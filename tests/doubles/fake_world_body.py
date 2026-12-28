#!/usr/bin/env python3
"""A body with no world behind it: the child of `ops/world-body/supervisor.py` in the tests.

    python fake_world_body.py LOG [WHAT_OPEN_DOES]

It writes one line to LOG for each request that it executes: `[pid, op, seq, name]`. The name of an action tells what
it does; each other name gives an `ok`:

    hang    no answer                                   late    the answer comes after `seconds`
    stuck   no answer, and SIGTERM has no effect        twice   the same answer two times
    die     the process ends with no answer             big     an answer that is longer than the limit
    eat     takes `mb` of memory, then no answer        edit    the answer, with `old` replaced by `new` in its text
    env     the names of its environment variables      say     the `status` and the `reason` of the arguments
    refuse  a `refused` with the reason `no_room`       child   an `ok`, and a process that ignores SIGTERM stays

The process of `child` has a line of its own in LOG: `[pid, "child", seq, name]`.

When WHAT_OPEN_DOES is the path of a `.jsonl` file, the answers come from it: the transcript of the real body
(`ops/world-body/body/test/transcript.jsonl`), one line for each request, with the names of this visit. A line with
`does` (`["hang", {}]`) does that thing of the table instead.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time

IDENTITY = ("v", "generation", "session", "visit", "seq")


def answer(frame: dict, status: str = "ok", reason: str = "", **data) -> str:
    """The line that answers a request."""
    return json.dumps({**{k: frame[k] for k in IDENTITY}, "status": status, "reason": reason, "data": data}) + "\n"


def act(frame: dict, what: str, args: dict) -> str:
    if what == "die":
        os._exit(3)
    if what == "stuck":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if what in ("hang", "stuck", "eat"):
        held = b"x" * (args.get("mb", 0) * 1024 * 1024)
        time.sleep(600)
        del held
    if what == "late":
        time.sleep(args["seconds"])
    if what == "refuse":
        return answer(frame, "refused", "no_room")
    if what == "say":
        return answer(frame, args["status"], args["reason"])
    if what == "edit":
        return answer(frame).replace(args["old"], args["new"])
    line = answer(frame, did=what, env=sorted(os.environ) if what == "env" else [], **{"x": "x" * 16384} if what == "big" else {})
    return line * 2 if what == "twice" else line


def recorded(rows: list[str], frame: dict) -> str:
    """The answer of the real body to this request. A request that is not the recorded one gets no answer."""
    row = json.loads(rows[frame["seq"]])
    if (row["op"], row.get("action")) != (frame["op"], frame.get("action")):
        os._exit(4)
    if "does" in row:
        return act(frame, *row["does"])
    return json.dumps({**row["answer"], **{k: frame[k] for k in IDENTITY}}) + "\n"


def leave_a_child() -> int:
    """A process of the same group that ignores SIGTERM. It ignores the signal before it starts."""
    old = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    pid = os.fork()
    if pid == 0:
        time.sleep(600)
        os._exit(0)
    signal.signal(signal.SIGTERM, old)
    return pid


def main() -> None:
    log, on_open = sys.argv[1], [*sys.argv[2:], ""][0]
    rows = []
    if on_open.endswith(".jsonl"):
        with open(on_open, encoding="utf-8") as file:
            rows = file.read().splitlines()
    print("text of the server", file=sys.stderr, flush=True)
    for text in sys.stdin:
        frame = json.loads(text)
        action = frame.get("action") or {"name": on_open if frame["op"] == "open" else "", "args": {}}
        with open(log, "a", encoding="utf-8") as out:
            if action["name"] == "child":
                out.write(json.dumps([leave_a_child(), "child", frame["seq"], action["name"]]) + "\n")
            out.write(json.dumps([os.getpid(), frame["op"], frame["seq"], action["name"]]) + "\n")
        sys.stdout.write(recorded(rows, frame) if rows else act(frame, action["name"], action["args"]))
        sys.stdout.flush()


if __name__ == "__main__":
    main()
