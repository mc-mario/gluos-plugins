"""A Log meal button on each photo capture that sends the photo to SparkyFitness. No model calls.

SparkyFitness (github.com/CodeWithCJ/SparkyFitness, self-hosted) logs a meal in two calls, both
authenticated with an API key in the ``x-api-key`` header:

1. ``POST <base>/api/food-entry-meals`` (JSON: ``name``, ``meal_type``, ``entry_date``,
   ``entry_time``, ``foods``, ``client_id``) creates a logged meal with no foods yet and answers
   ``201`` with its ``id``. ``client_id`` is a replay key: a repeat answers with the meal it
   already stored and logs nothing new.
2. ``POST <base>/api/food-entry-meals/<id>/image`` (multipart, file field ``images``; PNG, JPEG,
   GIF or WebP up to 10 MB) sets that meal's photo, replacing any earlier one.

``client_id`` is derived from the attachment id, so every send of one photo names the same meal:
a second press, a repeated answer or a crash between the two calls never logs it twice.

Flow: ``on_ingest`` (photos only; with the ``tag`` setting, only captures whose text holds that
``#tag``) puts the card on the capture; the button runs ``log_meal``, which checks
``ctx.gate("sparky_post")``: ``allow`` sends now, ``ask`` requests an approval and waits,
``deny`` sends nothing. Answering the request runs ``on_approval_decided``, which reads
the open requests and sends once for each approved one. Each card state is kept in the ``meals``
collection, each approval request in ``asks``. A failed send shows on the card and raises, so
``source_health`` is degraded; nothing is retried on its own. The API key is only ever put in a
request header: never in a card, a record, an error or ``source_health``.
"""

import json
import re
import urllib.error
import urllib.request
import uuid
from datetime import datetime

PLUGIN = "sparky-meal-button"
CLASS = "sparky_post"
ACTION = f"{PLUGIN}.log_meal"
SURFACE_PREFIX = f"plugin:{PLUGIN}:timeline_card:"
TIMEOUT_SECONDS = 10
MAX_ANSWER = 256 * 1024  # a logged meal's JSON is a few KB
MAX_PHOTO = 9 * 1024 * 1024  # SparkyFitness takes 10 MB per file and 10 MB per request
PHOTO_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snacks")
MEAL_WORDS = {"breakfast": "breakfast", "lunch": "lunch", "dinner": "dinner", "snacks": "a snack"}
PLAIN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
SPARKY_ID = re.compile(r"[0-9a-fA-F-]{36}")  # a uuid: it goes into the next request's path


class SendFailed(RuntimeError):
    """A send that did not happen; the message is plain words for the card and source_health."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the API key to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def handle(ctx, trigger, payload):
    if trigger["type"] == "on_ingest":
        return on_capture(ctx, payload)
    if trigger["type"] == "action":
        return on_press(ctx, payload)
    return on_answer(ctx)


# --- the three triggers ---


def on_capture(ctx, event):
    """Put the card on a new capture whose photo SparkyFitness can take."""
    object_id = event.get("object_id")
    found = [
        a for a in event.get("attachments", [])
        if a.get("kind") == "image" and a.get("mime_type") in PHOTO_TYPES
    ]  # fmt: skip
    if not isinstance(object_id, str) or not found or not tagged(ctx, object_id):
        return {"card": False}
    photo = find_photo(ctx, object_id, found[0].get("id"))
    meal = load_meal(ctx, photo)
    config = read_config(ctx.config)
    if meal is None:
        meal = save_meal(ctx, photo, state="offered")
    publish(ctx, photo, meal, config)
    return {"card": True, "state": meal["state"]}


def tagged(ctx, object_id):
    """With the ``tag`` setting, whether the capture's text holds that tag (``#meal``: the core's
    own tags of the text, lowercase); without it, every photo is."""
    tag = ctx.config.get("tag")
    if not isinstance(tag, str) or not tag.strip(" #"):
        return True
    capture = ctx.get_object(object_id) or {}
    tags = (capture.get("props") or {}).get("tags") or []
    return tag.strip(" #").casefold() in tags


def on_press(ctx, context):
    """The Log meal (or Try again) button on one capture's card."""
    photo = find_photo(ctx, context.get("objectId"), context.get("attachmentId"))
    config = read_config(ctx.config)
    meal = load_meal(ctx, photo) or save_meal(ctx, photo, state="offered")
    if config is None:
        publish(ctx, photo, meal, None)
        return {"state": "unset"}
    if meal["state"] == "logged":  # already there: never twice
        publish(ctx, photo, meal, config)
        return {"state": "logged"}
    if meal["state"] == "waiting":
        status = ctx.approval(meal["node_id"]) if meal.get("node_id") else None
        if status == "pending":
            publish(ctx, photo, meal, config)
            return {"state": "waiting"}
        if status == "approved":
            return {"state": send(ctx, config, photo, meal, approved_node=meal["node_id"])}
    verdict = ctx.gate(CLASS).verdict
    if verdict == "deny":
        meal = save_meal(ctx, photo, state="denied", approved_node=meal.get("approved_node"))
        publish(ctx, photo, meal, config)
        return {"state": "denied"}
    approved = meal.get("approved_node")  # a send this photo was approved for, which then failed
    if verdict == "allow" or (approved and ctx.approval(approved) == "approved"):
        return {"state": send(ctx, config, photo, meal, approved_node=approved)}
    where = f"for {day_words(photo)}, as {meal_words(photo, config)}"
    node = ctx.request_approval(
        CLASS,
        f"Send a meal photo to SparkyFitness {where}",
        {"object_id": photo["object_id"], "attachment_id": photo["id"]},
    )
    if node is None:  # the tier changed since the gate above: decide again
        return on_press(ctx, context)
    ctx.put_record(
        "asks",
        {"open": True, "object_id": photo["object_id"], "attachment_id": photo["id"]},
        record_id=node,
    )
    meal = save_meal(ctx, photo, state="waiting", node_id=node)
    publish(ctx, photo, meal, config)
    return {"state": "waiting"}


def on_answer(ctx):
    """Act once on each open approval request the person has answered: the one just decided, and
    any earlier answer whose run was lost (a stopped queue)."""
    config = read_config(ctx.config)
    if config is None:  # nowhere to send yet: the requests stay open
        return {"sent": 0}
    sent, failures = 0, []
    page = ctx.query_page("asks")
    while True:
        for ask in page["records"]:
            if ask.data["open"]:
                try:
                    sent += resume(ctx, config, ask)
                except SendFailed as failure:
                    failures.append(str(failure))
        if not page["has_more"]:
            break
        page = ctx.query_page("asks", after=page["next_after"])
    if failures:  # each card says so already; this marks the plugin degraded
        raise SendFailed(" ".join(failures))
    return {"sent": sent}


def resume(ctx, config, ask):
    """1 if this answered request led to a send, else 0; closes the request once acted on."""
    status = ctx.approval(ask.id)
    if status == "pending":
        return 0
    try:
        photo = find_photo(ctx, ask.data["object_id"], ask.data["attachment_id"])
    except ValueError:  # the capture or its photo is gone: nothing to send or show
        close(ctx, ask)
        return 0
    meal = load_meal(ctx, photo)
    if meal is None or meal["state"] != "waiting" or meal.get("node_id") != ask.id:
        close(ctx, ask)  # a later press already took this photo elsewhere
        return 0
    if status != "approved":  # dismissed, expired, or no longer ours: offer the button again
        close(ctx, ask)
        publish(ctx, photo, save_meal(ctx, photo, state="offered"), config)
        return 0
    if ctx.gate(CLASS).verdict == "deny":  # turned off since the approval
        close(ctx, ask)
        publish(ctx, photo, save_meal(ctx, photo, state="denied", approved_node=ask.id), config)
        return 0
    try:
        send(ctx, config, photo, meal, approved_node=ask.id)
    finally:  # sent or failed, this request is done; a failed send keeps its approval for retry
        close(ctx, ask)
    return 1


def close(ctx, ask):
    ctx.put_record("asks", {**ask.data, "open": False}, record_id=ask.id)


# --- the photo and its state ---


def find_photo(ctx, object_id, attachment_id):
    """The attachment, checked: it belongs to that object and is a photo SparkyFitness takes.
    Raises ``ValueError`` otherwise (ids from a button press are never trusted)."""
    if not isinstance(object_id, str) or not PLAIN_ID.fullmatch(object_id):
        raise ValueError("objectId must be an object id")
    if not isinstance(attachment_id, str) or not PLAIN_ID.fullmatch(attachment_id):
        raise ValueError("attachmentId must be an attachment id")
    found = [a for a in ctx.list_attachments(object_id) if a["id"] == attachment_id]
    if not found:
        raise ValueError("that attachment does not belong to that object")
    (attachment,) = found
    if attachment["kind"] != "image" or attachment["mime_type"] not in PHOTO_TYPES:
        raise ValueError("that attachment is not a PNG, JPEG, GIF or WebP photo")
    taken = datetime.fromisoformat(str(attachment["created_at"]).replace("Z", "+00:00"))
    return {
        "id": attachment_id,
        "object_id": object_id,
        "mime_type": attachment["mime_type"],
        "taken": taken.astimezone(),  # the diary day and time follow this server's clock
    }


def load_meal(ctx, photo):
    for row in ctx.query_records("meals", target_object_id=photo["object_id"], limit=200):
        if row.data["attachment_id"] == photo["id"]:
            return dict(row.data)
    return None


def save_meal(ctx, photo, *, state, **fields):
    data = {"object_id": photo["object_id"], "attachment_id": photo["id"], "state": state}
    data.update({k: v for k, v in fields.items() if v is not None})
    ctx.put_record(
        "meals", data, target_object_id=photo["object_id"], record_id=f"{PLUGIN}:{photo['id']}"
    )
    return data


def send(ctx, config, photo, meal, *, approved_node=None):
    """Send the photo now; ``"logged"``, or record the failure on the card and raise."""
    retry = True
    try:
        try:
            data, _ = ctx.read_attachment(photo["id"], max_bytes=MAX_PHOTO)
        except LookupError:
            retry = False
            raise SendFailed("The photo is no longer stored here.") from None
        except ValueError:  # over max_bytes
            retry = False
            raise SendFailed("The photo is over 9 MB, more than SparkyFitness takes.") from None
        meal_id = post_meal(config, photo, data)
    except SendFailed as failure:
        failed = save_meal(
            ctx, photo, state="failed", reason=str(failure), retry=retry,
            approved_node=approved_node,
        )  # fmt: skip
        publish(ctx, photo, failed, config)
        raise
    publish(ctx, photo, save_meal(ctx, photo, state="logged", sparky_meal_id=meal_id), config)
    return "logged"


# --- SparkyFitness ---


def read_config(config):
    """``{"base_url", "api_key", "meal_type"}``, or ``None`` until both address and key are set.
    A wrong value raises without naming the key (a config saved before the manifest changed)."""
    base_url, api_key = config.get("base_url"), config.get("api_key")
    if base_url in (None, "") or api_key in (None, ""):
        return None
    if not isinstance(base_url, str) or not re.match(r"https?://[^/\s]+", base_url):
        raise ValueError("config base_url must start with http:// or https:// and a host")
    if not isinstance(api_key, str) or not api_key.strip() or "\n" in api_key or "\r" in api_key:
        raise ValueError("config api_key must be one line of text")
    meal_type = config.get("meal_type")
    if meal_type not in (None, "", *MEAL_TYPES):
        raise ValueError("config meal_type must be breakfast, lunch, dinner or snacks")
    return {"base_url": base_url.rstrip("/"), "api_key": api_key.strip(), "meal_type": meal_type}


def post_meal(config, photo, data):
    """Log the meal, then set its photo; returns SparkyFitness's meal id."""
    base, taken = config["base_url"], photo["taken"]
    meal = {
        "name": "Meal photo",
        "meal_type": meal_type(photo, config),
        "entry_date": taken.date().isoformat(),
        "entry_time": taken.strftime("%H:%M"),
        "foods": [],
        "client_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"glueos:{PLUGIN}:{photo['id']}")),
    }
    created = call(
        config,
        f"{base}/api/food-entry-meals",
        json.dumps(meal).encode(),
        "application/json",
        (200, 201),
    )
    meal_id = created.get("id") if isinstance(created, dict) else None
    if not isinstance(meal_id, str) or not SPARKY_ID.fullmatch(meal_id):
        raise SendFailed("SparkyFitness gave an answer this plugin does not understand.")
    boundary = f"glueos-{uuid.uuid4().hex}"
    ext = PHOTO_TYPES[photo["mime_type"]]
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="images"; filename="meal.{ext}"\r\n'
            f"Content-Type: {photo['mime_type']}\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    call(
        config,
        f"{base}/api/food-entry-meals/{meal_id}/image",
        body,
        f"multipart/form-data; boundary={boundary}",
        (200,),
    )
    return meal_id


def call(config, url, body, content_type, ok):
    """POST to SparkyFitness; the JSON answer, or ``SendFailed`` in plain words."""
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "x-api-key": config["api_key"],
        },
    )
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
            answer = response.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as error:
        error.close()
        raise SendFailed(refusal(error.code)) from None
    except TimeoutError:
        raise SendFailed("SparkyFitness did not answer in time.") from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise SendFailed("SparkyFitness did not answer in time.") from None
        raise SendFailed("SparkyFitness could not be reached.") from None
    except OSError:
        raise SendFailed("SparkyFitness could not be reached.") from None
    if status not in ok:
        raise SendFailed(refusal(status))
    if len(answer) > MAX_ANSWER:
        raise SendFailed("SparkyFitness gave an answer this plugin does not understand.")
    try:
        return json.loads(answer)
    except ValueError:
        raise SendFailed("SparkyFitness gave an answer this plugin does not understand.") from None


def refusal(status):
    if status in (401, 403):
        return "SparkyFitness did not accept the API key. Check it in Settings, under Plugins."
    if 300 <= status < 400:
        return "SparkyFitness sent this request elsewhere. Check its address in Settings."
    if status == 404:
        return "SparkyFitness was not found at that address. Check it in Settings."
    if status == 413:
        return "The photo is larger than SparkyFitness takes."
    return f"SparkyFitness answered with an error ({status})."


# --- the card ---


def meal_type(photo, config):
    if config and config.get("meal_type"):
        return config["meal_type"]
    hour = photo["taken"].hour
    if 5 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 16:
        return "lunch"
    if 18 <= hour < 23:
        return "dinner"
    return "snacks"


def meal_words(photo, config):
    return MEAL_WORDS[meal_type(photo, config)]


def day_words(photo):
    taken = photo["taken"]
    return f"{taken:%A} {taken.day} {taken:%B}"


def publish(ctx, photo, meal, config):
    """The capture's one card, in the state ``meal`` is in."""
    press = {
        "event": {
            "name": ACTION,
            "context": {"objectId": photo["object_id"], "attachmentId": photo["id"]},
        }
    }
    log = [{"label": "Log meal", "action": press}]
    where = f"for {day_words(photo)}, as {meal_words(photo, config)}"
    state = meal["state"]
    if config is None:
        title = "Set up SparkyFitness to log this meal"
        body = "Add your SparkyFitness address and API key in Settings, under Plugins."
        actions = log
    elif state == "logged":
        title, body, actions = "Logged to SparkyFitness", f"Added to your diary {where}.", []
    elif state == "waiting":
        title = "Waiting for your approval"
        body = "Approve it on Home to send this photo to SparkyFitness."
        actions = []
    elif state == "denied":
        title = "Not sent to SparkyFitness"
        body = "Sending photos to SparkyFitness is turned off in your settings."
        actions = log
    elif state == "failed":
        title, body = "Could not log this meal", meal.get("reason") or "Something went wrong."
        actions = [{"label": "Try again", "action": press}] if meal.get("retry", True) else []
    else:
        title, body, actions = "Log this photo as a meal", f"It goes to SparkyFitness {where}.", log
    card = {"id": "meal", "component": "GlanceCard", "title": title, "body": body}
    if actions:
        card["actions"] = actions
    ctx.publish_surface(
        "timeline_card",
        [{"id": "root", "component": "Column", "children": ["meal"]}, card],
        surface_id=SURFACE_PREFIX + photo["object_id"],
        target_object_id=photo["object_id"],
    )
