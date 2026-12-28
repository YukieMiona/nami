#!/usr/bin/env python3
"""Look at the page of the control app with no Telegram client.

`serve` starts the server of the app (`app.control_api`) on a port, with synthetic settings, a
temporary data folder and a synthetic bot token, and prints the address of the page. The address
has an `initData` that is signed for that token, in the form that the script of Telegram reads
(`#tgWebAppData=...`), so the page in a browser works as in Telegram: it loads the data, and a
change is stored in the temporary folder. A restart request stops no process.

    # in the test image, with the port published to this host only:
    docker run --rm -p 127.0.0.1:18787:8787 -v "$PWD:/app" -w /app nami-dev:local \\
        python tests/eval/app_page.py serve --lang zh
    # then, on the host, a picture of a tab or of the page of a group (/tmp/page-0.png):
    node tests/eval/app_shots.mjs "<address>" /tmp/page

The address can have `?tab=settings`, `?group=<name>`, `?page=activity` or `?chat=<ID>` (`-100123`, `-100456`
or `111`) before the `#` part. The page Activity has 7 synthetic turns (`synthetic_turns`). Use synthetic data
only. The program needs aiohttp (the test image has it) and is not part of a suite: the runner
allows no listening socket.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
for _path in (str(ROOT / "tests" / "eval"), str(ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

#: The colors of the dark theme of Telegram for Android, so the picture is close to the app.
DARK = {
    "bg_color": "#17212b", "text_color": "#f5f5f5", "hint_color": "#708499", "button_color": "#5288c1",
    "button_text_color": "#ffffff", "secondary_bg_color": "#0e1621", "section_bg_color": "#17212b",
    "section_separator_color": "#101921",
}
#: The colors of the light theme of Telegram for Android (`--theme light`).
LIGHT = {
    "bg_color": "#ffffff", "text_color": "#000000", "hint_color": "#999999", "button_color": "#3390ec",
    "button_text_color": "#ffffff", "secondary_bg_color": "#f0f0f0", "section_bg_color": "#ffffff",
    "section_separator_color": "#e7e7e7",
}
OWNER = 111
# The synthetic groups of the tab Chats, with their titles.
GROUPS = {-100123: "Tea room", -100456: "Night owls"}
GROUPS_FIRST = -100123


SYNTHETIC_MEMORIES = (
    "", "Lin plays badminton each Tuesday", "Kai 在学日语，十二月有 N2 考试", "Mio の猫の名前は「もち」です 🐈",
    "Lin 和 Kai 约好春天一起去海边露营，Kai 负责帐篷，Lin 负责吃的，还没定哪个周末",
)


def synthetic_turns() -> None:
    """Fill the ring of the page Activity through the trace calls of production, with synthetic
    chats only, then give each turn a time in the last hour and a length (the calls take no time here)."""
    import dataclasses as dc

    from app import activity, trace

    def reply(chat: int, direct: bool, steps: list[tuple[str, str, str]], **record: object) -> None:
        with trace.turn("reply"):
            for stage, verdict, rule in steps:
                values: dict[str, object] = {"chat": chat, "stage": stage, "verdict": verdict, "rule": rule}
                if stage == "gate":
                    values["direct"] = direct
                if stage == "model":
                    values["model"] = "primary-model"
                if stage == "record":
                    values.update(record)
                trace.trace("reply", stage, **values)

    def own(chat: int, steps: list[tuple[str, dict[str, object]]]) -> None:
        with trace.turn("proactive"):
            for what, values in steps:
                trace.trace("proactive", what, chat=chat, **values)

    activity.reset()
    first, second = GROUPS_FIRST, list(GROUPS)[1]
    reply(OWNER, True, [("gate", "go", "bubble_limit"), ("context", "go", "context_read"), ("prompt", "go", "prompt_built"),
                        ("model", "go", "model_answer"), ("guards", "go", "kept"), ("parse", "go", "parse_reply"),
                        ("send", "go", "send_bubbles"), ("send", "go", "bubble_sent"), ("send", "go", "bubble_sent"),
                        ("record", "go", "sent")], delivered=2)
    reply(first, False, [("gate", "drop", "rate_window")])
    own(first, [("Gate open", {"gate": "open", "notes": 1}), ("outcome", {"outcome": "passed"})])
    reply(first, False, [("gate", "go", "interject_bubble_limit"), ("context", "go", "context_read"),
                         ("prompt", "go", "prompt_built"), ("model", "go", "model_answer"), ("guards", "drop", "pass"),
                         ("record", "drop", "silence")], delivered=0)
    reply(second, True, [("gate", "go", "bubble_limit"), ("context", "go", "context_read"), ("prompt", "go", "prompt_built"),
                         ("model", "drop", "model_error"), ("record", "drop", "nothing_delivered")], delivered=0)
    own(OWNER, [("outcome", {"outcome": "follow_up_sent"})])
    reply(second, True, [("gate", "wait", "cooldown")])
    now = time.time()
    lengths = [9.4, 0.1, 6.2, 7.8, 31.0, 5.1, 0.1]
    made = list(activity._ring)  # a synthetic time for each turn of this tool
    activity._ring.clear()
    for n, (summary, length) in enumerate(zip(made, lengths, strict=True)):
        started = now - 3000 + n * 420
        count = max(1, len(summary.steps))
        steps = tuple((s, v, r, int(length * 1000 * (i + 1) / count)) for i, (s, v, r, _) in enumerate(summary.steps))
        activity._ring.append(dc.replace(summary, started=started, ended=started + length, steps=steps))


def synthetic_room(settings: object) -> None:
    """Things for her room through the code of production: each kind, two on the desk and one under it, and two on a
    bed that is turned with its head to the viewer."""
    from app import room

    for thing in (
        {"kind": "bed", "x": 1, "y": 3.5, "turn": 180, "colour": "blue"}, {"kind": "desk", "x": 5, "y": 3, "turn": 90, "colour": "wood"},
        {"kind": "chair", "x": 4.25, "y": 3, "colour": "wood"}, {"kind": "shelf", "x": 0.25, "y": 1.5, "turn": 270, "colour": "beige"},
        {"kind": "rug", "x": 3, "y": 1.25, "colour": "teal"}, {"kind": "plant", "name": "pink flower", "x": 5.5, "y": 0.5, "colour": "pink"},
        {"kind": "plant", "x": 0.25, "y": 0.5, "colour": "green"}, {"kind": "lamp", "x": 2.5, "y": 3.5, "colour": "yellow"},
        {"kind": "cup", "name": "warm cocoa", "on": "2", "colour": "white", "note": "still warm"},
        {"kind": "book", "name": "my diary", "on": "2", "colour": "red", "note": "nobody else reads it"},
        {"kind": "poster", "name": "a whale at night", "on": "north", "colour": "navy"}, {"kind": "poster", "name": "map", "on": "west", "colour": "beige"},
        {"kind": "thing", "name": "music box", "x": 3, "y": 1.25, "colour": "purple"},
        {"kind": "thing", "name": "secret box", "x": 5, "y": 3, "colour": "orange", "note": "under the desk"},
        {"kind": "book", "name": "poems", "on": "1", "colour": "green"}, {"kind": "thing", "name": "toy whale", "on": "1", "colour": "navy"},
    ):
        done = room.change(settings, {"action": "place", "name": thing["kind"], **thing})
        if not done.startswith("Done"):
            raise ValueError(f"the synthetic thing is refused: {done}")


def address(port: int, lang: str, *, theme: dict[str, str] | None = DARK, query: str = "") -> str:
    """The address of the page on this host, with a signed `initData` and a theme."""
    import nami_cli

    signed = urllib.parse.urlencode(urllib.parse.parse_qsl(nami_cli.init_data(OWNER, lang=lang)))
    parts = [f"tgWebAppData={urllib.parse.quote(signed, safe='')}", "tgWebAppVersion=7.10", "tgWebAppPlatform=android"]
    if theme:
        parts.append(f"tgWebAppThemeParams={urllib.parse.quote(json.dumps(theme))}")
    return f"http://127.0.0.1:{port}/{query}#" + "&".join(parts)


async def serve(port: int, public_port: int, lang: str, seconds: float, changes: list[str], theme: str = "dark") -> None:
    import nami_cli
    from aiohttp import web

    from app import control_api
    from app import settings_table as table
    from app.config import Settings, local_zone

    with tempfile.TemporaryDirectory(prefix="nami-page-") as folder:
        os.environ["DATA_DIR"] = folder
        os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
        # The synthetic owner and groups also in the environment: a change loads the settings again from it
        # and refuses a value when the new settings have a problem that the running ones have not.
        os.environ["OWNER_IDS"] = str(OWNER)
        os.environ["ALLOWED_CHAT_IDS"] = ",".join(str(group) for group in GROUPS)
        os.environ["PROACTIVE_ENABLED"] = "true"
        os.environ["PROACTIVE_CHAT_IDS"] = str(GROUPS_FIRST)
        # The model page: a primary, a fallback and one more provider, with synthetic names and keys.
        # No request leaves this host: the model list of a provider is a double.
        os.environ.update({
            "LLM_MODEL": "primary-model", "LLM_FALLBACK_BASE_URL": "https://fallback.invalid/v1", "LLM_FALLBACK_MODEL": "backup-model",
            "LLM_FALLBACK_API_KEY": "synthetic-fallback-key", "SYNTHETIC_API_KEY": "synthetic-key",
            "MODEL_PROVIDERS": json.dumps([{"name": "second", "format": "openai-responses",
                                            "base_url": "https://second.invalid/v1", "key_env": "SYNTHETIC_API_KEY"}]),
        })

        class ModelList:
            async def model_names(self) -> list[str]:
                return ["second-model", "second-model-small"]

            async def aclose(self) -> None:
                return None

        control_api.build_model = lambda provider, model="": ModelList()
        from app.db import Store

        # A store in the temporary folder, with synthetic model calls and her own messages of today.
        store = Store(str(Path(folder) / "page.db"))
        for model, kind, status, attempt, request in (
            ("primary-model", "reply", "ok", 1, "a"), ("primary-model", "reply", "ok", 1, "b"),
            ("primary-model", "reply", "error", 1, "c"), ("second-model", "reply", "ok", 2, "c"),
            ("primary-model", "vision", "ok", 1, "d"), ("primary-model", "memory", "ok", 1, "e"),
            ("backup-model", "proactive", "error", 1, "f"),
        ):
            store.llm.record_call(kind=kind, model=model, input_tokens=900, output_tokens=120, duration_ms=2400,
                                  status=status, request_id=request, attempt=attempt)
        from app.cost import day_start

        start = day_start(time.time(), local_zone(Settings.load()))
        for outcome, count in (("sent", 2), ("passed", 5), ("dropped", 1)):
            store.counters.set(GROUPS_FIRST, f"proactive_{outcome}_{start}", count)
        # Synthetic members of the first group, and how they made her feel (the page of a chat).
        for uid, name, change in ((901, "Lin", -22), (902, "Kai", 8), (903, "Mio", 0)):
            store.profiles.touch(GROUPS_FIRST, uid, name, "")
            if change:
                store.profiles.bump_affinity(GROUPS_FIRST, uid, change)
        for uid, felt, delta, affinity in ((903, "tease", 1, 51), (902, "warm", 3, 58), (901, "rude", -5, 28)):
            store.profiles.record_felt(GROUPS_FIRST, uid, felt, delta, affinity)
        for uid, note in ((901, "Talks fast and likes to win an argument, but brings snacks for all."), (902, "Quiet in the morning. Helps when a computer breaks.")):
            store.profiles.set_note(GROUPS_FIRST, uid, note, hidden_note="Synthetic private note")
        # More memories than the first answer of the memory page has.
        for n in range(1, 61):
            store.memories.add(GROUPS_FIRST, SYNTHETIC_MEMORIES[n] if n < len(SYNTHETIC_MEMORIES) else f"Synthetic fact {n:02d}: number {n * n}",
                               observed=int(time.time()) - n * 86400)
        llm = SimpleNamespace(max_tokens=1024, provider_status=lambda: {
            "model": "primary-model", "reply_model": "", "second_model": "second-model",
            "fallback_model": "backup-model", "primary_in_cooldown": False,
        })
        ctx = SimpleNamespace(
            settings=dataclasses.replace(Settings.load(), owner_ids=frozenset({OWNER}), allowed_chat_ids=frozenset(GROUPS),
                                         proactive_enabled=True, room_enabled=True, proactive_chat_ids=frozenset(list(GROUPS)[:1])),
            store=store, llm=llm,
            proactive=None, follow_up=None, started_at=time.time() - 3600,
        )
        for group, title in GROUPS.items():
            store.group_titles.remember(group, title)
        synthetic_turns()
        synthetic_room(ctx.settings)
        for change in changes:
            key, _, value = change.partition("=")
            table.change(ctx, key.strip(), value.strip())
        runner = web.AppRunner(control_api.build_app(ctx, restart=lambda: print("restart asked (no process is stopped)", flush=True)))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        print(address(public_port, lang, theme=LIGHT if theme == "light" else DARK), flush=True)
        try:
            await asyncio.sleep(seconds)
        finally:
            await runner.cleanup()
            store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app_page.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("serve", help="start the page with synthetic data and print its address")
    one.add_argument("--port", type=int, default=8787, help="the port in this process (default 8787)")
    one.add_argument("--public-port", type=int, default=18787, help="the port of the host in the printed address (default 18787)")
    one.add_argument("--lang", default="en", help="the language of the Telegram client of the synthetic owner (default en)")
    one.add_argument("--theme", choices=("dark", "light"), default="dark", help="the Telegram theme of the page (default dark)")
    one.add_argument("--seconds", type=float, default=600.0, help="how long the server runs (default 600)")
    one.add_argument("--change", action="append", default=[], metavar="KEY=VALUE",
                     help="a setting change before the start, for example COCOA_ENABLED=true (it then waits for a restart)")
    args = parser.parse_args(argv)
    asyncio.run(serve(args.port, args.public_port, args.lang, args.seconds, args.change, args.theme))
    return 0


if __name__ == "__main__":
    sys.exit(main())
