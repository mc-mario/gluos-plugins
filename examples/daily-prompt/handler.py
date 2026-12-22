"""One short question a day, in a line under the home greeting (DESIGN §3.5). No model calls.

The ``cron`` trigger (8 pm unless the owner sets another time under Schedule) and the ``ask``
command publish today's question as an ``ephemeral_window`` surface that expires after
``hours_open`` hours: skipped, it goes quietly and nothing waits as overdue. ``write`` (the
prompt's "Write it down") makes a note titled with the question and tagged ``daily-prompt`` in its
Tags field, its words left empty for the owner, retires the prompt and answers
``{"open": <note id>}``, so the app that pressed it opens the note to write in.

Questions rotate by the owner's date, so every run of one day asks the same one; no state is
kept.
"""

from datetime import timedelta

SURFACE_ID = "plugin:daily-prompt:today"
SLOT = "ephemeral_window"
TAG = "daily-prompt"  # in the note's Tags, never in its words
QUESTION_MAX = 140
HOURS_DEFAULT = 4
QUESTIONS = (
    "What made you laugh today?",
    "Who did you talk to today?",
    "What did you learn today?",
    "What are you looking forward to?",
    "What was the best thing you ate today?",
    "What surprised you today?",
    "What would you do again tomorrow?",
)


def handle(ctx, trigger, payload):
    if trigger.get("id") == "write":
        return write(ctx, payload)
    return ask(ctx)


def ask(ctx):
    """Publish today's question, open for ``hours_open`` hours; asking again replaces it."""
    question = today(ctx)
    hours = read_hours(ctx.config)
    expires = ctx.at + timedelta(hours=hours)
    ctx.publish_surface(SLOT, prompt(question), surface_id=SURFACE_ID, expires_at=iso(expires))
    return {"question": question, "expires_at": iso(expires)}


def write(ctx, payload):
    """A note titled with the question pressed (today's when the press carries none), tagged and
    with one empty block to write in; and the prompt retired: it expires now, so it leaves the
    greeting and the mascot at once."""
    question = payload.get("question") if isinstance(payload, dict) else None
    if not isinstance(question, str) or not 0 < len(question.strip()) <= QUESTION_MAX:
        question = today(ctx)
    note = ctx.create_object(
        "note",
        title=" ".join(question.split()),
        blocks={"version": 1, "blocks": [{"id": "answer", "type": "markdown", "text": ""}]},
        fields={"Tags": [TAG]},
    )
    ctx.publish_surface(SLOT, prompt(question), surface_id=SURFACE_ID, expires_at=iso(ctx.at))
    return {"open": note["id"]}


def prompt(question):
    """One card: the question as its title and one action. The app draws it as one line."""
    write_it = {"event": {"name": "daily-prompt.write", "context": {"question": question}}}
    return [
        {
            "id": "root",
            "component": "GlanceCard",
            "title": question,
            "actions": [{"label": "Write it down", "action": write_it}],
        }
    ]


def today(ctx):
    questions = read_questions(ctx.config)
    day = ctx.at.astimezone(ctx.policy.timezone).date()  # the owner's day (GLUEOS_TIMEZONE)
    return questions[day.toordinal() % len(questions)]


def read_questions(config):
    """The owner's questions (``|``-separated), else the built-in ones; one too long raises."""
    raw = config.get("questions")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return QUESTIONS
    if not isinstance(raw, str):
        raise ValueError("config questions must be text")
    found = [" ".join(q.split()) for q in raw.split("|") if q.strip()]
    if any(len(q) > QUESTION_MAX for q in found):
        raise ValueError(f"each question must be at most {QUESTION_MAX} characters")
    return tuple(found)


def read_hours(config):
    hours = config.get("hours_open", HOURS_DEFAULT)
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24:
        raise ValueError("config hours_open must be a whole number from 1 to 24")
    return hours


def iso(at):
    return at.isoformat().replace("+00:00", "Z")
