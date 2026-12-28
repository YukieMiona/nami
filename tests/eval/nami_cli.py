#!/usr/bin/env python3
"""Operate Nami from a shell: one reply, the log lines of one turn, taps on the panel, or a request
to the control API.

This program is for a coding agent or a person who wants to see what the code does
without a suite run. It never reads or writes the data of production: `say` uses a new
store in memory. It calls no model and no network, except with `--real` (`say`, `video`, `visit --body`): for `say`, the
reply comes from the model of the environment (synthetic texts only, tools off).

    python tests/eval/nami_cli.py say "在吗" --answer "在|||怎么了"
    python tests/eval/nami_cli.py say "查一下" --chat 111 --owner \\
        --tool 'web_search:{"query":"x"}' --answer "查到了"
    python tests/eval/nami_cli.py logs --turn 1a066e7a --dir /data/logs
    python tests/eval/nami_cli.py tap pnl:tb:111 pnl:tv:111:58818:true pnl:tb:111

`say` runs one reply through the reply path of production (`app.handlers.core._flush`)
with the doubles of `tests/doubles/replykit.py`: a fake bot, a fake model that gives
the answer of `--answer`, and an in-memory `Store`. It prints what she sent, each
request that the model got, the offered tools, the log lines, the `DEBUG` lines of all
topics and the turn ID. `say` needs aiogram: run it in the test image
(`docker run --rm -v "$PWD:/app" -w /app nami-dev:local python tests/eval/nami_cli.py say ...`).

`own` runs her first message in a chat (`app.proactive.ProactiveWorker._tick_chat`) with a fake bot and a
fake model, and prints what she sent, the prompt and the log lines. It calls no model.

`logs` reads the log files of a folder and prints each line of one turn (`turn=<id>`),
with the flight recorder lines of that turn. It needs only the standard library. A
`DEBUG` line can have chat text when `DEBUG_TEXT=true`: read production lines only with
`DEBUG_TEXT=false` (`AGENTS.md`, "Logs").

`tap` gives each callback data of the inline panel to the handler of production
(`app.handlers.panel.on_panel_callback`), in the given order, as one member in one chat.
It prints the page, the buttons and the toast of each tap, and then the override file.
The data folder is a temporary folder, and the restart button stops no process. With
`--pending N`, the chat has a batch of N turns in `pending` and a flush task that runs
before the first tap; each tap then also prints `topic_gen`, the length of `pending` and
the state of that task. `tap` needs aiogram, as `say` does.

`api` sends requests to the JSON API of the control app (`app.control_api`), in the given order,
with an `initData` that is signed for a synthetic bot token. Each request is `METHOD PATH` or
`METHOD PATH JSON`. It prints the status and the body of each answer, and then the override file.
The options make an `initData` that the API must refuse. `api` needs aiohttp, as `say` does.

    python tests/eval/nami_cli.py api "GET /api/settings"
    python tests/eval/nami_cli.py api 'POST /api/settings/COCOA_ENABLED {"value": true}' --not-owner
    python tests/eval/nami_cli.py api 'POST /api/models/key/primary {"key": "sk-test-0000000000000000wxyz"}' "DELETE /api/models/key/primary"

The model list of a provider and the key test after a key change go to a fake that lists no model:
`api` sends no request to a provider.

`state` gives what `app.planner.render_state` (the 【你现在】 block of the reply prompt) and `render_status`
(the text of `/status`) make at a time of her clock, with a synthetic day plan and mood in a temporary store.
It needs only the dependencies of the app, not aiogram.

    python tests/eval/nami_cli.py state --at "2026-11-21 03:10" --sleep 01:00-09:00 --mood 0.3
    python tests/eval/nami_cli.py state --at "2026-10-01 15:00" --lang zh    # a holiday note, no plan

`visit` runs one visit to her world of blocks through `app.world_time.WorldWorker.visit` with a fake model
that asks for the given actions in order, then stops; no model is called. It prints the prompt of the visit,
each action with the result that she would read, the end and her goal. The world is new, or a copy of
`--world <file>` (a synthetic file, or a copy that you made; the file is only read).

    python tests/eval/nami_cli.py visit 'look:{}' 'move:{"to": "tree"}' 'dig:{"what": "log"}'

With `--body SOCKET --generation NAME`, `visit` goes to a real world instead: it gives each action to the body behind a
running `ops/world-body/supervisor.py`, as the call of a model (`app.world_body_tool.BodyVisit`). It prints the tool, each
text that she reads and the confirmed effects. The actions change that world. No prompt, no note and no model. With `--model`,
it is a whole visit (`app.world_body_visit.visit_body`) with a fake model that asks for the actions and then writes the note of
`--note`. With `--real`, the model of the environment chooses, as for `say --real`. It prints the prompt, each
round, each text, the effects, the note, and the reason when it is not kept.

    python tests/eval/nami_cli.py visit --body /run/body/body.sock --generation g1 look 'walk:{"x": 2, "y": 64, "z": 0}'
    python tests/eval/nami_cli.py visit --body /run/body/body.sock --generation g1 --model --note '{"did": "I looked around."}' look

`phone` runs one turn on her phone through `app.phone_time.PhoneWorker.turn` with a fake phone and a fake model
. The fake phone gives the Portal `state` answers of `--screens <file>` in order (a JSON list; each item is
the Portal JSON object, or the raw `Row: 0 result=...` text; the last one repeats), or a synthetic home screen.
The fake model asks for the given actions in order (`NAME` or `NAME:JSON`, a tool of the turn), then stops. It
prints the prompt of the turn, each action with the result that she reads, each command that the phone got (the
argv after `adb -s <serial> shell`), the end, her note and the INFO and WARN lines. No `adb` and no model run.

    python tests/eval/nami_cli.py phone 'tap:{"index": 3}' 'type:{"text": "你好"}' 'done:{"note": "I looked."}'

`video` gives the note that she reads for one uploaded video (`app.media.describe_cached`), with a fake bot
that gives the clip, a fake vision model and a fake speech service. It prints each request of the vision
model (the prompt, and the type and size of each media part), the number of speech requests, the note and the
log lines. With no CLIP, it makes a synthetic clip of 6 seconds with ffmpeg (colour bars and a tone). `--heard`
is the text that the fake speech service gives; with no `--heard` it finds no speech, and with `--stt-fails` it
does not answer. With `--real`, the vision
model is the model of the environment, as for `say --real`; the speech service is then that of `STT_BASE_URL`
when it is set and `--heard` is not given. `video` needs ffmpeg and aiogram: run it in the test image.

    python tests/eval/nami_cli.py video --caption "看这个" --heard "三 二 一 开始" --answer "彩条画面"

Each command prints one JSON object with `--json`, and plain text without it. When a
command cannot run, it prints `{"error": ..., "next": ...}` and ends with code 2: `next`
tells the next step. Use synthetic IDs, names and texts only.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: The synthetic chat and member of a `say` with no `--chat` and no `--user`.
CHAT_ID = -100123
USER_ID = 111
TURN = re.compile(r" turn=([0-9a-f]{8})$")
TURN_ID = re.compile(r"[0-9a-f]{8}")
#: The log files that `logs` reads, with their rotated copies (`app.log.1`).
LOG_FILES = ("app.log", "events.log", "errors.log", "debug.log")
RECORDER = "recorder:"
IN_IMAGE = (
    'run it in the test image: docker run --rm -v "$PWD:/app" -w /app nami-dev:local '
    "python tests/eval/nami_cli.py say ... "
    "(build the image: docker build --target test -t nami-dev:local .)"
)


class CliError(Exception):
    """A command cannot run. `next_step` tells the caller what to do."""

    def __init__(self, message: str, next_step: str) -> None:
        super().__init__(message)
        self.next_step = next_step


# ------------------------------------------------------------------------ say
def _typed(name: str, raw: str, current: Any) -> Any:
    """`raw` as the type of the settings field `name`, from the value that the field has now."""
    try:
        if isinstance(current, bool):
            if raw.lower() not in ("true", "false", "1", "0"):
                raise ValueError(raw)
            return raw.lower() in ("true", "1")
        if isinstance(current, int):
            return int(raw)
        if isinstance(current, float):
            return float(raw)
        if isinstance(current, frozenset):
            return frozenset(int(part) for part in raw.split(",") if part.strip())
        if isinstance(current, tuple):
            return tuple(part.strip() for part in raw.split(",") if part.strip())
    except ValueError:
        raise CliError(
            f"--set {name}: {raw!r} is not a value of the type {type(current).__name__}",
            "give a value of that type; for a set of IDs, give numbers with commas (111,222)",
        ) from None
    if isinstance(current, str):
        return raw
    raise CliError(
        f"--set {name}: a field of the type {type(current).__name__} cannot be set from a shell",
        "call nami_cli.say() from Python and give the value in `overrides`",
    )


def _overrides(base: Any, pairs: list[str]) -> dict[str, Any]:
    names = {field.name for field in dataclasses.fields(base)}
    out: dict[str, Any] = {}
    for pair in pairs:
        name, sep, raw = pair.partition("=")
        name = name.strip().lower()
        if not sep or name not in names:
            raise CliError(
                f"--set {pair!r}: no settings field with this name",
                "use NAME=VALUE with a field of `Settings` in app/config.py, for example --set vision_enabled=false",
            )
        out[name] = _typed(name, raw, getattr(base, name))
    return out


def _tool_steps(tools: list[str]) -> list[tuple[str, list[Any]]]:
    """One model step for each `--tool NAME:JSON`: the model asks for that call."""
    from app.llm_types import ToolCall

    steps = []
    for index, spec in enumerate(tools):
        name, _, raw = spec.partition(":")
        try:
            arguments = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            arguments = None
        if not name.strip() or not isinstance(arguments, dict):
            raise CliError(
                f"--tool {spec!r}: the form is NAME:JSON, and the JSON is an object",
                """for example --tool 'web_search:{"query":"x"}'""",
            )
        steps.append(("", [ToolCall(id=f"call_{index}", name=name.strip(), arguments=arguments)]))
    return steps


def _groups(specs: list[str]) -> dict[int, str]:
    """`--group ID=TITLE` items: {group ID: title}."""
    titles: dict[int, str] = {}
    for spec in specs:
        raw_id, _, title = spec.partition("=")
        try:
            group = int(raw_id)
        except ValueError:
            group = 0
        if group >= 0 or not title.strip():
            raise CliError(f"--group {spec!r}: the form is ID=TITLE, with a negative ID", "for example --group '-100777=Tea Room'")
        titles[group] = title
    return titles


def _earlier(kit: Any, raw: str) -> list[Any]:
    if not raw:
        return []
    try:
        rows = json.loads(raw)
        return [
            kit.Row(
                int(row["user_id"]), str(row["name"]), str(row["text"]),
                message_id=int(row.get("message_id", 0)), ago=float(row.get("ago", 60.0)),
                chat_id=int(row["chat_id"]) if row.get("chat_id") is not None else None,
            )
            for row in rows
        ]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise CliError(
            "--earlier: not a JSON list of rows",
            """give a list such as '[{"user_id": 222, "name": "Rin", "text": "an earlier line", "ago": 30}]'"""
            """ (with "chat_id" for a row of another chat)""",
        ) from None


def _pages(specs: list[str]) -> list[tuple[str, str]]:
    pages = []
    for spec in specs:
        part, sep, body = spec.partition("=")
        if not sep or not part:
            raise CliError(f"--fetch {spec!r}: not URL_PART=BODY", "give for example --fetch 'publish.x.com={\"html\": \"...\"}'")
        pages.append((part, body))
    return pages


def _real_client(settings: Any, attempts: list[dict[str, Any]], *more: str) -> Any:
    """The model client of production for `--real`. Each HTTP attempt (retries, the fallback, the side calls) goes to
    `attempts`: kind, model, status, attempt, why it failed, and the fields of `more`. The caller closes the client."""
    if not settings.llm_base_url or not settings.llm_api_key:
        raise CliError(
            "--real needs the model settings in the environment (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL)",
            "write them in an env file of mode 600 in a folder from `mktemp -d` (not a copy of .env), give it with "
            "`docker run --env-file`, and delete the folder after the run",
        )
    from app.main import build_llm

    client = build_llm(settings)
    keys = ("kind", "model", "status", "attempt", "duration_ms", "retry_reason", "error", *more)
    client.set_recorder(lambda row: attempts.append({key: row.get(key) for key in keys}))
    return client


def _recorder(base: type, real: Any) -> Any:
    """The real model client inside the record of the fake one (`base` is `replykit.FakeLLM`): the
    messages of each request in `prompts`, the offered tools in `offered`, the side calls in
    `completes`. Only the 4 calls of the reply path go to `real`."""

    class Recorder(base):
        async def chat(self, messages: list[dict], **kwargs: Any) -> str:
            self.prompts.append(messages)
            return await real.chat(messages, **kwargs)

        async def stream(self, messages: list[dict], **kwargs: Any) -> str:
            self.prompts.append(messages)
            return await real.stream(messages, **kwargs)

        async def chat_with_tools(self, messages: list[dict], tools: list[dict], **kwargs: Any) -> Any:
            self.prompts.append(messages)
            self.offered.extend(spec["function"]["name"] for spec in tools)
            return await real.chat_with_tools(messages, tools, **kwargs)

        async def complete(self, system: str, user: str, **kwargs: Any) -> str:
            self.completes.append((system, user))
            return await real.complete(system, user, **kwargs)

        def reply_model_reads_images(self) -> bool:
            return real.reply_model_reads_images()

    return Recorder()


def _sticker(spec: str) -> tuple[Any, bytes]:
    """The sticker message part and the file of `--sticker PATH[=EMOJI[=PACK]]`."""
    from types import SimpleNamespace

    path, _, rest = spec.partition("=")
    emoji, _, pack = rest.partition("=")
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise CliError(f"--sticker {path!r} cannot be read: {type(exc).__name__}", "give a WEBP file: PATH=EMOJI=PACK") from None
    return SimpleNamespace(file_id="synthetic-sticker", file_unique_id="synthetic-sticker", file_size=len(data), emoji=emoji,
                           set_name=pack, is_animated=False, is_video=False, thumbnail=None), data


def _looker(base: type, answer: str, script: list[Any]) -> Any:
    """The fake model as a reply model that reads images: the requests in `prompts` have the pictures (the first
    characters of each one)."""
    from app.llm import pictures_now
    from app.llm_types import with_pictures

    class Looker(base):
        def reply_model_reads_images(self) -> bool:
            return True

        async def chat(self, messages: list[dict], **kwargs: Any) -> str:
            seen = [picture._replace(url=f"{picture.url[:40]}... ({len(picture.url)} characters)") for picture in await pictures_now()]
            return await super().chat(with_pictures(messages, seen), **kwargs)

        stream = chat

    return Looker(answer, script=script)


def _notes_now(store: Any, note_ids: list[int]) -> list[dict[str, Any]]:
    """The text, the status and the passes of her notes with these IDs, in the order of the IDs."""
    found: list[dict[str, Any]] = []
    for note_id in note_ids:
        row = store._conn.execute(  # No public read gives a note that is not open.
            "SELECT text, status, passes FROM thoughts WHERE id = ?", (note_id,)
        ).fetchone()
        if row:
            found.append({"text": row["text"], "status": row["status"], "passes": row["passes"]})
    return found


def say(
    text: str,
    *,
    chat_id: int = CHAT_ID,
    user_id: int = USER_ID,
    name: str = "Mio",
    title: str = "Game Hall",
    answer: str = "嗯",
    tools: list[str] | None = None,
    earlier: str = "",
    owner: bool = False,
    direct: bool = True,
    overrides: dict[str, Any] | None = None,
    sets: list[str] | None = None,
    topics: str = "all",
    real: bool = False,
    groups: list[str] | None = None,
    fetches: list[str] | None = None,
    notes: list[str] | None = None,
    activities: list[str] | None = None,
    sticker: str = "",
    tags: str = "",
) -> dict[str, Any]:
    """One reply through `core._flush`, with a fake model or (`real`) the model of the environment.
    Returns what she did, as plain data.

    With `real`, the model is the client of production (`app.main.build_llm`) with the model
    settings of the environment, as production reads them (also `REPLY_PROVIDER`):
    synthetic texts only, tools off, and each run spends requests of the primary endpoint
    (`attempts` lists each one). `answer` and `tools` are then not used.

    A negative `chat_id` is a group and a positive one a private chat. `answer` is what the
    fake model gives (`|||` between bubbles, as the real model writes it). Each item of
    `tools` is `NAME:JSON`: the model asks for that tool call before it gives `answer`. Each item
    of `groups` is `ID=TITLE`: one more allowed group, with the title that she knows for it.
    Each item of `fetches` is `URL_PART=BODY`: with one or more, each public page fetch of the link
    digest (`link_digest.fetch_public_html`) gets the BODY of the first URL_PART in its URL, or ""
    (a failed fetch), and goes to no network. `fetched` lists the URLs that were asked for.
    Each item of `notes` is an open note of hers in the chat before the message (`app.notes.add`);
    `notes` in the result has the status and the passes of each one after the reply.
    Each item of `activities` is `TEXT=URL`: a page that she read in her own time, 1 hour before the message
    (`store.activities.add`, kind `cs_news`). Her prompt shows it only with `--set hobby_enabled=true`.
    `sticker` is `PATH=EMOJI=PACK`: with an empty `text` the message is this static sticker, else the message answers
    it. `tags` are its stored keywords. The fake model reads images, so its last request has the picture.
    """
    try:
        import app.trace as trace
        from app import activity, report_bug
        from app import notes as her_notes
        from app.config import Settings
        from app.decide import is_good_night
        from tests.doubles import replykit as kit
    except ImportError as exc:
        raise CliError(f"`say` cannot import the reply path: {type(exc).__name__}: {exc.name}", IN_IMAGE) from None

    base = kit.settings(tz_name=Settings.load().tz_name, tz_offset=Settings.load().tz_offset)  # her real time of day
    titles = _groups(list(groups or []))
    changes: dict[str, Any] = {"allowed_chat_ids": frozenset({chat_id, *titles})}
    if owner:
        changes["owner_ids"] = frozenset({user_id})
    changes.update(_overrides(base, list(sets or [])))
    changes.update(overrides or {})
    with_settings = dataclasses.replace(base, **changes)
    after = None
    attempts: list[dict[str, Any]] = []
    earlier_rows = _earlier(kit, earlier)
    pages = _pages(list(fetches or []))
    fetched: list[str] = []
    if real:
        if tools:
            raise CliError("--tool needs the fake model", "leave out --real, or leave out --tool")
        # The model only: no web search or page read from this tool.
        with_settings = dataclasses.replace(with_settings, tools_enabled=False)
        # Each input is checked above: the client is built last, and `after` closes it.
        client = _real_client(with_settings, attempts)
        llm = _recorder(kit.FakeLLM, client)
        after = client.aclose
    else:
        steps = _tool_steps(list(tools or []))
        llm = _looker(kit.FakeLLM, answer, steps) if sticker else kit.FakeLLM(answer, script=steps)
    in_chat = kit.chat(chat_id, title if chat_id < 0 else None)
    # As `core._decide_reply` marks a line that does not call her.
    said: dict[str, Any] = {"good_night": chat_id < 0 and not direct and is_good_night(text)}
    picture = b""
    if sticker:
        import io
        from unittest.mock import AsyncMock

        from app.media import sticker_line

        shown, picture = _sticker(sticker)
        said |= {"sticker": shown, "stored": sticker_line(shown, tags)} if not text else {
            "reply_to_message": kit.fake_message(None, in_chat, user_id, name, sticker=shown)}

    with tempfile.TemporaryDirectory(prefix="nami-cli-") as folder:
        # The texts are synthetic, so the DEBUG lines keep them. The file is in a folder of its own.
        trace.configure(topics, folder, with_text=True)
        # The report_bug tool sends with the fake bot, as `main` sets it with the real bot: a report to an
        # owner is in `elsewhere`.
        bot = kit.FakeBot()
        if sticker:
            bot.download = AsyncMock(side_effect=lambda *_a, **_k: io.BytesIO(picture))
        report_bug.reset()
        report_bug.configure(report_bug.bot_sender(bot))
        store = kit.Store(":memory:")
        for group, group_title in titles.items():
            store.group_titles.remember(group, group_title)
        note_ids = [her_notes.add(store, chat_id, note, motivation=5) for note in (notes or [])]
        for item in activities or []:
            read, _, url = item.partition("=")
            store.activities.add("cs_news", read, source_url=url, now=time.time() - 3600)
        notes_after: list[dict[str, Any]] = []
        try:
            with contextlib.ExitStack() as stack:
                if pages:
                    from app import link_digest

                    async def fake_fetch(url: str, **kwargs: Any) -> str:
                        fetched.append(url)
                        return next((body for part, body in pages if part in url), "")

                    stack.enter_context(patch.object(link_digest, "fetch_public_html", fake_fetch))
                out = kit.reply_once(
                    with_settings, in_chat, [kit.turn(text, user_id, name, direct=direct, **said)],
                    earlier=earlier_rows, llm=llm, bot=bot, rows_of=(chat_id,), store=store, after=after,
                )
            notes_after = _notes_now(store, note_ids)
        finally:
            store.close()
            trace.configure("", None)
            report_bug.configure(None)
        debug_file = Path(folder) / trace.FILE_NAME
        debug = debug_file.read_text(encoding="utf-8").splitlines() if debug_file.is_file() else []

    turn = next((found.group(1) for line in out.raw_log if (found := TURN.search(line))), "")
    return {
        "model": "real" if real else "fake",
        # With --real: each HTTP attempt to a model; count these against the limit of the primary.
        "attempts": attempts,
        "turn": turn,
        "chat_id": chat_id,
        "bubbles": out.bubbles,
        "elsewhere": [{"chat_id": cid, "text": sent} for cid, sent in out.elsewhere],
        "stickers": [{"chat_id": cid, "sticker": sticker} for cid, sticker in out.bot.stickers],
        "reactions": [
            {key: value if isinstance(value, (str, int, float, bool, type(None))) else repr(value)
             for key, value in reaction.items()}
            for reaction in out.bot.reactions
        ],
        "offered": sorted(set(out.offered)),
        # The `--tool` calls that the model was never asked for: no tool was offered for this reply.
        "tools_not_used": [call.name for _, calls in llm.script for call in calls],
        "model_calls": len(llm.prompts),
        # With --fetch: each public page fetch of the link digest, in order.
        "fetched": fetched,
        # With --note: each note of hers after the reply (`open`, `said` or `dropped`, and its passes).
        "notes": notes_after,
        "side_calls": len(llm.completes),
        "requests": llm.prompts,
        "log": out.log,
        "debug": debug,
        # The summary of the turn on the page Activity, with its steps; also with no topic on.
        "activity": activity.find(turn) if turn else None,
        "rows": [
            {"user_id": row.get("user_id"), "name": row.get("user_name"), "text": row.get("text")}
            for row in out.rows.get(chat_id, [])
        ],
    }


def _print_say(result: dict[str, Any]) -> None:
    print(f"model {result['model']}  turn {result['turn'] or '(none)'}  chat {result['chat_id']}  "
          f"model calls {result['model_calls']}  side calls {result['side_calls']}"
          + (f"  HTTP attempts {len(result['attempts'])}" if result["model"] == "real" else ""))
    print(f"bubbles ({len(result['bubbles'])}):")
    for bubble in result["bubbles"]:
        print(f"  {bubble}")
    for key in ("elsewhere", "stickers", "reactions"):
        if result[key]:
            print(f"{key}: {json.dumps(result[key], ensure_ascii=False)}")
    print(f"offered tools: {', '.join(result['offered']) or '(none)'}")
    for note in result["notes"]:
        print(f"note {note['status']} passes={note['passes']}: {note['text']}")
    if result["fetched"]:
        print(f"fetched ({len(result['fetched'])}): {', '.join(result['fetched'])}")
    if result["tools_not_used"]:
        print(f"tool calls not used: {', '.join(result['tools_not_used'])} "
              "(the reply offered no tool; turn the tool on with --set, and use --owner for an owner tool)")
    print(f"log ({len(result['log'])}):")
    for line in result["log"]:
        print(f"  {line}")
    seen = result.get("activity")
    if seen:
        steps = " ".join(f"{s['stage']}:{s['verdict']}:{s['rule']}" for s in seen["steps"])
        print(f"activity: {seen['kind']} {seen['outcome']} rule={seen['rule']} model={seen['model'] or '-'} "
              f"bubbles={seen['bubbles']} steps={steps}")
    print(f"debug lines: {len(result['debug'])}; requests: {len(result['requests'])} (use --json to read them)")


# ----------------------------------------------------------------------- own
def own(
    *, chat_id: int = CHAT_ID, answer: str = "[[pass]]", notes: list[str] | None = None,
    activities: list[str] | None = None, sets: list[str] | None = None, topics: str = "proactive",
) -> dict[str, Any]:
    """Her first message in a chat (`ProactiveWorker._tick_chat`), with a fake bot and a fake model. Returns plain data.

    The fake model gives `answer` (`|||` between bubbles). The chat has one member line of 1 hour before, an
    open note of hers (each item of `notes`, or one synthetic note) and each item of `activities` (`TEXT=URL`,
    a page that she read 2 hours before). It calls no model and no network.
    """
    import asyncio
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import app.trace as trace
    from app import notes as her_notes
    from app import proactive
    from app.config import Settings
    from app.db import Store

    base = Settings.load()
    changes: dict[str, Any] = {
        "proactive_enabled": True, "hobby_enabled": True, "proactive_chat_ids": frozenset({chat_id}),
        "allowed_chat_ids": frozenset({chat_id}), "allow_any_chat": False, "jev_api_key": "", "cost_gate": "off",
        "proactive_idle_seconds": 600, "proactive_self_cooldown": 1800, "proactive_stale_seconds": 86400,
        "proactive_daily_cap": 5, "proactive_think_cap": 20, "tz_name": "", "tz_offset": 0,
    }
    changes.update(_overrides(base, list(sets or [])))
    settings = dataclasses.replace(base, **changes)
    sent: list[dict[str, Any]] = []

    async def send_message(chat: int, text: str, **kwargs: Any) -> Any:
        sent.append({"chat_id": chat, "text": text, **{k: v for k, v in kwargs.items() if isinstance(v, (bool, int, str))}})
        return SimpleNamespace(message_id=9000 + len(sent))

    bot = SimpleNamespace(send_message=send_message, send_chat_action=AsyncMock(return_value=True))
    prompts: list[dict[str, str]] = []

    async def complete(system: Any, user: str, **kwargs: Any) -> str:
        prompts.append({"system": str(system), "user": user})
        return answer

    state = SimpleNamespace(last_reply=0.0, since_reply=0, pending=[], proactive_wait_until=0.0, busy=asyncio.Lock(),
                            told_quiet_until=0.0, pacing=SimpleNamespace(note_own_line=lambda: None))

    class Grab(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.INFO)
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(f"{record.levelname} {record.getMessage()}")

    grab = Grab()
    logger = logging.getLogger("cli-own")
    logger.addHandler(grab)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    now = time.time()
    with tempfile.TemporaryDirectory(prefix="nami-cli-own-") as folder:
        trace.configure(topics, folder, with_text=True)
        store = Store(":memory:")
        try:
            for text in notes or ["synthetic note: ask the group about the weekend"]:
                her_notes.add(store, chat_id, text, motivation=4, now=now - 3600)
            for item in activities or []:
                read, _, url = item.partition("=")
                store.activities.add("cs_news", read, source_url=url, now=now - 2 * 3600)
            store.messages._add(chat_id, USER_ID, "Mio", "synthetic member line", message_id=8001, ts=int(now - 3600))
            ctx = SimpleNamespace(state=lambda c: state, bot_id=7, bot_name="N")
            worker = proactive.ProactiveWorker(
                store=store, llm=SimpleNamespace(complete=complete), settings=settings, ctx=ctx, bot=bot, log=logger,
            )
            with patch.object(proactive, "TYPING_SECONDS", (0.0, 0.0)):
                spoke = asyncio.run(worker._tick_chat(chat_id, now))
        finally:
            store.close()
            trace.configure("", None)
            logger.removeHandler(grab)
        debug_file = Path(folder) / trace.FILE_NAME
        debug = debug_file.read_text(encoding="utf-8").splitlines() if debug_file.is_file() else []
    return {"chat_id": chat_id, "spoke": bool(spoke), "sent": sent, "requests": prompts, "log": grab.lines, "debug": debug}


def _print_own(result: dict[str, Any]) -> None:
    print(f"chat {result['chat_id']}  spoke {result['spoke']}  model calls {len(result['requests'])}")
    print(f"sent ({len(result['sent'])}):")
    for item in result["sent"]:
        print(f"  {json.dumps(item['text'], ensure_ascii=False)}")
    print(f"log ({len(result['log'])}):")
    for line in result["log"]:
        print(f"  {line}")
    print(f"debug lines: {len(result['debug'])}; requests: {len(result['requests'])} (use --json to read them)")


# ----------------------------------------------------------------------- logs
def _app_context(settings: Any, store: Any) -> Any:
    """The `AppContext` of production with a fake model client and no workers (a context
    that was made by hand missed the store writes and `bot_name`). Each field that a new handler reads
    is then present, with the default of production."""
    from types import SimpleNamespace

    from app.handlers.core import AppContext

    return AppContext(settings=settings, store=store, llm=SimpleNamespace(max_tokens=settings.llm_max_tokens),
                      memory=None, bot_name="Nami", bot_id=999)


def tap(
    taps: list[str],
    *,
    chat_id: int = USER_ID,
    user_id: int = USER_ID,
    owner: bool = True,
    lang: str = "en",
    sets: list[str] | None = None,
    pending: int = 0,
) -> dict[str, Any]:
    """Taps on the inline panel, in order, through `panel.on_panel_callback`. Returns the page,
    the buttons and the toast of each tap, and the override file after the last tap.

    With `pending` > 0, the chat has that number of turns in `pending` and a flush task that
    runs (a sleep) before the first tap. Each tap then also gives `chat`: `topic_gen`, the
    length of `pending` and the state of that task (`running`, `cancelled`, `none`).

    Each item of `taps` is the callback data of a button (`pnl:tb:111`). The member taps in the
    chat `chat_id`: a positive ID is a private chat. The settings come from `Settings.load()`
    with a temporary data folder, so a change is written there and to no other location.
    """
    try:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from app.config import Settings
        from app.handlers.panel import on_panel_callback
    except ImportError as exc:
        raise CliError(
            f"`tap` cannot import the panel: {type(exc).__name__}: {exc.name}", IN_IMAGE.replace("say ...", "tap ...")
        ) from None

    try:
        from app.handlers import panel_table as table_pages
    except ImportError:  # the code from before 2026-11-20 has no pages of the settings table
        table_pages = None
    import app.config as config

    # A change puts its value into the environment of this process (as the bot does): put the
    # environment and the record of the override file back after the last tap.
    environment, record = dict(os.environ), dict(config._ENV_BEFORE_OVERRIDE)
    pages: list[dict[str, Any]] = []
    restarts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="nami-cli-") as folder:
        os.environ["DATA_DIR"] = folder
        store = None
        try:
            base = Settings.load()
            changes: dict[str, Any] = {"owner_ids": frozenset({user_id}) if owner else frozenset()}
            changes.update(_overrides(base, list(sets or [])))
            # A store in the temporary folder, as `api` has: the taps that change a setting of the
            # chat (tone, pacing, reset, a feeling reset) write their rows there.
            from app.db import Store

            store = Store(str(Path(folder) / "cli.db"))
            ctx = _app_context(dataclasses.replace(base, **changes), store)
            if pending > 0:
                ctx.state(chat_id).pending = [SimpleNamespace(row_id=i, text=f"turn {i}") for i in range(1, pending + 1)]
            # One event loop for all taps, so that the flush task of `--pending` lives across them.
            loop = asyncio.new_event_loop()
            flush: list[asyncio.Task] = []
            for data in taps:
                message = SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id, title="" if chat_id > 0 else "Game Hall"),
                    edit_text=AsyncMock(), message_id=7,
                )
                query = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=user_id, language_code=lang), message=message, answer=AsyncMock(),
                )

                async def one(query: Any = query, data: str = data) -> None:
                    if pending > 0 and not flush:
                        flush.append(asyncio.create_task(asyncio.sleep(3600)))
                        ctx.state(chat_id).flush_task = flush[0]
                    # The restart is 1 second after the tap: do not wait, and record it only.
                    with contextlib.ExitStack() as stack:
                        if table_pages is not None:
                            stack.enter_context(patch.object(table_pages, "_restart_now", lambda: restarts.append(data)))
                            stack.enter_context(patch.object(table_pages, "RESTART_DELAY", 0.0))
                        await on_panel_callback(query, ctx, None)
                        await asyncio.sleep(0.01)

                loop.run_until_complete(one())
                shown, answered = message.edit_text.await_args, query.answer.await_args
                keyboard = shown.kwargs.get("reply_markup") if shown else None
                pages.append({
                    "tap": data,
                    "page": shown.args[0] if shown and shown.args else "",
                    "buttons": [
                        [[button.text, button.callback_data] for button in line]
                        for line in (keyboard.inline_keyboard if keyboard else [])
                    ],
                    "toast": answered.args[0] if answered and answered.args and answered.args[0] else "",
                    "restart": data in restarts,
                })
                if pending > 0:
                    chat_state = ctx.state(chat_id)
                    task = flush[0]
                    pages[-1]["chat"] = {
                        "topic_gen": chat_state.topic_gen,
                        "pending": len(chat_state.pending),
                        "flush_task": "cancelled" if task.cancelled() else "running" if not task.done() else "none",
                    }
            # As `asyncio.run` does at its end: cancel each task that is left (the flush task, a panel timer).
            async def drain() -> None:
                left = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
                for task in left:
                    task.cancel()
                await asyncio.gather(*left, return_exceptions=True)

            loop.run_until_complete(drain())
            loop.close()
            file = Path(folder) / "env_override.json"
            stored = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
        finally:
            if store is not None:
                store.close()
            os.environ.clear()
            os.environ.update(environment)
            config._ENV_BEFORE_OVERRIDE.clear()
            config._ENV_BEFORE_OVERRIDE.update(record)
    return {"chat_id": chat_id, "user_id": user_id, "owner": owner, "taps": pages, "override_file": stored}


#: The bot token of `api`: synthetic, in the form of a real one.
API_TOKEN = "123456789:" + "A" * 35


def init_data(user_id: int, token: str = API_TOKEN, *, age: float = 0.0, now: float | None = None, lang: str = "en") -> str:
    """An `initData` as Telegram signs it for the bot with `token`, made `age` seconds before `now`."""
    import time
    from urllib.parse import urlencode

    from app.control_api import sign_init_data

    fields = {
        "auth_date": str(int((time.time() if now is None else now) - age)),
        "query_id": "AAF-synthetic",
        "user": json.dumps({"id": user_id, "first_name": "Mio", "language_code": lang}, separators=(",", ":")),
    }
    fields["hash"] = sign_init_data(fields, token)
    return urlencode(fields)


def api(
    requests: list[str],
    *,
    user_id: int = USER_ID,
    owner: bool = True,
    age: float = 0.0,
    bad_signature: bool = False,
    no_header: bool = False,
    sets: list[str] | None = None,
    http: bool = False,
) -> dict[str, Any]:
    """Requests to the control API, in order, with a signed `initData` of the member `user_id`.

    Each item of `requests` is `METHOD PATH` or `METHOD PATH JSON`. The settings come from
    `Settings.load()` with a temporary data folder and the synthetic token `API_TOKEN`.
    `age` is the age of the `initData` in seconds; `bad_signature` signs it for a different
    token; `no_header` sends no `Authorization` header. With `http` the requests go through a
    server on a local port (the HTTP layer of aiohttp); else they go to `control_api.Api.answer()`
    with no socket, which is what the suites can do (the test runner allows no listening socket)."""
    try:
        import asyncio

        from aiohttp.test_utils import TestClient, TestServer

        import app.config as config
        from app import control_api
        from app.config import Settings
    except ImportError as exc:
        raise CliError(
            f"`api` cannot import the control API: {type(exc).__name__}: {exc.name}", IN_IMAGE.replace("say ...", "api ...")
        ) from None

    steps: list[tuple[str, str, Any]] = []
    for item in requests:
        parts = item.split(None, 2)
        if len(parts) < 2 or parts[0].upper() not in ("GET", "POST", "DELETE"):
            raise CliError(f"not a request: {item!r}", 'give each request as "GET /api/settings" or \'POST /api/settings/KEY {"value": 1}\'')
        body = None
        if len(parts) == 3:
            try:
                body = json.loads(parts[2])
            except ValueError:
                raise CliError(f"the body of {item!r} is not JSON", "give the body as JSON, in single quotes for the shell") from None
        steps.append((parts[0].upper(), parts[1], body))

    environment, record = dict(os.environ), dict(config._ENV_BEFORE_OVERRIDE)
    answers: list[dict[str, Any]] = []
    restarts: list[int] = []  # a restart request is recorded; the tool stops no process
    # The stack closes the store before the folder is deleted.
    with tempfile.TemporaryDirectory(prefix="nami-cli-") as folder, contextlib.ExitStack() as stack:
        os.environ["DATA_DIR"] = folder
        # The token is in the environment: a change loads the settings again and checks them.
        os.environ["TG_BOT_TOKEN"] = API_TOKEN
        try:
            base = Settings.load()
            changes: dict[str, Any] = {"owner_ids": frozenset({user_id}) if owner else frozenset()}
            changes.update(_overrides(base, list(sets or [])))
            # A store in the temporary folder, for this run only: the rows that the API reads and
            # writes (the settings of a chat, the model calls of today).
            from app.db import Store

            store = Store(str(Path(folder) / "cli.db"))
            stack.callback(store.close)
            ctx = _app_context(dataclasses.replace(base, **changes), store)
            # The tool calls no network: the model list of a provider (and the key test after a key change) comes from a fake that lists no model. `tested` has the provider of each request.
            tested: list[str] = []

            class _NoNetworkModel:
                def __init__(self, provider: Any) -> None:
                    tested.append(provider.name)

                async def model_names(self) -> list[str]:
                    return []

                async def aclose(self) -> None:
                    return None

            stack.enter_context(patch.object(control_api, "build_model", lambda provider, model="": _NoNetworkModel(provider)))
            signed = init_data(user_id, "987654321:" + "B" * 35 if bad_signature else API_TOKEN, age=age)
            headers = {} if no_header else {"Authorization": f"tma {signed}"}

            async def over_http() -> None:
                async with TestClient(TestServer(control_api.build_app(ctx, restart=lambda: restarts.append(1)))) as client:
                    for method, path, body in steps:
                        got = await client.request(method, path, json=body, headers=headers)
                        text = await got.text()
                        try:
                            data = json.loads(text)
                        except ValueError:
                            data = text
                        answers.append({"request": f"{method} {path}", "status": got.status, "body": data})

            if http:
                asyncio.run(over_http())
            else:
                direct = control_api.Api(ctx, restart=lambda: restarts.append(1))
                for method, path, body in steps:
                    raw = b"" if body is None else json.dumps(body).encode()
                    # `answer_async`: also the routes that wait (the model list of a provider).
                    status, data = asyncio.run(direct.answer_async(method, path, headers.get("Authorization", ""), raw))
                    answers.append({"request": f"{method} {path}", "status": status, "body": data})
            file = Path(folder) / "env_override.json"
            stored = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
            # The provider key file: its mode and the names of its providers, never a key.
            keys = Path(folder) / "provider_keys.json"
            key_file = ({"mode": f"{keys.stat().st_mode & 0o777:o}", "providers": sorted(json.loads(keys.read_text(encoding="utf-8")))}
                        if keys.is_file() else None)
        finally:
            os.environ.clear()
            os.environ.update(environment)
            config._ENV_BEFORE_OVERRIDE.clear()
            config._ENV_BEFORE_OVERRIDE.update(record)
    return {"user_id": user_id, "owner": owner, "answers": answers, "override_file": stored, "key_file": key_file,
            "model_list_requests": tested, "restarts": len(restarts)}


def _print_api(result: dict[str, Any]) -> None:
    for answer in result["answers"]:
        print(f"{answer['request']} -> {answer['status']}")
        body = answer["body"]
        if isinstance(body, str):
            print(f"  {len(body)} characters: {body[:60].splitlines()[0] if body else ''}")
        elif isinstance(body, dict) and "groups" in body:
            if body.get("language"):
                print(f"  language: {body['language']}  first group: {body['groups'][0].get('title', '')}")
            for group in body["groups"]:
                print(f"  {group['name']}: " + ", ".join(f"{row['key']}={row['value']}" for row in group["settings"]))
            print(f"  waiting: {body['waiting']}")
        else:
            print(f"  {json.dumps(body, ensure_ascii=False)}")
    print(f"override file: {json.dumps(result['override_file'], ensure_ascii=False)}")
    if result.get("model_list_requests"):
        print(f"model list requests (a fake, no network): {', '.join(result['model_list_requests'])}")
    if result.get("key_file") is not None:
        print(f"provider key file: mode {result['key_file']['mode']}, providers {', '.join(result['key_file']['providers'])}")
    if result.get("restarts"):
        print(f"restart requests: {result['restarts']} (the tool stops no process)")


def _print_tap(result: dict[str, Any]) -> None:
    for page in result["taps"]:
        print(f"tap {page['tap']}" + ("  (restart)" if page["restart"] else ""))
        if page["toast"]:
            print(f"  toast: {page['toast']}")
        if "chat" in page:
            print("  chat: " + " ".join(f"{key}={value}" for key, value in page["chat"].items()))
        for line in page["page"].splitlines():
            print(f"  | {line}")
        for row in page["buttons"]:
            print("  " + "  ".join(f"[{text} -> {data}]" for text, data in row))
    print(f"override file: {json.dumps(result['override_file'], ensure_ascii=False)}")


def _files(folder: Path) -> list[Path]:
    found = []
    for base in LOG_FILES:
        found.extend(path for path in folder.glob(f"{base}*") if path.is_file())
    return sorted(found)


_LINE_TIME = re.compile(r"^(?:\d{4}-)?(\d\d-\d\d \d\d:\d\d:\d\d)")


def _line_time(line: str) -> str:
    """`MM-DD HH:MM:SS` at the start of a log line (with or without the year of `debug.log`), or "" for a line with
    no time (a recorder line: it keeps its place after its header)."""
    found = _LINE_TIME.match(line)
    return found.group(1) if found else ""


def logs(turn: str, folder: str | Path = "") -> dict[str, Any]:
    """Each line of the turn `turn` in the log files of `folder`, in the order of the time at the line start.

    A line of the turn ends with `turn=<id>`. The flight recorder writes a header
    (`recorder: dump ... turn=<id> ...`) and then its lines with no turn ID: those lines
    are included up to the next line that is not a recorder line.
    """
    if not TURN_ID.fullmatch(turn or ""):
        raise CliError(
            f"--turn {turn!r} is not a turn ID",
            "give the 8 hex characters after `turn=` of a log line, for example --turn 1a066e7a",
        )
    folder = Path(folder or os.environ.get("NAMI_LOG_DIR") or "/data/logs")
    if not folder.is_dir():
        raise CliError(
            f"no log folder at {folder}",
            "give the folder with --dir or NAMI_LOG_DIR; in the container it is /data/logs, "
            "and on the production host it is data/logs in the deploy root",
        )
    files = _files(folder)
    if not files:
        raise CliError(
            f"no log file in {folder}",
            f"the folder must have one of: {', '.join(LOG_FILES)}",
        )
    tail = f" turn={turn}"
    head = re.compile(rf"{RECORDER} dump .*\bturn={turn}\b")
    lines: list[dict[str, Any]] = []
    for path in files:
        in_dump = False
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for number, raw in enumerate(handle, 1):
                    line = raw.rstrip("\n")
                    if RECORDER in line:
                        in_dump = bool(head.search(line)) or (in_dump and f"{RECORDER} dump " not in line)
                        keep = in_dump
                    else:
                        in_dump = False
                        keep = line.endswith(tail)
                    if keep:
                        lines.append({"file": path.name, "line_no": number, "line": line})
        except OSError as exc:
            raise CliError(
                f"cannot read {path.name}: {type(exc).__name__}",
                "run the command as a user that can read the log folder",
            ) from None
    # `debug.log` starts a line with `YYYY-MM-DD HH:MM:SS+ZZZZ`, the other files with `MM-DD HH:MM:SS`, all in
    # the zone of the container: the sort reads `MM-DD HH:MM:SS` of both. The sort is stable.
    lines.sort(key=lambda item: _line_time(item["line"]))
    return {"turn": turn, "folder": str(folder), "files": [path.name for path in files], "lines": lines}


def _print_logs(result: dict[str, Any]) -> None:
    for item in result["lines"]:
        print(f"{item['file']}: {item['line']}")
    print(f"{len(result['lines'])} lines of turn {result['turn']} in {len(result['files'])} files of {result['folder']}")

# ---------------------------------------------------------------------- state
def _sleep_slots(window: str) -> list[dict[str, Any]]:
    """48 half-hour slots: `sleep` (not interruptible) inside `HH:MM-HH:MM` (it can pass midnight), else awake."""
    found = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", window)
    if not found:
        raise CliError(f"--sleep {window!r} is not HH:MM-HH:MM", "give the window as --sleep 01:00-09:00 (hours 00 to 23)")
    start, end = (int(found.group(1)) * 60 + int(found.group(2)), int(found.group(3)) * 60 + int(found.group(4)))
    slots = []
    for index in range(48):
        minute = index * 30 + 15
        inside = start <= minute < end if start <= end else (minute >= start or minute < end)
        # The shape of app.planner.expand_blocks_to_slots: `s` is the index, `t` the label, `i` interruptible.
        slots.append({"s": index, "t": "sleep", "i": False} if inside else {"s": index, "t": "awake", "i": True})
    return slots


def _mood_curve(raw: str) -> list[float]:
    try:
        values = [float(part) for part in raw.split(",")]
    except ValueError:
        raise CliError(f"--mood {raw!r} is not a number or 48 numbers", "give --mood 0.4 or 48 values with commas") from None
    if len(values) == 1:
        values = values * 48
    if len(values) != 48 or not all(0.0 <= value <= 1.0 for value in values):
        raise CliError("--mood needs 1 or 48 values from 0 to 1", "give --mood 0.4 or 48 values with commas")
    return values


def state(
    *,
    chat_id: int = CHAT_ID,
    at: str = "",
    sleep: str = "",
    mood: str = "",
    lang: str = "",
    sets: list[str] | None = None,
) -> dict[str, Any]:
    """`render_state` and `render_status` at `at` (`YYYY-MM-DD HH:MM` on her clock, default now), with a day plan
    whose sleep window is `sleep`, a mood curve `mood`, and the locale `lang` of the chat. With no `sleep` the store
    has no plan, as on a new install: the planner then uses its own default day. Nothing is sent anywhere."""
    from datetime import datetime, timedelta

    from app import planner
    from app.config import Settings, local_zone
    from app.db import Store
    from app.her_state import render_now

    base = Settings.load()
    settings = dataclasses.replace(base, **_overrides(base, list(sets or [])))
    zone = local_zone(settings)
    try:
        now = datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=zone) if at else datetime.now(zone)
    except ValueError:
        raise CliError(f"--at {at!r} is not YYYY-MM-DD HH:MM", 'give the time as --at "2026-11-21 03:10"') from None
    hour = settings.planner_hour
    # The row of the day that `render_state` reads: before the planner hour it is the plan of the day before.
    day = now if now.hour >= hour else now - timedelta(days=1)
    key = day.strftime("%Y-%m-%d")
    with tempfile.TemporaryDirectory(prefix="nami-cli-state-") as folder:
        store = Store(str(Path(folder) / "cli.db"))
        try:
            if sleep:
                store.plans.put("day", key, status="done", payload=json.dumps({"slots": _sleep_slots(sleep)}), source="cli")
            if mood:
                store.moods.put(key, status="done", curve=json.dumps(_mood_curve(mood)), source="cli")
            if lang:
                store.plans.put("chat_locale", str(chat_id), status="ok", payload=lang, source="cli")
            # The call of the reply path (app.her_state.render_now), and the one of /status (app.handlers.memory).
            text = render_now(store, settings, now=now, bot_name="Nami", chat_id=chat_id)
            # Her state in the slot of `now` (planner.Rest), and if a job of her own waits for it.
            rest, rest_error = planner.rest_state(
                store, now=now, tz=zone, hour=hour, schedule=settings.planner_schedule, chat_id=chat_id,
            )
            own_time = planner.asleep_for_own_time(store, settings, now.timestamp(), job="Cli")
            status = planner.render_status(
                store, now=now, tz=zone, bot_name="Nami", hour=hour, schedule_enabled=settings.planner_schedule,
                mood_enabled=settings.planner_mood, locale=lang or None,
            )
        finally:
            store.close()
    return {"at": now.isoformat(), "chat": chat_id, "plan_day": key if sleep else None, "sleep": sleep or None,
            "mood": mood or None, "lang": lang or None, "rest": rest.value, "rest_error": rest_error or None,
            "own_time": "waits" if own_time else "runs", "state": text, "status": status}


def _print_state(result: dict[str, Any]) -> None:
    print(f"at {result['at']} chat {result['chat']} sleep {result['sleep']} mood {result['mood']} lang {result['lang']}")
    print(f"rest {result['rest']} (planner.Rest) own_time {result['own_time']}")
    print("--- render_state (the 【你现在】 block; empty: the prompt has none)")
    print(result["state"] or "(empty)")
    print("--- render_status (/status)")
    print(result["status"] or "(empty)")


# ---------------------------------------------------------------------- video
def demo_clip(path: str, *, sound: bool = True, seconds: int = 6) -> None:
    """A synthetic clip at `path`: colour bars, with a tone of 440 Hz when `sound`."""
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise CliError("`video` needs ffmpeg", IN_IMAGE)
    cmd = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x240:r=10:d={seconds}"]
    if sound:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac", "-shortest"]
    subprocess.run([*cmd, "-pix_fmt", "yuv420p", path], check=True, capture_output=True, timeout=120)


def _media_parts(messages: list[dict[str, Any]]) -> list[str]:
    """`type mime bytes` for each part of a request that is not text."""
    import base64

    found = []
    for message in messages:
        content = message.get("content")
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict) or part.get("type") == "text":
                continue
            inner = part.get(part.get("type", ""))
            url = str(inner.get("url") or inner.get("data") or "") if isinstance(inner, dict) else str(inner or "")
            head, _, body = url.partition(";base64,")
            size = len(base64.b64decode(body)) if body else len(url)
            found.append(f"{part.get('type')} {head.removeprefix('data:') or '?'} {size} bytes")
    return found


def video(
    clip: str = "",
    *,
    caption: str = "",
    answers: str = "",
    heard: str = "",
    answer: str = "a description from the fake model",
    lang: str = "zh",
    silent: bool = False,
    no_stt: bool = False,
    stt_fails: bool = False,
    sets: list[str] | None = None,
    real: bool = False,
) -> dict[str, Any]:
    """The note that she reads for one uploaded video, through `media.describe_cached`. Returns plain data.

    `caption` is the caption of the message and `answers` the line that the message answers. `heard`
    is what the fake speech service gives for the first piece of the sound ("": it finds no speech).
    `stt_fails`: the fake speech service does not answer. `no_stt`: no speech service is set. `silent`: the synthetic clip has no audio track. With `real`, the vision
    model is the client of production with the model settings of the environment (synthetic clips
    and texts only; `attempts` lists each HTTP attempt), and the speech service is that of the
    environment when `STT_BASE_URL` is set and `heard` is empty.
    """
    import asyncio
    import io
    import logging
    from types import SimpleNamespace

    try:
        import app.clip_frames as clip_frames
        import app.media as media
        import app.speech as speech
        import app.trace as trace
        from tests.doubles import replykit as kit
    except ImportError as exc:
        raise CliError(f"`video` cannot import the media path: {type(exc).__name__}: {exc.name}", IN_IMAGE) from None

    base = kit.settings()
    real_stt = real and bool(base.stt_base_url) and not heard and not no_stt
    changes: dict[str, Any] = {} if real_stt else {"stt_base_url": "" if no_stt else "http://speech.invalid"}
    changes.update(_overrides(base, list(sets or [])))
    settings = dataclasses.replace(base, **changes)
    requests: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    speech_calls: list[int] = []
    client = None
    if real:
        client = _real_client(settings, attempts)

    class Vision:
        """Records each description request; the answer is `answer`, or that of the real model."""

        image_timeout = getattr(client, "image_timeout", 60.0)

        async def describe_image(self, *, system: str, prompt: str, data_url: str, max_tokens: int = 200) -> str:
            requests.append({
                "system_chars": len(system), "prompt": prompt, "max_tokens": max_tokens,
                "media": _media_parts([{"content": [{"type": "image_url", "image_url": {"url": data_url}}]}]),
            })
            if client is None:
                return answer
            return await client.describe_image(system=system, prompt=prompt, data_url=data_url, max_tokens=max_tokens)

    async def fake_speech(audio: bytes, **kwargs: Any) -> str | None:
        speech_calls.append(len(audio))
        if stt_fails:
            return None
        return heard if len(speech_calls) == 1 else ""

    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(f"{record.levelname} {record.getMessage()}")

    keep = Keep(level=logging.INFO)
    with tempfile.TemporaryDirectory(prefix="nami-cli-") as folder:
        path = clip or str(Path(folder) / "demo.mp4")
        if not clip:
            demo_clip(path, sound=not silent)
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            raise CliError(f"the clip cannot be read: {type(exc).__name__}", "give the path of an MP4 or WebM file") from None
        seconds = round(clip_frames.clip_seconds(path))

        async def download(file_id: str, **kwargs: Any) -> io.BytesIO:
            return io.BytesIO(data)

        item = SimpleNamespace(file_id="clip", file_unique_id="clip_unique", file_size=len(data), duration=seconds, thumbnail=None)
        reply_to = SimpleNamespace(text=answers, caption=None) if answers else None
        message = SimpleNamespace(
            video=item, video_note=None, caption=caption or None, text=None, reply_to_message=reply_to,
            chat=SimpleNamespace(id=CHAT_ID), message_id=1,
        )
        trace.configure("all", folder, with_text=True)
        app_log = logging.getLogger("app")
        level = app_log.level
        app_log.addHandler(keep)
        app_log.setLevel(logging.INFO)
        store = kit.Store(":memory:")

        async def run() -> str:
            try:
                return await media.describe_cached(
                    SimpleNamespace(download=download), Vision(), store, message, kind="video", locale=lang,
                    settings=settings,
                )
            finally:
                if client is not None:
                    await client.aclose()

        try:
            with contextlib.ExitStack() as stack:
                if not real_stt:
                    stack.enter_context(patch.object(speech, "transcribe_voice", fake_speech))
                note = asyncio.run(run())
        finally:
            store.close()
            app_log.removeHandler(keep)
            app_log.setLevel(level)
            trace.configure("", None)
        debug_file = Path(folder) / trace.FILE_NAME
        debug = debug_file.read_text(encoding="utf-8").splitlines() if debug_file.is_file() else []
    return {
        "model": "real" if real else "fake", "speech": "real" if real_stt else ("none" if no_stt else "fake"),
        "clip": {"bytes": len(data), "seconds": seconds}, "caption": caption, "answers": answers,
        "attempts": attempts, "speech_calls": len(speech_calls), "requests": requests, "note": note,
        "log": lines, "debug": debug,
    }


def _print_video(result: dict[str, Any]) -> None:
    print(f"model {result['model']}  speech service {result['speech']}  clip {result['clip']['bytes']} bytes "
          f"{result['clip']['seconds']} s  speech requests {result['speech_calls']}"
          + (f"  HTTP attempts {len(result['attempts'])}" if result["model"] == "real" else ""))
    for index, request in enumerate(result["requests"], start=1):
        print(f"--- vision request {index}: max_tokens {request['max_tokens']}  media: {', '.join(request['media']) or '(none)'}")
        print(request["prompt"])
    print("--- the note that she reads (empty: no description)")
    print(result["note"] or "(empty)")
    print(f"--- log ({len(result['log'])} lines)")
    for line in result["log"]:
        print(f"  {line}")


# ---------------------------------------------------------------------- visit
def _action(spec: str) -> tuple[str, dict[str, Any]]:
    name, _, raw = spec.partition(":")
    try:
        args = json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise CliError(f"the args of {name!r} are not JSON", "give an action as NAME or 'NAME:{\"key\": \"value\"}'") from None
    if not name.strip() or not isinstance(args, dict):
        raise CliError(f"{spec!r} is not NAME:JSON", "give an action as NAME or 'NAME:{\"key\": \"value\"}'")
    return name.strip(), args


def visit(
    actions: list[str],
    *,
    world: str = "",
    at: str = "",
    note: str = "",
    sets: list[str] | None = None,
) -> dict[str, Any]:
    """One visit with a fake model: each item of `actions` (`NAME` or `NAME:JSON`) is one tool call, in order,
    then the model answers with no call (end=stopped, or end=steps at the step limit). `note` is the JSON
    answer for her note. The world is a copy of `world` or a new one; nothing is written back."""
    import asyncio
    from datetime import datetime

    from app import world as engine
    from app import world_prompt, world_time
    from app.config import Settings, local_zone
    from app.db import Store
    from app.llm_types import ToolCall
    from app.world.state import snapshot

    steps = [_action(spec) for spec in actions]
    base = Settings.load()
    with tempfile.TemporaryDirectory(prefix="nami-cli-visit-") as folder:
        changes: dict[str, Any] = {
            "world_enabled": True, "world_dir": str(Path(folder) / "world"), "data_dir": folder,
            "owner_ids": frozenset({USER_ID}), "proactive_owner_dm": True,
        }
        changes.update(_overrides(base, list(sets or [])))
        settings = dataclasses.replace(base, **changes)
        zone = local_zone(settings)
        try:
            now = (datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=zone) if at else datetime.now(zone)).timestamp()
        except ValueError:
            raise CliError(f"--at {at!r} is not YYYY-MM-DD HH:MM", 'give the time as --at "2026-11-21 15:00"') from None
        if world:
            try:
                Path(settings.world_dir).mkdir(parents=True)
                engine.save(settings, snapshot(Path(world)))
            except (engine.WorldUnreadable, OSError) as exc:
                raise CliError(f"cannot copy --world {world}: {type(exc).__name__}", "give visits.json or a legacy world.json") from None

        class Script:
            """The fake model: one tool call for each action, then no call; `chat` gives the note."""

            def __init__(self) -> None:
                self.prompt = ""
                self.left = list(steps)

            async def chat_with_tools(self, messages: list[dict[str, Any]], tools: Any, **kwargs: Any) -> Any:
                if not self.prompt and messages:
                    self.prompt = str(messages[0].get("content") or "")
                if not self.left:
                    return "", []
                name, args = self.left.pop(0)
                return "", [ToolCall(id=f"cli_{len(steps) - len(self.left)}", name=world_prompt.TOOL_NAME,
                                     arguments={"action": name, "args": args})]

            async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
                return note or '{"did": "", "felt": "", "tell": "", "next": ""}'

        script = Script()
        store = Store(str(Path(folder) / "cli.db"))
        try:
            worker = world_time.WorldWorker(store, script, settings, clock=lambda: now)
            done = asyncio.run(worker.visit(now))
        finally:
            store.close()
    return {
        "at": datetime.fromtimestamp(now, zone).isoformat(), "world": world or None, "prompt": script.prompt,
        "steps": [{"action": step.action, "args": step.args, "result": step.result} for step in done.steps],
        "not_run": [name for name, _ in script.left], "end": done.end, "goal": done.goal,
        "goal_changed": done.goal_changed, "note": dataclasses.asdict(done.note),
    }


def _no_visit(why: str, entered: str) -> CliError:
    return CliError(f"no visit: {why}. She reads: {entered}",
                    "make sure that the supervisor and the server of the world run and let her in, and compare the socket, the "
                    "`generation` and `peer_uid` of the config")


class _VisitModel:
    """The model of `model_visit`: `real`, or a fake one that asks for the given actions in order and then writes `note`.
    It keeps what the model answered."""

    def __init__(self, steps: list[tuple[str, dict[str, Any]]], note: str, real: Any = None) -> None:
        self.left, self.note, self.real = list(steps), note, real
        self.rounds: list[dict[str, Any]] = []
        self.notes: list[dict[str, Any]] = []

    async def chat_with_tools(self, messages: list[dict[str, Any]], tools: list[Any], **kwargs: Any) -> Any:
        from app.llm_types import ToolCall

        self.rounds.append({})
        if self.real is not None:
            said, calls = await self.real.chat_with_tools(messages, tools, **kwargs)
        else:
            name, args = self.left.pop(0) if self.left else ("", {})
            said = ""
            calls = [ToolCall(id=f"cli_{len(self.rounds)}", name="world", arguments={"action": name, "args": args})] if name else []
        self.rounds[-1] = {"said": said, "calls": [{"name": call.name, "arguments": call.arguments} for call in calls]}
        return said, calls

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        self.notes.append({"prompt": messages[0]["content"], "record": messages[1]["content"]})
        answer = await self.real.chat(messages, **kwargs) if self.real is not None else self.note
        self.notes[-1]["answer"] = answer
        return answer


def model_visit(actions: list[str], *, path: str, generation: str, real: bool, note: str, sets: list[str]) -> dict[str, Any]:
    """One whole visit to a real world (`app.world_body_visit.visit_body`), with a fake model or the one of the environment.
    She has no goal, wish or earlier note. Nothing is kept."""
    import asyncio

    try:
        from app.config import Settings
        from app.db import Store
        from app.i18n import normalize_locale
        from app.own_view import own_view
        from app.world_body import Body
        from app.world_body_visit import Before, visit_body
    except ImportError as exc:
        raise CliError(f"`visit` cannot import the visit: {type(exc).__name__}: {exc.name}", IN_IMAGE) from None

    base, now = Settings.load(), time.time()
    settings = dataclasses.replace(base, **_overrides(base, sets))
    store = Store(":memory:")
    try:
        own = own_view(store, settings, now=now)
    finally:
        store.close()
    before = Before(name="Nami", own=own, now=now, locale=normalize_locale(), muted=settings.muted_names)
    attempts: list[dict[str, Any]] = []
    steps = [_action(spec) for spec in actions]
    client = _real_client(settings, attempts, "input_tokens", "output_tokens", "usage_known") if real else None
    model = _VisitModel(steps, note or '{"did": ""}', client)

    async def run() -> Any:
        try:
            return await visit_body(model, Body(path, generation, "cli"), before, steps=settings.world_steps_per_visit)
        finally:
            if model.real is not None:
                await model.real.aclose()

    done = asyncio.run(run())
    if done.end == "closed":
        raise _no_visit(done.error, done.entered)
    return {
        "model": "real" if real else "fake", "prompt": done.system, "rounds": model.rounds,
        "steps": [dataclasses.asdict(step) for step in done.steps], "not_run": [name for name, _ in model.left],
        "end": done.end, "error": done.error, "effects": dataclasses.asdict(done.effects), "note": dataclasses.asdict(done.note),
        "note_request": model.notes[0] if model.notes else None, "model_requests": len(model.rounds) + len(model.notes),
        # With --real: each HTTP attempt, with its tokens (`usage_known`: the endpoint gave them).
        "attempts": attempts, "seconds": round(done.seconds, 1),
    }


def body_visit(actions: list[str], *, path: str, generation: str) -> dict[str, Any]:
    """One visit to a real world through a running supervisor: each item of `actions` is one tool call, in order."""
    import asyncio

    from app.world_body import Body
    from app.world_body_tool import BodyVisit, body_tool

    steps = [_action(spec) for spec in actions]
    texts: list[str] = []

    async def run() -> tuple[str, BodyVisit]:
        body = Body(path, generation, "cli")
        trip = BodyVisit(body)
        try:
            entered = await trip.enter()
            if trip.over:
                raise _no_visit(f"{trip.last.status} {trip.last.reason}", entered)
            for name, args in steps:
                if trip.over:
                    break
                texts.append(await trip.act({"action": name, "args": args}))
        finally:
            await body.close()
        return entered, trip

    entered, trip = asyncio.run(run())
    return {
        "tool": body_tool(), "entered": entered, "over": trip.over, "effects": dataclasses.asdict(trip.effects),
        "steps": [{"action": name, "args": args, "result": text} for (name, args), text in zip(steps, texts, strict=False)],
        "not_run": [name for name, _ in steps[len(texts):]],
    }


# ---------------------------------------------------------------------- phone
def _node(index: int, cls: str, text: str, bounds: str, children: list[Any] | None = None, rid: str = "") -> dict[str, Any]:
    return {"index": index, "resourceId": rid, "className": cls, "text": text, "bounds": bounds,
            "children": children or []}


def phone_screen(package: str, nodes: list[Any], *, activity: str = "", editable: bool = False,
                 keyboard: bool = False) -> dict[str, Any]:
    """One synthetic Portal `state` answer (the JSON object): a root of 1080 by 2400 with `nodes` in it."""
    return {"status": "success", "result": {
        "a11y_tree": _node(0, "android.widget.FrameLayout", "", "0, 0, 1080, 2400", nodes),
        "phone_state": {"packageName": package, "activityName": activity, "keyboardVisible": keyboard,
                        "isEditable": editable, "focusedElement": None},
    }}


_HOME_NODES = [
    _node(1, "com.android.launcher3.BubbleTextView", "Settings", "40, 200, 260, 420"),
    _node(2, "com.android.launcher3.BubbleTextView", "Tailscale", "300, 200, 520, 420"),
    _node(3, "com.android.launcher3.BubbleTextView", "Notes", "560, 200, 780, 420"),
    _node(4, "com.android.launcher3.BubbleTextView", "Browser", "820, 200, 1040, 420"),
    _node(5, "android.widget.EditText", "Search", "40, 2100, 1040, 2220"),
]
#: A synthetic home screen: four app icons (Tailscale is a blocked app) and a search field; then the same
#: screen with the focus in the search field (the default answers of `phone` with no `--screens`).
HOME_SCREEN = phone_screen("com.android.launcher3", _HOME_NODES, activity="com.android.launcher3.Launcher")
HOME_SEARCH = phone_screen("com.android.launcher3", _HOME_NODES, activity="com.android.launcher3.Launcher",
                           editable=True, keyboard=True)


def portal_text(item: Any) -> str:
    """The stdout of `content query` for one item of `--screens`: a text as it is, an object as `Row: 0 result=`."""
    return item if isinstance(item, str) else "Row: 0 result=" + json.dumps(item, ensure_ascii=False)


class ScriptPhone:
    """A fake `PhoneTransport`: `state` gives the next answer (the last one repeats), and each command is kept
    as the argv that `AdbTransport` sends after `shell`."""

    def __init__(self, screens: list[Any]) -> None:
        self.screens = [portal_text(item) for item in screens or [HOME_SCREEN, HOME_SEARCH]]
        self.commands: list[list[str]] = []
        self.reads = 0

    async def state(self) -> Any:
        from app import phone_time

        raw = self.screens[min(self.reads, len(self.screens) - 1)]
        self.reads += 1
        self.commands.append(phone_time.state_args())
        return phone_time.parse_state(raw)

    async def tap(self, x: int, y: int) -> None:
        from app import phone_time

        self.commands.append(phone_time.tap_args(x, y))

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None:
        from app import phone_time

        self.commands.append(phone_time.swipe_args(x1, y1, x2, y2, ms))

    async def key(self, name: str) -> None:
        from app import phone_time

        self.commands.append(phone_time.key_args(name))

    async def type_text(self, text: str) -> None:
        from app import phone_time

        self.commands.append(phone_time.type_args(text))


def phone(actions: list[str], *, screens: str = "", sets: list[str] | None = None) -> dict[str, Any]:
    """One phone turn with a fake phone and a fake model: each item of `actions` (`NAME` or `NAME:JSON`) is one
    tool call, in order, then the model answers with no call. `screens` is a JSON file of Portal answers."""
    import asyncio
    import logging

    from app import phone_time
    from app.config import Settings
    from app.db import Store
    from app.llm_types import ToolCall

    steps = [_action(spec) for spec in actions]
    items: list[Any] = []
    if screens:
        try:
            items = json.loads(Path(screens).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CliError(f"cannot read --screens {screens}: {type(exc).__name__}",
                           "give a JSON file with a list of Portal state answers") from None
        if not isinstance(items, list) or not items:
            raise CliError("--screens is not a JSON list with items", "give a JSON list of Portal state answers")
    base = Settings.load()
    changes: dict[str, Any] = {"phone_enabled": True, "phone_adb_serial": "emulator-5554"}
    changes.update(_overrides(base, list(sets or [])))
    settings = dataclasses.replace(base, **changes)
    fake = ScriptPhone(items)

    class Script:
        """The fake model: one tool call for each action, then no call."""

        def __init__(self) -> None:
            self.left = list(steps)

        async def chat_with_tools(self, messages: list[dict[str, Any]], tools: Any, **kwargs: Any) -> Any:
            if not self.left:
                return "", []
            name, args = self.left.pop(0)
            return "", [ToolCall(id=f"cli_{len(steps) - len(self.left)}", name=name, arguments=args)]

    class Grab(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.INFO)
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(f"{record.levelname} {record.getMessage()}")

    grab = Grab()
    logger = logging.getLogger("app.phone_time")
    old_level, old_propagate = logger.level, logger.propagate
    logger.addHandler(grab)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    script = Script()
    with tempfile.TemporaryDirectory(prefix="nami-cli-phone-") as folder:
        store = Store(str(Path(folder) / "cli.db"))
        try:
            async def no_wait(_: float) -> None:
                return None

            worker = phone_time.PhoneWorker(store, script, settings, transport=fake, sleep=no_wait)
            try:
                done = asyncio.run(worker.turn(1795240000.0))
            except phone_time.PhoneError as exc:
                raise CliError(f"the fake phone refused a command: {exc}", "give actions that the tools take") from None
        finally:
            store.close()
            logger.removeHandler(grab)
            logger.setLevel(old_level)
            logger.propagate = old_propagate
    return {
        "screens": screens or None, "prompt": done.prompt,
        "steps": [{"action": step.action, "args": step.args, "result": step.result, "reason": step.reason}
                  for step in done.steps],
        "not_run": [name for name, _ in script.left], "commands": fake.commands, "end": done.end,
        "blocked": done.blocked, "note": done.note, "note_reason": done.note_reason, "log": grab.lines,
    }


def _print_phone(result: dict[str, Any]) -> None:
    print(f"screens {result['screens'] or '(the synthetic home screen)'} end={result['end']} blocked={result['blocked']}")
    print("--- the prompt of the turn")
    print(result["prompt"])
    for index, step in enumerate(result["steps"], 1):
        print(f"--- {index}. {step['action']} {json.dumps(step['args'], ensure_ascii=False)}")
        print(step["result"])
    if result["not_run"]:
        print(f"--- not run (the turn ended first): {', '.join(result['not_run'])}")
    print(f"--- note: {result['note'] or '(none)'}{' (dropped: ' + result['note_reason'] + ')' if result['note_reason'] else ''}")
    print("--- the commands that the phone got (after `adb -s <serial> shell`)")
    for argv in result["commands"]:
        print(" ".join(argv))
    print("--- log lines (INFO and WARN)")
    for line in result["log"]:
        print(line)


def _print_visit(result: dict[str, Any]) -> None:
    print(f"at {result['at']} world {result['world'] or '(new)'} end={result['end']}")
    print("--- the prompt of the visit")
    print(result["prompt"])
    _print_steps(result)
    print(f"--- goal: {result['goal'] or '(none)'}{' (changed)' if result['goal_changed'] else ''}")


def _print_steps(result: dict[str, Any]) -> None:
    for index, step in enumerate(result["steps"], 1):
        print(f"--- {index}. {step['action']} {json.dumps(step['args'], ensure_ascii=False)}")
        print(step["result"])
    if result["not_run"]:
        print(f"--- not run (the visit ended first): {', '.join(result['not_run'])}")


def _print_body_visit(result: dict[str, Any]) -> None:
    print("--- the tool")
    print(json.dumps(result["tool"], ensure_ascii=False, indent=1))
    print("--- enter")
    print(result["entered"])
    _print_steps(result)
    print(f"--- effects: {json.dumps(result['effects'], ensure_ascii=False)}")


def _print_model_visit(result: dict[str, Any]) -> None:
    print(f"model {result['model']}  end={result['end']} {result['error']}  model requests {result['model_requests']}  {result['seconds']} s")
    print("--- the prompt of the visit")
    print(result["prompt"])
    for index, one in enumerate(result["rounds"], 1):
        print(f"--- round {index}: {json.dumps(one, ensure_ascii=False)}")
    _print_steps(result)
    print(f"--- effects: {json.dumps(result['effects'], ensure_ascii=False)}")
    print(f"--- the answer for the note: {(result['note_request'] or {}).get('answer')}")
    print(f"--- the note: {json.dumps(result['note'], ensure_ascii=False)}")
    for one in result["attempts"]:
        print(f"--- attempt: {json.dumps(one, ensure_ascii=False)}")


# ----------------------------------------------------------------------- main
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nami_cli.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)

    one = commands.add_parser(
        "say", help="one reply through the real reply path, with a fake model (or --real)",
        description="One reply through app.handlers.core._flush with a fake bot, a fake model (or with --real the model "
                    "of the environment) and an in-memory store.",
    )
    one.add_argument("text", help="the message that a member sends to her (synthetic text)")
    one.add_argument("--chat", type=int, default=CHAT_ID, help=f"chat ID; negative is a group, positive a private chat (default {CHAT_ID})")
    one.add_argument("--user", type=int, default=USER_ID, help=f"ID of the member who sends the message (default {USER_ID})")
    one.add_argument("--name", default="Mio", help="display name of the member (default Mio)")
    one.add_argument("--title", default="Game Hall", help="title of the group (default Game Hall)")
    one.add_argument("--group", action="append", default=[], metavar="ID=TITLE", dest="groups",
                     help="one more allowed group and its title, for example a group of an owner in a private chat")
    one.add_argument("--note", action="append", default=[], metavar="TEXT",
                     help="an open note of hers in the chat before the message; give it again for more notes")
    one.add_argument("--activity", action="append", default=[], metavar="TEXT=URL", dest="activities",
                     help="a page that she read in her own time, 1 hour before (with --set hobby_enabled=true)")
    one.add_argument("--sticker", default="", metavar="PATH=EMOJI=PACK",
                     help='a static sticker (a WEBP file): with an empty text ("") the message is this sticker, else it answers it')
    one.add_argument("--tags", default="", help="the stored keywords of the --sticker")
    one.add_argument("--answer", default="嗯", help="what the fake model answers; ||| between bubbles (default 嗯)")
    one.add_argument("--real", action="store_true",
                     help="the real model of the environment (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL from --env-file of docker); "
                          "synthetic text only; each run spends requests of the primary")
    one.add_argument("--tool", action="append", default=[], metavar="NAME:JSON",
                     help="the model first asks for this tool call; give it again for a second call")
    one.add_argument("--earlier", default="", metavar="JSON",
                     help='rows that are in the chat before the message: [{"user_id": 222, "name": "Rin", "text": "...", "ago": 30}]')
    one.add_argument("--fetch", action="append", default=[], metavar="URL_PART=BODY", dest="fetches",
                     help="a link digest fetch of a URL with URL_PART gets BODY; with one or more, the other fetches get \"\" "
                          "and no fetch goes to the network")
    one.add_argument("--owner", action="store_true", help="the member is an owner (OWNER_IDS)")
    one.add_argument("--not-direct", action="store_true", help="the message is not to her (no mention, no reply to her)")
    one.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                     help="one settings field for this reply, for example --set vision_enabled=false")
    one.add_argument("--topics", default="all", help="DEBUG_TOPICS for the debug lines (default all)")
    one.add_argument("--json", action="store_true", help="print one JSON object")

    turn = commands.add_parser(
        "logs", help="each log line of one turn",
        description="Each line with turn=<id> in the log files of a folder, with the flight recorder lines of the turn.",
    )
    turn.add_argument("--turn", required=True, help="the 8 hex characters after turn= of a log line")
    turn.add_argument("--dir", default="", help="the log folder (default: NAMI_LOG_DIR, then /data/logs)")
    turn.add_argument("--json", action="store_true", help="print one JSON object")

    panel = commands.add_parser(
        "tap", help="taps on the inline panel through the real callback handler",
        description="Give each callback data to app.handlers.panel.on_panel_callback, with a temporary data folder.",
    )
    panel.add_argument("taps", nargs="+", metavar="DATA", help="the callback data of a button, for example pnl:tb:111")
    panel.add_argument("--chat", type=int, default=USER_ID, help=f"chat ID of the message with the panel (default {USER_ID}, a private chat)")
    panel.add_argument("--user", type=int, default=USER_ID, help=f"ID of the member who taps (default {USER_ID})")
    panel.add_argument("--not-owner", action="store_true", help="the member is not an owner (OWNER_IDS)")
    panel.add_argument("--lang", default="en", help="the language of the member: en, zh, zh-tw or ja (default en)")
    panel.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                       help="a field of Settings before the first tap, for example cocoa_enabled=true")
    panel.add_argument("--pending", type=int, default=0, metavar="N",
                       help="a batch of N turns in pending and a running flush task before the first tap")
    panel.add_argument("--json", action="store_true", help="print one JSON object")

    control = commands.add_parser(
        "api", help="requests to the JSON API of the control app, with a signed initData",
        description="Send each request to app.control_api with an initData for a synthetic bot token and a temporary data folder.",
    )
    control.add_argument("requests", nargs="+", metavar="REQUEST", help='"GET /api/settings" or \'POST /api/settings/KEY {"value": 1}\'')
    control.add_argument("--user", type=int, default=USER_ID, help=f"ID of the member of the initData (default {USER_ID})")
    control.add_argument("--not-owner", action="store_true", help="the member is not an owner (OWNER_IDS)")
    control.add_argument("--age", type=float, default=0.0, help="the age of the initData in seconds (the API refuses more than 3600)")
    control.add_argument("--bad-signature", action="store_true", help="sign the initData for a different bot token")
    control.add_argument("--no-header", action="store_true", help="send no Authorization header")
    control.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                         help="a field of Settings before the first request, for example cocoa_enabled=true")
    control.add_argument("--http", action="store_true",
                         help="send the requests through a server on a local port (not in a suite: the runner allows no socket)")
    control.add_argument("--json", action="store_true", help="print one JSON object")
    now = commands.add_parser(
        "state", help="what render_state and render_status give at a time of her clock",
        description="app.planner.render_state and render_status with a synthetic day plan and mood in a temporary store.",
    )
    now.add_argument("--chat", type=int, default=CHAT_ID, help=f"chat ID (default {CHAT_ID})")
    now.add_argument("--at", default="", help='the time on her clock, "YYYY-MM-DD HH:MM" (default now)')
    now.add_argument("--sleep", default="", help="the sleep window of the day plan, HH:MM-HH:MM (default: no plan)")
    now.add_argument("--mood", default="", help="the mood: one value from 0 to 1, or 48 values with commas (default: none)")
    now.add_argument("--lang", default="", help="the locale of the chat: en, zh, zh-tw or ja (default: none chosen)")
    now.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                     help="a field of Settings, for example mood_enabled=false")
    now.add_argument("--json", action="store_true", help="print one JSON object")
    clip = commands.add_parser(
        "video", help="the note that she reads for one uploaded video, with a fake vision model and a fake speech service",
        description="app.media.describe_cached for one video message: the requests of the vision model, the speech requests and the note.",
    )
    clip.add_argument("clip", nargs="?", default="", help="an MP4 or WebM file (default: a synthetic clip of 6 seconds from ffmpeg)")
    clip.add_argument("--caption", default="", help="the caption of the message")
    clip.add_argument("--answers", default="", help="the line that the message answers")
    clip.add_argument("--heard", default="", help="the text that the fake speech service gives (default: it finds no speech)")
    clip.add_argument("--answer", default="a description from the fake model", help="the answer of the fake vision model")
    clip.add_argument("--lang", default="zh", help="the locale of the chat: en, zh, zh-tw or ja (default zh)")
    clip.add_argument("--silent", action="store_true", help="the synthetic clip has no audio track")
    clip.add_argument("--no-stt", action="store_true", help="no speech service is set (STT_BASE_URL empty)")
    clip.add_argument("--stt-fails", action="store_true", help="the fake speech service does not answer")
    clip.add_argument("--real", action="store_true",
                      help="the real vision model of the environment, as for `say --real`: synthetic clips and texts only")
    clip.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                      help="a field of Settings, for example llm_image_timeout=30")
    clip.add_argument("--json", action="store_true", help="print one JSON object")
    trip = commands.add_parser(
        "visit", help="one visit to her world with a fake model that asks for the given actions",
        description="app.world_time.WorldWorker.visit with a fake model: the actions in order, then no call.",
    )
    trip.add_argument("actions", nargs="*", metavar="ACTION", help="NAME or 'NAME:JSON', for example 'move:{\"to\": \"tree\"}'")
    trip.add_argument("--world", default="", help="visits.json or a legacy world.json (copied; default: a new world)")
    trip.add_argument("--at", default="", help='the time on her clock, "YYYY-MM-DD HH:MM" (default now)')
    trip.add_argument("--note", default="", help='the JSON answer for her note (default: an empty note)')
    trip.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                      help="a field of Settings, for example world_steps_per_visit=4")
    trip.add_argument("--body", default=None, metavar="SOCKET",
                      help="visit a real world: the socket of a running ops/world-body/supervisor.py (only with --generation)")
    trip.add_argument("--generation", default=None, help="with --body: the `generation` of the config of the supervisor")
    trip.add_argument("--model", action="store_true",
                      help="with --body: a whole visit with a fake model that asks for the given actions, then writes the note of --note")
    trip.add_argument("--real", action="store_true",
                      help="with --body: a whole visit with the real model of the environment, as for `say --real` (synthetic data only)")
    trip.add_argument("--json", action="store_true", help="print one JSON object")
    hand = commands.add_parser(
        "phone", help="one turn on her phone with a fake phone and a fake model that asks for the given actions",
        description="app.phone_time.PhoneWorker.turn with a fake phone (Portal state answers) and a fake model.",
    )
    hand.add_argument("actions", nargs="*", metavar="ACTION", help="NAME or 'NAME:JSON', for example 'tap:{\"index\": 3}'")
    hand.add_argument("--screens", default="", help="a JSON list of Portal state answers, in order (default: a home screen)")
    hand.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets",
                      help="a field of Settings, for example phone_steps=4")
    hand.add_argument("--json", action="store_true", help="print one JSON object")
    mine = commands.add_parser(
        "own", help="her first message in a chat, with a fake bot and a fake model",
        description="app.proactive.ProactiveWorker._tick_chat for one chat, with an open note, a member line of 1 hour before "
                    "and a fake model.",
    )
    mine.add_argument("--chat", type=int, default=CHAT_ID, help=f"chat ID; negative is a group (default {CHAT_ID})")
    mine.add_argument("--answer", default="[[pass]]", help="what the fake model answers; ||| between bubbles")
    mine.add_argument("--note", action="append", default=[], metavar="TEXT", help="an open note of hers (default: one synthetic note)")
    mine.add_argument("--activity", action="append", default=[], metavar="TEXT=URL", dest="activities",
                      help="a page that she read in her own time, 2 hours before")
    mine.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", dest="sets", help="a field of Settings")
    mine.add_argument("--topics", default="proactive", help="DEBUG_TOPICS for the debug lines (default proactive)")
    mine.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "say":
            result = say(
                args.text, chat_id=args.chat, user_id=args.user, name=args.name, title=args.title,
                answer=args.answer, tools=args.tool, earlier=args.earlier, owner=args.owner, notes=args.note,
                direct=not args.not_direct, sets=args.sets, topics=args.topics, real=args.real,
                groups=args.groups, fetches=args.fetches, activities=args.activities, sticker=args.sticker, tags=args.tags,
            )
            show = _print_say
        elif args.command == "tap":
            result = tap(
                args.taps, chat_id=args.chat, user_id=args.user, owner=not args.not_owner, lang=args.lang, sets=args.sets,
                pending=args.pending,
            )
            show = _print_tap
        elif args.command == "api":
            result = api(
                args.requests, user_id=args.user, owner=not args.not_owner, age=args.age,
                bad_signature=args.bad_signature, no_header=args.no_header, sets=args.sets, http=args.http,
            )
            show = _print_api
        elif args.command == "video":
            result = video(
                args.clip, caption=args.caption, answers=args.answers, heard=args.heard, answer=args.answer,
                lang=args.lang, silent=args.silent, no_stt=args.no_stt, stt_fails=args.stt_fails, sets=args.sets, real=args.real,
            )
            show = _print_video
        elif args.command == "visit" and (args.body is not None or args.generation is not None):
            if not args.body or not args.generation:
                raise CliError("--body and --generation go together", "give the socket and the `generation` of the config of the supervisor")
            whole = args.model or args.real
            unused = [("--at", args.at), ("--world", args.world), ("--set", args.sets and not whole),
                      ("--note", args.note and not args.model), ("an ACTION", args.actions and args.real), ("--model", args.model and args.real)]
            if other := [name for name, value in unused if value]:
                raise CliError(f"{', '.join(other)}: not used by this visit",
                               "leave it out. --set needs --model or --real, --note needs --model, and --real takes no ACTION")
            if whole:
                result = model_visit(args.actions, path=args.body, generation=args.generation, real=args.real, note=args.note, sets=args.sets)
                show = _print_model_visit
            else:
                result = body_visit(args.actions, path=args.body, generation=args.generation)
                show = _print_body_visit
        elif args.command == "visit":
            if args.model or args.real:
                raise CliError("--model and --real need --body", "give --body and --generation, or leave them out")
            result = visit(args.actions, world=args.world, at=args.at, note=args.note, sets=args.sets)
            show = _print_visit
        elif args.command == "own":
            result = own(chat_id=args.chat, answer=args.answer, notes=args.note, activities=args.activities,
                         sets=args.sets, topics=args.topics)
            show = _print_own
        elif args.command == "phone":
            result = phone(args.actions, screens=args.screens, sets=args.sets)
            show = _print_phone
        elif args.command == "state":
            result = state(chat_id=args.chat, at=args.at, sleep=args.sleep, mood=args.mood, lang=args.lang, sets=args.sets)
            show = _print_state
        else:
            result = logs(args.turn, args.dir)
            show = _print_logs
    except CliError as exc:
        problem = {"error": str(exc), "next": exc.next_step}
        if args.json:
            print(json.dumps(problem, ensure_ascii=False))
        else:
            print(f"cannot run: {problem['error']}\nnext: {problem['next']}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, default=str))
    else:
        show(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
