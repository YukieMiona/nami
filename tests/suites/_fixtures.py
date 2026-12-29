"""Shared synthetic anime character name & ID fixtures for test suites.

Naming convention:
- CHAR1 / CHAR2_A..D / CHAR3: 1-char, 2-char, and 3-char given names.
- FULL4_PFX_A / FULL4_PFX_B: 4-char full names sharing 2-char family name ("锦木")
  and ending with CHAR2_A ("千束") and CHAR2_B ("泷奈") respectively.
- FULL4_TAIL_B: 4-char full name ("锦泽香奈") sharing 1st char ("锦") and last char ("奈")
  with FULL4_PFX_B, ending with CHAR2_C ("香奈").
- *_SPACED: whitespace-inserted variants of the corresponding 4-char full names.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

# --- Given names by exact character count ---
CHAR1 = "凉"         # 1 char (Ryo Yamada) - single-char filter tests
CHAR2_A = "千束"     # 2 chars (Chisato)
CHAR2_B = "泷奈"     # 2 chars (Takina)
CHAR2_C = "香奈"     # 2 chars (Kana) - shares last char with CHAR2_B
CHAR2_D = "胡桃"     # 2 chars (Kurumi)
CHAR3 = "喜多郁"     # 3 chars (Ikuyo Kita)

# --- 4-char full names with prefix/suffix topology for 2-gram IoU >= 0.8 ---
FULL4_PFX_A = "锦木千束"      # 2-char prefix "锦木" + CHAR2_A
FULL4_PFX_B = "锦木泷奈"      # 2-char prefix "锦木" + CHAR2_B
FULL4_TAIL_B = "锦泽香奈"     # shares 1st char "锦" & last char "奈" with FULL4_PFX_B; ends with CHAR2_C

# --- Spaced vs compact variants for whitespace-insensitive dedup ---
FULL4_PFX_B_SPACED = "锦木 泷奈"
FULL4_TAIL_B_SPACED = "锦泽 香奈"
FULL4_WS_A = "月城胡桃"
FULL4_WS_A_SPACED = "月城 胡桃"
FULL4_WS_B = "星野泷奈"
FULL4_WS_B_SPACED = "星野 泷奈"

GROUP3 = "咖啡厅"

# --- Standard synthetic IDs ---
SYNTH_BOT_ID = 9990001001
SYNTH_OWNER_ID = 88888888
SYNTH_CHAT_ID_A = -100999001
SYNTH_CHAT_ID_B = -100999002

# Import-time self-check invariants
assert len(CHAR1) == 1
assert len(CHAR2_A) == 2 and len(CHAR2_B) == 2 and len(CHAR2_C) == 2 and len(CHAR2_D) == 2
assert len(CHAR3) == 3
assert len(FULL4_PFX_A) == 4 and len(FULL4_PFX_B) == 4 and len(FULL4_TAIL_B) == 4
assert FULL4_PFX_A[:2] == FULL4_PFX_B[:2], "FULL4_PFX_A and FULL4_PFX_B must share 2-char prefix"
assert FULL4_PFX_A[2:] == CHAR2_A and FULL4_PFX_B[2:] == CHAR2_B
assert FULL4_TAIL_B[0] == FULL4_PFX_B[0] and FULL4_TAIL_B[-1] == FULL4_PFX_B[-1]
assert FULL4_TAIL_B[2:] == CHAR2_C
assert FULL4_PFX_B_SPACED.replace(" ", "") == FULL4_PFX_B
assert FULL4_TAIL_B_SPACED.replace(" ", "") == FULL4_TAIL_B
assert FULL4_WS_A_SPACED.replace(" ", "") == FULL4_WS_A
assert FULL4_WS_B_SPACED.replace(" ", "") == FULL4_WS_B
assert len(FULL4_WS_A) == 4 and len(FULL4_WS_B) == 4
assert FULL4_WS_A[2:] == CHAR2_D and FULL4_WS_B[2:] == CHAR2_B
assert FULL4_TAIL_B[:2] != FULL4_PFX_B[:2], "Must differ in first 2 chars so 8-char prefix differs"
assert len(GROUP3) == 3
assert SYNTH_CHAT_ID_A < 0 and SYNTH_CHAT_ID_B < 0 and SYNTH_CHAT_ID_A != SYNTH_CHAT_ID_B

import sys

PASS = 0
FAIL = 0
FAILURES: list[str] = []

# The opt-in control runner records names before a detail is added. No subprocess inherits this list.
_control: list[tuple[str, bool]] | None = None


class _CheckFailed(AssertionError):
    """A suite that stops on its first check ends here, unlike a crash in the tested code."""


def measure() -> None:
    import json
    import runpy
    from pathlib import Path

    global _control
    _control = []
    _, script, report = sys.argv
    sys.argv = [script]
    sys.path.insert(0, str(Path(script).parent))
    first_failure = False
    try:
        runpy.run_path(script, run_name="__main__")
    except _CheckFailed:
        first_failure = True
        code = 1
    except SystemExit as stop:
        if stop.code not in (None, 0, 1):
            raise
        code = stop.code
    else:
        code = 0
    Path(report).write_text(json.dumps({"checks": _control, "first_failure": first_failure}), encoding="utf-8")
    raise SystemExit(code)


def reset_counters() -> None:
    """Reset global PASS and FAIL counters."""
    global PASS, FAIL, FAILURES
    PASS = 0
    FAIL = 0
    FAILURES.clear()


def check(name: str, cond: bool, detail: object = "", *, raise_on_fail: bool | None = None) -> None:
    """Centralized test assertion helper for Nami test suites.

    Enforces that 'cond' must be an explicit boolean to prevent the silent bug
    where callers pass check(name, actual, expected) instead of check(name, actual == expected).
    Updates calling module's PASS/FAIL counters and failure lists dynamically.
    """
    global PASS, FAIL, FAILURES
    if not isinstance(cond, bool):
        raise TypeError(
            f"check({name!r}) 'cond' must be a bool, got {type(cond).__name__}: {cond!r}. "
            "Did you pass check(name, actual, expected) instead of check(name, actual == expected)?"
        )

    if _control is not None:
        _control.append((name, cond))
    caller = sys._getframe(1).f_globals
    caller_locals = sys._getframe(1).f_locals
    should_raise = raise_on_fail if raise_on_fail is not None else caller.get("_CHECK_RAISE_ON_FAIL", False)

    if cond:
        PASS += 1
        if "PASS" in caller and isinstance(caller["PASS"], int):
            caller["PASS"] += 1
        elif "PASS" in caller_locals and isinstance(caller_locals["PASS"], int):
            caller_locals["PASS"] += 1
        elif "passed_checks" in caller:
            caller["passed_checks"] += 1
        elif "passed_checks" in caller_locals:
            caller_locals["passed_checks"] += 1

        marker = caller.get("_CHECK_PASS_MARKER", "  [OK]")
        print(f"{marker} {name}")
    else:
        FAIL += 1
        if "FAIL" in caller:
            if isinstance(caller["FAIL"], int):
                caller["FAIL"] += 1
            elif isinstance(caller["FAIL"], list):
                caller["FAIL"].append(name)
        elif "FAIL" in caller_locals:
            if isinstance(caller_locals["FAIL"], int):
                caller_locals["FAIL"] += 1
            elif isinstance(caller_locals["FAIL"], list):
                caller_locals["FAIL"].append(name)
        elif "failed_checks" in caller:
            caller["failed_checks"] += 1
        elif "failed_checks" in caller_locals:
            caller_locals["failed_checks"] += 1

        msg = f"{name}: {detail}" if detail else name
        FAILURES.append(msg)
        if "FAILURES" in caller and isinstance(caller["FAILURES"], list):
            caller["FAILURES"].append(msg)
        elif "FAILURES" in caller_locals and isinstance(caller_locals["FAILURES"], list):
            caller_locals["FAILURES"].append(msg)

        if "FAIL_LIST" in caller and isinstance(caller["FAIL_LIST"], list):
            caller["FAIL_LIST"].append(msg)
        elif "FAIL_LIST" in caller_locals and isinstance(caller_locals["FAIL_LIST"], list):
            caller_locals["FAIL_LIST"].append(msg)

        print(f"  [FAIL] {msg}")

        if should_raise:
            if _control is not None:
                raise _CheckFailed(msg)
            raise AssertionError(msg)


@contextmanager
def background_vacuum(store, path: str, hold: float):
    """Run `store.defragment` in a thread, and stop it while its connection has the SQLite write lock.

    A read of the store runs at that point. If the vacuum kept the lock of the store, the read would wait, the vacuum
    would get no `proceed` in 5 s, and the job would raise. This needs no limit in ms, which a slow host can exceed.
    Then the body runs, and the vacuum keeps the write lock for `hold` seconds more: a write of the body waits for it."""
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch

    ready, proceed = threading.Event(), threading.Event()
    connect = sqlite3.connect

    class Writer(sqlite3.Connection):
        def executescript(self, sql, /):
            if "INCREMENTAL_VACUUM" in sql.upper():
                self.execute("BEGIN IMMEDIATE")
                ready.set()
                if not proceed.wait(5):
                    raise AssertionError("No `proceed` in 5 s: a read of the store, or the second defragment, waited for the vacuum")
                time.sleep(hold)
                self.commit()
            return super().executescript(sql)

    def open_db(database, *args, **kwargs):
        if database == path:
            kwargs["factory"] = Writer
        return connect(database, *args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool, patch("sqlite3.connect", side_effect=open_db):
        job = pool.submit(store.defragment, threshold=0.01, min_free_pages=1)
        try:
            if not ready.wait(5):
                raise AssertionError("No maintenance write lock")
            concurrent = store.defragment(threshold=0.01, min_free_pages=1)
            store.fragmentation_report()
            proceed.set()
            yield job, concurrent
        finally:
            proceed.set()
            job.result(timeout=5)


async def request_through_bot(bot: SimpleNamespace, make_request, method: object) -> object:
    """Send `method` through each request middleware that the entry point gave to the bot, as aiogram does (the first one is
    the outermost). `make_request(bot, method)` is the answer of Telegram."""
    for middleware in reversed(bot.middlewares):
        make_request = (lambda inner, outer: lambda b, m: outer(inner, b, m))(make_request, middleware)
    return await make_request(bot, method)


def run_main_until_polling(
    allowed_chat_id: int = -100777, *, during=None, folder: str | None = None, env: dict[str, str] | None = None,
    virtual: bool = False,
) -> SimpleNamespace:
    """Run the real `app.main.main()` with a fake Telegram bot, up to the start of polling.

    `Dispatcher.start_polling` is replaced by a function that records the dispatcher and the bot and
    returns, so the real shutdown then runs. Returns the bot (`middlewares` = what the entry point gave
    to `bot.session.middleware`), the dispatcher, the exit code, the log records of the run, and `closed_early`:
    True when the session of the bot was closed before the polling started.

    `during(dispatcher, bot, ctx)` is awaited in the place of the polling, with the store open. `folder` is a data
    folder that stays (two runs with one folder are a restart), and `env` has more settings.
    """
    import contextlib
    import asyncio
    import logging
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import app.main as app_main

    seen = SimpleNamespace(bot=None, dispatcher=None, code=None, records=[], closed_early=None)

    class FakeBot:
        def __init__(self, token: str, default=None, session=None) -> None:
            self.given_session = session
            self.middlewares: list = []
            self.session = SimpleNamespace(middleware=self.middlewares.append, close=AsyncMock())

        async def get_me(self):
            return SimpleNamespace(id=4242, first_name="Nami", username="nami_test_bot", can_read_all_group_messages=True)

        def __getattr__(self, name: str):
            if name.startswith("_"):
                raise AttributeError(name)
            return AsyncMock(return_value=True)

    async def fake_start_polling(dispatcher, bot, **kwargs) -> None:
        seen.dispatcher, seen.bot, seen.asked = dispatcher, bot, kwargs["allowed_updates"]
        seen.closed_early = bot.session.close.await_count > 0
        if during is not None:
            await during(dispatcher, bot, kwargs["ctx"])

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.records.append(record)

    capture = Capture(logging.DEBUG)
    loggers = [logging.getLogger("tgbot"), logging.getLogger("app.config")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(capture)
        lg.setLevel(logging.DEBUG)
    try:
        with contextlib.nullcontext(folder) if folder else tempfile.TemporaryDirectory() as folder:
            env = {
                "TG_BOT_TOKEN": "123456:SYNTHETIC_TOKEN", "LLM_API_KEY": "fake_key", "ALLOWED_CHAT_IDS": str(allowed_chat_id),
                "DATA_DIR": folder, "LOG_DIR": folder, "PLANNER_ENABLED": "false", "PANEL_PORT": "0",
                **(env or {}),
            }
            with (
                patch.dict("os.environ", env, clear=True),
                patch.object(app_main, "Bot", FakeBot),
                patch.object(app_main, "setup_logging", lambda *a, **k: None),
                patch.object(app_main, "configure_debug_log", lambda *a, **k: None),
                patch.object(app_main.Dispatcher, "start_polling", fake_start_polling),
            ):
                from tests.doubles import vclock

                seen.code = (vclock.run if virtual else asyncio.run)(app_main.main())
    finally:
        # The router is one object of the process, and a router has one dispatcher: the next run makes a new one.
        app_main.router._parent_router = None
        for lg, level in zip(loggers, levels):
            lg.removeHandler(capture)
            lg.setLevel(level)
    return seen
