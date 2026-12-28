#!/usr/bin/env python3
"""The part of `try.mjs` that is the bot: `python3 try_client.py SOCKET ANSWERS`.

It makes one visit with the client of the bot (`app/world_body.py`). Then it reads each answer that the body gave in the
run (ANSWERS: one line for each, `[request, answer]`) as the bot reads it: a form that the bot refuses is an error.
It prints one line of JSON: what each step gave, the number of the answers, and the ones that the bot cannot read.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.world_body import Body  # noqa: E402
from app.world_body_data import Action, BadAnswer, read_action, read_data  # noqa: E402


async def visit(path: str) -> list[str]:
    body, steps = Body(path, "trial", "client"), []
    for call in (body.open(), body.act("look", {}), body.act("walk", {"x": -2, "y": 101, "z": 0}),
                 body.act("craft", {"item": "stick", "count": 4}), body.act("craft", {"item": "stick", "count": True}), body.close()):
        outcome = await call
        steps.append(f"{outcome.status} {outcome.reason} {type(outcome.data).__name__}")
    return steps


def misfit(request: dict, answer: dict) -> str | None:
    """Why the bot cannot read this answer, or None."""
    name, args = request["op"], {}
    if name == "act":
        action = read_action(request["action"]["name"], request["action"]["args"])
        if not isinstance(action, Action):
            return f"request {action.reason}"
        name, args = action.name, action.args
    try:
        if answer["status"] != "unknown":
            read_data(name, args, answer["status"], answer["data"])
    except BadAnswer:
        return "answer"
    return None


def main() -> None:
    path, answers = sys.argv[1:]
    pairs = [json.loads(line) for line in Path(answers).read_text().splitlines()]
    bad = [[why, request, answer] for request, answer in pairs if (why := misfit(request, answer))]
    print(json.dumps({"steps": asyncio.run(visit(path)), "answers": len(pairs), "bad": bad}))


if __name__ == "__main__":
    main()
