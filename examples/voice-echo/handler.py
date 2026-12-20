"""Voice echo: the example voice provider (VOX.1), and what GlueOS's voice tests call.

A provider plugin declares a ``voice`` trigger; ``handle`` then serves one call through
``ctx.call`` until the call ends, on a thread of its own. This one calls no service: it plays the
owner's audio back, and treats each typed line as a heard turn, which it says back. Typed:

- ``tool <name> [<JSON arguments>]`` runs one of GlueOS's tools and says its result;
- ``bye`` says goodbye and hangs up; ``refuse`` refuses the call; ``fail`` raises.
"""

import json


def handle(ctx, trigger, payload):
    call = ctx.call
    call.state("listening")
    turn = 0
    while True:
        item = call.receive(timeout=1.0)
        if item is None:
            continue
        if item.kind == "end":
            return None
        if item.kind == "audio":
            call.play(item.pcm)
        elif item.kind == "tool_result":
            call.said(f"{item.name} came back: {json.dumps(item.result)}", final=True)
        elif item.kind == "text":
            turn += 1
            if not answer(call, item.text.strip(), turn):
                return None


def answer(call, text, turn):
    """Hear ``text`` and answer it; False when the call is over."""
    call.heard(text[: len(text) // 2], final=False)  # a partial turn first, as a real voice does
    call.heard(text, final=True)
    if text == "fail":
        raise RuntimeError("echo broke while holding sk-not-for-the-owner")
    if text == "refuse":
        call.refuse("Voice echo refuses a call that asks it to. Say something else next time.")
        return False
    call.state("speaking")
    if text.startswith("tool "):
        name, _, raw = text[len("tool ") :].partition(" ")
        args = json.loads(raw) if raw.strip() else {}
        result = call.run_tool(name, args, f"echo-{turn}")
        call.said(f"{name}: {json.dumps(result, sort_keys=True)}", final=True)
    elif text == "bye":
        call.said("Bye.", final=True)
        return False
    else:
        call.said(f"You said: {text}", final=True)
    call.state("listening")
    return True
