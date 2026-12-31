#!/usr/bin/env python3
"""Unified domain test suite: Operations, Watchdog, Health, and Telemetry.

Consolidates legacy test suites:
- LLM cost tracking, daily budget thresholds, and alert plans.
- HealthWatch model tracking, error window truncation, recovery notifications.
- Watchdog process heartbeat staleness, restart logic, and state persistence.
- Test runner timeout tiers, override policies, and resilience.
- Prometheus metrics export formatting and type tags.
- Deployment health probes and safe rollback guards.
- Database storage asset telemetry and metrics.
- Operational community weekly report aggregations.
- test_q2_runner_safety.py: Runner sandbox isolation, environment sanitization, token checks.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

# The checks of this suite read the zh catalog. The runner sets no locale.
os.environ["BOT_LOCALE"] = "zh"

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import recall
from app.cost import cost_of, format_money, parse_prices
from app.db import Store
from app.llm_types import UsePlan
from app.health import (
    HealthWatch,
    health_alert_plan,
    health_alert_text,
    health_recovered_text,
    render_prometheus_metrics,
)
from tests.runner_policy import evaluate_suite_result, get_suite_timeout

PASS = 0
FAIL = 0
FAILURES: list[str] = []


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_s1_health_watch_and_alert_plan() -> None:
    print("--- Section 1: HealthWatch tracking and alert decision ---")
    hw = HealthWatch()
    check("s1_initial_failures_zero", hw.failures == 0)

    hw.note_failure("API Timeout", now=1000.0)
    check("s1_noted_failure_incremented", hw.failures == 1)

    should_alert_below = health_alert_plan(hw.failures, hw.last_alert_at, now=1000.0, threshold=3)
    check("s1_below_threshold_no_alert", should_alert_below is False)

    hw.note_failure("API 500", now=1010.0)
    hw.note_failure("API 503", now=1020.0)
    check("s1_threshold_reached", hw.failures == 3)

    should_alert = health_alert_plan(hw.failures, hw.last_alert_at, now=10000.0, threshold=3, window=300.0)
    check("s1_threshold_triggers_alert", should_alert is True)

    msg = health_alert_text(hw.failures, hw.last_error, fallback_configured=False)
    check("s1_alert_text_formatted", isinstance(msg, str) and ("故障" in msg or "失败" in msg))

    hw.alerted = True
    was_recovered = hw.note_success(now=1030.0)
    check("s1_recovery_notified", was_recovered is True and hw.failures == 0)

    rec_msg = health_recovered_text(failures=3, minutes=1.5)
    check("s1_recovered_text_rendered", "恢复" in rec_msg)


def test_s2_prometheus_metrics_export() -> None:
    print("--- Section 2: Prometheus metrics format ---")
    store = Store(":memory:")
    try:
        metrics_output = render_prometheus_metrics(store=store, health=HealthWatch())
        check("s2_metrics_is_str", isinstance(metrics_output, str) and len(metrics_output) > 0)
        check("s2_metrics_has_help_type", "# HELP" in metrics_output and "# TYPE" in metrics_output)
        check("s2_metrics_has_gauge", "gauge" in metrics_output.lower())
    finally:
        store.close()


def test_s3_cost_calculation_and_pricing() -> None:
    print("--- Section 3: Cost calculation and price table ---")
    cost_val = cost_of(model="gemini-2.5-flash", input_tokens=1000, output_tokens=500)
    check("s3_cost_calculated", isinstance(cost_val, float) and cost_val >= 0.0)

    formatted = format_money(0.1234)
    check("s3_format_money_rendered", "¥" in formatted or "0." in formatted)

    parsed = parse_prices("custom-model:0.1/1.0/2.0")
    check("s3_custom_prices_parsed", "custom-model" in parsed)

    # Section 3.1: Behavioral cost_alert_plan & formatting
    from app.cost import cost_alert_owner_text, cost_alert_plan
    now = 1727345678.0
    check("s3_alert_plan_on_initial", cost_alert_plan("on", last_at=0.0, now=now) == (True, True))
    check("s3_alert_plan_shadow_initial", cost_alert_plan("shadow", last_at=0.0, now=now) == (True, False))
    check("s3_alert_plan_off", cost_alert_plan("OFF", last_at=0.0, now=now) == (True, False))
    check("s3_alert_plan_window_cooldown", cost_alert_plan("on", last_at=now - 10, now=now, window=3600) == (False, False))
    check("s3_alert_plan_window_expired", cost_alert_plan("on", last_at=now - 3601, now=now, window=3600) == (True, True))
    check("s3_alert_owner_text_format", "超预算提醒" in cost_alert_owner_text(0.12, 0.10, True))

    # Section 3.2: Behavioral _cost_alert send-path execution
    try:
        from app.handlers import ChatState
        from app.handlers.gates import cost_alert as _cost_alert
    except ImportError:
        print("    [SKIP] s3.2 handler cost alert skipped: aiogram not installed in host environment")
        return

    class FakeCostBot:
        def __init__(self):
            self.sent: list[dict] = []
        async def send_message(self, chat_id: int, text: str, **kwargs):
            self.sent.append({"chat_id": chat_id, "text": text})
            return SimpleNamespace(message_id=9001)

    ctx_cost = SimpleNamespace(
        store=SimpleNamespace(plans=SimpleNamespace(get=lambda *_key: None)),
        settings=SimpleNamespace(
            cost_gate="on",
            cost_alert_enabled=True,
            cost_alert_window_seconds=3600,
            cost_alert_group_text="Back tomorrow.",
            owner_ids=frozenset({10001, 10002}),
        )
    )

    bot_cost = FakeCostBot()
    state_cost = ChatState()

    # 1. First trigger: sends to both owners and group
    asyncio.run(_cost_alert(ctx_cost, bot_cost, chat_id=-1001, state=state_cost, spent=1.5, budget=1.0, blocked=True))
    owner_recipients = [m["chat_id"] for m in bot_cost.sent if m["chat_id"] in (10001, 10002)]
    check("s3_cost_alert_owners_notified", sorted(owner_recipients) == [10001, 10002])
    check("s3_cost_alert_group_notified", any(m["chat_id"] == -1001 for m in bot_cost.sent))
    check("s3_cost_alert_timestamp_updated", state_cost.cost_alert_at > 0)

    # 2. Cooldown suppression: subsequent calls within window do not spam
    count_before = len(bot_cost.sent)
    asyncio.run(_cost_alert(ctx_cost, bot_cost, chat_id=-1001, state=state_cost, spent=1.6, budget=1.0, blocked=True))
    check("s3_cost_alert_duplicate_suppressed", len(bot_cost.sent) == count_before)


def test_s4_database_asset_telemetry_and_community_report() -> None:
    print("--- Section 4: Database asset telemetry and weekly report ---")
    store = Store(":memory:")
    try:
        summary = store.database_asset_summary()
        check("s4_summary_has_total_messages", "total_messages" in summary)
        check("s4_summary_has_total_memories", "total_memories" in summary)
        check("s4_summary_has_db_size", "db_size_kb" in summary or "size_bytes" in summary or "messages" in summary)

        report = store.weekly_community_report(chat_id=12345)
        check("s4_weekly_report_generated", isinstance(report, dict))
    finally:
        store.close()


def test_s5_runner_timeout_and_policy() -> None:
    print("--- Section 5: Runner timeout tiers and policy evaluation ---")
    t_default = get_suite_timeout("test_some_suite.py")
    check("s5_default_timeout_valid", t_default >= 30)

    t_dup = get_suite_timeout("test_b24_dup.py")
    check("s5_override_timeout_applied", t_dup >= 120)

    passed, reason, _ = evaluate_suite_result(
        returncode=0,
        stdout="[PASS] all checks passed",
        stderr="",
        strict=True,
        allow_skips=False,
        is_critical=True,
    )
    check("s5_suite_result_evaluated_pass", passed is True, reason)

    passed_fail, _reason_fail, _ = evaluate_suite_result(
        returncode=1,
        stdout="AssertionError: failed",
        stderr="",
        strict=True,
        allow_skips=False,
        is_critical=True,
    )
    check("s5_suite_result_evaluated_fail", passed_fail is False)



def test_s6_watchdog_decisions() -> None:
    """Verify watchdog heartbeat age calculation, restart decisions, and state persistence."""
    print("\n--- Section 6: Watchdog heartbeat and decision state machine ---")
    import ops.watchdog as wd

    def up(health: str):
        return wd.ContainerState("running", health)

    tmp_dir = Path(tempfile.mkdtemp(prefix="test_ops_wd_"))
    try:
        hb_file = tmp_dir / "heartbeat"
        check("s6_heartbeat_missing_is_none", wd.heartbeat_age(hb_file, time.time()) is None)

        now = 2000.0
        hb_file.write_text("heartbeat", encoding="utf-8")
        os.utime(hb_file, (now - 50.0, now - 50.0))
        age_fresh = wd.heartbeat_age(hb_file, now)
        check("s6_heartbeat_fresh_age", age_fresh is not None and abs(age_fresh - 50.0) < 0.1)

        os.utime(hb_file, (now - 200.0, now - 200.0))
        age_stale = wd.heartbeat_age(hb_file, now)
        check("s6_heartbeat_stale_age", age_stale is not None and abs(age_stale - 200.0) < 0.1)

        os.utime(hb_file, (now + 30.0, now + 30.0))
        age_skew = wd.heartbeat_age(hb_file, now)
        check("s6_heartbeat_negative_skew", age_skew is not None and abs(age_skew - (-30.0)) < 0.1)

        # 1. Healthy container with fresh heartbeat produces no restart or alert
        st_ok = wd.WatchState(restarts=[], last_alert_at=0.0, last_ok=True)
        d_ok = wd.decide(container=up("healthy"), hb_age=30.0, now=now, state=st_ok)
        check("s6_healthy_fresh_healthy_true", d_ok.healthy is True and d_ok.stale is False)
        check("s6_healthy_fresh_no_action", d_ok.should_alert is False and d_ok.should_restart is False and d_ok.suppressed is False)

        # 2. Unhealthy container triggers restart and alert
        st_unhealthy = wd.WatchState(restarts=[], last_alert_at=0.0, last_ok=True)
        d_unhealthy = wd.decide(container=up("unhealthy"), hb_age=30.0, now=now, state=st_unhealthy)
        check("s6_unhealthy_triggers_restart_and_alert", d_unhealthy.healthy is False and d_unhealthy.should_restart is True and d_unhealthy.should_alert is True)

        # 3. Healthy container with stale heartbeat triggers restart and alert
        d_stale = wd.decide(container=up("healthy"), hb_age=190.0, now=now, state=st_unhealthy)
        check("s6_stale_heartbeat_triggers_restart", d_stale.healthy is False and d_stale.stale is True and d_stale.should_restart is True)

        # 4. Starting container with fresh heartbeat is considered normal
        st_starting = wd.WatchState(restarts=[], last_alert_at=0.0, last_ok=True)
        d_starting = wd.decide(container=up("starting"), hb_age=12.0, now=now, state=st_starting)
        check("s6_starting_fresh_no_restart", d_starting.healthy is True and d_starting.should_restart is False)

        # 5. Starting container with stale heartbeat still restarts
        d_starting_stale = wd.decide(container=up("starting"), hb_age=200.0, now=now, state=st_ok)
        check("s6_starting_stale_triggers_restart", d_starting_stale.healthy is False and d_starting_stale.should_restart is True)

        # 6. Negative heartbeat age is not treated as failure
        d_skew = wd.decide(container=up("healthy"), hb_age=-2.0, now=now, state=st_starting)
        check("s6_negative_age_healthy", d_skew.healthy is True and d_skew.stale is False)

        # 7. Restart cooldown window (< 600s) suppresses restart
        st_cooldown = wd.WatchState(restarts=[now - 300.0], last_alert_at=0.0, last_ok=False)
        d_cool = wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_cooldown)
        check("s6_restart_cooldown_suppressed", d_cool.suppressed is True and d_cool.should_restart is False)

        # 8. Hourly restart cap (3 restarts in 1h) suppresses restart
        st_max_hour = wd.WatchState(restarts=[now - 2000.0, now - 1500.0, now - 700.0], last_alert_at=0.0, last_ok=False)
        d_hour = wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_max_hour)
        check("s6_max_per_hour_suppressed", d_hour.suppressed is True and d_hour.should_restart is False)

        # 9. Recovery transition from unhealthy to healthy sets recovered flag
        st_prev_bad = wd.WatchState(restarts=[], last_alert_at=now - 200.0, last_ok=False)
        d_recovered = wd.decide(container=up("healthy"), hb_age=10.0, now=now, state=st_prev_bad)
        check("s6_recovery_transition_flag", d_recovered.recovered is True and d_recovered.healthy is True)

        # 10. Alert repeat throttling within window
        st_alert_silent = wd.WatchState(restarts=[], last_alert_at=now - 1800.0, last_ok=False)
        d_silent = wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_alert_silent)
        check("s6_alert_repeat_suppressed", d_silent.should_alert is False)

        st_alert_due = wd.WatchState(restarts=[], last_alert_at=now - 3601.0, last_ok=False)
        d_due = wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_alert_due)
        check("s6_alert_repeat_allowed_after_window", d_due.should_alert is True)

        # A failed delivery retries after the retry interval, not after the quiet window.
        st_retry_wait = wd.WatchState(restarts=[], last_alert_at=now - 1800.0, last_ok=False,
                                      last_alert_attempt_at=now - 30.0)
        st_retry_due = wd.WatchState(restarts=[], last_alert_at=now - 1800.0, last_ok=False,
                                     last_alert_attempt_at=now - 61.0)
        check("s6_failed_alert_retries_after_interval",
              wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_retry_wait).should_alert is False
              and wd.decide(container=up("unhealthy"), hb_age=10.0, now=now, state=st_retry_due).should_alert is True)
        b_wait = wd.WatchState(last_backup_alert_at=now - 1800.0, last_backup_alert_attempt_at=now - 30.0)
        b_due = wd.WatchState(last_backup_alert_at=now - 1800.0, last_backup_alert_attempt_at=now - 61.0)
        check("s6_failed_backup_alert_retries_after_interval",
              wd.should_alert_backup(b_wait, now) is False and wd.should_alert_backup(b_due, now) is True)
        no_restart_text = wd.alert_text(container="nami", health="unhealthy", hb_age=10.0,
                                        restarts_last_hour=0, will_restart=False, no_restart=True)
        check("s6_no_restart_alert_names_no_restart",
              "skipped via --no-restart" in no_restart_text and "rate limit" not in no_restart_text,
              no_restart_text)
        short_down = wd.recovered_text(container="nami", down_seconds=45.0, restarts_last_hour=1)
        long_down = wd.recovered_text(container="nami", down_seconds=180.0, restarts_last_hour=0)
        check("s6_recovery_reports_the_downtime",
              "Downtime: 45.0s" in short_down and "Downtime: 3.0 min" in long_down,
              (short_down, long_down))

        # 11. State file save and load roundtrip
        st_file = tmp_dir / "watchstate.json"
        orig_state = wd.WatchState(restarts=[123.4, 567.8], last_alert_at=999.0, last_ok=False)
        wd.save_state(st_file, orig_state)
        loaded = wd.load_state(st_file)
        check("s6_save_load_roundtrip", loaded.restarts == orig_state.restarts and loaded.last_alert_at == orig_state.last_alert_at and loaded.last_ok == orig_state.last_ok)

        # 12. Parse env file handling
        env_file = tmp_dir / "sample.env"
        env_lines = [
            "# Comment line",
            "",
            "PLAIN_VAL=hello",
            'DOUBLE_QUOTED="spaced string"',
            "SINGLE_QUOTED='single quote text'",
            "MULTI_EQUALS=url=https://example.com?a=1&b=2",
            "SPACED_KEY = value_with_strip ",
            "123_INVALID=cannot_start_with_number",
            "KEY_EMPTY=",
        ]
        env_file.write_text("\n".join(env_lines), encoding="utf-8")
        parsed = wd.parse_env_file(env_file)
        check("s6_parse_env_plain", parsed.get("PLAIN_VAL") == "hello")
        check("s6_parse_env_quotes_stripped", parsed.get("DOUBLE_QUOTED") == "spaced string" and parsed.get("SINGLE_QUOTED") == "single quote text")
        check("s6_parse_env_multi_equals", parsed.get("MULTI_EQUALS") == "url=https://example.com?a=1&b=2")
        check("s6_parse_env_invalid_filtered", "123_INVALID" not in parsed)
        check("s6_parse_env_empty", parsed.get("KEY_EMPTY") == "")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class _S8FlushedOutput(io.StringIO):
    """A stdout double that keeps what it had at the last flush (section 8)."""

    def __init__(self):
        super().__init__()
        self.flushed = ""

    def flush(self):
        self.flushed = self.getvalue()
        super().flush()


def test_s8_the_readiness_middleware() -> None:
    import logging
    import unittest.mock

    from aiogram import Bot
    from aiogram.methods import GetMe, GetUpdates

    from app.main import _polling_readiness

    marker = "[HEALTH] Telegram polling ready.\n"
    FlushedOutput = _S8FlushedOutput

    async def success_case(level):
        output = FlushedOutput()
        before_response = []
        result = []
        bot = Bot(token="123456:TEST_TOKEN_FOR_READINESS")
        bot.session.middleware(_polling_readiness())
        root = logging.getLogger()
        old_level = root.level

        async def make_request(_bot, _method, **_kwargs):
            before_response.append(output.getvalue())
            await asyncio.sleep(0)
            return result

        try:
            root.setLevel(level)
            with (
                contextlib.redirect_stdout(output),
                unittest.mock.patch.object(bot.session, "make_request", new=make_request),
            ):
                await bot(GetMe())
                after_non_polling = output.getvalue()
                first = await bot(GetUpdates())
                await bot(GetUpdates())
            return output.getvalue(), after_non_polling, before_response, first is result, output.flushed
        finally:
            root.setLevel(old_level)
            await bot.session.close()

    for level in (logging.WARNING, logging.ERROR):
        output, non_polling, before, preserved, flushed = asyncio.run(success_case(level))
        check(f"s8_readiness_independent_of_log_level_{level}", output == marker)
        check(f"s8_readiness_waits_for_successful_response_{level}", non_polling == "" and before[:2] == ["", ""])
        check(f"s8_readiness_preserves_response_{level}", preserved)
        check(f"s8_readiness_flushes_stdout_{level}", flushed == marker)

    async def failure_case(error):
        output = io.StringIO()
        bot = Bot(token="123456:TEST_TOKEN_FOR_READINESS")
        bot.session.middleware(_polling_readiness())

        async def make_request(_bot, _method, **_kwargs):
            raise error

        propagated = False
        try:
            with (
                contextlib.redirect_stdout(output),
                unittest.mock.patch.object(bot.session, "make_request", new=make_request),
            ):
                try:
                    await bot(GetUpdates())
                except (RuntimeError, asyncio.CancelledError) as exc:
                    propagated = exc is error
            return propagated and output.getvalue() == ""
        finally:
            await bot.session.close()

    check("s8_failed_poll_does_not_emit_readiness", asyncio.run(failure_case(RuntimeError("mock failure"))))
    check("s8_cancelled_poll_does_not_emit_readiness", asyncio.run(failure_case(asyncio.CancelledError())))

    async def broken_stdout_case(error):
        result = []
        bot = Bot(token="123456:TEST_TOKEN_FOR_READINESS")
        bot.session.middleware(_polling_readiness())
        try:
            with (
                unittest.mock.patch.object(bot.session, "make_request", new=AsyncMock(return_value=result)),
                unittest.mock.patch("builtins.print", side_effect=error),
            ):
                return await bot(GetUpdates()) is result
        finally:
            await bot.session.close()

    for error in (BrokenPipeError("mock closed pipe"), ValueError("mock closed stream")):
        check(f"s8_stdout_failure_preserves_updates_{type(error).__name__}", asyncio.run(broken_stdout_case(error)))

    async def counted_polls():
        now = [100.0]
        given = [[object(), object()], [], [object()], [], []]
        batches = iter(given)
        lines: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: lines.append(f"{record.levelname} {record.getMessage()}")
        bot = Bot(token="123456:TEST_TOKEN_FOR_READINESS")
        bot.session.middleware(_polling_readiness(clock=lambda: now[0]))

        async def make_request(_bot, method, **_kwargs):
            return next(batches) if isinstance(method, GetUpdates) else object()

        logger = logging.getLogger("tgbot")
        old_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        seen, kept = [], []
        try:
            with (
                contextlib.redirect_stdout(io.StringIO()),
                unittest.mock.patch.object(bot.session, "make_request", new=make_request),
            ):
                for step in (0, 1800, 1800, 3599, 1):
                    now[0] += step
                    await bot(GetMe())
                    kept.append(await bot(GetUpdates()))
                    seen.append(list(lines))
            return seen, all(a is b for a, b in zip(kept, given, strict=True))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
            await bot.session.close()

    seen, all_kept = asyncio.run(counted_polls())
    check("s8_each_counted_poll_keeps_its_updates", all_kept)
    first = "INFO Telegram polled polls=3 updates=3 seconds=3600"
    check("s8_no_poll_count_before_one_hour", seen[1] == [], seen[1])
    check("s8_poll_count_after_one_hour", seen[2] == [first], seen[2])
    check("s8_a_quiet_hour_has_a_line_too", seen[3] == [first] and seen[4] == [first, "INFO Telegram polled polls=2 updates=0 seconds=3600"],
          seen[3:])

    # The real entry point gives the readiness middleware to the bot, and logs no premature marker.
    from tests.suites._fixtures import request_through_bot, run_main_until_polling

    started = run_main_until_polling()
    check("s8_entry_reaches_polling", started.code == 0 and started.bot is not None, started.code)
    # What the start opens (the store, the model client, the bot session) stays open until the polling ends.
    check("s8_entry_keeps_the_session_open_until_polling", started.closed_early is False and started.bot.session.close.await_count == 1,
          (started.closed_early, started.bot.session.close.await_count))
    # The bot of the start sends Telegram requests through the proxy of the environment (S47b).
    check("s8_entry_gives_the_proxy_session", type(started.bot.given_session).__name__ == "EnvProxySession",
          started.bot.given_session)

    async def poll_through_registered_middlewares():
        output = io.StringIO()

        async def make_request(_bot, _method):
            return []

        with contextlib.redirect_stdout(output):
            await request_through_bot(started.bot, make_request, GetUpdates())
        return output.getvalue()

    # One marker: the entry point registers one readiness middleware.
    check("s8_entry_middleware_reports_the_first_poll", asyncio.run(poll_through_registered_middlewares()) == marker)
    check("s8_entry_logs_no_premature_marker",
          not any("polling loop active" in r.getMessage() for r in started.records))


def test_s8_the_shutdown_block_of_main() -> None:
    """The shutdown after the polling (`main._poll_then_shut_down`): the health line goes to stdout and is
    flushed, each part stops in order, and an error or a cancel of the polling goes up after the shutdown."""
    import logging
    import unittest.mock

    import app.main as app_main

    FlushedOutput = _S8FlushedOutput

    async def shutdown_case(level, error=None, broken_stdout=False):
        output = FlushedOutput()
        workers = [asyncio.create_task(asyncio.Event().wait()) for _ in range(5)]
        await asyncio.sleep(0)
        stop = asyncio.Event()
        drain = AsyncMock()
        llm = SimpleNamespace(aclose=AsyncMock())
        bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
        # The servers of the control app and of the companion API are closed first, before the store.
        order: list[str] = []
        store = SimpleNamespace(checkpoint=unittest.mock.Mock(), close=unittest.mock.Mock(side_effect=lambda: order.append("store")))
        control_runner = object()

        async def control_stop(runner):
            order.append("control_api" if runner is control_runner else "other runner")

        companion_server = object()

        async def companion_stop(started):
            order.append("companion" if started is companion_server else "other server")

        dispatcher = SimpleNamespace(start_polling=AsyncMock(side_effect=error))
        old_level = logging.getLogger().level
        propagated = error is None
        try:
            logging.getLogger().setLevel(level)
            print_patch = (unittest.mock.patch("builtins.print", side_effect=BrokenPipeError("mock closed pipe"))
                           if broken_stdout else contextlib.nullcontext())
            with (
                contextlib.redirect_stdout(output), print_patch,
                unittest.mock.patch.object(app_main, "control_api", SimpleNamespace(stop=control_stop)),
                unittest.mock.patch.object(app_main, "companion", SimpleNamespace(stop=companion_stop)),
                unittest.mock.patch.object(app_main, "_bg_tasks", {workers[4]}),
                unittest.mock.patch.object(app_main, "drain_background", drain),
                unittest.mock.patch.object(app_main, "close_jev_client", AsyncMock()),
            ):
                try:
                    await app_main._poll_then_shut_down(
                        dispatcher, bot, SimpleNamespace(), stop=stop, control_runner=control_runner,
                        companion_server=companion_server, tasks=workers[:4], llm=llm, store=store,
                    )
                except (RuntimeError, asyncio.CancelledError) as exc:
                    propagated = exc is error
            cleaned = (stop.is_set() and all(task.cancelled() for task in workers)
                       and drain.await_count == 1 and llm.aclose.await_count == 1
                       and bot.session.close.await_count == 1
                       and store.checkpoint.call_count == 1 and store.close.call_count == 1
                       and order == ["control_api", "companion", "store"])
            return output.getvalue(), output.flushed, cleaned, propagated
        finally:
            logging.getLogger().setLevel(old_level)
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    stop_marker = "[HEALTH] Telegram polling stopped.\n"
    for level in (logging.WARNING, logging.ERROR):
        for label, error in (("normal", None), ("error", RuntimeError("mock polling failure")),
                             ("cancelled", asyncio.CancelledError())):
            output, flushed, cleaned, propagated = asyncio.run(shutdown_case(level, error))
            check(f"s8_shutdown_stdout_{level}_{label}", output == stop_marker)
            check(f"s8_shutdown_flushes_stdout_{level}_{label}", flushed == stop_marker)
            check(f"s8_shutdown_cleanup_{level}_{label}", cleaned)
            check(f"s8_shutdown_propagation_{level}_{label}", propagated)
        output, flushed, cleaned, propagated = asyncio.run(shutdown_case(level, broken_stdout=True))
        check(f"s8_shutdown_cleanup_with_broken_stdout_{level}", cleaned and propagated and output == "")


def test_s9_command_menus_and_identity() -> None:
    """Verify localized commands and identity registration across scopes and languages."""
    import unittest.mock

    import app.main as app_main

    # 1. Structure integrity
    expected_langs = {"", "zh", "en", "ja"}
    menus = app_main.command_menus()
    check("s9_localized_commands_has_required_languages", set(menus.keys()) == expected_langs)
    # The default-language ("") menu, bio and name follow BOT_LOCALE.
    with unittest.mock.patch.dict("os.environ", {"BOT_LOCALE": "zh"}):
        check("s9_default_menu_follows_bot_locale_zh", app_main.command_menus()[""] == app_main._LOCALIZED_COMMANDS["zh"])
        check("s9_default_bio_follows_bot_locale_zh",
              app_main.identity_texts(app_main.BOT_DESCRIPTIONS)[""] == app_main.BOT_DESCRIPTIONS["zh"])
        check("s9_name_follows_bot_locale_zh", app_main.bot_display_name() == "小鲸")
    with unittest.mock.patch.dict("os.environ", {"BOT_LOCALE": "zh-tw"}):
        check("s9_default_menu_falls_back_to_en", app_main.command_menus()[""] == app_main._LOCALIZED_COMMANDS["en"])
    with unittest.mock.patch.dict("os.environ", {}, clear=True):
        check("s9_default_menu_is_en_without_bot_locale", app_main.command_menus()[""] == app_main._LOCALIZED_COMMANDS["en"])
        check("s9_name_is_nami_without_bot_locale", app_main.bot_display_name() == "Nami")
    expected_cmds = ["panel", "whoami", "help", "forgetme", "rememberme"]
    check("s9_command_keys_consistent",
          [c.command for c in app_main._LOCALIZED_COMMANDS["zh"]] == [c.command for c in app_main._LOCALIZED_COMMANDS["en"]] == expected_cmds)
    check("s9_identity_descriptions_has_zh_and_en",
          all(k in app_main.identity_texts(app_main.BOT_DESCRIPTIONS) for k in expected_langs))

    # 2. _set_commands execution across 3 scopes x 5 languages = 15 calls
    mock_bot = SimpleNamespace(
        set_my_commands=AsyncMock(),
        set_my_name=AsyncMock(),
        set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),
        set_chat_menu_button=AsyncMock(),
    )
    asyncio.run(app_main._set_commands(mock_bot))
    check("s9_set_commands_called_all_matrices", mock_bot.set_my_commands.call_count == 12)

    seen_scopes = {call.kwargs.get("scope").type for call in mock_bot.set_my_commands.call_args_list if call.kwargs.get("scope")}
    seen_langs = {call.kwargs.get("language_code") for call in mock_bot.set_my_commands.call_args_list}
    check("s9_set_commands_covers_all_scopes", seen_scopes == {"default", "all_private_chats", "all_group_chats"})
    check("s9_set_commands_covers_languages", seen_langs == {None, "zh", "en", "ja"})

    # Error isolation: single failure does not halt subsequent registrations
    failing_bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=[Exception("fail")] + [None] * 11))
    asyncio.run(app_main._set_commands(failing_bot))
    check("s9_set_commands_isolates_exceptions", failing_bot.set_my_commands.call_count == 12)

    # 3. _set_identity execution
    me_user = SimpleNamespace(first_name="OldName")
    has_name = asyncio.run(app_main._set_identity(mock_bot, me_user))
    check("s9_set_identity_updates_name_when_different", mock_bot.set_my_name.call_count == 1)
    check("s9_set_identity_gives_the_new_name", has_name == app_main.bot_display_name(), has_name)
    refused = SimpleNamespace(**{**vars(mock_bot), "set_my_name": AsyncMock(side_effect=Exception("Too Many Requests"))})
    check("s9_set_identity_gives_the_old_name_when_telegram_refuses", asyncio.run(app_main._set_identity(refused, me_user)) == "OldName")
    check("s9_set_identity_updates_descriptions_multilingual", mock_bot.set_my_description.call_count == 8)
    check("s9_set_identity_updates_short_descriptions_multilingual", mock_bot.set_my_short_description.call_count == 8)
    check("s9_set_identity_updates_menu_button", mock_bot.set_chat_menu_button.call_count == 2)

    # The first start: @BotFather has another name (`Nami` in the double), and she has the name of the catalog at once.
    from tests.suites._fixtures import run_main_until_polling

    made, real_context = [], app_main.AppContext
    with (unittest.mock.patch.object(app_main, "AppContext", lambda **fields: made.append(real_context(**fields)) or made[-1]),
          unittest.mock.patch.object(app_main, "bot_display_name", lambda: "小鲸")):
        run_main_until_polling()
    names = [ctx.bot_name for ctx in made]
    check("s9_the_first_start_has_the_new_name", names == ["小鲸"], names)


def test_s9_the_logging_setup() -> None:
    """app.main setup_logging: levels, files, redaction and rotation."""
    import app.main as app_main

    # 9. app.main setup_logging level normalization & fallback
    import logging
    old_log_level = logging.getLogger().level
    old_handlers = list(logging.root.handlers)
    try:
        app_main.setup_logging("debug")
        check("s9_setup_logging_lowercase_debug", logging.getLogger().level == logging.DEBUG)
        app_main.setup_logging("invalid_level_name")
        check("s9_setup_logging_invalid_fallback_info", logging.getLogger().level == logging.INFO)

        # A redirected stdout on Windows (here cp936): a character outside the code page goes out escaped, and nothing
        # goes to stderr.
        import io
        raw, errors = io.BytesIO(), io.StringIO()
        redirected = io.TextIOWrapper(raw, encoding="cp936", write_through=True)
        with patch("sys.stdout", redirected), patch("sys.stderr", errors):
            app_main.setup_logging("info")
            logging.getLogger("redirected").warning("Privacy mode \u2717 \u4f60\u597d")
        shown = raw.getvalue().decode("cp936")
        check("s9_a_redirected_stdout_takes_each_character", "Privacy mode \\u2717 \u4f60\u597d" in shown and not errors.getvalue(),
              (shown, errors.getvalue()[:200]))

        # 9b. Persistent logging files, secret redaction, rotation, and unwritable folder defense
        import tempfile
        from logging.handlers import RotatingFileHandler
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp_log_dir:
            log_path = Path(tmp_log_dir)
            app_main.setup_logging("info", log_dir=log_path)
            test_log = logging.getLogger("persistent_test")

            # Emit test messages
            test_log.info("Regular operational info line")
            test_log.warning("Something needs attention warning line")
            test_log.error("An error occurred line")
            test_log.info("Closure chat=-1001 without event marker")
            test_log.info("Sensitive token sk-secret123456789 and bot 123456789:ABCdefGHIjklMNOpqrsTUVwxyz1234567890")

            # Real call site invocation (real call sites reach events.log without app.handlers)
            from app.events import log_event
            from app.feelings import apply_felt
            from app.proactive import ProactiveWorker

            ops_store = Store(":memory:")
            try:
                apply_felt(ops_store, -1001, 42, "warm")
            finally:
                ops_store.close()
            event_worker = SimpleNamespace(
                store=MagicMock(), _log=logging.getLogger("persistent_test"), _outcome_counter=lambda *_a: "c"
            )
            ProactiveWorker._note(event_worker, -1002, "passed", 0.0)
            ProactiveWorker._set_wake(event_worker, -1003, 2.0, 0.0)

            for h in logging.root.handlers:
                h.flush()

            app_content = (log_path / "app.log").read_text(encoding="utf-8")
            err_content = (log_path / "errors.log").read_text(encoding="utf-8")
            evt_content = (log_path / "events.log").read_text(encoding="utf-8")

            check("p_events_log_has_real_call_site_event", "Feeling chat=-1001" in evt_content, evt_content)
            check("p_events_log_has_proactive_outcome", "Proactive outcome chat=-1002" in evt_content, evt_content)
            check("p_events_log_has_wake", "Wake set chat=-1003" in evt_content, evt_content)
            check("p_events_log_excludes_unmarked_closure", "Closure chat=-1001" not in evt_content, evt_content)
            check("p_app_log_has_info_and_above", "Regular operational info line" in app_content and "An error occurred line" in app_content)
            check("p_errors_log_has_no_info", "Regular operational info line" not in err_content and "Something needs attention warning line" in err_content)
            check("p_secrets_redacted_in_app_log", "sk-secret" not in app_content and "ABCdef" not in app_content and "[REDACTED]" in app_content)

            # Test exception traceback redaction directly on RedactingFormatter
            formatter = app_main.RedactingFormatter("%(levelname)s: %(message)s")
            dummy_record = logging.LogRecord(
                name="test_traceback",
                level=logging.ERROR,
                pathname="test.py",
                lineno=1,
                msg="Polling error with sensitive URL",
                args=(),
                exc_info=None,
            )
            try:
                raise ValueError("Connection failed to https://api.telegram.org/bot123456789:ABCdefGHIjklMNOpqrsTUVwxyz1234567890/getUpdates")
            except Exception:
                import sys as _sys
                dummy_record.exc_info = _sys.exc_info()

            formatted_traceback = formatter.format(dummy_record)
            check("p_secrets_redacted_in_errors_traceback", "ABCdef" not in formatted_traceback and "[REDACTED]" in formatted_traceback)

            redact = app_main.RedactingFormatter._redact
            token = "123456789:ABCdefGHIjklMNOpqrsTUVwxyz1234567890"
            check("p_token_before_chinese_redacted", "ABCdef" not in redact(f"bot{token}失败"))
            check("p_query_secret_redacted", "s3cret" not in redact("https://x.io/a?key=s3cret&b=1"))
            check("p_url_password_redacted", "s3cret" not in redact("socks5://u:s3cret@h:1/a"))
            check("p_bearer_base64_redacted", "abc/def" not in redact("Bearer abc/def+ghi=1234567890+"))
            plain = "task-abcdefgh12 https://api.x.com:8443/a?e=a@b.co"
            check("p_plain_text_left_alone", redact(plain) == plain, redact(plain))

            # backupCount 4 and 2 keep the total at 130 MB; a small limit shows rotation really runs.
            sizes = {
                Path(h.baseFilename).name: (h.maxBytes, h.backupCount)
                for h in logging.root.handlers
                if isinstance(h, RotatingFileHandler)
            }
            total = sum(limit * (backups + 1) for limit, backups in sizes.values())
            check("p_total_limit_is_130_mb", total == 130 * 1024 * 1024, repr(sizes))
            rotated = app_main._make_rotating_handler(log_path / "rotate.log", logging.INFO, 200, 2, logging.Formatter("%(message)s"))
            rotate_log = logging.getLogger("rotate_test")
            rotate_log.propagate = False
            rotate_log.addHandler(rotated)
            rotate_log.setLevel(logging.INFO)
            for i in range(10):
                rotate_log.info(f"Line {i} " + "X" * 60)
            rotated.close()
            rotate_log.removeHandler(rotated)
            check("p_rotation_keeps_only_two_backups", (log_path / "rotate.log.2").exists() and not (log_path / "rotate.log.3").exists())

            app_main.setup_logging("warning", log_dir=log_path)
            log_event(logging.getLogger("persistent_test"), "Closure chat=-7 kept at warning level")
            stdout_levels = [h.level for h in logging.root.handlers if type(h) is logging.StreamHandler]
            for h in logging.root.handlers:
                h.flush()
            check("p_log_level_rules_stdout_only", stdout_levels == [logging.WARNING] and "chat=-7" in (log_path / "events.log").read_text(encoding="utf-8"))

            def only_stdout() -> bool:
                return not any(isinstance(h, RotatingFileHandler) for h in logging.root.handlers)

            app_main.setup_logging("info", log_dir="/proc/invalid_readonly_dir_test_404")
            check("p_unwritable_dir_leaves_stdout_only", only_stdout() and len(logging.root.handlers) == 1)

            (log_path / "app.log").unlink()
            (log_path / "app.log").mkdir()
            app_main.setup_logging("info", log_dir=log_path)
            check("p_one_bad_file_attaches_no_file", only_stdout())
            (log_path / "app.log").rmdir()

            from app.config import Settings

            with patch.dict(os.environ, {"LOG_DIR": "", "DATA_DIR": "/srv/n"}):
                check("p_empty_log_dir_means_stdout", Settings.load().log_dir == "")
            env = {k: v for k, v in os.environ.items() if k != "LOG_DIR"}
            with patch.dict(os.environ, {**env, "DATA_DIR": "/srv/n"}, clear=True):
                check("p_log_dir_follows_data_dir", Settings.load().log_dir == "/srv/n/logs")
    finally:
        logging.getLogger().setLevel(old_log_level)
        logging.root.handlers = old_handlers


def test_s9_background_tasks_and_get_me_retry() -> None:
    """app.main: an exception of a background task is logged; get_me retries, except for a refused token."""
    import logging

    import app.main as app_main

    # 10. app.main background task exception handling
    logged_errors: list[str] = []

    class MockLogHandler(logging.Handler):
        def emit(self, record):
            logged_errors.append(record.getMessage())

    test_handler = MockLogHandler()
    app_main.log.addHandler(test_handler)
    try:
        async def run_failing_task():
            def crash_inner_step():
                raise RuntimeError("simulated background task crash")

            async def failing_bg_coro():
                crash_inner_step()

            bg_task = app_main._spawn(failing_bg_coro(), name="test_failing_coro")
            await asyncio.sleep(0.05)
            return bg_task

        bg_task_res = asyncio.run(run_failing_task())
        check("s9_bg_task_discarded_from_set", bg_task_res not in app_main._bg_tasks)
        check("s9_bg_task_logged_unhandled_exception", any("test_failing_coro" in m and "error=RuntimeError" in m for m in logged_errors), logged_errors)
        # The line has the type and the place of an unknown exception, not its text.
        check("s9_bg_task_line_has_no_exception_text", not any("simulated background task crash" in m for m in logged_errors), logged_errors)
        # The at= value is the call chain, innermost first: the frame that raised, then its caller.
        bg_line = next((m for m in logged_errors if "test_failing_coro" in m), "")
        bg_at = bg_line.split(" at=", 1)[1] if " at=" in bg_line else ""
        print(f"  background task at= {bg_at}")
        check(
            "s9_bg_task_at_has_the_call_chain",
            "crash_inner_step" in bg_at and "failing_bg_coro" in bg_at and bg_at.index("crash_inner_step") < bg_at.index("failing_bg_coro"),
            bg_at,
        )
    finally:
        app_main.log.removeHandler(test_handler)

    # 11. app.main startup _get_me_with_retry backoff
    attempts = 0

    async def flaky_get_me():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ConnectionError("transient network blip")
        return SimpleNamespace(id=999, first_name="NamiBot", username="namibot", can_read_all_group_messages=True)

    mock_retry_bot = SimpleNamespace(get_me=flaky_get_me)
    resolved_me = asyncio.run(app_main._get_me_with_retry(mock_retry_bot, initial_delay=0.01, backoff_factor=1.5))
    check("s9_get_me_retry_recovers_after_transient_errors", resolved_me.id == 999 and attempts == 3)

    # A rejected token fails on the first attempt instead of retrying.
    from aiogram.exceptions import TelegramUnauthorizedError
    from aiogram.methods import GetMe

    unauthorized_calls = 0

    async def unauthorized_get_me():
        nonlocal unauthorized_calls
        unauthorized_calls += 1
        raise TelegramUnauthorizedError(method=GetMe(), message="Unauthorized")

    raised_unauthorized = False
    try:
        asyncio.run(app_main._get_me_with_retry(SimpleNamespace(get_me=unauthorized_get_me), initial_delay=0.01))
    except TelegramUnauthorizedError:
        raised_unauthorized = True
    check("s9_get_me_unauthorized_not_retried", raised_unauthorized and unauthorized_calls == 1)


def test_s11_behavioral_regression_and_preflight_checks() -> None:
    print("\n--- Section 11: Behavioral Regression & Preflight Checks Contract (OPT-08) ---")
    import asyncio

    from app.db.store import Store
    from app.embedding import get_embedding

    # 1. Vector Timeout Fallback & Graceful Degradation Gate (OPT-04/OPT-06 regression invariant)
    # Handles both missing aiohttp dependency fallback and simulated TimeoutError
    async def run_timeout_probe():
        try:
            import aiohttp
            has_aiohttp = True
        except ImportError:
            has_aiohttp = False

        if has_aiohttp:
            with (
                patch.object(aiohttp.ClientSession, "post", side_effect=TimeoutError("simulated embedding timeout")),
                patch("logging.Logger.warning") as mock_warn,
                patch("logging.Logger.error"),
            ):
                res = await get_embedding("测试长文本语义抽取", base_url="https://emb.mock", timeout=0.1)
                check("s11_embedding_timeout_returns_none", res is None)
                check("s11_embedding_timeout_warns_cleanly", mock_warn.called)
        else:
            # Fallback path when aiohttp is absent: verify graceful None return without exceptions
            with patch("logging.Logger.warning") as mock_warn:
                res = await get_embedding("测试长文本语义抽取", base_url="https://emb.mock", timeout=0.1)
                check("s11_embedding_timeout_returns_none", res is None)
                check("s11_embedding_timeout_warns_cleanly", mock_warn.called)

    asyncio.run(run_timeout_probe())

    # 2. Memory Retrieval under Vector Timeout Fallback
    with tempfile.TemporaryDirectory() as tmp_m_dir:
        db_path = str(Path(tmp_m_dir) / "test_recall.db")
        store = Store(db_path)
        try:
            store.memories.add(1001, "关键事实：小鲸是一只可爱的小虎鲸")
            # When query_vec is None (e.g. from upstream embedding failure), recall_dated seamlessly falls back to FTS/LIKE
            hits = recall.recall_dated(store, 1001, "小鲸", limit=5, query_vec=None)
            check("s11_recall_dated_falls_back_without_vector", any("小虎鲸" in str(h["content"]) for h in hits))
        finally:
            store.close()

    # 3. Test Runner Offline Sandbox & Credential Sanitization Invariant
    # Ensure offline test execution strips real secrets (API keys, bot tokens) and sets isolated sandboxes
    from tests.runner_policy import sanitize_environment
    base_leak_env = {
        "TG_BOT_TOKEN": "123456789:SECRET_LEAK_TOKEN",
        "LLM_API_KEY": "sk-REAL_SECRET_KEY",
        "HTTP_PROXY": "http://127.0.0.1:2080",
        "PATH": os.environ.get("PATH", ""),
    }
    with tempfile.TemporaryDirectory() as tmp_sandbox:
        sb_dict = {
            "root": tmp_sandbox,
            "tmp": str(Path(tmp_sandbox) / "tmp"),
            "work": str(Path(tmp_sandbox) / "work"),
            "data": str(Path(tmp_sandbox) / "data"),
        }
        for d in sb_dict.values():
            os.makedirs(d, exist_ok=True)
        sanitized = sanitize_environment(base_leak_env, sb_dict, repo_root=Path(ROOT).resolve())
        check("s11_sanitized_token_stripped", sanitized.get("TG_BOT_TOKEN") != "123456789:SECRET_LEAK_TOKEN")
        check("s11_sanitized_key_stripped", sanitized.get("LLM_API_KEY") != "sk-REAL_SECRET_KEY")
        check("s11_synthetic_token_injected", sanitized.get("TG_BOT_TOKEN") == "123456:MOCK_TOKEN_FOR_TESTS")
        check("s11_proxy_stripped", "HTTP_PROXY" not in sanitized)
        check("s11_sandbox_temp_redirected", sanitized.get("TMP") == sb_dict["tmp"])


def test_s12_legacy_calls_cannot_alias_request_ids() -> None:
    for count in (1, 2, 10):
        with contextlib.closing(Store(":memory:")) as store:
            for _ in range(count):
                store.llm.record_call(kind="chat", model="sample", input_tokens=0, output_tokens=0, duration_ms=1)
            for key in (f"row_{count}", str(count), "req_sample"):
                for attempt in (1, 2):
                    store.llm.record_call(kind="chat", model="sample", input_tokens=0, output_tokens=0,
                                          duration_ms=1, request_id=key, attempt=attempt)
            usage = store.llm.usage_since(0)
            check(f"legacy_distinct_{count}", usage["requests"] == count + 3 and usage["attempts"] == count + 6, usage)


def test_s12_model_retry_cost_and_request_stats() -> None:
    print("--- Section 12: Model retry, cost, and request statistics (OPT-07) ---")
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    from app.db import Store
    from app.llm import LLMClient
    from app.llm_types import LLMError

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = str(Path(tmp_dir) / "test_opt07.db")
        store = Store(db_path)
        try:
            with patch("logging.Logger.warning"), patch("logging.Logger.info"):
                client = LLMClient(
                    api_key="test-key",
                    base_url="https://api.mock.llm",
                    model="deepseek-chat",
                    timeout=1.0,
                    # 5.0 is the smallest LLM_TOTAL_TIMEOUT that config allows. With a
                    # fallback the primary has 3.0 s of it, so the 1.2 s retry backoff fits.
                    total_timeout=5.0,
                    fallback_base_url="https://fallback.mock.llm",
                    fallback_model="deepseek-v4-pro",
                    fallback_api_key="fb-key",
                    fallback_cooldown=300.0,
                )
                client.set_recorder(lambda ev: store.llm.record_call(**ev))

                # 1. Reasoning content is never sent as reply (filtered, stripped, retry without thinking)
                # Test 1.1: Raw <think>...</think> tag inside content is stripped
                resp_think_tag = {
                    "choices": [{"message": {"content": "<think>private internal reasoning</think>最终回复内容", "reasoning_content": ""}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                }
                with patch.object(client._primary._client, "post", AsyncMock(return_value=MagicMock(status_code=200, json=lambda: resp_think_tag))):
                    res = asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
                    check("s12_think_tag_stripped_from_reply", res == "最终回复内容")
                    check("s12_reasoning_not_in_reply", "private internal reasoning" not in res)

                # Test 1.1b: Closing-only </think> tag without opening <think> is also stripped
                resp_closing_only = {
                    "choices": [{"message": {"content": "closing reasoning</think>纯净回复", "reasoning_content": ""}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 15},
                }
                with patch.object(client._primary._client, "post", AsyncMock(return_value=MagicMock(status_code=200, json=lambda: resp_closing_only))):
                    res_closing = asyncio.run(client.chat([{"role": "user", "content": "hi2"}]))
                    check("s12_closing_only_think_stripped", res_closing == "纯净回复")
                    check("s12_closing_only_reasoning_not_in_reply", "closing reasoning" not in res_closing)

                # Test 1.2: Model output with reasoning only triggers retry without thinking
                resp_reasoning_only = {
                    "choices": [{"message": {"content": "", "reasoning_content": "only reasoning without answer"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 30},
                }
                resp_after_retry = {
                    "choices": [{"message": {"content": "直接回复答案", "reasoning_content": ""}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 15},
                }
                post_mock = AsyncMock(side_effect=[
                    MagicMock(status_code=200, json=lambda: resp_reasoning_only),
                    MagicMock(status_code=200, json=lambda: resp_after_retry),
                ])
                with patch.object(client._primary._client, "post", post_mock):
                    res_retry = asyncio.run(client.chat([{"role": "user", "content": "solve math"}]))
                    check("s12_reasoning_only_retried_cleanly", res_retry == "直接回复答案")
                    check("s12_reasoning_only_not_returned_as_reply", "only reasoning" not in res_retry)

                # 2. Per-attempt accounting and distinguishing user requests vs upstream attempts
                # Test 2.1: Primary attempt 1 fails (502), attempt 2 succeeds (200)
                resp_502 = MagicMock(status_code=502, text="Bad Gateway", headers={})
                resp_ok = MagicMock(status_code=200, json=lambda: {
                    "choices": [{"message": {"content": "成功恢复", "reasoning_content": ""}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 50},
                })
                post_retry_mock = AsyncMock(side_effect=[resp_502, resp_ok])
                with (
                    patch.object(client._primary._client, "post", post_retry_mock),
                    patch("asyncio.sleep", AsyncMock()),
                ):
                    res_502 = asyncio.run(client.chat([{"role": "user", "content": "retry test"}]))
                    check("s12_chat_succeeds_after_502_retry", res_502 == "成功恢复")

                # Query Store telemetry to verify requests vs attempts distinction
                since = 0
                stats = store.llm.usage_since(since)
                check("s12_requests_attempts_distinguished", stats["requests"] < stats["attempts"])
                check("s12_failed_attempts_recorded", stats["failed"] >= 1)

                # Test 2.2: each row has the reason of its retry and its model
                rows = store._conn.execute("SELECT model, retry_reason FROM llm_calls").fetchall()
                check("s12_a_row_has_the_retry_reason", "http_502" in {r["retry_reason"] for r in rows})
                check("s12_a_row_has_the_model", "deepseek-chat" in {r["model"] for r in rows})

                # 3. Failover from primary to fallback provider
                fb_client = client._get_fallback().client
                resp_fb_ok = MagicMock(status_code=200, json=lambda: {
                    "choices": [{"message": {"content": "来自备用模型的回复", "reasoning_content": ""}}],
                    "usage": {"prompt_tokens": 300, "completion_tokens": 40},
                })
                with (
                    patch.object(client._primary._client, "post", AsyncMock(side_effect=httpx.ConnectError("Primary down"))),
                    patch.object(fb_client, "post", AsyncMock(return_value=resp_fb_ok)),
                    patch("asyncio.sleep", AsyncMock()),
                ):
                    res_fb = asyncio.run(client.chat([{"role": "user", "content": "fallback test"}]))
                    check("s12_failover_succeeds_on_fallback", res_fb == "来自备用模型的回复")

                # 4. Total timeout budget enforcement
                client_short = LLMClient(
                    api_key="k", base_url="https://m", model="m", timeout=0.2, total_timeout=0.15
                )
                client_short.set_recorder(lambda ev: store.llm.record_call(**ev))

                async def slow_post(*args, **kwargs):
                    await asyncio.sleep(0.3)
                    return resp_ok

                with patch.object(client_short._primary._client, "post", slow_post):
                    timed_out = False
                    try:
                        asyncio.run(client_short.chat([{"role": "user", "content": "slow"}]))
                    except LLMError as exc:
                        timed_out = "Total timeout budget exceeded" in str(exc)
                    check("s12_total_timeout_budget_exceeded_raises", timed_out)

                    all_calls = store.llm.usage_since(0)
                    check("s12_timeout_failure_recorded", all_calls["failed"] > 0)

                # 5. Cost calculation on known usage only
                spend = store.llm.spend_since(since)
                check("s12_cost_reported_for_known_usage", isinstance(spend, float) and spend > 0.0)

                # 6. Legacy ledger records without request_id do not crash aggregation
                store.llm.record_call(
                    kind="legacy",
                    model="deepseek-chat",
                    input_tokens=100,
                    output_tokens=50,
                    duration_ms=120,
                    request_id="",
                )
                legacy_stats = store.llm.usage_since(since)
                check("s12_legacy_record_without_request_id_aggregates", legacy_stats["requests"] >= 1)

                # 7. Failed fallback does NOT trigger primary cooldown
                client_cd = LLMClient(
                    api_key="k", base_url="https://p", model="p",
                    fallback_base_url="https://f", fallback_model="f", fallback_api_key="fk",
                    fallback_cooldown=300.0,
                )
                with (
                    patch.object(client_cd._primary._client, "post", AsyncMock(side_effect=httpx.ConnectError("Primary down"))),
                    patch.object(client_cd._get_fallback().client, "post", AsyncMock(side_effect=httpx.ConnectError("Fallback down"))),
                    patch("asyncio.sleep", AsyncMock()),
                ):
                    failed_both = False
                    try:
                        asyncio.run(client_cd.chat([{"role": "user", "content": "test"}]))
                    except Exception:
                        failed_both = True
                    check("s12_both_fail_raises_exception", failed_both)
                    check("s12_failed_fallback_no_primary_cooldown", client_cd._cooldowns["reply"]._until <= time.monotonic())
        finally:
            store.close()


def test_s13_stream_reasoning_never_leaks() -> None:
    print("--- Section 13: Streamed reasoning is never pushed to the chat (OPT-07) ---")
    import json as _json

    import httpx

    from app.llm import LLMClient

    def sse(deltas: list[dict]) -> bytes:
        lines = [f"data: {_json.dumps({'choices': [{'delta': d}]})}" for d in deltas]
        return ("\n\n".join([*lines, "data: [DONE]"]) + "\n\n").encode("utf-8")

    def run(deltas: list[dict], *, thinking: bool) -> tuple[str, list[str]]:
        client = LLMClient(api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=4.0)
        client._primary._client = httpx.AsyncClient(
            base_url="https://p",
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=sse(deltas))),
        )
        pushed: list[str] = []

        async def on_text(text: str) -> None:
            pushed.append(text)

        answer = asyncio.run(client.stream([{"role": "user", "content": "hi"}], on_text=on_text, thinking=thinking))
        return answer, pushed

    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        # Closing-only reasoning split across deltas: nothing before </think> may be pushed.
        answer, pushed = run(
            [{"content": "private reasoning "}, {"content": "continues"}, {"content": "</think>最终回复"}],
            thinking=True,
        )
        check("s13_closing_only_split_answer", answer == "最终回复", answer)
        check("s13_closing_only_split_no_leak", all("private" not in p for p in pushed), pushed)

        # Provider separates reasoning: content streams immediately and stays clean.
        answer, pushed = run(
            [{"reasoning_content": "thinking..."}, {"content": "第一句。"}, {"content": "第二句。"}],
            thinking=True,
        )
        check("s13_separated_reasoning_streams_early", pushed[:1] == ["第一句。"], pushed)
        check("s13_separated_reasoning_answer", answer == "第一句。第二句。", answer)

        # Thinking disabled: content streams as before.
        answer, pushed = run([{"content": "你好"}, {"content": "呀"}], thinking=False)
        check("s13_thinking_off_streams", pushed == ["你好", "你好呀"], pushed)

        # An endpoint can ignore the switch that turns thinking off. After one answer with only a closing tag, a stream
        # with thinking off waits for the tag too. Same for the primary and the fallback, and after a whole answer.
        bare = [{"content": "private a"}, {"content": "private b"}, {"content": "</think>"}, {"content": "最终"}, {"content": "回复"}]
        text = "".join(part["content"] for part in bare)
        for who in ("primary", "fallback"):
            for first in ("stream", "chat"):
                client = LLMClient(api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=4.0,
                                   fallback_base_url="https://f", fallback_model="f", fallback_api_key="k")

                def answer_of(req: httpx.Request) -> httpx.Response:
                    if _json.loads(req.content).get("stream"):
                        return httpx.Response(200, content=sse(bare))
                    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

                good, down = httpx.MockTransport(answer_of), httpx.MockTransport(lambda req: httpx.Response(401))
                client._primary._client = httpx.AsyncClient(base_url="https://p", transport=good if who == "primary" else down)
                client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=good)
                pushed = []

                async def on_text(t: str, pushed: list[str] = pushed) -> bool:
                    pushed.append(t)
                    return False

                async def both(client: LLMClient = client, first: str = first, on_text=on_text) -> list[str]:
                    msgs = [{"role": "user", "content": "hi"}]
                    one = await (client.chat(msgs) if first == "chat" else client.stream(msgs, on_text=on_text))
                    return [one, await client.stream(msgs, on_text=on_text, thinking=False)]

                got = asyncio.run(both())
                check(f"s13_{who}_a_closing_tag_in_a_{first}_holds_the_next_stream", got == ["最终回复"] * 2
                      and set(pushed) == {"最终", "最终回复"}, (got, pushed))


def test_s13_an_answer_that_ends_in_the_thoughts() -> None:
    """The primary and the fallback. After one answer with only a closing tag, an answer that ends before the tag (the
    output limit, a lost connection) has only thoughts: the model is asked again. A thought on the screen is no answer."""
    print("\n--- Section 13: an answer that ends in the thoughts is no reply ---")
    import json as _json

    import httpx

    from app.llm import LLMClient

    bare, clean = ("SECRET a", "</think>", "最终", "stop"), ("最终", "回复", "stop")

    def run(who: str, how: str, *answers: tuple, thinking: bool = True, times: int = 0, **more) -> tuple[list[object], list[str]]:
        """The replies and the number of answers that no request took, and the texts of the stream. With `bare` as the
        first answer there are two replies, else one."""
        left = list(answers)

        def handler(req: httpx.Request) -> httpx.Response:
            *parts, end = left.pop(0)
            body = _json.loads(req.content)
            if not body.get("stream"):
                return httpx.Response(200, json={"choices": [{"message": {"content": "".join(parts)}, "finish_reason": end}]})
            events = [{"choices": [{"delta": {"content": part}}]} for part in parts]
            events += [] if end in ("breaks", "done") else [{"choices": [{"delta": {}, "finish_reason": end}]}]
            text = "".join(f"data: {_json.dumps(event)}\n\n" for event in events) + ("data: [DONE]\n\n" if end == "done" else "")
            return httpx.Response(200, content=text.encode())

        client = LLMClient(api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=9.0,
                           fallback_base_url="https://f", fallback_model="f", fallback_api_key="k")
        good, down = httpx.MockTransport(handler), httpx.MockTransport(lambda req: httpx.Response(401))
        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=good if who == "primary" else down)
        client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=good)
        pushed: list[str] = []

        async def on_text(text: str) -> bool:
            pushed.append(text)
            return True

        async def calls() -> list[object]:
            msgs = [{"role": "user", "content": "hi"}]
            got: list[object] = []
            for _ in range(times or (2 if answers[0] == bare else 1)):
                got.append(await (client.chat(msgs, thinking=thinking, **more) if how == "chat"
                                  else client.stream(msgs, on_text=on_text, thinking=thinking)))
            return [*got, len(left)]

        async def no_sleep(_seconds: float) -> None:
            return None

        with patch("app.llm.asyncio.sleep", no_sleep), patch("logging.Logger.warning"), patch("logging.Logger.info"), patch("logging.Logger.error"):
            return asyncio.run(calls()), pushed

    for who in ("primary", "fallback"):
        for how, ends in (("stream", ("length", "breaks", "done", "error")), ("chat", ("length", "error"))):
            for end in ends:
                got, pushed = run(who, how, bare, ("SECRET b.", "SECRET c.", end), clean)
                check(f"s13_{who}_{how}_{end}_in_the_thoughts_is_no_reply", got == ["最终", "最终回复", 0] and "SECRET" not in str(pushed), (got, pushed))
            # Also the first answer of a model, when it ends in the tag.
            got, pushed = run(who, how, ("SECRET a.", "</thi", "length"), clean)
            check(f"s13_{who}_{how}_a_first_answer_that_ends_in_the_tag_is_no_reply", got == ["最终回复", 0] and "SECRET" not in str(pushed), (got, pushed))
            # A server can have its own word for the end of an answer. It does not tell of a cut.
            got, pushed = run(who, how, bare, ("今晚", "见", "eos"))
            check(f"s13_{who}_{how}_an_answer_with_an_unknown_reason_is_a_reply", got == ["最终", "今晚见", 0], (got, pushed))
    # An answer that gives no reason, or an unknown one, does not tell that the text of the model is clean.
    for end in (None, "eos"):
        got, _pushed = run("primary", "chat", ("最终", end), ("SECRET <think> 是标签", "</think>", "回复", "stop"), times=2)
        check(f"s13_the_reason_{end}_does_not_tell_that_a_model_is_clean", got == ["最终", "回复", 0], got)
    # A whole answer of a known model with no tag is an answer.
    got, pushed = run("primary", "stream", bare, clean)
    check("s13_a_whole_answer_of_that_model_is_a_reply", got == ["最终", "最终回复", 0], (got, pushed))
    got, _pushed = run("primary", "chat", bare, ("最终", "回复", None), ("另一个", "stop"))
    check("s13_an_answer_with_no_stream_and_no_reason_is_a_reply", got == ["最终", "最终回复", 1], got)
    # With thinking off, the first stream shows its text at once. The text was a thought when the tag comes, and it can
    # be one when the stream breaks in the tag: the next answer replaces it.
    for name, first in (("after_the_tag", ("SECRET a.", "</think>", "breaks")), ("in_the_tag", ("SECRET a.", "</thi", "breaks"))):
        got, pushed = run("primary", "stream", first, clean, thinking=False)
        check(f"s13_a_break_{name}_keeps_no_thought", got == ["最终回复", 0] and pushed[:1] == ["SECRET a."], (got, pushed))
    text = '{"note": "what the <think> tag does"}'
    got, _pushed = run("primary", "chat", (text, "stop"), json_mode=True)
    check("s13_a_json_answer_that_names_a_tag_stays_whole", got == [text, 0], got)


def test_s14_stream_without_completion_marker() -> None:
    print("--- Section 14: A stream that stops early is not a finished answer ---")
    import json as _json

    import httpx

    from app.llm import LLMClient
    from app.llm_types import LLMError

    def sse(deltas: list[dict], *, done: bool = True, finish: bool = False) -> bytes:
        frames = [{"choices": [{"delta": d}]} for d in deltas]
        if finish:
            frames.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        lines = [f"data: {_json.dumps(f)}" for f in frames]
        if done:
            lines.append("data: [DONE]")
        return ("\n\n".join(lines) + "\n\n").encode("utf-8")

    def run(bodies: list[bytes], *, with_on_text: bool) -> tuple[object, list[str], list[dict], int]:
        client = LLMClient(api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=30.0)
        calls = [0]

        def handler(req: httpx.Request) -> httpx.Response:
            body = bodies[min(calls[0], len(bodies) - 1)]
            calls[0] += 1
            return httpx.Response(200, content=body)

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        events: list[dict] = []
        client.set_recorder(events.append)
        pushed: list[str] = []

        async def on_text(text: str) -> bool:
            pushed.append(text)
            return True

        async def no_sleep(_seconds: float) -> None:
            return None

        with patch("app.llm.asyncio.sleep", no_sleep):
            try:
                result: object = asyncio.run(
                    client.stream(
                        [{"role": "user", "content": "hi"}],
                        on_text=on_text if with_on_text else None,
                        thinking=False,
                    )
                )
            except LLMError as exc:
                result = exc
        return result, pushed, events, calls[0]

    cut = sse([{"content": "半句"}], done=False)
    whole = sse([{"content": "完整回复"}])
    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        answer, _, events, calls = run([cut, whole], with_on_text=False)
        check("s14_retry_after_cut_answer", answer == "完整回复", answer)
        check("s14_retry_after_cut_calls", calls == 2, calls)
        check(
            "s14_retry_after_cut_recorded",
            [e.get("status") for e in events] == ["error", "ok"]
            and events[0].get("retry_reason") == "stream_incomplete",
            events,
        )

        answer, _, events, calls = run([cut], with_on_text=False)
        check("s14_retries_spent_keeps_partial", answer == "半句", answer)
        check("s14_retries_spent_calls", calls == 3, calls)
        check("s14_retries_spent_marked", events[-1].get("status") == "incomplete", events)

        answer, pushed, events, calls = run([cut, whole], with_on_text=True)
        check("s14_pushed_no_retry_calls", calls == 1, calls)
        check("s14_pushed_keeps_partial", answer == "半句" and pushed == ["半句"], (answer, pushed))
        check("s14_pushed_marked", events[-1].get("status") == "incomplete", events)

        answer, _, events, calls = run([sse([{"content": "好"}], done=False, finish=True)], with_on_text=False)
        check("s14_finish_reason_completes", answer == "好" and calls == 1, (answer, calls))
        check("s14_finish_reason_ok", events[-1].get("status") == "ok", events)

        result, _, _, calls = run([sse([], done=False)], with_on_text=False)
        check("s14_empty_cut_raises", isinstance(result, LLMError), result)
        check("s14_empty_cut_retried", calls == 3, calls)


def test_s15_loop_lag_probe_and_store_lock_timing() -> None:
    """Loop stalls and slow Store lock waits are measured."""
    print("\n--- Section 15: Event-loop lag probe and Store lock timing ---")
    import threading

    from app.db.store import _LOCK_WAIT_WARN, _TimedRLock
    import logging

    from app.looplag import LoopLagProbe

    async def stuck_report() -> list[str]:
        probe = LoopLagProbe(interval=0.01, stuck_after=0.06)
        stop = asyncio.Event()
        task = asyncio.create_task(probe.run(stop))
        await asyncio.sleep(0.03)

        def blocking_call_for_probe() -> None:
            time.sleep(0.3)

        records: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        logging.getLogger("app.looplag").addHandler(handler)
        try:
            blocking_call_for_probe()
            await asyncio.sleep(0.03)
        finally:
            logging.getLogger("app.looplag").removeHandler(handler)
            stop.set()
            await task
        return [r for r in records if "stuck" in r]

    stuck_lines = asyncio.run(stuck_report())
    check("looplag_names_blocking_code_once", len(stuck_lines) == 1, repr(stuck_lines))
    check("looplag_stack_shows_the_function", "blocking_call_for_probe" in "".join(stuck_lines), repr(stuck_lines))

    probe = LoopLagProbe(interval=0.05, warn_after=0.2, report_every=60.0)
    probe.observe(0.01, now=0.0)
    check("s15_small_lag_not_a_stall", probe.stalls == 0 and probe.max_lag == 0.01)
    probe.observe(0.5, now=1.0)
    probe.observe(0.3, now=2.0)
    check("s15_stalls_counted", probe.stalls == 2 and probe.max_lag == 0.5)
    check("s15_report_window_holds_unreported_stall", probe._window_stalls == 1)
    probe.observe(-0.01, now=3.0)
    check("s15_negative_lag_clamped", probe.max_lag == 0.5)
    # A stall held back by the cooldown is still reported once the window is
    # due, even if every later observation is healthy.
    probe.observe(0.0, now=30.0)
    check("s15_cooldown_holds_until_due", probe._window_stalls == 1)
    probe.observe(0.0, now=61.5)
    check("s15_healthy_tick_flushes_due_window", probe._window_stalls == 0)
    probe.observe(0.0, now=200.0)
    check("s15_empty_window_stays_quiet", probe._last_report == 61.5)

    async def blocked_loop() -> LoopLagProbe:
        live = LoopLagProbe(interval=0.05, warn_after=0.2)
        stop = asyncio.Event()
        task = asyncio.create_task(live.run(stop))
        await asyncio.sleep(0.01)
        time.sleep(0.35)  # a synchronous call that never yields
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, timeout=1.0)
        return live

    live = asyncio.run(blocked_loop())
    check("s15_probe_sees_real_stall", live.stalls >= 1 and live.max_lag >= 0.25, f"max={live.max_lag:.3f}")

    lock = _TimedRLock()
    with lock, lock:
        pass
    check("s15_lock_is_reentrant_and_cheap_uncontended", lock.slow_waits == 0)

    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with lock:
            held.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(1.0)
    check("s15_nonblocking_acquire_fails_when_held", lock.acquire(blocking=False) is False)
    threading.Timer(_LOCK_WAIT_WARN + 0.05, release.set).start()
    with lock:
        pass
    t.join(2.0)
    check("s15_slow_wait_recorded", lock.slow_waits == 1 and lock.max_wait >= _LOCK_WAIT_WARN)

    store = Store(":memory:")
    check("s15_store_uses_timed_lock", isinstance(store._lock, _TimedRLock))


def test_s16_budget_gates_panel_readiness_and_dependabot() -> None:
    print("\n--- Section 16: Budget gates, panel readiness, and Dependabot ---")
    from app import main as app_main
    from app.handlers import panel as app_panel
    from app.handlers import whoami as app_whoami
    from app.handlers.core import _is_paid_stt
    from app.i18n import t as i18n_t

    # 1. Dependabot configuration contract
    dep_path = Path(ROOT) / ".github" / "dependabot.yml"
    check("s16_dependabot_file_exists", dep_path.is_file())
    dep_text = dep_path.read_text(encoding="utf-8")
    check("s16_dependabot_version_2", "version: 2" in dep_text)
    check("s16_dependabot_has_docker", 'package-ecosystem: "docker"' in dep_text and 'interval: "monthly"' in dep_text)
    check("s16_dependabot_has_pip", 'package-ecosystem: "pip"' in dep_text and "requirements-lock.txt" in dep_text)

    # 2. _privacy_selfcheck return value and panel ops readiness
    class MockMe:
        def __init__(self, can_read: bool):
            self.can_read_all_group_messages = can_read
            self.username = "test_bot"
            self.first_name = "Nami"
            self.id = 12345

    res_ok = asyncio.run(app_main._privacy_selfcheck(None, MockMe(True)))
    check("s16_privacy_selfcheck_ok", res_ok is True)
    res_bad = asyncio.run(app_main._privacy_selfcheck(None, MockMe(False)))
    check("s16_privacy_selfcheck_restricted", res_bad is False)

    store = Store(":memory:")
    try:
        from app.config import Settings
        settings = Settings.load()
        ctx_ok = SimpleNamespace(
            store=store,
            settings=settings,
            bot_username="test_bot",
            can_read_all_group_messages=True,
        )
        text_ok, _ = app_panel.build_panel_content(ctx_ok, -1001, "Test Chat", page="ops")
        check("s16_panel_shows_privacy_ok", i18n_t("panel_privacy_ok") in text_ok)

        ctx_bad = SimpleNamespace(
            store=store,
            settings=settings,
            bot_username="test_bot",
            can_read_all_group_messages=False,
        )
        text_bad, _ = app_panel.build_panel_content(ctx_bad, -1001, "Test Chat", page="ops")
        check("s16_panel_shows_privacy_restricted", "BotFather" in text_bad)

        # 3. STT paid provider detection & distinct accounting
        s_local = SimpleNamespace(stt_base_url="http://faster-whisper:8000/v1", stt_api_key="secret", stt_fallback_base_url="", stt_fallback_api_key="")
        check("s16_is_paid_stt_local_false", _is_paid_stt(s_local) is False)
        s_remote = SimpleNamespace(stt_base_url="https://api.openai.com/v1", stt_api_key="sk-real", stt_fallback_base_url="", stt_fallback_api_key="")
        check("s16_is_paid_stt_remote_true", _is_paid_stt(s_remote) is True)
        s_fallback_paid = SimpleNamespace(stt_base_url="http://faster-whisper:8000/v1", stt_api_key="", stt_fallback_base_url="https://api.openai.com/v1", stt_fallback_api_key="sk-real")
        check("s16_is_paid_stt_fallback_paid_true", _is_paid_stt(s_fallback_paid) is True)
        s_tailscale = SimpleNamespace(stt_base_url="https://whisper-box.my-tailnet.ts.net/v1", stt_api_key="bearer-secret", stt_fallback_base_url="", stt_fallback_api_key="")
        check("s16_is_paid_stt_tailscale_false", _is_paid_stt(s_tailscale) is False)
        s_tailscale_ip = SimpleNamespace(stt_base_url="http://100.64.0.5:8000/v1", stt_api_key="bearer-secret", stt_fallback_base_url="", stt_fallback_api_key="")
        check("s16_is_paid_stt_tailscale_ip_false", _is_paid_stt(s_tailscale_ip) is False)
        s_no_key = SimpleNamespace(stt_base_url="https://api.openai.com/v1", stt_api_key="", stt_fallback_base_url="", stt_fallback_api_key="")
        check("s16_is_paid_stt_no_key_false", _is_paid_stt(s_no_key) is False)
        from app.handlers.core import _is_paid_stt_endpoint

        for url, paid in (
            ("https://api.openai.com/v1", True),
            ("https://api.groq.com/openai/v1.10", True),
            ("https://stt10.example.com/v1", True),
            ("http://faster-whisper:8000/v1", False),
            ("http://10.0.0.5:8000/v1", False),
            ("http://[::1]:8000/v1", False),
            ("http://box.tail1234.ts.net/v1", False),
            ("http://100.101.102.103/v1", False),
        ):
            check(f"s16_paid_host_{url}", _is_paid_stt_endpoint(url, "sk-x") is paid)

        store.llm.record_call(
            kind="stt",
            model="whisper-large-v3",
            input_tokens=0,
            output_tokens=0,
            usage_known=False,
            duration_ms=450,
            chat_id=-1001,
        )
        stt_calls = store._conn.execute("SELECT kind, model, usage_known FROM llm_calls WHERE kind = 'stt'").fetchall()
        check("s16_stt_call_recorded_in_ledger", len(stt_calls) == 1 and stt_calls[0]["kind"] == "stt")
        check("s16_stt_usage_not_billed_as_llm_tokens", stt_calls[0]["usage_known"] == 0 and store.llm.spend_since(0) == 0.0)

        # 4. Remold 1-hour cooldown
        class MockQuery:
            def __init__(self, data: str, uid: int, chat_id: int):
                self.data = data
                self.from_user = SimpleNamespace(id=uid, full_name="User", language_code="zh")
                self.message = SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id, type="supergroup"),
                    edit_text=self._edit_text,
                )
                self.answers: list[tuple[str, bool]] = []

            async def _edit_text(self, *a, **k):
                pass

            async def answer(self, text: str = "", show_alert: bool = False):
                self.answers.append((text, show_alert))

        class MockMemWorker:
            def __init__(self):
                self.calls = []
                self.result = True
            async def synthesize_profile_deep(self, *a, **k):
                self.calls.append((a, k))
                return self.result

        store.profiles.touch(-1001, 77777, "Test Member", "testmem")
        mem_worker = MockMemWorker()
        ctx_remold = SimpleNamespace(
            store=store,
            settings=SimpleNamespace(owner_ids=frozenset({99999})),
            memory=mem_worker,
        )

        app_whoami._last_remold_user.clear()
        q1 = MockQuery("who:refresh:-1001:77777", 77777, -1001)
        asyncio.run(app_whoami.on_whoami_callback(q1, ctx_remold))
        check("s16_remold_first_attempt_succeeds", len(mem_worker.calls) == 1)

        q2 = MockQuery("who:refresh:-1001:77777", 77777, -1001)
        asyncio.run(app_whoami.on_whoami_callback(q2, ctx_remold))
        check("s16_remold_second_attempt_rate_limited", len(q2.answers) == 1 and q2.answers[0][1] is True and "分钟" in q2.answers[0][0])
        check("s16_remold_second_attempt_no_synth", len(mem_worker.calls) == 1)

        # 5. Internal synthesis failure releases cooldown reservation
        store.profiles.touch(-1001, 88888, "Fail Member", "failmem")
        mem_worker.result = False  # Simulate internal LLMError / failure
        q_fail = MockQuery("who:refresh:-1001:88888", 88888, -1001)
        asyncio.run(app_whoami.on_whoami_callback(q_fail, ctx_remold))
        check("s16_remold_failure_releases_cooldown", 88888 not in app_whoami._last_remold_user)
        # Immediate retry allowed
        mem_worker.result = True
        q_retry = MockQuery("who:refresh:-1001:88888", 88888, -1001)
        asyncio.run(app_whoami.on_whoami_callback(q_retry, ctx_remold))
        check("s16_remold_retry_succeeds_after_failure", 88888 in app_whoami._last_remold_user)
        # 6. The owner's remold of a /forgetme member: the toast says why, not "no synthesizer".
        store.profiles.touch(-1001, 66666, "Gone Member", "gonemem")
        store.forgetme.set(66666, True)
        mem_worker.result = False
        q_gone = MockQuery("who:refresh:-1001:66666", 99999, -1001)
        asyncio.run(app_whoami.on_whoami_callback(q_gone, ctx_remold))
        check("s16_remold_forgetme_member_toast",
              q_gone.answers == [(i18n_t("profile_remold_opted_out_toast"), True)], str(q_gone.answers))
    finally:
        store.close()



def test_s17_chat_tool_calls() -> None:
    print("\n--- Section 17: chat() can carry function calls ---")
    import json as _json

    import httpx

    from app.llm import LLMClient
    from app.llm_types import ToolCall, parse_tool_calls

    tools = [{"type": "function", "function": {"name": "set_wake_time", "parameters": {"type": "object"}}}]

    def run(message: dict, *, with_tools: bool) -> tuple[str, list[ToolCall], list[dict]]:
        client = LLMClient(api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=30.0)
        sent: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            sent.append(_json.loads(req.content))
            body = {"choices": [{"message": message, "finish_reason": "stop"}], "usage": {}}
            return httpx.Response(200, json=body)

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        msgs = [{"role": "user", "content": "hi"}]
        if with_tools:
            content, calls = asyncio.run(client.chat_with_tools(msgs, tools))
        else:
            content, calls = asyncio.run(client.chat(msgs)), []
        return content, calls, sent

    call_msg = {
        "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "set_wake_time", "arguments": '{"at": "08:00"}'}},
            {"id": "c2", "type": "function", "function": {"name": "set_wake_time", "arguments": "{oops"}},
            {"id": "c3", "type": "function", "function": {"name": "", "arguments": "{}"}},
        ],
    }
    with patch("logging.Logger.warning"):
        content, calls, sent = run(call_msg, with_tools=True)
    check(
        "s17_tool_call_parsed",
        calls == [ToolCall(id="c1", name="set_wake_time", arguments={"at": "08:00"})],
        calls,
    )
    check("s17_tool_call_only_reply_is_not_empty_error", content == "", content)
    check("s17_tools_sent_in_payload", sent and sent[0].get("tools") == tools, sent)

    content, calls, sent = run({"content": "早上好"}, with_tools=False)
    check("s17_plain_chat_unchanged", content == "早上好" and calls == [], (content, calls))
    check("s17_plain_chat_sends_no_tools", sent and "tools" not in sent[0], sent)

    with patch("logging.Logger.warning"):
        check(
            "s17_non_object_arguments_dropped",
            parse_tool_calls({"tool_calls": [{"function": {"name": "x", "arguments": "[1, 2]"}}]}) == [],
        )
    check(
        "s17_non_object_function_dropped",
        parse_tool_calls({"tool_calls": [
            {"function": "invalid"},
            {"id": "ok", "function": {"name": "y", "arguments": "{}"}},
        ]}) == [ToolCall(id="ok", name="y", arguments={})],
    )
    check(
        "s17_empty_arguments_mean_no_arguments",
        parse_tool_calls({"tool_calls": [{"id": "a", "function": {"name": "x", "arguments": ""}}]})
        == [ToolCall(id="a", name="x", arguments={})],
    )


def test_s18_provider_errors_are_readable() -> None:
    print("\n--- Section 18: provider error messages and failure runs ---")
    import logging

    from app.llm import LLMClient, _provider_message
    from app.llm_types import LLMError

    body = '{"error":{"code":400,"message":"Penalty is not enabled\\nfor this model","status":"INVALID_ARGUMENT"}}'
    check("s18_provider_message_kept", _provider_message(body) == ": Penalty is not enabled for this model", _provider_message(body))
    check("s18_plain_body_ignored", _provider_message("<html>bad gateway</html>") == "")
    check("s18_long_reason_dropped", _provider_message('{"error":{"message":"' + "word " * 20 + '"}}') == "")
    check("s18_quoted_excerpt_dropped", _provider_message('{"error":{"message":"Content flagged in \\u0027john said he lives at 12 Baker St\\u0027"}}') == ": Content flagged in")
    # Privacy: an excerpt of the prompt after a colon, or non-ASCII text, is not kept.
    check("s18_excerpt_after_colon_dropped", _provider_message('{"error":{"message":"Input contains disallowed content: 小明说他住在"}}') == ": Input contains disallowed content")
    check("s18_non_ascii_dropped", _provider_message('{"error":{"message":"内容违规 小明"}}') == "")
    check("s18_string_error_kept", _provider_message('{"error":"Penalty is not enabled for this model"}') == ": Penalty is not enabled for this model")
    check("s18_list_body_kept", _provider_message('[{"error":{"message":"quota exceeded"}}]') == ": quota exceeded")

    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    grab = Grab(level=logging.INFO)
    llm_log = logging.getLogger("app.llm")
    old_level = llm_log.level
    llm_log.setLevel(logging.INFO)
    llm_log.addHandler(grab)
    try:
        client = LLMClient(api_key="k", base_url="http://127.0.0.1:9", model="m")
        for _ in range(2):
            client._cooldowns["reply"].note_failure(LLMError("HTTP 400, body 120 chars"))
        check("s18_no_warning_before_third", not any("in a row" in r for r in records), str(records))
        client._cooldowns["reply"].note_failure(LLMError("HTTP 400, body 120 chars"))
        check("s18_warning_on_third_failure", any("failed 3 times in a row" in r and "HTTP 400" in r for r in records), str(records))
        client._cooldowns["reply"].note_ok()
        check("s18_recovery_logged", any("works again after 3 failures" in r for r in records), str(records))
        check("s18_streak_reset", client._cooldowns["reply"]._failures == 0)
        # An LLMError that quotes the response body is logged by its type only.
        records.clear()
        for _ in range(3):
            client._cooldowns["reply"].note_failure(LLMError("No choices in LLM response: {'echo': 'synthetic chat line'}"))
        check("s18_body_echo_warned", any("failed 3 times in a row" in r and "last=LLMError" in r for r in records), str(records))
        check("s18_body_echo_not_logged", not any("synthetic chat line" in r for r in records), str(records))
    finally:
        llm_log.removeHandler(grab)
        llm_log.setLevel(old_level)



def test_s19_vision_never_uses_the_fallback() -> None:
    """On 11-06 and 11-07, 3 image descriptions came from the
    text-only fallback after HTTP 400 from the main model. An image call now
    fails instead, also while the main model is in cooldown; a text call
    still falls back."""
    print("\n--- Section 19: vision never uses the fallback ---")
    import time as _time
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.llm import LLMClient
    from app.llm_types import LLMError

    # The HTTP 400 cases log at warning and error level; keep those lines out
    # of the output, as the other LLM tests here do (runner_policy counts them).
    quiet = [patch(f"logging.Logger.{lvl}") for lvl in ("info", "warning", "error", "exception")]
    for q in quiet:
        q.start()
    try:
        _run_s19(LLMClient, LLMError, AsyncMock, MagicMock, patch, _time)
    finally:
        for q in quiet:
            q.stop()


def _vision_seen(client):
    """Mark the image input as checked: a test of the request path is not a test of the colour probe."""
    client._vision_state, client._vision_until = "seen", float("inf")
    return client


def _run_s19(LLMClient, LLMError, AsyncMock, MagicMock, patch, _time) -> None:
    def client():
        return _vision_seen(LLMClient(
            api_key="k", base_url="https://primary.mock", model="vision-model", timeout=1.0, total_timeout=2.0,
            fallback_base_url="https://fallback.mock", fallback_model="text-only", fallback_api_key="fk",
            fallback_cooldown=300.0,
        ))

    ok = MagicMock(status_code=200, json=lambda: {
        "choices": [{"message": {"content": "a cat on a sofa", "reasoning_content": ""}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    })
    bad = MagicMock(status_code=400, text='{"error":{"message":"bad request"}}', headers={})
    image = dict(system="describe", prompt="what is this?", data_url="data:image/png;base64,AAAA")

    c = client()
    fb_post = AsyncMock(return_value=ok)
    with patch.object(c._primary._client, "post", AsyncMock(return_value=bad)), \
         patch.object(c._get_fallback().client, "post", fb_post), patch("asyncio.sleep", AsyncMock()):
        failed = False
        try:
            asyncio.run(c.describe_image(**image))
        except LLMError:
            failed = True
    check("s19_vision_fails_instead_of_fallback", failed and fb_post.await_count == 0, fb_post.await_count)

    c = client()
    c._cooldowns["background"]._until = _time.monotonic() + 100.0
    primary_post = AsyncMock(return_value=ok)
    fb_post = AsyncMock(return_value=ok)
    with patch.object(c._primary._client, "post", primary_post), patch.object(c._get_fallback().client, "post", fb_post):
        text = asyncio.run(c.describe_image(**image))
    check(
        "s19_vision_in_cooldown_uses_primary",
        text == "a cat on a sofa" and primary_post.await_count == 1 and fb_post.await_count == 0,
        (primary_post.await_count, fb_post.await_count),
    )

    c = client()
    fb_post = AsyncMock(return_value=ok)
    with patch.object(c._primary._client, "post", AsyncMock(return_value=bad)), \
         patch.object(c._get_fallback().client, "post", fb_post), patch("asyncio.sleep", AsyncMock()):
        text = asyncio.run(c.chat([{"role": "user", "content": "hi"}]))
    check("s19_text_still_falls_back", text == "a cat on a sofa" and fb_post.await_count >= 1, fb_post.await_count)


def test_s23_fallback_on_primary_timeout() -> None:
    """2026-11-12, 15:52 to 17:06: the primary timed out on each attempt and used
    the whole deadline, so the fallback never ran and the cooldown never started.
    Now the primary keeps a reserve of the deadline for the fallback, and 3
    primary failures in a row start the cooldown."""
    print("\n--- Section 23: the fallback answers when the primary times out ---")
    import json as _json
    import logging

    import httpx

    from app.llm import LLMClient
    from app.llm_types import LLMError
    from tests.doubles import vclock

    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    grab = Grab(level=logging.INFO)
    llm_log = logging.getLogger("app.llm")
    old_level, old_propagate = llm_log.level, llm_log.propagate
    llm_log.setLevel(logging.INFO)
    llm_log.propagate = False
    llm_log.addHandler(grab)
    try:
        vclock.run(_run_s23(LLMClient, LLMError, httpx, _json, records))
    finally:
        llm_log.removeHandler(grab)
        llm_log.setLevel(old_level)
        llm_log.propagate = old_propagate


async def _run_s23(LLMClient, LLMError, httpx, _json, records) -> None:
    k = _s23_kit(LLMClient, LLMError, httpx, _json)
    await _s23_chat_cases(LLMError, records, k)
    await _s23_stream_cases(LLMError, records, k)
    await _s23_cases_in_cooldown(LLMError, records, k)
    await _run_s23_primary_first(records, k.Endpoint, k.make, k.timed, k.msgs, k.ok_body, k.primary_body)


def _s23_kit(LLMClient, LLMError, httpx, _json):
    """Fake endpoints, a client with a given deadline, a timer, and the log lines of section 23."""
    from types import SimpleNamespace

    ok_body = {"choices": [{"message": {"content": "fallback answer"}}], "usage": {}}
    primary_body = {"choices": [{"message": {"content": "primary answer"}}], "usage": {}}

    def sse(text: str) -> bytes:
        frame = _json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})
        return f"data: {frame}\n\ndata: [DONE]\n\n".encode()

    class Endpoint:
        """A synthetic provider: "hang" never answers, "bad" gives HTTP 400, "ok" answers,
        "conn" refuses the connection, "conn_once" refuses it one time and then answers as "ok",
        "status" gives `status` and then answers as "ok", "slow_stream" sends the first part of the
        stream at once and the rest after `delay`, "cut_stream" sends the first part and then loses the
        connection, "role_then_hang" sends a role-only chunk and then nothing, "not_gzip" sends a body that
        is not the gzip data that its header names."""

        def __init__(self, mode: str, body: dict | None = None, delay: float = 0.0, stream_text: str = "",
                     status: int = 502) -> None:
            self.mode, self.body, self.delay, self.stream_text = mode, body, delay, stream_text
            self.status = status
            self.count = 0
            self.started: list[float] = []

        async def __call__(self, req: httpx.Request) -> httpx.Response:
            self.count += 1
            self.started.append(time.monotonic())
            if self.mode == "hang":
                # The client's own timeout ends the attempt.
                await asyncio.Event().wait()
            if self.mode == "bad":
                return httpx.Response(400, json={"error": {"message": "bad request"}})
            if self.mode == "conn" or (self.mode == "conn_once" and self.count == 1):
                raise httpx.ConnectError("refused", request=req)
            if self.mode == "role_then_hang":
                role = _json.dumps({"choices": [{"delta": {"role": "assistant", "content": ""}}]})

                async def stalled():
                    yield f"data: {role}\n\n".encode()
                    await asyncio.Event().wait()

                return httpx.Response(200, content=stalled())
            if self.mode == "status" and self.count == 1:
                return httpx.Response(self.status, json={"error": {"message": "busy"}})
            if self.mode == "not_gzip":
                async def junk():
                    yield b"not gzip data"

                return httpx.Response(200, headers={"content-encoding": "gzip"}, content=junk())
            if self.mode in ("slow_stream", "cut_stream"):
                head = _json.dumps({"choices": [{"delta": {"content": self.stream_text[:2]}}]})
                tail = sse(self.stream_text[2:])
                delay, cut = self.delay, self.mode == "cut_stream"

                async def body():
                    yield f"data: {head}\n\n".encode()
                    if cut:
                        raise httpx.ReadError("connection lost", request=req)
                    await asyncio.sleep(delay)
                    yield tail

                return httpx.Response(200, content=body())
            if self.delay:
                await asyncio.sleep(self.delay)
            if _json.loads(req.content).get("stream"):
                return httpx.Response(200, content=sse(self.stream_text))
            return httpx.Response(200, json=self.body)

    def make(primary: Endpoint, fallback: Endpoint | None, *, timeout: float, total: float,
             cooldown: float | None = 300.0, wait: float | None = None, fb_model: str = "fb-model"):
        # cooldown=None: the default of LLMClient. The cases 1 to 12 keep the cooldown.
        kwargs: dict = {}
        if fallback is not None:
            kwargs = {"fallback_base_url": "https://fallback.mock", "fallback_model": fb_model,
                      "fallback_api_key": "fk"}
            if cooldown is not None:
                kwargs["fallback_cooldown"] = cooldown
        if wait is not None:
            kwargs["primary_wait"] = wait
        c = _vision_seen(LLMClient(api_key="k", base_url="https://primary.mock", model="primary-model",
                                   timeout=timeout, total_timeout=total, **kwargs))
        c._primary._client = httpx.AsyncClient(base_url="https://primary.mock", transport=httpx.MockTransport(primary))
        if fallback is not None:
            c._get_fallback()._client = httpx.AsyncClient(
                base_url="https://fallback.mock", transport=httpx.MockTransport(fallback)
            )
        return c

    starts: list[float] = []

    async def timed(coro) -> tuple[object, float]:
        # The start is taken inside the event loop, just before the call runs.
        start = time.monotonic()
        starts.append(start)
        try:
            result: object = await coro
        except LLMError as exc:
            result = exc
        return result, time.monotonic() - start

    async def four_calls(fn, fallback) -> list[object]:
        # The fallback fails in the first 3 calls and works in the 4th: a failed
        # fallback call in cooldown ends the cooldown (case 9).
        out = []
        for i in range(4):
            if i == 3:
                fallback.mode, fallback.body, fallback.stream_text = "ok", ok_body, "fallback answer"
            out.append((await timed(fn()))[0])
        return out

    msgs = [{"role": "user", "content": "hi"}]
    used_line = "; fallback fb-model gets this request"
    cooldown_line = "in cooldown after 3 failures; fallback fb-model is used for 300s"

    return SimpleNamespace(Endpoint=Endpoint, make=make, timed=timed, four_calls=four_calls,
                           msgs=msgs, used_line=used_line, cooldown_line=cooldown_line, ok_body=ok_body,
                           primary_body=primary_body, starts=starts)


async def _s23_chat_cases(LLMError, records, k) -> None:
    """1 to 5: chat calls with a primary that hangs or fails, and with no fallback."""
    Endpoint, make, timed, four_calls, msgs, used_line, cooldown_line, ok_body, primary_body, starts = (
        k.Endpoint, k.make, k.timed, k.four_calls, k.msgs, k.used_line, k.cooldown_line, k.ok_body,
        k.primary_body, k.starts)

    # 1. Chat: the primary never answers (as on 11-12), the fallback answers in 0.1 s.
    # The attempt timeout (2.4 s) is equal to the budget (2.4 s), so one primary
    # attempt can use the whole budget, as 60 s + 28.8 s of 90 s in production.
    # (With a 0.3 s attempt timeout the fixed 1.2 s retry backoff in _post stops
    # the primary after 1 attempt, with or without the reserve, so such a case
    # cannot show the reserve.)
    records.clear()
    primary, fallback = Endpoint("hang"), Endpoint("ok", ok_body, delay=0.1)
    c = make(primary, fallback, timeout=2.4, total=2.4)
    result, took = await timed(c.chat(msgs))
    check("s23_chat_timeout_fallback_answers", result == "fallback answer", (result, took))
    check("s23_chat_timeout_within_deadline", took < 2.4 + 0.6, took)
    # The primary share is 1.2 s: the fallback starts after that, not at 2.4 s.
    fb_after = fallback.started[0] - starts[-1] if fallback.started else None
    check("s23_chat_timeout_fallback_starts_after_primary_share",
          primary.count == 1 and fb_after is not None and 0.6 <= fb_after < 1.8,
          (primary.count, fb_after))
    check("s23_chat_timeout_fallback_called_once", fallback.count == 1, fallback.count)
    check("s23_chat_timeout_warn_line", any(used_line in r for r in records), records)

    # 2. Chat: 3 calls with a failing primary (and fallback) start the cooldown;
    # the 4th call does not try the primary.
    records.clear()
    primary, fallback = Endpoint("bad"), Endpoint("bad")
    c = make(primary, fallback, timeout=0.3, total=0.9)
    results = await four_calls(lambda: c.chat(msgs), fallback)
    check("s23_chat_each_call_raises",
          all(isinstance(r, LLMError) for r in results[:3]) and results[3] == "fallback answer", results)
    check("s23_chat_fourth_call_skips_primary", primary.count == 3 and fallback.count == 4,
          (primary.count, fallback.count))
    check("s23_chat_cooldown_warn_once", sum(cooldown_line in r for r in records) == 1, records)

    # 3. After the cooldown (the clock of app.llm moves 400 s on), the primary is
    # tried again; its success resets the counter, so one new failure does not
    # start a new cooldown.
    records.clear()
    primary.mode, primary.body = "ok", primary_body
    await asyncio.sleep(400.0)
    text = await c.chat(msgs)
    check("s23_after_cooldown_primary_tried",
          text == "primary answer" and primary.count == 4 and fallback.count == 4,
          (text, primary.count, fallback.count))
    check("s23_primary_success_resets_counter", c._cooldowns["reply"]._failures == 0, c._cooldowns["reply"]._failures)
    check("s23_recovery_info_line", any("works again after" in r for r in records), records)
    primary.mode, fallback.mode = "bad", "bad"
    records.clear()
    await timed(c.chat(msgs))
    check("s23_one_failure_after_reset_no_cooldown",
          not any("in cooldown after" in r for r in records)
          and c._cooldowns["reply"]._until <= time.monotonic(),
          records)

    # 4. No fallback configured: the primary may use the whole deadline
    # (it answers at 1.8 s of a 2.4 s budget; with a reserve it would have 1.2 s).
    primary = Endpoint("ok", primary_body, delay=1.8)
    c = make(primary, None, timeout=2.4, total=2.4)
    result, took = await timed(c.chat(msgs))
    check("s23_no_fallback_primary_has_whole_deadline", result == "primary answer", (result, took))

    # 4b. A fallback is configured, but an image call cannot use it
    # (allow_fallback=False): the primary has the whole deadline.
    primary, fallback = Endpoint("ok", primary_body, delay=1.8), Endpoint("ok", ok_body)
    c = make(primary, fallback, timeout=2.4, total=2.4)
    result, took = await timed(c.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AAAA"))
    check("s23_image_call_primary_has_whole_deadline",
          result == "primary answer" and fallback.count == 0, (result, took, fallback.count))

    # 5. The fallback also times out: one LLMError within the deadline.
    primary, fallback = Endpoint("hang"), Endpoint("hang")
    c = make(primary, fallback, timeout=0.3, total=0.9)
    result, took = await timed(c.chat(msgs))
    check("s23_both_time_out_one_error", isinstance(result, LLMError) and fallback.count >= 1,
          (result, fallback.count))
    check("s23_both_time_out_within_deadline", took < 0.9 + 0.6, took)


async def _s23_stream_cases(LLMError, records, k) -> None:
    """6 to 8: stream calls with a primary that hangs or fails."""
    Endpoint, make, timed, four_calls, msgs, used_line, cooldown_line, ok_body, primary_body, starts = (
        k.Endpoint, k.make, k.timed, k.four_calls, k.msgs, k.used_line, k.cooldown_line, k.ok_body,
        k.primary_body, k.starts)

    # 6. Stream: the primary hangs, the fallback answers within the deadline.
    # Budget 2.4 s, attempt timeout 0.8 s: the primary share is 1.44 s, and the
    # fallback has 0.96 s for an answer in 0.1 s.
    records.clear()
    primary, fallback = Endpoint("hang"), Endpoint("ok", delay=0.1, stream_text="fallback stream")
    c = make(primary, fallback, timeout=0.8, total=2.4)
    result, took = await timed(c.stream(msgs, thinking=False))
    check("s23_stream_timeout_fallback_answers", result == "fallback stream", (result, took))
    check("s23_stream_timeout_within_deadline", took < 2.4 + 0.6, took)
    check("s23_stream_timeout_warn_line", any(used_line in r for r in records), records)

    # 7. Stream: 3 failing calls start the cooldown; the 4th does not try the primary.
    records.clear()
    primary, fallback = Endpoint("bad"), Endpoint("bad")
    c = make(primary, fallback, timeout=0.3, total=0.9)
    results = await four_calls(lambda: c.stream(msgs, thinking=False), fallback)
    check("s23_stream_each_call_raises",
          all(isinstance(r, LLMError) for r in results[:3]) and results[3] == "fallback answer", results)
    check("s23_stream_fourth_call_skips_primary", primary.count == 3 and fallback.count == 4,
          (primary.count, fallback.count))
    check("s23_stream_cooldown_warn_once", sum(cooldown_line in r for r in records) == 1, records)

    # 8. Stream: the fallback also hangs: one LLMError within the deadline.
    primary, fallback = Endpoint("hang"), Endpoint("hang")
    c = make(primary, fallback, timeout=0.3, total=0.9)
    result, took = await timed(c.stream(msgs, thinking=False))
    check("s23_stream_both_hang_one_error", isinstance(result, LLMError), result)
    check("s23_stream_both_hang_within_deadline", took < 0.9 + 0.6, took)


async def _s23_cases_in_cooldown(LLMError, records, k) -> None:
    """9 to 12: calls while the primary is in cooldown."""
    Endpoint, make, timed, four_calls, msgs, used_line, cooldown_line, ok_body, primary_body, starts = (
        k.Endpoint, k.make, k.timed, k.four_calls, k.msgs, k.used_line, k.cooldown_line, k.ok_body,
        k.primary_body, k.starts)

    # 9. The primary is in cooldown and the fallback does not work (HTTP 400, or
    # no answer): the cooldown ends, and the primary answers in the same request.
    # A hanging fallback stream can use the whole deadline; then the next
    # request goes to the primary.
    ended_line = "failed in cooldown"

    def in_cooldown(primary: Endpoint, fallback: Endpoint):
        c = make(primary, fallback, timeout=0.3, total=0.9)
        c._cooldowns["reply"]._failures = 5
        c._cooldowns["reply"]._until = time.monotonic() + 100.0
        return c

    for fb_mode in ("bad", "hang"):
        for path in ("chat", "stream"):
            records.clear()
            primary = Endpoint("ok", primary_body, stream_text="primary answer")
            fallback = Endpoint(fb_mode)
            c = in_cooldown(primary, fallback)
            call = c.chat(msgs) if path == "chat" else c.stream(msgs, thinking=False)
            result, took = await timed(call)
            # "hang" + "chat" answers in the same request only because the 1.2 s backoff check
            # in _post stops the 0.3 s fallback attempt early. With the production ratio
            # (30 s of 90 s) a hanging fallback in cooldown uses the whole deadline.
            if isinstance(result, LLMError) and fb_mode == "hang" and path == "stream":
                result, took = await timed(c.stream(msgs, thinking=False))
            check(f"s23_{path}_cooldown_fallback_{fb_mode}_primary_answers",
                  result == "primary answer" and fallback.count == 1 and primary.count == 1,
                  (result, took, primary.count, fallback.count))
            check(f"s23_{path}_cooldown_fallback_{fb_mode}_cooldown_ended",
                  c._cooldowns["reply"]._until == 0.0 and any(ended_line in r for r in records),
                  (c._cooldowns["reply"]._until, records))

    # 10. Both fail in cooldown: one LLMError, the primary is tried one time, and
    # its failure does not start a new cooldown (no loop, no new cooldown).
    for path in ("chat", "stream"):
        primary, fallback = Endpoint("bad"), Endpoint("bad")
        c = in_cooldown(primary, fallback)
        call = c.chat(msgs) if path == "chat" else c.stream(msgs, thinking=False)
        result, _took = await timed(call)
        check(f"s23_{path}_cooldown_both_fail_one_primary_try",
              isinstance(result, LLMError) and primary.count == 1 and fallback.count == 1
              and c._cooldowns["reply"]._until == 0.0,
              (result, primary.count, fallback.count, c._cooldowns["reply"]._until))

    # 11. The primary is in cooldown and the fallback works: no primary call.
    for path in ("chat", "stream"):
        primary = Endpoint("ok", primary_body, stream_text="primary answer")
        fallback = Endpoint("ok", ok_body, stream_text="fallback answer")
        c = in_cooldown(primary, fallback)
        call = c.chat(msgs) if path == "chat" else c.stream(msgs, thinking=False)
        result, _took = await timed(call)
        check(f"s23_{path}_cooldown_fallback_works_no_primary_call",
              result == "fallback answer" and primary.count == 0 and c._cooldowns["reply"]._until > 0.0,
              (result, primary.count))

    # 12. An image call (allow_fallback=False) in cooldown does not use the fallback.
    primary, fallback = Endpoint("ok", primary_body), Endpoint("bad")
    c = in_cooldown(primary, fallback)
    result, _took = await timed(c.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AAAA"))
    check("s23_image_call_in_cooldown_no_fallback",
          result == "primary answer" and fallback.count == 0 and c._cooldowns["reply"]._until > 0.0,
          (result, fallback.count))


async def _run_s23_primary_first(records, Endpoint, make, timed, msgs, ok_body, primary_body) -> None:
    """2026-11-13: the fallback is used only after the primary failed for that request.
    Each request tries the primary first (LLM_FALLBACK_COOLDOWN=0 is the default). A stream from the
    primary has LLM_PRIMARY_WAIT to give its first text; a non-stream call keeps one full attempt
    (LLM_TIMEOUT), because its headers come with the whole answer. A timeout is not tried again at the
    primary; a fast transport error gets one quick retry. The fallback answers after 0.1 s on the virtual clock."""
    from app.llm import PrimaryUnavailable, answer_route

    # The virtual clock skips timer waits, but actual processing still takes time.
    wait, fb_time, margin = 0.6, 0.1, 1.0
    gets_line = "; fallback fb-model gets this request"

    async def calls(fn, n: int) -> list[tuple[object, float]]:
        return [await timed(fn()) for _ in range(n)]

    async def routed(coro):
        with answer_route() as route:
            result = await coro
        return result, route

    for path in ("chat", "stream"):
        def call(c, path=path):
            return c.chat(msgs) if path == "chat" else c.stream(msgs, thinking=False)

        # chat: the attempt timeout (1.0 s) ends a primary that does not answer, not the wait (0.6 s).
        # stream: the wait (0.6 s) ends it. Budget 4.0 s, so the primary share (2.4 s or 2.0 s) is longer.
        timeout, first = (1.0, 1.0) if path == "chat" else (2.4, wait)

        # 13. The default cooldown (0): 5 requests in a row with a primary that does not answer.
        # Each request calls the primary one time, then the fallback; none skips the primary.
        records.clear()
        primary = Endpoint("hang")
        fallback = Endpoint("ok", ok_body, delay=fb_time, stream_text="fallback answer")
        c = make(primary, fallback, timeout=timeout, total=4.0, cooldown=None, wait=wait)
        got = await calls(lambda c=c: call(c), 5)
        results, took = [r for r, _ in got], [t for _, t in got]
        check(f"s23_{path}_default_each_request_tries_the_primary",
              results == ["fallback answer"] * 5 and primary.count == 5 and fallback.count == 5,
              (results, primary.count, fallback.count))
        check(f"s23_{path}_default_limit_then_fallback",
              all(first - 0.05 <= t < first + fb_time + margin for t in took), took)
        gets = [r for r in records if gets_line in r]
        check(f"s23_{path}_default_one_line_per_request",
              len(gets) == 5 and all("Primary failed error=TimeoutError after=" in r for r in gets), records)
        status = c.provider_status()
        check(f"s23_{path}_default_no_cooldown",
              c._cooldowns["reply"]._until == 0.0 and not status["primary_in_cooldown"]
              and status["active_model"] == "primary-model" and not any("in cooldown" in r for r in records),
              (c._cooldowns["reply"]._until, status, records))
        (result, route) = await routed(call(c))
        check(f"s23_{path}_route_names_the_fallback",
              result == "fallback answer" and (route.model, route.fallback) == ("fb-model", True), route)
        # The primary works again: the next request gets its answer, and the route and the line tell it.
        primary.mode, primary.body, primary.stream_text = "ok", primary_body, "primary answer"
        (result, route) = await routed(call(c))
        check(f"s23_{path}_default_primary_answers_again",
              result == "primary answer" and fallback.count == 6 and (route.model, route.fallback) == ("primary-model", False)
              and any("works again after 6 failures" in r for r in records), (result, route, records))

        # 13b. The same model name at the fallback: the route tells the provider, not the name.
        primary = Endpoint("conn")
        fallback = Endpoint("ok", ok_body, stream_text="fallback answer")
        c = make(primary, fallback, timeout=timeout, total=4.0, cooldown=None, wait=wait, fb_model="primary-model")
        (result, route) = await routed(call(c))
        check(f"s23_{path}_route_same_name_fallback",
              result == "fallback answer" and (route.model, route.fallback) == ("primary-model", True), route)

        # 14. A transport error that comes at once: one quick retry at the primary (a kept connection
        # that the proxy closed), no backoff; a second one sends the request to the fallback.
        primary = Endpoint("conn_once", primary_body, stream_text="primary answer")
        fallback = Endpoint("ok", ok_body, stream_text="fallback answer")
        c = make(primary, fallback, timeout=timeout, total=4.0, cooldown=None, wait=wait)
        result, t = await timed(call(c))
        check(f"s23_{path}_transport_error_quick_retry_primary_answers",
              result == "primary answer" and primary.count == 2 and fallback.count == 0 and t < margin,
              (result, primary.count, fallback.count, t))
        primary = Endpoint("conn")
        fallback = Endpoint("ok", ok_body, delay=fb_time, stream_text="fallback answer")
        c = make(primary, fallback, timeout=timeout, total=4.0, cooldown=None, wait=wait)
        result, t = await timed(call(c))
        check(f"s23_{path}_transport_error_two_primary_attempts",
              result == "fallback answer" and primary.count == 2 and t < fb_time + margin,
              (result, primary.count, t))

        # 15. HTTP 500 and 502 from the primary: the retry at the primary stays (429, 503 and 504: see s27).
        for status_code in (500, 502):
            primary = Endpoint("status", primary_body, stream_text="primary answer", status=status_code)
            fallback = Endpoint("ok", ok_body, stream_text="fallback answer")
            c = make(primary, fallback, timeout=timeout, total=4.0, cooldown=None, wait=wait)
            result, _t = await timed(call(c))
            check(f"s23_{path}_http_{status_code}_retried_at_the_primary",
                  result == "primary answer" and primary.count == 2 and fallback.count == 0,
                  (result, primary.count, fallback.count))

        # 16. The primary answers at 1.2 s, after the wait (0.6 s), inside the attempt timeout (2.4 s).
        # chat: the primary keeps the call (its headers come with the whole answer), and no failure is
        # counted. stream: the first text came after the wait, so the fallback answers.
        primary = Endpoint("ok", primary_body, delay=1.2, stream_text="primary answer")
        fallback = Endpoint("ok", ok_body, delay=fb_time, stream_text="fallback answer")
        c = make(primary, fallback, timeout=2.4, total=4.0, cooldown=None, wait=wait)
        result, t = await timed(call(c))
        if path == "chat":
            check("s23_chat_slow_primary_keeps_the_call",
                  result == "primary answer" and fallback.count == 0 and c._cooldowns["reply"]._failures == 0 and t >= 1.2,
                  (result, fallback.count, c._cooldowns["reply"]._failures, t))
        else:
            check("s23_stream_late_primary_fallback_answers",
                  result == "fallback answer" and primary.count == 1 and t < wait + fb_time + margin,
                  (result, primary.count, t))
        primary = Endpoint("ok", primary_body, delay=1.2, stream_text="primary answer")
        c = make(primary, None, timeout=2.4, total=4.0, wait=wait)
        result, t = await timed(call(c))
        check(f"s23_{path}_late_primary_no_fallback_answers", result == "primary answer" and t >= 1.2,
              (result, t))

    # 17. Stream: the first text comes at once, the rest after 1.0 s (after the wait). The wait does
    # not cut a stream that started.
    primary = Endpoint("slow_stream", delay=1.0, stream_text="primary answer")
    fallback = Endpoint("ok", ok_body, stream_text="fallback answer")
    c = make(primary, fallback, timeout=2.4, total=4.0, cooldown=None, wait=wait)
    shown: list[str] = []

    async def show(text: str) -> None:
        shown.append(text)

    result, t = await timed(c.stream(msgs, thinking=False, on_text=show))
    check("s23_stream_started_not_cut_by_the_wait",
          result == "primary answer" and fallback.count == 0 and t >= 1.0 and shown[:1] == ["pr"],
          (result, fallback.count, t, shown))

    # 17b. Stream: a role-only chunk at once, then nothing. It is not text, so the wait ends the stream.
    primary = Endpoint("role_then_hang")
    fallback = Endpoint("ok", ok_body, delay=fb_time, stream_text="fallback answer")
    c = make(primary, fallback, timeout=2.4, total=4.0, cooldown=None, wait=wait)
    result, t = await timed(c.stream(msgs, thinking=False))
    check("s23_stream_role_chunk_does_not_end_the_wait",
          result == "fallback answer" and t < wait + fb_time + margin, (result, t))

    # 18. An image description (the fallback cannot do it). The short wait comes only after a primary
    # failure with no answer, only with a fallback configured, and not 400 s later; a failure in it
    # raises PrimaryUnavailable (the caller keeps no empty caption).
    image = dict(system="s", prompt="p", data_url="data:image/png;base64,AAAA")
    short_line = "Image description gets a short wait wait=0.6s reason=primary_unreachable"
    for when in ("healthy", "after_http_400", "no_fallback", "long_ago", "unreachable"):
        records.clear()
        first_mode = "bad" if when == "after_http_400" else "conn"
        primary = Endpoint(first_mode)
        fallback = None if when == "no_fallback" else Endpoint("ok", ok_body)
        c = make(primary, fallback, timeout=2.4, total=4.0, cooldown=None, wait=wait)
        if when != "healthy":
            # One text call that fails: HTTP 400 (the primary answered) or refused twice (no answer).
            await timed(c.chat(msgs))
        if when == "long_ago":
            await asyncio.sleep(400.0)
        primary.mode, primary.body, primary.delay = ("hang" if when == "unreachable" else "ok"), primary_body, 1.0
        fb_before = fallback.count if fallback is not None else 0
        result, t = await timed(c.describe_image(**image))
        fb_used = (fallback.count if fallback is not None else 0) - fb_before
        short = any(short_line in r for r in records)
        if when == "unreachable":
            check("s23_image_unreachable_short_wait",
                  isinstance(result, PrimaryUnavailable) and t < wait + margin and fb_used == 0 and short,
                  (result, t, records))
        else:
            check(f"s23_image_{when}_whole_deadline",
                  result == "primary answer" and t >= 1.0 and not short and fb_used == 0,
                  (result, t, records))


def test_s23_time_for_the_next_model() -> None:
    """A reply has a second model but no usable fallback. Count attempts and observe who answers."""
    import httpx

    from app.llm import LLMClient, direct_reply
    from app.llm_types import LLMError, UsePlan
    from tests.doubles import vclock

    messages = [{"role": "user", "content": "Hello"}]

    class Writer:
        model = "writer"

        def __init__(self, *, delay=0, fail_once=False):
            self.delay, self.fail_once, self.count = delay, fail_once, 0

        async def answer_with_tools(self, messages, tools, *, limit, **kwargs):
            self.count += 1
            if self.fail_once and self.count == 1:
                raise LLMError("No answer")
            if self.delay > limit:
                raise LLMError("Not enough time for the answer")
            await asyncio.sleep(self.delay)
            return "writer answer", [], {}

    def make(handler, *, backup=False):
        more = dict(fallback_base_url="https://unused.invalid", fallback_model="backup", fallback_api_key="fk") if backup else {}
        client = LLMClient(api_key="k", base_url="https://p.mock", model="primary", timeout=12, total_timeout=16,
                           primary_wait=3, **more)
        client._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(handler))
        return client

    async def exercise(mode, stream=False):
        calls = []

        async def primary(req):
            calls.append("primary")
            if mode == "timeout":
                raise httpx.ReadTimeout("No answer", request=req)
            if mode == "connect":
                # Only a connection timeout shorter than the connection delay stops this request.
                connect = req.extensions["timeout"]["connect"]
                await asyncio.sleep(min(connect, 5))
                if connect < 5:
                    raise httpx.ConnectTimeout("No connection", request=req)
            elif mode == "slow":
                assert req.extensions["timeout"]["read"] > client._primary_wait
                await asyncio.sleep(5)
            else:
                return httpx.Response(mode, json={"error": {"message": "busy"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}}]})

        client = make(primary, backup=mode == 400)
        writer = Writer(delay=10 if mode == 400 else 0)
        client.set_plans({"reply": UsePlan(second=(writer,), fallback=False)})
        try:
            with direct_reply():
                if stream:
                    answer = await client.stream(messages, thinking=False)
                else:
                    answer = await client.chat(messages, thinking=False)
        except LLMError:
            answer = "no answer"
        finally:
            await client.aclose()
        return answer, len(calls), writer.count

    async def child_failure():
        def primary(req):
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}}]})

        client = make(primary)
        writer = Writer(fail_once=True)
        client.set_plans({"reply": UsePlan(first=(writer,))})
        try:
            with direct_reply():
                child = await asyncio.create_task(client.chat(messages))
                with direct_reply():
                    nested = await client.chat(messages)
                parent = await client.chat(messages)
            with direct_reply():
                fresh = await client.chat(messages)
        finally:
            await client.aclose()
        return child, nested, parent, fresh, writer.count

    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        expected = ("writer answer", 1, 1)
        for path in ("chat", "stream"):
            for mode in ("timeout", 429, 503, 504):
                got = vclock.run(exercise(mode, stream=path == "stream"))
                check(f"s23_{path}_next_after_{mode}", got == expected, got, raise_on_fail=False)
        answers = [vclock.run(exercise(mode)) for mode in ("connect", "slow")]
        check("s23_connect_wait_keeps_slow_answer", answers == [expected, ("primary answer", 1, 0)], answers, raise_on_fail=False)
        got = vclock.run(exercise(400))
        check("s23_no_reserve_for_excluded_fallback", got == expected, got, raise_on_fail=False)
        scope = vclock.run(child_failure())
        check("s23_child_failure_stays_in_one_reply",
              scope == ("primary answer", "writer answer", "primary answer", "writer answer", 3), scope, raise_on_fail=False)


def test_s23_primary_recovers_after_the_second_model_fails() -> None:
    """Try the primary once more only if the caller still needs an answer and the first failure can pass."""
    import json

    import httpx

    from app.llm import LLMClient, answer_route, direct_reply
    from app.llm_types import LLMError, UsePlan
    from tests.doubles import vclock

    messages = [{"role": "user", "content": "Hello"}]
    tool = {"type": "function", "function": {"name": "look", "parameters": {"type": "object"}}}

    primary_times = []

    async def exercise(path, mode):
        visits, limits, rows, shown = [], [], [], []
        primary_times.clear()

        def primary(req):
            if mode == "key" and req.headers["authorization"] == "Bearer group":
                visits.append("group")
                return httpx.Response(401, json={"error": {}})
            visits.append("primary")
            primary_times.append(time.monotonic())
            if len(primary_times) == 1:
                if mode == "event":
                    return httpx.Response(200, content=b'data: {"error":{"code":"server_busy"}}\n\n')
                if mode in ("wait", "too_late"):
                    wait = "5" if mode == "wait" else "16"
                    return httpx.Response(429, headers={"Retry-After": wait}, json={"error": {}})
                if mode == "timeout":
                    raise httpx.ReadTimeout("No answer", request=req)
                if mode == "empty_account":
                    return httpx.Response(429, json={"error": {"code": "credit_balance_exhausted"}})
                return httpx.Response(400 if mode == "bad" else 429 if mode == "busy" else 503, json={"error": {}})
            if mode == "still_down":
                return httpx.Response(500, json={"error": {}})
            if path == "stream":
                frame = json.dumps({"choices": [{"delta": {"content": "Recovered"}, "finish_reason": "stop"}]})
                return httpx.Response(200, content=f"data: {frame}\n\ndata: [DONE]\n\n".encode())
            if path == "tools":
                assert json.loads(req.content)["tools"] == [tool]
            return httpx.Response(200, json={"choices": [{"message": {"content": "Recovered"}, "finish_reason": "stop"}]})

        class Writer:
            def __init__(self, name):
                self.model = name

            async def answer_with_tools(self, messages, tools, *, limit, on_text, **kwargs):
                visits.append(self.model)
                limits.append(limit)
                if self.model == "B":
                    return "B answered", [], {}
                if mode in ("wait", "too_late"):
                    await asyncio.sleep(0.2)
                if mode == "pair":
                    await asyncio.sleep(limit)
                if mode == "late":
                    await asyncio.sleep(limit - 0.5)
                if mode == "visible":
                    await on_text("Already visible")
                raise LLMError("No answer from writer")

        async def show(text):
            shown.append(text)
            return True

        client = LLMClient(api_key="k", base_url="https://p.mock", model="primary", timeout=16, total_timeout=16,
                           api_keys={"reply": "group"} if mode == "key" else None,
                           fallback_base_url="https://unused.invalid", fallback_api_key="fk", fallback_model="unused")
        client._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(primary))
        writers = (Writer("A"), Writer("B")) if mode == "pair" else (Writer("A"),)
        client.set_plans({"world" if path == "world" else "reply": UsePlan(second=writers, fallback=False)})
        client.set_recorder(rows.append)
        try:
            with direct_reply(), answer_route() as route:
                if path == "stream":
                    answer = await client.stream(messages, thinking=False, on_text=show)
                elif path == "tools":
                    answer, _ = await client.chat_with_tools(messages, [tool])
                else:
                    answer = await client.chat(messages, kind=path)
        except LLMError:
            answer = "no answer"
        finally:
            await client.aclose()
        return (answer, visits, route.model, rows[-1]["retry_reason"], client.provider_status()["primary_in_cooldown"]), limits, shown

    with patch("logging.Logger.warning") as warning, patch("logging.Logger.info"):
        for path, mode in (("chat", "busy"), ("stream", "timeout"), ("tools", "unavailable"), ("world", "unavailable")):
            warning.reset_mock()
            got, _, _ = vclock.run(exercise(path, mode))
            expected = ("Recovered", ["primary", "A", "primary"], "primary", "second_failed_retry_primary", False)
            check(f"s23_{path}_primary_recovers", got == expected, got, raise_on_fail=False)
            if path == "chat":
                lines = [call.args[0] % call.args[1:] for call in warning.call_args_list]
                check("s23_excluded_fallback_is_not_the_next_action",
                      any("action=next_model" in line for line in lines) and any("then=primary" in line for line in lines),
                      lines, raise_on_fail=False)
        for mode in ("bad", "empty_account", "late", "visible", "still_down"):
            got, _, shown = vclock.run(exercise("stream" if mode == "visible" else "chat", mode))
            expected = ["primary", "A", "primary"] if mode == "still_down" else ["primary", "A"]
            check(f"s23_recovery_limit_{mode}", got[:2] == ("no answer", expected)
                  and shown == (["Already visible"] if mode == "visible" else []), (got, shown), raise_on_fail=False)
        warning.reset_mock()
        got, limits, _ = vclock.run(exercise("chat", "pair"))
        lines = [call.args[0] % call.args[1:] for call in warning.call_args_list]
        check("s23_next_writer_has_time", got[:2] == ("B answered", ["primary", "A", "B"]) and len(limits) == 2
              and all(7 < limit <= 8 for limit in limits) and any("then=next_model" in line for line in lines),
              (got, limits, lines), raise_on_fail=False)

        got, _, _ = vclock.run(exercise("stream", "event"))
        check("s23_recover_stream_error_event", got[:2] == ("Recovered", ["primary", "A", "primary"]),
              got, raise_on_fail=False)
        for path in ("chat", "stream"):
            got, _, _ = vclock.run(exercise(path, "wait"))
            delay = primary_times[-1] - primary_times[0]
            check(f"s23_{path}_recover_after_wait", got[:2] == ("Recovered", ["primary", "A", "primary"])
                  and 5 <= delay < 5.2, (got, delay), raise_on_fail=False)
            got, _, _ = vclock.run(exercise(path, "too_late"))
            check(f"s23_{path}_skip_late_retry", got[:2] == ("no answer", ["primary", "A"]), got, raise_on_fail=False)
            got, _, _ = vclock.run(exercise(path, "key"))
            check(f"s23_{path}_recover_with_main_key",
                  got[:2] == ("Recovered", ["group", "primary", "A", "group", "primary"]), got, raise_on_fail=False)


def test_s20_follow_up_loop() -> None:
    """The poll loop for a second thought in a private chat. One failed poll is
    logged and the next poll still runs; the loop ends when the stop event is set."""
    print("\n--- Section 20: the follow-up poll loop ---")
    import asyncio
    import logging

    try:
        from app import main as app_main
    except ImportError:
        print("    [SKIP] s20 follow-up poll loop skipped: aiogram not installed in host environment")
        return

    class Worker:
        def __init__(self):
            self.polls = 0
            self.stop = None

        async def tick(self):
            self.polls += 1
            if self.polls == 1:
                raise RuntimeError("synthetic poll problem")
            if self.polls == 3:
                self.stop.set()
            return 0

    records: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    keep = Keep()
    app_main.log.addHandler(keep)
    real_poll = app_main.FOLLOW_UP_POLL_SECONDS
    app_main.FOLLOW_UP_POLL_SECONDS = 0.01
    worker = Worker()
    try:
        async def scenario():
            worker.stop = asyncio.Event()
            await asyncio.wait_for(app_main._follow_up_loop(worker, worker.stop), timeout=5)

        asyncio.run(scenario())
        check("s20_loop_goes_on_after_a_poll_error", worker.polls == 3, worker.polls)
        check("s20_poll_error_is_logged", any("Follow-up poll" in r and "RuntimeError" in r for r in records), records)
        # The text of an unknown exception can echo chat text, so the line has only its type.
        check("s20_poll_line_has_no_exception_text", not any("synthetic poll problem" in r for r in records), records)
    finally:
        app_main.FOLLOW_UP_POLL_SECONDS = real_poll
        app_main.log.removeHandler(keep)


def test_s21_log_levels_and_debug_log() -> None:
    """2026-11-11: one set of log levels (ERROR, WARN, INFO, DEBUG, NONE) and a debug log
    with topics, because 3 of 4 bubbles were not sent and no line told why."""
    print("\n--- Section 21: log levels and the debug log (11-11) ---")
    import asyncio
    import logging
    import os
    import tempfile
    import time
    from pathlib import Path
    from types import SimpleNamespace

    import app.main as app_main
    from app import tools, trace
    from app.llm_types import ToolCall

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)

    def lines(folder, name="debug.log"):
        path = Path(folder) / name
        for handler in logging.getLogger("nami.trace").handlers + root.handlers:
            handler.flush()
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    try:
        check("s21_topics_from_text", trace.parse_topics("reply, Sticker,unknown") == frozenset({"reply", "sticker"}))
        check("s21_all_is_each_topic", trace.parse_topics("all") == frozenset(trace.TOPICS))
        check("s21_bad_topic_values_are_no_topics", [trace.parse_topics(v) for v in (None, 7, "", ["x"], [None])] == [frozenset()] * 5)
        with tempfile.TemporaryDirectory() as folder:
            # Only the topics that are on write a line, and the line stays out of the other logs.
            app_main.setup_logging("info", log_dir=folder)
            on = trace.configure("reply,sticker", folder, with_text=False)
            trace.trace("reply", "gates passed", chat=-100123, bubble_cap=1)
            trace.trace("tools", "call", name="web_search")
            got = lines(folder)
            check("s21_topic_that_is_on_writes", on == frozenset({"reply", "sticker"}) and len(got) == 1
                  and got[0].endswith("[reply] gates passed chat=-100123 bubble_cap=1"), str(got))
            check("s21_debug_lines_stay_out_of_app_log", not any("gates passed" in line for line in lines(folder, "app.log")), str(lines(folder, "app.log")))
            check("s21_tracing_tells_the_topics", trace.tracing("reply") and not trace.tracing("tools"))
            # With DEBUG_TEXT=false a line has the length of a text, not the text.
            check("s21_text_is_hidden_with_debug_text_false", str(trace.text("a secret line")) == "<13 chars>" and str(trace.text(["x"])) == "<list>")
            trace.trace("reply", "model answered", answer=trace.text("the words of a member"))
            check("s21_line_has_the_length_not_the_text", "the words of a member" not in lines(folder)[-1] and "answer=<21 chars>" in lines(folder)[-1], lines(folder)[-1])
            trace.configure("reply", folder, with_text=True)
            trace.trace("reply", "model answered", answer=trace.text("the words of a member"))
            check("s21_text_with_debug_text", lines(folder)[-1].endswith("answer=the words of a member"), lines(folder)[-1])
            # A text is cut one time, and the line tells how much was cut.
            trace.trace("reply", "model answered", answer=trace.text("字" * 1000))
            check("s21_text_is_cut_one_time", lines(folder)[-1].endswith("字" * 10 + "…(+600)"), lines(folder)[-1][-30:])
            trace.trace("reply", "parsed", text=trace.text(["one bubble", "two bubbles"]))
            check("s21_list_of_texts_is_shown", '["one bubble", "two bubbles"]' in lines(folder)[-1], lines(folder)[-1])
            long = trace.clip("字" * 1000)
            check("s21_long_value_is_cut", long.startswith("字" * trace.VALUE_CHARS + "…") and long.endswith("(+600)") and trace.clip("a\nb  c") == "a b c", long[-12:])

            class Bad:
                def __str__(self):
                    raise RuntimeError("no text")

            before = len(lines(folder))
            trace.trace("reply", "a value that cannot be shown", value=Bad())
            check("s21_trace_never_raises", len(lines(folder)) == before)
            # A tool call: the arguments are text of the model, so DEBUG_TEXT=false hides them.
            trace.configure("tools", folder, with_text=False)

            async def with_tools(messages, offered, **kwargs):
                return "好", []

            steps = [("", [ToolCall("c1", "search_chat", {"query": "a private question"})]), ("好", [])]

            async def scripted(messages, offered, **kwargs):
                return steps.pop(0)

            settings = SimpleNamespace(tools_enabled=True, searxng_base_url="")
            asyncio.run(tools.answer_with_tools(
                SimpleNamespace(chat_with_tools=scripted, chat=with_tools), [{"role": "user", "content": "x"}],
                tools.tool_specs(settings), settings, -100123,
            ))
            call = [line for line in lines(folder) if "[tools] call" in line]
            check("s21_tool_call_is_traced_without_text", len(call) == 1 and "name=search_chat" in call[0]
                  and "a private question" not in call[0] and "arguments=<" in call[0], str(call))
            # The older files of the debug log go after KEEP_DAYS; the file in use and other logs stay.
            now = time.time()
            for name, age in (("debug.log.1", 8), ("debug.log.2", 6), ("app.log.1", 30)):
                path = Path(folder) / name
                path.write_text("x", encoding="utf-8")
                os.utime(path, (now - age * 86400, now - age * 86400))
            removed = trace.purge_old(folder, now=now)
            left = sorted(p.name for p in Path(folder).iterdir())
            check("s21_old_debug_files_are_deleted", removed == 1 and "debug.log.1" not in left
                  and {"debug.log", "debug.log.2", "app.log.1"} <= set(left), str(left))
            # 2026-11-11: a DEBUG line shows the text by default.
            from app.config import Settings

            check("s21_debug_text_is_on_by_default", Settings.load().debug_text is True)
            app_main.configure_debug_log(SimpleNamespace(log_level="INFO", debug_topics=("reply",), debug_text=True, log_dir=folder))
            trace.trace("reply", "model answered", answer=trace.text("shown by default"))
            check("s21_settings_give_the_text_to_the_log", lines(folder)[-1].endswith("answer=shown by default"), lines(folder)[-1])
            # LOG_LEVEL and DEBUG_TOPICS together.
            def topics_for(level, topics=()):
                return app_main.configure_debug_log(
                    SimpleNamespace(log_level=level, debug_topics=topics, debug_text=False, log_dir=folder)
                )

            check("s21_level_debug_turns_each_topic_on", topics_for("DEBUG") == frozenset(trace.TOPICS)
                  and topics_for("DEBUG", ("sticker",)) == frozenset(trace.TOPICS))
            check("s21_level_info_uses_the_topic_list", topics_for("INFO", ("sticker",)) == frozenset({"sticker"}))
            check("s21_level_info_with_no_topic_is_off", topics_for("INFO") == frozenset())
            check("s21_level_none_turns_the_debug_log_off", topics_for("NONE", ("reply",)) == frozenset())
            # With no log folder the lines go to stdout, which has no limit of days: no chat text there.
            trace.configure("reply", None, with_text=True)
            check("s21_stdout_gets_no_chat_text", str(trace.text("the words of a member")) == "<21 chars>")
            # The two settings can be changed in env_override.json, as LOG_LEVEL.
            from app.config import ALLOWED_CONFIG_KEYS

            check("s21_debug_settings_can_be_overridden", {"DEBUG_TOPICS", "DEBUG_TEXT"} <= ALLOWED_CONFIG_KEYS)
            trace.configure(())
            trace.trace("reply", "after off")
            check("s21_off_writes_nothing", not any("after off" in line for line in lines(folder)))

        # The five level names.
        app_main.setup_logging("warn")
        check("s21_warn_is_a_level", root.level == logging.WARNING)
        app_main.setup_logging("error")
        check("s21_error_is_a_level", root.level == logging.ERROR)
        with tempfile.TemporaryDirectory() as folder:
            app_main.setup_logging("error", log_dir=folder)
            logging.getLogger("levels_test").info("an info line")
            logging.getLogger("levels_test").error("a line of the highest level")
            app_log = "\n".join(lines(folder, "app.log"))
            check("s21_level_error_keeps_info_out_of_app_log", "an info line" not in app_log and "a line of the highest level" in app_log, app_log)
            app_main.setup_logging("none", log_dir=folder)
            size = (Path(folder) / "app.log").stat().st_size
            logging.getLogger("levels_test").critical("a line with the level none")
            check("s21_level_none_writes_no_line", (Path(folder) / "app.log").stat().st_size == size
                  and not root.isEnabledFor(logging.CRITICAL))
    finally:
        trace.configure(())
        for handler in list(root.handlers):
            handler.close()
        root.handlers[:] = old_handlers
        root.setLevel(old_level)




def _s21b_clock(trace_module: object, clock: list[float]):
    """Patch the clock of app/trace.py: `time.time()` there gives `clock[0]`."""
    fake = SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    return patch.object(trace_module, "time", fake)


def _s21b_line(trace_module, at: float) -> None:
    """One debug line, written at `at`, through the handlers of the debug log."""
    import logging

    trace_module._log.handle(logging.makeLogRecord(
        {"name": "nami.trace", "msg": f"[reply] line at={at:.0f}", "levelno": logging.DEBUG,
         "levelname": "DEBUG", "created": at}
    ))


def _s21b_times(folder: str) -> dict[str, list[float]]:
    """The write time of each line in each file of the debug log (the files that hold lines)."""
    out: dict[str, list[float]] = {}
    for path in sorted(Path(folder).iterdir()):
        if path.name == "debug.log" or path.name.removeprefix("debug.log.").isdigit():
            out[path.name] = [float(part[3:]) for part in path.read_text(encoding="utf-8").split() if part.startswith("at=")]
    return out


def _s21b_enforce(trace_module, folder: str, now: float) -> None:
    """The maintenance call. Before 2026-11-30 there was none: the purge of the start stands in for it."""
    enforce = getattr(trace_module, "enforce_age", None)
    if enforce is not None:
        enforce(folder, now=now)
    else:
        trace_module.purge_old(folder, now=now)


def test_s21b_retention_uses_the_first_line() -> None:
    """Neither a later write nor a restart resets the age of a file."""
    from itertools import product
    from app import trace

    first, day = 1_800_000_000, 86_400
    for mode, gap, days, offset in product(("open", "restart", "off"), (0, 1, 3600, day - 2), (1, 7), (-1, 0, 1)):
        age = days * day + offset
        clock = [first]
        with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
            try:
                trace.configure("reply", folder)
                _s21b_line(trace, first)
                clock[0] += gap
                _s21b_line(trace, clock[0])
                if mode != "open":
                    trace.configure(())
                    os.utime(Path(folder) / "debug.log", (clock[0], clock[0]))
                    if mode == "restart":
                        trace.configure("reply", folder)
                clock[0] = first + age
                case = f"retention_{mode}_{gap}_{days}_{offset}"
                expected = {} if age > 7 * day else {
                    "debug.log" if age <= day else "debug.log.1": [first, first + gap],
                }
                for step in (1, 2):
                    removed = trace.enforce_age(folder, now=clock[0])
                    actual = {k: v for k, v in _s21b_times(folder).items() if v}
                    check(f"{case}_{step}", actual == expected and removed == int(step == 1 and age > 7 * day),
                          (actual, expected, removed))
            finally:
                trace.configure(())


def test_s21b_debug_log_rotates_by_age() -> None:
    """/forgetme does not reach the debug log, so no line of it stays longer than KEEP_DAYS and one day:
    with a restart each hour, with no new line, with the topics off, and when an open fails."""
    print("\n--- S21b: no debug line stays past KEEP_DAYS ---")
    import logging

    from app import trace

    day = 86400.0
    bound = trace.KEEP_DAYS * day + day
    t0 = float(int(time.time() - 60 * day))  # whole seconds: a line holds its time as `at=<seconds>`
    clock = [t0]

    # A restart each hour for 9 days, with one line after each restart.
    worst_any = worst_current = 0.0
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        try:
            for hour in range(9 * 24):
                clock[0] = t0 + hour * 3600
                trace.configure("reply", folder)
                _s21b_line(trace, clock[0])
                times = _s21b_times(folder)
                ages = [clock[0] - t for lines in times.values() for t in lines]
                worst_any = max([worst_any, *ages])
                worst_current = max([worst_current, *(clock[0] - t for t in times.get("debug.log", []))])
        finally:
            trace.configure("")
    check("s21b_restart_each_hour_no_line_past_the_bound", worst_any <= bound, f"oldest={worst_any / day:.2f} d")
    check("s21b_restart_each_hour_debug_log_is_one_day_at_most", worst_current <= trace.FILE_AGE + 3600,
          f"oldest={worst_current / day:.2f} d")

    # A quiet log: one line, then none. The maintenance call rotates it and later deletes it.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        clock[0] = t0
        try:
            trace.configure("reply", folder)
            _s21b_line(trace, t0)
            _s21b_enforce(trace, folder, t0 + 2 * day)
            rotated = _s21b_times(folder)
            _s21b_enforce(trace, folder, t0 + trace.KEEP_DAYS * day + 3600)
            left = _s21b_times(folder)
        finally:
            trace.configure("")
    check("s21b_quiet_log_rotates_with_no_new_line", rotated.get("debug.log", []) == [] and rotated.get("debug.log.1") == [t0],
          rotated)
    check("s21b_quiet_log_is_deleted_after_keep_days", not any(left.values()), left)

    # The topics are off at the start: an old debug.log from before 2026-11-30 (no start file) goes at the start.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        path = Path(folder) / trace.FILE_NAME
        path.write_text(f"11-01 00:00:00 [reply] line at={t0:.0f}\n", encoding="utf-8")
        os.utime(path, (t0, t0))
        clock[0] = t0 + 10 * day
        trace.configure("", folder)
        left = _s21b_times(folder)
    check("s21b_topics_off_an_old_file_goes_at_the_start", not any(left.values()), left)

    # A debug.log from before 2026-11-30 (no start file): its lines are not deleted at once
    # (2026-11-30), and its age from its last change stays across a restart each hour.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        path = Path(folder) / trace.FILE_NAME
        path.write_text(f"11-01 00:00:00 [reply] line at={t0 - 19 * day:.0f}\n", encoding="utf-8")
        os.utime(path, (t0, t0))
        first: dict[str, list[float]] = {}
        try:
            for hour in range(1, 31):
                clock[0] = t0 + hour * 3600
                trace.configure("reply", folder)
                _s21b_line(trace, clock[0])
                if hour == 1:
                    first = _s21b_times(folder)
        finally:
            trace.configure("")
        times = _s21b_times(folder)
    check("s21b_an_old_file_is_not_deleted_at_the_deploy", t0 - 19 * day in first.get("debug.log", []), first)
    check("s21b_an_old_file_rotates_one_day_after_its_last_change", t0 - 19 * day in times.get("debug.log.1", [])
          and min(times.get("debug.log", [clock[0]])) >= t0 + trace.FILE_AGE, times)

    # The topics are off at the start: a young debug.log stays.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        clock[0] = t0
        try:
            trace.configure("reply", folder)
            _s21b_line(trace, t0)
        finally:
            clock[0] = t0 + 3600
            trace.configure("", folder)
        left = _s21b_times(folder)
    check("s21b_topics_off_a_young_file_stays", left.get("debug.log") == [t0], left)

    # A file that the process started rotates by age, and a second line after the rollover does not rotate again.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        clock[0] = t0
        try:
            trace.configure("reply", folder)
            _s21b_line(trace, t0)
            late = t0 + trace.FILE_AGE + 60
            _s21b_line(trace, late)
            _s21b_line(trace, late + 1)
        finally:
            trace.configure("")
        times = _s21b_times(folder)
    check("s21b_a_file_of_this_process_rotates_by_age", times.get("debug.log.1") == [t0], times)
    check("s21b_a_second_line_after_a_rollover_does_not_rotate", times.get("debug.log") == [late, late + 1]
          and "debug.log.2" not in times, times)

    # The open after the rename fails: the next lines must not rotate again and delete the older files.
    with tempfile.TemporaryDirectory() as folder, _s21b_clock(trace, clock):
        base = Path(folder) / trace.FILE_NAME
        for n in (1, 2, 3):
            older = base.with_name(f"debug.log.{n}")
            older.write_text(f"older at={t0 - n:.0f}\n", encoding="utf-8")
            os.utime(older, (t0, t0))
        clock[0] = t0
        raise_old = logging.raiseExceptions
        try:
            trace.configure("reply", folder)
            _s21b_line(trace, t0)
            handler = trace._log.handlers[0]
            real_open = handler._open

            def refuse() -> object:
                raise OSError(24, "synthetic: too many open files")

            handler._open = refuse
            logging.raiseExceptions = False
            for n in range(5):
                _s21b_line(trace, t0 + trace.FILE_AGE + 60 + n)
            handler._open = real_open
            _s21b_line(trace, t0 + trace.FILE_AGE + 120)
        finally:
            logging.raiseExceptions = raise_old
            trace.configure("")
        times = _s21b_times(folder)
    kept = sorted(t for name, lines in times.items() if name != "debug.log" for t in lines)
    check("s21b_a_failed_open_deletes_no_older_file", kept == [t0 - 3, t0 - 2, t0 - 1, t0], times)
    check("s21b_after_a_failed_open_the_next_line_is_written", times.get("debug.log") == [t0 + trace.FILE_AGE + 120], times)



def test_s21c_the_purge_takes_only_numbered_files() -> None:
    """The purge deletes `debug.log.<ASCII digits>` only, not other files that start with the name."""
    print("\n--- S21c: the purge takes only numbered files of the debug log ---")
    from app import trace

    with tempfile.TemporaryDirectory() as folder:
        old = time.time() - 30 * 86400
        for name in ("debug.log.3", "debug.log.backup.1", "debug.log.start.1", "debug.log.\u00b2"):
            path = Path(folder) / name
            path.write_text("x", encoding="utf-8")
            os.utime(path, (old, old))
        removed = trace.purge_old(folder)
        left = sorted(p.name for p in Path(folder).iterdir())
    check("s21c_only_the_numbered_file_goes", removed == 1 and left == sorted(
        ["debug.log.backup.1", "debug.log.start.1", "debug.log.\u00b2"]), (removed, left))

def test_s23_turn_id_and_flight_recorder() -> None:
    """One turn ID on the lines of a turn, and a buffer of the last DEBUG lines that an ERROR line writes out."""
    print("\n--- S23: turn ID and flight recorder ---")
    import asyncio
    import logging
    import re
    import tempfile
    from pathlib import Path

    import app.main as app_main
    from app import trace
    from app.events import log_event
    from tests import runner_policy

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    log = logging.getLogger("turn_test")

    class Keep(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.DEBUG)
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(record.getMessage())

    def read(folder: str, name: str) -> list[str]:
        for handler in root.handlers:
            handler.flush()
        path = Path(folder) / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def ids(lines: list[str]) -> list[str]:
        return [m.group(1) if (m := re.search(r" turn=([0-9a-f]{8})$", line)) else "" for line in lines]

    try:
        trace.set_recorder(True)
        trace.recorder_reset()
        with tempfile.TemporaryDirectory() as folder:
            keep = Keep()
            root.addHandler(keep)
            root.setLevel(logging.DEBUG)
            trace.configure("reply", folder, with_text=False)
            log.info("outside before")
            trace.trace("reply", "outside trace")
            with trace.turn("reply", chat=-100123) as first:
                trace.trace("reply", "gates passed", chat=-100123)
                log.info("sent a bubble")
                log.warning("a slow call")
                log_event(log, "Reply delivered chat=%s", -100123)

                async def child() -> None:
                    log.info("inside a task")

                async def parent() -> None:
                    await asyncio.create_task(child())

                asyncio.run(parent())
            with trace.turn("reply") as second:
                log.info("second turn")
            log.info("outside after")
            seen = ids(keep.lines)
            check("s23_turn_ids_are_8_hex_and_differ", re.fullmatch("[0-9a-f]{8}", first) and first != second, f"{first} {second}")
            inside = [i for line, i in zip(keep.lines, seen, strict=True) if line.startswith(("sent", "a slow", "Reply delivered", "inside"))]
            check("s23_each_line_of_a_turn_has_its_id", inside == [first] * 4, str(keep.lines))
            check("s23_second_turn_has_another_id", [i for line, i in zip(keep.lines, seen, strict=True) if line.startswith("second")] == [second])
            check("s23_lines_outside_a_turn_have_no_turn", all(" turn=" not in line for line in keep.lines if line.startswith("outside")), str(keep.lines))
            debug = read(folder, "debug.log")
            check("s23_debug_log_line_has_the_turn", len(debug) == 2 and ids(debug) == ["", first], str(debug))
            root.removeHandler(keep)

        # The recorder: the buffer fills for each topic, also when no topic is on.
        trace.configure((), None)
        trace.recorder_reset()
        with tempfile.TemporaryDirectory() as folder:
            trace.trace("tools", "no topic on")
            check("s23_buffer_fills_with_no_topic_on", len(trace.recorded()) == 1 and not (Path(folder) / "debug.log").exists())
            trace.recorder_reset()
            for n in range(300):
                trace.trace("reply", "line", n=n)
            kept = trace.recorded()
            check("s23_buffer_keeps_200_lines", len(kept) == 200 and kept[0][4] == (("n", 100),) and kept[-1][4] == (("n", 299),), str(len(kept)))
            trace.recorder_reset()

            # An ERROR line writes the lines of its turn, one time; the lines leave the buffer.
            app_main.setup_logging("info", log_dir=folder)
            with trace.turn("reply", chat=-100123) as one:
                trace.trace("reply", "gate", chat=-100123, cap=2)
                trace.trace("tools", "call", name="web_search")
                log.error("Reply flush failed chat=%s", -100123)
                errors = read(folder, "errors.log")
                dump = [line for line in errors if "recorder:" in line]
                check("s23_error_writes_the_turn_lines", len(dump) == 3 and "[reply] gate chat=-100123 cap=2" in dump[1]
                      and "[tools] call name=web_search" in dump[2] and f"turn={one}" in dump[0] and "chat=-100123" in dump[0], str(dump))
                check("s23_dump_lines_are_warn", all(" WARNING " in line for line in dump), str(dump))
                check("s23_dumped_lines_leave_the_buffer", not [e for e in trace.recorded() if e[1] == one])
                trace.trace("reply", "later line")
                trace._last_dump = float("-inf")
                log.error("A second line of the highest level")
                check("s23_second_error_of_the_turn_does_not_dump", len([line for line in read(folder, "errors.log") if "recorder:" in line]) == 3)
            # Another turn inside 60 seconds: no dump. After the gap: a dump.
            trace._last_dump = time.monotonic()  # a dump was made just now
            with patch("time.monotonic", return_value=trace._last_dump), trace.turn("reply") as two:
                trace.trace("reply", "other turn line")
                log.error("An error in another turn")
                check("s23_one_dump_in_60_seconds", len([line for line in read(folder, "errors.log") if "recorder:" in line]) == 3)
                trace._last_dump = float("-inf")
                log.error("Again after the gap")
                after = [line for line in read(folder, "errors.log") if "recorder:" in line]
                check("s23_dump_after_the_gap", len(after) == 5 and f"turn={two}" in after[3], str(after))
            # No turn: the newest 50 lines.
            trace.recorder_reset()
            for n in range(80):
                trace.trace("reply", "free", n=n)
            log.error("An error with no turn")
            free = [line for line in read(folder, "errors.log") if "recorder:" in line][5:]
            check("s23_no_turn_dumps_the_newest_50", len(free) == 51 and "n=79" in free[-1] and "n=30" in free[1] and "turn=-" in free[0], str(free[:2]))
            # The prefix is not read as a failure marker by the test runner.
            check("s23_dump_prefix_is_not_a_failure_marker",
                  not any(runner_policy.FAIL_TOKEN_PATTERN.search(x) or runner_policy.ERROR_TOKEN_PATTERN.search(x) for x in free[:1] + after[:1]), free[0])

        # No chat text in the buffer, with DEBUG_TEXT on or off.
        for with_text in (True, False):
            with tempfile.TemporaryDirectory() as folder:
                trace.configure("reply", folder, with_text=with_text)
                app_main.setup_logging("info", log_dir=folder)
                trace.recorder_reset()
                with trace.turn("reply"):
                    trace.trace("reply", "model answered", answer=trace.text("MARKER-words-of-a-member"), bubbles=trace.text(["MARKER-two"]))
                    log.error("Reply flush failed")
                    errors = "\n".join(read(folder, "errors.log"))
                    check(f"s23_buffer_has_no_chat_text_text_{with_text}", "MARKER" not in errors and "answer=<24 chars>" in errors and "bubbles=<list>" in errors, errors[-300:])
                debug = "\n".join(read(folder, "debug.log"))
                check(f"s23_debug_log_keeps_its_rule_text_{with_text}", ("MARKER-words" in debug) is with_text, debug[-200:])

        # LOG_LEVEL=NONE: nothing is kept, nothing is written.
        with tempfile.TemporaryDirectory() as folder:
            app_main.setup_logging("none", log_dir=folder)
            trace.trace("reply", "nothing")
            check("s23_level_none_keeps_no_line", trace.recorded() == [])
            app_main.setup_logging("info", log_dir=folder)
            check("s23_level_info_turns_the_buffer_on", (trace.trace("reply", "x"), len(trace.recorded()))[1] == 1)
    finally:
        trace.configure(())
        trace.set_recorder(True)
        trace.recorder_reset()
        for handler in list(root.handlers):
            handler.close()
        root.handlers[:] = old_handlers
        root.setLevel(old_level)


def _changelog_module():
    import importlib.util
    path = Path(ROOT) / "ops" / "changelog.py"
    spec = importlib.util.spec_from_file_location("changelog_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_s22_changelog_script_adds_the_pr_lines_since_the_last_tag() -> None:
    print("\n--- S22: ops/changelog.py adds the lines since the last tag to Unreleased ---")
    import subprocess
    if shutil.which("git") is None:
        print("  git unavailable: the changelog script checks are skipped")
        return
    module = _changelog_module()
    tmp = Path(tempfile.mkdtemp(prefix="changelog-test-"))
    try:
        base_env = dict(os.environ)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            base_env.pop(key, None)

        def git(*args: str) -> str:
            # The offline guard removes env names that contain AUTH, so the identity goes in with -c.
            done = subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                 "-c", "commit.gpgsign=false", *args],
                cwd=tmp, env=base_env, capture_output=True, text=True, encoding="utf-8")
            if done.returncode != 0:
                raise RuntimeError(f"git {args[0]}: {done.stderr}")
            return done.stdout.strip()

        def commit(subject: str) -> None:
            git("commit", "--allow-empty", "-m", subject)

        git("init", "-q")
        commit("feat(old): before the tag (#1)")
        log = tmp / "CHANGELOG.md"
        head = "# Changelog\n\nIntro line.\n\n"
        tail = "## v0.1.0 (2026-01-01)\n\n### Added\n\n- Old line (#1)\n"
        original = (head + "## Unreleased\n\n" + tail).encode("utf-8")
        log.write_bytes(original)
        module.CHANGELOG = log

        def run(*argv: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = module.main(list(argv))
                except SystemExit as exit_:
                    code = int(exit_.code or 0)
            return code, out.getvalue(), err.getvalue()

        code, out, err = run("--write")
        check("changelog: refuses when the repository has no tag",
              code != 0 and "no tag" in err and log.read_bytes() == original, f"code={code} err={err!r}")

        git("tag", "v0.1.0")
        for subject in ("feat(a): one (#2)", "fix(b): two (#3)", "docs(changelog): add a deploy (#4)",
                        "refactor(c): inner (#5)", "perf(d): fast (#6)", "fix(e)!: hard (#7)",
                        "chore: tools (#8)"):
            commit(subject)
        code, out, _ = run()
        check("changelog: prints the groups and changes no file",
              code == 0 and log.read_bytes() == original
              and out == ("## Unreleased\n\n### Added\n\n- A: one (#2)\n\n### Changed\n\n"
                          "- E: hard (#7)\n- D: fast (#6)\n\n### Fixed\n\n- B: two (#3)\n\n"),
              repr(out))
        check("changelog: leaves out docs, refactor and chore lines",
              all(word not in out for word in ("deploy", "inner", "tools")), repr(out))

        code, out, _ = run("--write")
        written = log.read_bytes().decode("utf-8")
        check("changelog: --write puts the lines in Unreleased and keeps the rest",
              code == 0 and written.startswith(head + "## Unreleased\n\n### Added\n\n- A: one (#2)\n")
              and written.endswith("\n" + tail), repr(written))
        code, out, _ = run("--write")
        check("changelog: a second --write changes nothing",
              code == 0 and log.read_bytes().decode("utf-8") == written and "nothing changed" in out, out)

        commit("feat(f): later (#9)")
        code, out, _ = run("--write")
        check("changelog: a new PR is added above the older lines of its group",
              code == 0 and "### Added\n\n- F: later (#9)\n- A: one (#2)\n" in log.read_bytes().decode("utf-8"),
              repr(log.read_bytes()))

        code, out, err = run("--since", "nonexistent-rev")
        check("changelog: refuses a revision that git does not know", code != 0 and "refused" in err, err)
        log.write_bytes(b"# Changelog\n\n## v0.1.0\n")
        code, out, err = run("--write")
        check("changelog: refuses a CHANGELOG.md with no Unreleased line",
              code != 0 and "Unreleased" in err, err)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_s23_text_that_the_chat_shows_is_not_sent_again() -> None:
    """A stream that breaks after its first text ends the request: the chat shows that text already, and a second
    answer from the other provider would come after it. This holds when the primary answers and when the fallback
    answers in the cooldown of the primary. A stream that breaks with no text still goes to the other provider."""
    print("\n--- Section 23: text that the chat shows is not sent again ---")
    import json as _json

    import httpx

    from app.llm import LLMClient
    from app.llm_types import LLMError
    from tests.doubles import vclock

    k = _s23_kit(LLMClient, LLMError, httpx, _json)

    def ask(client) -> tuple[object, str]:
        shown: list[str] = []

        async def show(text: str) -> bool:
            shown.append(text)
            return True

        result, _took = vclock.run(k.timed(client.stream(k.msgs, thinking=False, on_text=show)))
        return result, "".join(shown)

    # The reply path catches LLMError only: another error leaves the member with no answer at all.
    result, shown = ask(k.make(k.Endpoint("conn"), None, timeout=2.0, total=1.0))
    check("s23_stream_refused_is_a_model_error", isinstance(result, LLMError) and shown == "", (result, shown))
    result, shown = ask(k.make(k.Endpoint("not_gzip"), None, timeout=2.0, total=1.0))
    check("s23_stream_not_decoded_is_a_model_error", isinstance(result, LLMError) and shown == "", (result, shown))
    result, shown = ask(k.make(k.Endpoint("not_gzip"), k.Endpoint("ok", k.ok_body, stream_text="fallback answer"), timeout=2.0, total=4.0))
    check("s23_stream_not_decoded_goes_to_the_fallback", shown == "fallback answer", (result, shown))
    for name, text in (("shown", "primary answer"), ("nothing_shown", "")):
        primary, fallback = k.Endpoint("cut_stream", stream_text=text), k.Endpoint("ok", k.ok_body, stream_text="fallback answer")
        result, shown = ask(k.make(primary, fallback, timeout=2.0, total=4.0))
        want = (True, "pr", 0) if text else (False, "fallback answer", 1)
        check(f"s23_primary_stream_broke_{name}", (isinstance(result, LLMError), shown, fallback.count) == want, (result, shown, fallback.count))

        primary, fallback = k.Endpoint("conn"), k.Endpoint("ok", k.ok_body, stream_text="fallback answer")
        client = k.make(primary, fallback, timeout=2.0, total=4.0)
        for _ in range(3):
            ask(client)
        check(f"s23_cooldown_started_{name}", client.provider_status()["primary_in_cooldown"], client.provider_status())
        before = primary.count
        primary.mode, primary.stream_text = "ok", "primary answer"
        fallback.mode, fallback.stream_text = "cut_stream", text
        result, shown = ask(client)
        want = (True, "pr", 0) if text else (False, "primary answer", 1)
        check(f"s23_fallback_stream_broke_{name}", (isinstance(result, LLMError), shown, primary.count - before) == want,
              (result, shown, primary.count - before))


def test_s23_a_cut_stream_that_nobody_sees_gets_another_answer() -> None:
    """A stream that ends early with nothing on the screen gets the retry and the next model that a refused request
    gets. `on_text` tells what is on the screen: with a bubble on it, the same streams get no second answer.
    (Synthetic endpoints and texts.)"""
    print("\n--- Section 23: a cut stream that nobody sees gets another answer ---")
    import json as _json

    import httpx

    from app.llm import LLMClient, direct_reply
    from app.llm_types import LLMError, UsePlan
    from app.providers import OpenAIChatModel
    from tests.doubles import vclock

    k = _s23_kit(LLMClient, LLMError, httpx, _json)

    class Script:
        """An endpoint. Each request takes the next step, and the last step stays: "whole" is a complete stream. The
        others send the first `cut` characters, and then the connection breaks ("lost"), the stream stops with no finish
        reason ("ends"), an error event comes ("event"), or nothing more comes ("stalls")."""

        def __init__(self, text: str, *steps: str, cut: int = 7) -> None:
            self.text, self.steps, self.cut, self.count = text, steps, cut, 0

        def __call__(self, req: httpx.Request) -> httpx.Response:
            step = self.steps[min(self.count, len(self.steps) - 1)]
            self.count += 1

            async def body():
                text = self.text if step == "whole" else self.text[:self.cut]
                reason = {"finish_reason": "stop"} if step == "whole" else {}
                yield f"data: {_json.dumps({'choices': [{'delta': {'content': text}, **reason}]})}\n\n".encode()
                if step == "whole":
                    yield b"data: [DONE]\n\n"
                elif step == "lost":
                    raise httpx.ReadError("connection lost", request=req)
                elif step == "event":
                    yield f"data: {_json.dumps({'error': {'code': 'server_busy'}})}\n\n".encode()
                elif step == "stalls":
                    await asyncio.Event().wait()

            return httpx.Response(200, content=body())

    def http_model(endpoint: Script) -> OpenAIChatModel:
        return OpenAIChatModel(client=httpx.AsyncClient(base_url="https://m.mock", transport=httpx.MockTransport(endpoint)),
                               base_url="https://m.mock", api_key="synthetic", model="m-other", provider="p1")

    def ask(primary: Script, fallback: Script | None, plan: UsePlan | None, sink, *, total: float = 6.0, cooldown: bool = False) -> object:
        client = k.make(primary, fallback, timeout=2.0, total=total)
        if plan is not None:
            client.set_plans({"reply": plan})
        if cooldown:
            client._cooldowns["reply"]._until = time.monotonic() + 60

        async def call() -> object:
            with direct_reply():
                return await client.stream(k.msgs, thinking=False, on_text=sink)

        result, _took = vclock.run(k.timed(call()))
        return "model error" if isinstance(result, LLMError) else result

    whole, other = "primary answer", "fallback answer"
    # name: (the primary, the fallback, the other models, the answer with nothing on the screen, and with a bubble on it)
    cases = {
        "lost_fallback": (("lost",), ("whole",), {}, other, "model error"),
        "ends_fallback": (("ends",), ("whole",), {}, other, "primary"),
        "event_fallback": (("event",), ("whole",), {}, other, "primary"),
        "stalls_fallback": (("stalls",), ("whole",), {}, other, "model error"),
        "lost_retry": (("lost", "whole"), None, {}, whole, "model error"),
        "ends_retry": (("ends", "whole"), None, {}, whole, "primary"),
        "ends_no_model_left": (("ends",), None, {}, "primary", "primary"),
        "lost_second_model": (("lost",), None, {"second": ("whole",)}, "One moment. I look.", "model error"),
        "ends_second_model": (("ends",), None, {"second": ("whole",)}, "One moment. I look.", "primary"),
        # The first model breaks after a whole sentence: on the screen, that sentence is the answer.
        "first_model_lost": (("whole",), None, {"first": ("lost",)}, whole, "One moment."),
        "first_model_ends": (("whole",), None, {"first": ("ends",)}, whole, "One moment."),
        "cooldown_fallback_lost": (("whole",), ("lost",), {"cooldown": True}, whole, "model error"),
        "cooldown_fallback_ends": (("whole",), ("ends",), {"cooldown": True}, whole, "fallbac"),
    }
    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        for name, (steps, fallback_steps, more, hidden_want, seen_want) in cases.items():
            for on_screen, want in ((False, hidden_want), (True, seen_want)):
                async def sink(_text: str, on_screen: bool = on_screen) -> bool:
                    return on_screen

                plan = {use: (http_model(Script("One moment. I look.", "whole", *more[use], cut=11)),) for use in ("first", "second") if use in more}
                for (model,) in plan.values():
                    # One whole answer with no tag: the next stream of the model does not wait for a closing tag (s44g).
                    asyncio.run(model.answer(list(k.msgs), limit=2.0, on_text=sink))
                got = ask(Script(whole, *steps), Script(other, *fallback_steps) if fallback_steps else None,
                          UsePlan(**plan) if plan else None, sink, total=1.0 if "stalls" in steps else 6.0, cooldown="cooldown" in more)
                check(f"s23_cut_stream_{name}_{'bubble_on_screen' if on_screen else 'nothing_on_screen'}", got == want, (got, want))

        # The deadline stops the send of the first bubble. Telegram can still show that bubble, so no other model answers.
        async def sending(_text: str) -> bool:
            await asyncio.Event().wait()
            return True

        fallback = Script(other, "whole")
        got = ask(Script(whole, "whole"), fallback, None, sending, total=1.0)
        check("s23_cut_stream_during_a_send_no_second_answer", got == "model error" and fallback.count == 0, (got, fallback.count))


def test_s24_a_refused_token_ends_the_start_with_one_line() -> None:
    """Telegram refuses the token at the first call: one ERROR line, exit code 2, no traceback, no token."""
    import logging
    import tempfile
    import unittest.mock

    from aiogram.exceptions import TelegramUnauthorizedError
    from aiogram.methods import GetMe

    import app.main as app_main

    token = "987654:SecretTokenValueNotShown"
    calls: list[str] = []

    class _FakeBot:
        def __init__(self, token: str, default=None, session=None) -> None:
            from aiogram.methods import EditMessageText, SendMessage
            from aiogram.types import InputTextMessageContent, LinkPreviewOptions

            self.default = default
            url = "https://docs.example.org/entry"
            for method in (SendMessage(chat_id=111, text=url), EditMessageText(chat_id=111, message_id=12, text=url),
                           InputTextMessageContent(message_text=url)):
                off = session.prepare_value(method.model_dump(warnings=False), self, {}, _dumps_json=False)
                method.link_preview_options = LinkPreviewOptions(url=url)
                on = session.prepare_value(method.model_dump(warnings=False), self, {}, _dumps_json=False)
                check(f"preview_wire_{type(method).__name__}", off.get("link_preview_options") == {"is_disabled": True}
                      and on.get("link_preview_options") == {"url": url} and "disable_web_page_preview" not in on,
                      (off, on), raise_on_fail=False)
            self.session = SimpleNamespace(middleware=lambda mw: None, close=AsyncMock())

        async def get_me(self):
            calls.append("get_me")
            raise TelegramUnauthorizedError(method=GetMe(), message="Unauthorized")

    class _Capture(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.DEBUG)
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    cap = _Capture()
    loggers = [logging.getLogger("tgbot"), logging.getLogger("app.config")]
    for lg in loggers:
        lg.addHandler(cap)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "TG_BOT_TOKEN": token,
                "LLM_API_KEY": "fake_key",
                "ALLOWED_CHAT_IDS": "*",
                "DATA_DIR": tmp,
                "LOG_DIR": tmp,
                "INTERJECT_PROBABILITY": "high",
            }
            with (
                patch.dict("os.environ", env, clear=True),
                patch.object(app_main, "Bot", _FakeBot),
                patch.object(app_main, "setup_logging", lambda *a, **k: None),
                patch.object(app_main, "configure_debug_log", lambda *a, **k: None),
            ):
                code = asyncio.run(app_main.main())
    finally:
        for lg in loggers:
            lg.removeHandler(cap)
    errors = [r for r in cap.records if r.levelno >= logging.ERROR]
    check("s24_refused_token_exit_code_is_2", code == 2, code)
    check("s24_refused_token_asks_telegram_once", calls == ["get_me"], calls)
    check("s24_refused_token_one_error_line", len(errors) == 1, [r.getMessage() for r in errors])
    check(
        "s24_refused_token_line_names_the_setting",
        bool(errors) and errors[0].getMessage() == "TG_BOT_TOKEN was refused by Telegram; get a token from @BotFather",
        [r.getMessage() for r in errors],
    )
    check("s24_refused_token_line_has_no_traceback", all(r.exc_info is None for r in cap.records))
    check("s24_no_line_has_the_token", all(token not in r.getMessage() for r in cap.records))
    rejected = [r.getMessage() for r in cap.records if r.getMessage().startswith("Setting ignored")]
    check(
        "s24_rejected_number_is_a_warn_line_after_logging_is_set_up",
        rejected == ["Setting ignored name=INTERJECT_PROBABILITY given='high' reason=not a number; the default 0.25 is used"],
        rejected,
    )


def _s25_kit():
    """Fake endpoints that record the key of each request, a log capture, and a client with given keys (section 25)."""
    import json as _json
    import logging

    import httpx

    from app.llm import LLMClient

    real_client = httpx.AsyncClient
    keys = {
        "reply": "sk-test-reply", "vision": "sk-test-vision",
        "background": "sk-test-background", "world": "sk-test-world",
    }
    seen: list[tuple[str, str]] = []  # (host, Authorization) of each request
    primary_fails = [0]
    refused: dict[str, int] = {}  # Authorization value -> HTTP status that the primary gives for it

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        seen.append((host, req.headers.get("authorization", "")))
        payload = _json.loads(req.content)
        if host == "primary.mock" and req.headers.get("authorization", "") in refused:
            return httpx.Response(refused[req.headers["authorization"]], json={"error": {"message": "refused"}})
        if host == "primary.mock" and primary_fails[0] > 0:
            primary_fails[0] -= 1
            # HTTP 500 keeps its retries at the primary also with a fallback (503 goes to the fallback at once: s27).
            return httpx.Response(500, json={"error": {"message": "busy"}})
        if payload.get("stream"):
            frame = _json.dumps({"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]})
            return httpx.Response(200, content=f"data: {frame}\n\ndata: [DONE]\n\n".encode())
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}})

    def factory(**options):
        return real_client(transport=httpx.MockTransport(handler), **options)

    class Capture(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.DEBUG)
            self.lines: list[tuple[int, str]] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append((record.levelno, record.getMessage()))

    def make(api_keys, *, fallback: bool = False, kind_groups=None) -> LLMClient:
        extra = dict(fallback_base_url="https://fallback.mock", fallback_model="fb", fallback_api_key="sk-test-fallback") if fallback else {}
        return _vision_seen(LLMClient(api_key="sk-test-default", base_url="https://primary.mock", model="p",
                                      timeout=2.0, total_timeout=30.0, api_keys=api_keys,
                                      kind_groups=kind_groups, **extra))

    async def no_sleep(_seconds: float) -> None:
        return None

    def auth_of(coro_fn) -> list[tuple[str, str]]:
        seen.clear()
        asyncio.run(coro_fn())
        return list(seen)

    msgs = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    return keys, primary_fails, seen, refused, factory, Capture, make, no_sleep, auth_of, msgs, tools


def test_s25_the_probe_tests_the_reply_key() -> None:
    import httpx

    from app import llm
    from app.phone_time import PHONE_KIND
    from app.llm_types import UsePlan
    from tests.doubles import vclock

    keys, _, seen, refused, factory, Capture, make, _, _, msgs, tools = _s25_kit()
    capture = Capture()

    async def run():
        client = make(keys, fallback=True)
        default = make({})
        try:
            for c, expected in ((client, keys["background"]), (default, "sk-test-default")):
                seen.clear()
                await c.chat_with_tools(msgs, tools, kind=PHONE_KIND)
                check("s25_phone_" + ("own" if c is client else "default"),
                      seen == [("primary.mock", "Bearer " + expected)], raise_on_fail=False)
            for c, backup, expected in ((client, False, keys["reply"]), (client, True, "sk-test-fallback"),
                                        (default, False, "sk-test-default")):
                seen.clear()
                ok, _, error = await c.ping_provider(use_fallback=backup)
                host = "fallback.mock" if backup else "primary.mock"
                check("s25_ping_" + ("fallback" if backup else "reply" if c is client else "default"),
                      ok and not error and seen == [(host, "Bearer " + expected)], raise_on_fail=False)

            # A retry with the default key hides a refusal and spends a second request.
            refused["Bearer " + keys["reply"]] = 401
            seen.clear()
            ok, _, error = await client.ping_provider()
            check("s25_probe_no_retry", not ok and error == "HTTP 401, LLM_API_KEY_REPLY" and len(seen) == 1, raise_on_fail=False)
            check("s25_probe_refusal_log", any("group=reply" in m and "401" in m for _, m in capture.lines), raise_on_fail=False)
            # An HTTP body and a transport exception can contain a credential or an address.
            for label, result, expected in (("body", httpx.Response(403, text="private marker"), "HTTP 403, LLM_API_KEY_REPLY"),
                                             ("transport", httpx.ConnectError("private marker"), "ConnectError")):
                with patch.object(client._primary.client, "post", AsyncMock(side_effect=[result])):
                    ok, _, error = await client.ping_provider()
                check("s25_probe_safe_" + label, not ok and error == expected, raise_on_fail=False)
            # The setup shows the words of the provider in the terminal, without the key: they tell what to repair.
            for label, result, expected in (
                ("body", httpx.Response(400, text="API key not valid: sk-test-default"), "HTTP 400: API key not valid: ***"),
                ("transport", httpx.ConnectError("no such host, key sk-test-default"), "no such host, key ***"),
            ):
                with patch.object(default._primary.client, "post", AsyncMock(side_effect=[result])):
                    error = await default.ping_reply(stream=False)
                check("s25_setup_reason_" + label, error == expected, error, raise_on_fail=False)
            client.set_plans({"reply": UsePlan(model="reply-model", fallback_model="reply-backup")})
            for backup, field, model in ((False, "probe_model", "reply-model"), (True, "probe_fallback_model", "reply-backup")):
                target = client._get_fallback() if backup else client._primary
                with patch.object(target.client, "post", AsyncMock(return_value=httpx.Response(500))) as post:
                    await client.ping_provider(use_fallback=backup)
                check("s25_" + field, post.await_args.kwargs["json"]["model"] == model
                      and client.provider_status()[field] == model, raise_on_fail=False)
            check("s25_active_route", client.provider_status()["active_model"] == "reply-model", raise_on_fail=False)
            client._cooldown(client._cooldown_name("chat")).start_refusal(429, "", "fallback fb")
            check("s25_active_route_in_cooldown", client.provider_status()["active_model"] == "reply-backup", raise_on_fail=False)
            check("s25_probe_safe_logs", not any("private marker" in m or "sk-test" in m for _, m in capture.lines))
        finally:
            await client.aclose()
            await default.aclose()

    llm.log.addHandler(capture)
    try:
        # The fallback opens its client on the first request.
        with patch("httpx.AsyncClient", factory):
            vclock.run(run())
    finally:
        llm.log.removeHandler(capture)


def test_s25_a_model_key_for_each_use() -> None:
    print("\n--- Section 25: the primary model can get a key for each use ---")
    import logging

    import app.llm as llm_mod
    from app.llm_types import LLMError

    keys, primary_fails, seen, refused, factory, Capture, make, no_sleep, auth_of, msgs, tools = _s25_kit()
    cap = Capture()
    llm_mod.log.addHandler(cap)
    old_level = llm_mod.log.level
    llm_mod.log.setLevel(logging.DEBUG)
    try:
        with patch("httpx.AsyncClient", factory), patch("app.llm.asyncio.sleep", no_sleep):
            c = make({**keys, "bogus": "sk-test-bogus", "reply": "  sk-test-reply  "})
            start_lines = list(cap.lines)
            check("s25_start_line_names_only",
                  (20, "Model keys by use reply=own vision=own background=own world=own") in start_lines, start_lines)
            check("s25_unknown_group_warns_by_name",
                  any(lv == 30 and "group=bogus" in m for lv, m in start_lines), start_lines)
            check("s25_no_key_in_start_lines", not any("sk-test" in m for _, m in start_lines), start_lines)

            for kind, group in (("chat", "reply"), ("followup", "reply"), ("proactive", "reply"), ("sticker", "reply"), ("remold", "reply"),
                                ("memory", "background"), ("summary", "background"), ("diary", "background"),
                                ("world", "world")):
                got = auth_of(lambda kind=kind: c.chat(msgs, kind=kind, thinking=False))
                check(f"s25_chat_{kind}_sends_{group}_key", got == [("primary.mock", f"Bearer {keys[group]}")], got)
            got = auth_of(lambda: c.complete("sys", "hi", kind="world"))
            check("s25_complete_sends_group_key", got == [("primary.mock", "Bearer sk-test-world")], got)
            got = auth_of(lambda: c.chat(msgs, thinking=False))
            check("s25_default_kind_chat_sends_reply_key", got == [("primary.mock", "Bearer sk-test-reply")], got)
            got = auth_of(lambda: c.stream(msgs, on_text=None, thinking=False))
            check("s25_stream_sends_group_key", got == [("primary.mock", "Bearer sk-test-reply")], got)
            got = auth_of(lambda: c.chat_with_tools(msgs, tools, kind="world"))
            check("s25_tool_call_sends_group_key", got == [("primary.mock", "Bearer sk-test-world")], got)
            got = auth_of(lambda: c.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AAAA"))
            check("s25_vision_sends_vision_key", got == [("primary.mock", "Bearer sk-test-vision")], got)

            # A kind that is in no group, and a group with no key, use LLM_API_KEY.
            got = auth_of(lambda: c.chat(msgs, kind="no-such-kind", thinking=False))
            check("s25_unknown_kind_sends_default_key", got == [("primary.mock", "Bearer sk-test-default")], got)
            c2 = make({"reply": "sk-test-reply", "world": "   ", "vision": None})
            for kind in ("world", "vision", "memory"):
                got = auth_of(lambda kind=kind: c2.chat(msgs, kind=kind, thinking=False))
                check(f"s25_no_own_key_{kind}_sends_default", got == [("primary.mock", "Bearer sk-test-default")], got)
            c3 = make(None)
            got = auth_of(lambda: c3.chat(msgs, thinking=False))
            check("s25_no_keys_at_all_sends_default", got == [("primary.mock", "Bearer sk-test-default")], got)
            check("s25_start_line_default_everywhere",
                  (20, "Model keys by use reply=default vision=default background=default world=default") in cap.lines, cap.lines)

            # A custom PROACTIVE_KIND stays in the reply group; a kind of the table keeps its group.
            ck = make(keys, kind_groups={"idle": "reply", "world": "reply", "odd": "no-such-group"})
            for kind, want in (("idle", "reply"), ("world", "world"), ("odd", "default")):
                got = auth_of(lambda kind=kind: ck.chat(msgs, kind=kind, thinking=False))
                bearer = keys.get(want, "sk-test-default")
                check(f"s25_extra_kind_{kind}", got == [("primary.mock", f"Bearer {bearer}")], got)

            # A group key that cannot be a header value is ignored (one WARN line, the group
            # name only), and the group uses LLM_API_KEY; no request raises.
            cap.lines.clear()
            cb = make({"reply": "sk-test-\u00e9", "world": "sk-test-a\nb", "vision": "sk-test-ok-vision"})
            bad_lines = list(cap.lines)
            check("s25_bad_header_value_warns_by_group",
                  [m for lv, m in bad_lines if lv == 30] == [
                      "Model key is not valid in an HTTP header and is ignored group=reply",
                      "Model key is not valid in an HTTP header and is ignored group=world"], bad_lines)
            check("s25_bad_header_value_start_line",
                  (20, "Model keys by use reply=default vision=own background=default world=default") in bad_lines, bad_lines)
            for kind, bearer in (("chat", "sk-test-default"), ("world", "sk-test-default"), ("vision", "sk-test-ok-vision")):
                got = auth_of(lambda kind=kind: cb.chat(msgs, kind=kind, thinking=False))
                check(f"s25_bad_header_value_{kind}", got == [("primary.mock", f"Bearer {bearer}")], got)

            # HTTP 401 or 403 for the key of a group: the same request again, one time, with
            # LLM_API_KEY (a call and a stream), no state after it; 429 keeps the group key.
            for status in (401, 403):
                for how in ("chat", "stream"):
                    cap.lines.clear()
                    refused[f"Bearer {keys['reply']}"] = status
                    run = (lambda: c.chat(msgs, thinking=False)) if how == "chat" else (
                        lambda: c.stream(msgs, on_text=None, thinking=False))
                    got = auth_of(run)
                    refused.clear()
                    check(f"s25_refused_{status}_{how}_uses_default_key",
                          got == [("primary.mock", f"Bearer {keys['reply']}"), ("primary.mock", "Bearer sk-test-default")], got)
                    check(f"s25_refused_{status}_{how}_warns_once",
                          [m for lv, m in cap.lines if lv == 30]
                          == [f"Model key refused group=reply status={status}; used LLM_API_KEY"], cap.lines)
            refused[f"Bearer {keys['reply']}"] = 401
            got = auth_of(lambda: c.chat(msgs, thinking=False))
            got += auth_of(lambda: c.chat(msgs, thinking=False))
            refused.clear()
            check("s25_refused_key_is_no_lasting_state",
                  got == [("primary.mock", f"Bearer {keys['reply']}"), ("primary.mock", "Bearer sk-test-default")] * 2, got)
            # Both the group key and LLM_API_KEY refused: one extra request, then the error.
            refused[f"Bearer {keys['reply']}"] = 401
            refused["Bearer sk-test-default"] = 401
            for how in ("chat", "stream"):
                seen.clear()
                try:
                    asyncio.run(c.chat(msgs, thinking=False) if how == "chat" else c.stream(msgs, on_text=None, thinking=False))
                    err = ""
                except LLMError as exc:
                    err = type(exc).__name__
                check(f"s25_both_keys_refused_{how}_raises_after_2_requests",
                      err == "LLMError" and len(seen) == 2, (err, seen))
            refused.clear()
            # No own key: nothing to try again.
            refused["Bearer sk-test-default"] = 401
            seen.clear()
            try:
                asyncio.run(c3.chat(msgs, thinking=False))
            except LLMError:
                pass
            refused.clear()
            check("s25_default_key_refused_is_not_sent_again", len(seen) == 1, seen)
            # HTTP 429 is retried with the same group key, never with LLM_API_KEY.
            refused[f"Bearer {keys['world']}"] = 429
            seen.clear()
            try:
                asyncio.run(c.chat(msgs, kind="world", thinking=False))
            except LLMError:
                pass
            refused.clear()
            check("s25_429_keeps_group_key", len(seen) == 3 and all(a == f"Bearer {keys['world']}" for _, a in seen), seen)

            # Each retry carries the same key, for a call and for a stream.
            primary_fails[0] = 2
            got = auth_of(lambda: c.chat(msgs, thinking=False))
            check("s25_retry_sends_same_key",
                  got == [("primary.mock", "Bearer sk-test-reply")] * 3, got)
            primary_fails[0] = 1
            got = auth_of(lambda: c.stream(msgs, on_text=None, kind="world", thinking=False))
            check("s25_stream_retry_sends_same_key",
                  got == [("primary.mock", "Bearer sk-test-world")] * 2, got)

            # The fallback has its own key only; the primary never gets it.
            cf = make(keys, fallback=True)
            primary_fails[0] = 3
            got = auth_of(lambda: cf.chat(msgs, thinking=False))
            check("s25_fallback_carries_only_fallback_key",
                  got == [("primary.mock", "Bearer sk-test-reply")] * 3 + [("fallback.mock", "Bearer sk-test-fallback")], got)
            primary_fails[0] = 3
            got = auth_of(lambda: cf.stream(msgs, on_text=None, kind="world", thinking=False))
            check("s25_stream_fallback_carries_only_fallback_key",
                  got[-1] == ("fallback.mock", "Bearer sk-test-fallback")
                  and all(a == "Bearer sk-test-world" for h, a in got if h == "primary.mock"), got)
            try:
                primary_fails[0] = 0
                got = auth_of(lambda: cf.chat(msgs, kind="vision", thinking=False))
            except LLMError as exc:
                got = [("error", type(exc).__name__)]
            check("s25_primary_requests_never_carry_fallback_key",
                  all(a != "Bearer sk-test-fallback" for h, a in got if h == "primary.mock"), got)
    finally:
        llm_mod.log.removeHandler(cap)
        llm_mod.log.setLevel(old_level)


def test_s25_log_lines_hide_the_model_keys() -> None:
    import logging

    from app.main import RedactingFormatter, model_key_values, register_secret_values

    # The exact values of the model keys are removed from a log line, whatever their shape.
    fmt = RedactingFormatter("%(message)s")
    plain = {
        "LLM_API_KEY": "plugkey-default-0001", "reply": "plugkey-reply-0001", "vision": "plugkey-vision-0001",
        "background": "plugkey-background-0001", "world": "plugkey-world-0001", "fallback": "plugkey-fallback-01",
    }
    from dataclasses import replace
    from app.config import Settings

    conf = replace(Settings.load(),
        llm_api_key=plain["LLM_API_KEY"], llm_fallback_api_key=plain["fallback"], llm_api_key_reply=plain["reply"],
        llm_api_key_vision=plain["vision"], llm_api_key_background=plain["background"],
        llm_api_key_world=plain["world"],
    )
    try:
        register_secret_values(model_key_values(conf))
        for name, key in plain.items():
            rec = logging.LogRecord("x", logging.WARNING, __file__, 1, "request failed with %s in it", (key,), None)
            out = fmt.format(rec)
            check(f"s25_log_removes_{name}_key", key not in out and "[REDACTED]" in out, out)
        register_secret_values(["short", ""])
        rec = logging.LogRecord("x", logging.INFO, __file__, 1, "a short word", (), None)
        check("s25_log_keeps_short_values", fmt.format(rec) == "a short word", fmt.format(rec))
        # A key that the owner set in the control app after the start is removed too.
        import tempfile

        from app import provider_keys

        stored = "plain-test-stored-key-0001"
        with tempfile.TemporaryDirectory() as folder:
            provider_keys.write(folder, {"open": stored})
        rec = logging.LogRecord("x", logging.WARNING, __file__, 1, "request failed with %s in it", (stored,), None)
        check("s25_log_removes_a_stored_provider_key", stored not in fmt.format(rec) and "[REDACTED]" in fmt.format(rec), "")
        provider_keys._known.discard(stored)
    finally:
        register_secret_values([])


def test_s25_a_hidden_environment_key_is_redacted_after_a_removal() -> None:
    """A stored key hides the environment key at the start. After a removal of the stored key, the
    environment key is active, and the formatter removes it from a log line (a value with no sk- shape)."""
    import json
    import logging
    import tempfile
    from types import SimpleNamespace

    from app import provider_keys
    from app import settings_table as table
    from app.config import Settings
    from app.main import RedactingFormatter, model_key_values, register_secret_values

    env_key, stored = "plainenvhidden-0002-abcdef", "plain-stored-0003-abcdef"
    fallback_env, anthropic_env = "plainenvfallback-0006-abcdef", "plainenvanthropic-0007-abcdef"
    names = ["DATA_DIR", "LLM_API_KEY", "MODEL_PROVIDERS", "OPEN_API_KEY", "LLM_FALLBACK_API_KEY", "ANTHROPIC_API_KEY",
             "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL"]
    saved, known = {n: os.environ.get(n) for n in names}, set(provider_keys._known)
    try:
        provider_keys._known.clear()
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update({"DATA_DIR": tmp, "LLM_API_KEY": env_key, "OPEN_API_KEY": "plain-custom-env-0004-abcdef",
                               "MODEL_PROVIDERS": '[{"name":"open","format":"openai-chat","base_url":"https://o.mock/v1","key_env":"OPEN_API_KEY"}]'})
            # The fallback and anthropic keys of the environment are hidden by stored keys too.
            os.environ.update({"LLM_FALLBACK_API_KEY": fallback_env, "ANTHROPIC_API_KEY": anthropic_env,
                               "LLM_FALLBACK_BASE_URL": "https://f.mock", "LLM_FALLBACK_MODEL": "fb"})
            path = os.path.join(tmp, provider_keys.FILE)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"primary": stored, "open": "plain-custom-stored-0005-abcdef", "fallback": "plain-fallback-stored-0008-abcdef",
                           "anthropic": "plain-anthropic-stored-0009-abcdef"}, handle)
            os.chmod(path, 0o600)
            settings = Settings.load()
            register_secret_values(model_key_values(settings))  # as `main()` does at the start
            ctx = SimpleNamespace(settings=settings, llm=None, store=None, proactive=None, follow_up=None)
            done = table.change_key(ctx, "primary", None)
            fmt = RedactingFormatter("%(message)s")
            outs = [fmt.format(logging.LogRecord("x", logging.WARNING, __file__, 1, "request failed with %s", (value,), None))
                    for value in (env_key, "plain-custom-env-0004-abcdef", fallback_env, anthropic_env)]
            check("s862_a_hidden_environment_key_is_redacted_after_a_removal", done.ok and ctx.settings.llm_api_key == env_key
                  and all(out == "request failed with [REDACTED]" for out in outs), [done.ok, len(outs)])
    finally:
        register_secret_values([])
        provider_keys._known.clear()
        provider_keys._known.update(known)
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s25_the_recorder_row_has_the_kind() -> None:
    import app.llm as llm_mod

    keys, primary_fails, seen, refused, factory, Capture, make, no_sleep, auth_of, msgs, tools = _s25_kit()

    # The recorder row has the kind, so the group is known from it: no key and no new column.
    rows: list[dict] = []
    with patch("httpx.AsyncClient", factory), patch("app.llm.asyncio.sleep", no_sleep):
        c = make(keys)
        c.set_recorder(rows.append)
        asyncio.run(c.chat(msgs, kind="world", thinking=False))
    check("s25_recorder_row_has_kind_and_no_key",
          len(rows) == 1 and rows[0].get("kind") == "world" and "sk-test" not in repr(rows), rows)
    check("s25_groups_come_from_the_table",
          llm_mod.KEY_GROUPS == ("reply", "vision", "background", "world")
          and llm_mod.USE_GROUPS.get("chat") == "reply", llm_mod.KEY_GROUPS)


def test_s26_the_colour_probe_before_a_description() -> None:
    """The image input is checked with a one-colour PNG before a description is trusted. The model
    doubles decode the PNG that they get: a seeing double names its colour, a blind double does not."""
    print("\n--- Section 26: the colour probe before a description ---")
    import base64
    import json as _json
    import logging
    import re
    import struct
    import zlib

    import httpx
    from app.llm import ImageNotSeen, LLMClient, PrimaryUnavailable
    from app.llm_types import LLMError

    words = {(220, 30, 30): "red", (30, 170, 50): "green", (30, 60, 220): "blue",
             (240, 220, 30): "yellow", (0, 0, 0): "black", (255, 255, 255): "white"}

    def colour_of(url: str) -> str:
        png = base64.b64decode(url.split(",", 1)[1])
        pos, idat = 8, b""
        while pos < len(png):
            size, tag = struct.unpack(">I4s", png[pos:pos + 8])
            if tag == b"IDAT":
                idat += png[pos + 8:pos + 8 + size]
            pos += 12 + size
        raw = zlib.decompress(idat)
        return words[tuple(raw[1:4])]

    class Rng:
        """Take the colours from a list when they are allowed; if not, the first allowed one."""

        def __init__(self, *first: str) -> None:
            self.queue = list(first)

        def choice(self, options):
            want = self.queue.pop(0) if self.queue else None
            return want if want in options else options[0]

    class Clock:
        now = 1000.0

        def __call__(self) -> float:
            return self.now

    class Grab(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.INFO)
            self.lines: list[tuple[str, str]] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append((record.levelname, record.getMessage()))

    image = dict(system="describe", prompt="what is this?", data_url="data:image/png;base64,AAAA")

    def make(mode, *, rng=None, fallback=False, delay=0.0):
        """mode: "see", "none", "red", "error" (the probe gets HTTP 400). Returns client, log of requests."""
        seen_requests: list[str] = []
        clock = Clock()
        client = LLMClient(
            api_key="k", base_url="https://p", model="p", timeout=2.0, total_timeout=4.0,
            rng=rng or Rng(), clock=clock,
            **(dict(fallback_base_url="https://f", fallback_model="t", fallback_api_key="fk", fallback_cooldown=300.0)
               if fallback else {}),
        )

        async def handler(req: httpx.Request) -> httpx.Response:
            body = _json.loads(req.content)
            parts = body["messages"][-1]["content"]
            url = next((p["image_url"]["url"] for p in parts if p.get("type") == "image_url"), "")
            if delay:
                await asyncio.sleep(delay)
            if req.url.host == "f":
                seen_requests.append("fallback")
                return httpx.Response(200, json={"choices": [{"message": {"content": "red"}}], "usage": {}})
            if parts[0]["text"].startswith("Name the main colour"):
                seen_requests.append("probe")
                if mode == "error":
                    return httpx.Response(400, json={"error": {"message": "bad"}})
                answer = colour_of(url) if mode == "see" else mode
            else:
                seen_requests.append("describe")
                answer = "a cat on a sofa"
            return httpx.Response(200, json={"choices": [{"message": {"content": answer}}], "usage": {}})

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        if fallback:
            client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=httpx.MockTransport(handler))
        return client, seen_requests, clock

    def run(client, grab=None):
        logger = logging.getLogger("app.llm")
        grab = grab or Grab()
        logger.addHandler(grab)
        previous = logger.level
        logger.setLevel(logging.INFO)
        try:
            return asyncio.run(client.describe_image(**image)), grab
        except LLMError as exc:
            return exc, grab
        finally:
            logger.removeHandler(grab)
            logger.setLevel(previous)

    # A seeing model: the description comes back; a second one inside 30 minutes sends no probe.
    c, reqs, clock = make("see", rng=Rng("blue"))

    async def twice():
        return await c.describe_image(**image), await c.describe_image(**image)

    got = asyncio.run(twice())
    check("s26_seeing_model_describes", got == ("a cat on a sofa",) * 2, got)
    check("s26_one_probe_in_30_minutes", reqs == ["probe", "describe", "describe"], reqs)
    clock.now += 1801
    run(c)
    check("s26_a_pass_expires_after_30_minutes", reqs.count("probe") == 2, reqs)

    # A blind model that answers none: ImageNotSeen, no description request, one WARN line, no new probe.
    c, reqs, clock = make("none", rng=Rng("blue", "green"))
    first, grab = run(c)
    second, grab = run(c, grab)
    warns = [m for lvl, m in grab.lines if lvl == "WARNING"]
    check("s26_blind_model_raises_not_seen", isinstance(first, ImageNotSeen) and isinstance(first, PrimaryUnavailable), first)
    check("s26_blind_sends_no_description", "describe" not in reqs and reqs.count("probe") == 2, reqs)
    check("s26_blind_one_warn_line", warns == ["Image input is not seen by the model sent=green got=other next_check=600s"], warns)
    check("s26_blind_second_call_sends_nothing", isinstance(second, ImageNotSeen) and reqs.count("probe") == 2, reqs)

    # A blind model that always answers red cannot pass in the second try: that colour is not red.
    for first_colour in ("blue", "black", "yellow"):
        c, reqs, clock = make("red", rng=Rng(first_colour))
        result, grab = run(c)
        check(f"s26_always_red_fails_after_{first_colour}", isinstance(result, ImageNotSeen) and "describe" not in reqs, (result, reqs))
    c, reqs, clock = make("red", rng=Rng("red"))
    result, grab = run(c)
    check("s26_always_red_passes_by_chance_when_red_is_sent", result == "a cat on a sofa", (result, reqs))

    # After 10 minutes the probe runs again; a model that sees now gets descriptions back, with the INFO line.
    blind = make("none")
    c, reqs, clock = blind
    run(c)
    clock.now += 599
    inside, grab = run(c)
    check("s26_blind_holds_for_10_minutes", isinstance(inside, ImageNotSeen) and reqs.count("probe") == 2, reqs)
    clock.now += 2

    async def sees_now(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        parts = body["messages"][-1]["content"]
        url = next((p["image_url"]["url"] for p in parts if p.get("type") == "image_url"), "")
        text = colour_of(url) if parts[0]["text"].startswith("Name the main colour") else "a cat on a sofa"
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {}})

    c._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(sees_now))
    again, grab = run(c)
    infos = [m for lvl, m in grab.lines if lvl == "INFO"]
    check("s26_seen_again_after_the_route_is_repaired", again == "a cat on a sofa", again)
    check("s26_seen_again_line", infos[:1] == ["Image input is seen again"], infos)
    # After a blind result the probe and the description run one after the other.
    check("s569_after_blind_one_after_the_other", len(infos) == 2 and infos[1].endswith("together=false"), infos)

    # A probe that fails with an LLMError does not make her blind: the description call runs by itself.
    c, reqs, clock = make("error")
    result, grab = run(c)
    run(c)
    check("s26_probe_error_is_not_blind", result == "a cat on a sofa" and sorted(reqs) == ["describe", "describe", "probe", "probe"], (result, reqs))
    check("s26_probe_error_no_warn", not [1 for lvl, _m in grab.lines if lvl == "WARNING"], grab.lines)

    # Two descriptions at the same time make one probe.
    c, reqs, clock = make("see", delay=0.05)

    async def together():
        return await asyncio.gather(c.describe_image(**image), c.describe_image(**image))

    both = asyncio.run(together())
    check("s26_one_probe_for_two_descriptions", both == ["a cat on a sofa"] * 2 and reqs.count("probe") == 1, reqs)

    # The probe and the description run at the same time: the wait is the longer one, not the sum.
    c, reqs, clock = make("see", rng=Rng("blue"), delay=0.3)
    started = time.monotonic()
    result, grab = run(c)
    took = time.monotonic() - started
    infos = [m for lvl, m in grab.lines if lvl == "INFO"]
    check("s569_probe_beside_description", result == "a cat on a sofa" and took < 0.55, f"took={took:.2f}s {reqs}")
    check("s569_one_line_with_the_times",
          len(infos) == 1 and bool(re.fullmatch(r"Image probe and description took probe_ms=\d+ total_ms=\d+ together=true", infos[0])),
          infos)

    # A probe that finds the model blind cancels the description that runs beside it.
    c, reqs, clock = make("none", rng=Rng("blue", "green"), delay=0.3)
    result, grab = run(c)
    check("s569_blind_probe_drops_the_description", isinstance(result, ImageNotSeen), result)

    # The probe never goes to the fallback, also while the primary is in cooldown.
    c, reqs, clock = make("see", fallback=True)
    c._cooldowns["background"]._until = time.monotonic() + 100.0
    result, grab = run(c)
    check("s26_probe_never_uses_the_fallback", result == "a cat on a sofa" and "fallback" not in reqs, reqs)


def test_s28_an_image_request_has_its_own_time_limit() -> None:
    """A request with an image part uses LLM_IMAGE_TIMEOUT for each attempt (and a total budget of
    at least one such attempt); a text request keeps LLM_TIMEOUT. The numbers are small (a fraction of a
    second) and stand for 16 s, 24 s and 60 s of production."""
    print("\n--- Section 28: an image request has its own time limit ---")
    import json as _json
    import logging

    import httpx

    import app.llm as llm_mod
    from app.llm import LLMClient
    from app.llm_types import LLMError

    lines: list[tuple[str, str]] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append((record.levelname, record.getMessage()))

    grab = Grab(level=logging.INFO)
    llm_log = logging.getLogger("app.llm")
    old_level, old_propagate = llm_log.level, llm_log.propagate
    llm_log.setLevel(logging.INFO)
    llm_log.propagate = False
    llm_log.addHandler(grab)
    try:
        _run_s28(LLMClient, LLMError, httpx, _json, llm_mod, lines)
    finally:
        llm_log.removeHandler(grab)
        llm_log.setLevel(old_level)
        llm_log.propagate = old_propagate


def _run_s28(LLMClient, LLMError, httpx, _json, llm_mod, lines) -> None:
    real_sleep = asyncio.sleep

    class Ep:
        """A synthetic provider. It answers `text` after `delay` seconds, or never (`hang`)."""

        def __init__(self, text: str = "primary answer", delay: float = 0.0, hang: bool = False) -> None:
            self.text, self.delay, self.hang, self.count = text, delay, hang, 0

        async def __call__(self, req: httpx.Request) -> httpx.Response:
            self.count += 1
            if self.hang:
                await asyncio.Event().wait()
            if self.delay:
                await real_sleep(self.delay)
            return httpx.Response(200, json={"choices": [{"message": {"content": self.text}}], "usage": {}})

    class Rng:
        def choice(self, options):
            return "red" if "red" in options else options[0]

    def make(primary: Ep, fallback: Ep | None = None, *, image: float | None, timeout: float = 0.4,
             total: float = 0.6, seen: bool = True) -> LLMClient:
        kwargs: dict = {}
        if fallback is not None:
            kwargs = {"fallback_base_url": "https://fallback.mock", "fallback_model": "fb-model",
                      "fallback_api_key": "fk"}
        c = LLMClient(api_key="k", base_url="https://primary.mock", model="primary-model", timeout=timeout,
                      total_timeout=total, image_timeout=image, rng=Rng(), **kwargs)
        if seen:
            c._vision_state, c._vision_until = "seen", float("inf")
        c._primary._client = httpx.AsyncClient(base_url="https://primary.mock", transport=httpx.MockTransport(primary))
        if fallback is not None:
            c._get_fallback()._client = httpx.AsyncClient(
                base_url="https://fallback.mock", transport=httpx.MockTransport(fallback)
            )
        return c

    async def no_backoff(_seconds: float) -> None:
        return None

    async def attempt(coro):
        try:
            return await coro
        except LLMError as exc:
            return exc

    pic = dict(system="s", prompt="p", data_url="data:image/png;base64,AAAA")
    pic_msgs = [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]
    text_msgs = [{"role": "user", "content": "hi"}]

    # 1. The answer comes at 0.9 s: after LLM_TIMEOUT (0.4) and LLM_TOTAL_TIMEOUT (0.6), before the
    # image limit (1.6). A description gets it; so does a chat call with an image part.
    primary = Ep(delay=0.9)
    c = make(primary, image=1.6)
    result = asyncio.run(attempt(c.describe_image(**pic)))
    check("s28_description_slower_than_llm_timeout_succeeds", result == "primary answer" and primary.count == 1,
          (result, primary.count))
    primary = Ep(delay=0.9)
    c = make(primary, image=1.6)
    result = asyncio.run(attempt(c.chat(pic_msgs)))
    check("s28_chat_with_image_part_gets_the_image_limit", result == "primary answer" and primary.count == 1,
          (result, primary.count))

    # 2. The same delay on a text request: the attempt times out at LLM_TIMEOUT, and the fallback answers.
    primary, fallback = Ep(delay=0.9), Ep(text="fallback answer")
    c = make(primary, fallback, image=1.6)
    result = asyncio.run(attempt(c.chat(text_msgs)))
    check("s28_text_request_keeps_llm_timeout_and_goes_to_the_fallback",
          result == "fallback answer" and primary.count == 1 and fallback.count == 1,
          (result, primary.count, fallback.count))
    primary = Ep(delay=0.9)
    c = make(primary, image=1.6)
    result = asyncio.run(attempt(c.chat(text_msgs)))
    check("s28_text_request_keeps_its_total_budget", isinstance(result, LLMError), result)

    # 3. With no image setting, an image request has LLM_TIMEOUT, as before.
    primary = Ep(delay=0.9)
    c = make(primary, image=None)
    check("s28_no_image_setting_means_llm_timeout", c.image_timeout == 0.4, c.image_timeout)
    result = asyncio.run(attempt(c.describe_image(**pic)))
    check("s28_no_image_setting_image_request_times_out", isinstance(result, LLMError), result)

    # 4. The colour probe is an image request too: the probe and the description each take 0.9 s.
    primary = Ep(text="red", delay=0.9)
    c = make(primary, image=1.6, seen=False)
    result = asyncio.run(attempt(c.describe_image(**pic)))
    check("s28_probe_uses_the_image_limit", result == "red" and primary.count == 2 and c._vision_state == "seen",
          (result, primary.count, c._vision_state))

    # 5. The WARN line of an attempt that timed out names the limit that applied.
    for name, msgs, image_limit, want in (("image", pic_msgs, 0.3, "limit=0.3s"), ("text", text_msgs, 0.3, "limit=0.1s")):
        lines.clear()
        c = make(Ep(hang=True), image=image_limit, timeout=0.1, total=0.9)
        with patch.object(llm_mod.asyncio, "sleep", no_backoff):
            result = asyncio.run(attempt(c.chat(msgs)))
        timed_out = [m for lv, m in lines if lv == "WARNING" and "attempt timed out" in m]
        check(f"s28_{name}_timeout_line_names_the_limit", isinstance(result, LLMError) and timed_out
              and all(want in m for m in timed_out), (result, lines))
        check(f"s28_{name}_timeout_line_has_no_failure_word", not any("FAIL" in m or "ERROR" in m for m in timed_out), timed_out)

    # 6. An image request that times out at the image limit: the budget is one attempt at that limit.
    primary = Ep(hang=True)
    c = make(primary, image=0.5, timeout=0.1, total=0.2)
    started = time.monotonic()
    result = asyncio.run(attempt(c.chat(pic_msgs)))
    took = time.monotonic() - started
    check("s28_image_budget_is_one_image_attempt", isinstance(result, LLMError) and primary.count == 1 and 0.45 < took < 1.0,
          (result, primary.count, took))


def test_s27_the_primary_error_contract() -> None:
    """Since 2026-11-15 the primary endpoint refuses fast with a status and a code (503, 504, 429, 400,
    502), and ends a failed stream with an error event. A retry at the primary gives the same answer,
    so the fallback gets the request at once, and an explicit refusal starts a short cooldown."""
    print("\n--- Section 27: the error contract of the primary endpoint ---")
    import json as _json
    import logging

    import httpx

    import app.llm as llm_mod
    from app.llm import ImageNotRead, ImageNotSeen, LLMClient
    from app.llm_types import LLMError

    lines: list[tuple[str, str]] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append((record.levelname, record.getMessage()))

    grab = Grab(level=logging.INFO)
    llm_log = logging.getLogger("app.llm")
    old_level, old_propagate = llm_log.level, llm_log.propagate
    llm_log.setLevel(logging.INFO)
    llm_log.propagate = False
    llm_log.addHandler(grab)
    try:
        _run_s27(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines)
    finally:
        llm_log.removeHandler(grab)
        llm_log.setLevel(old_level)
        llm_log.propagate = old_propagate


def _run_s27(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines) -> None:
    kit = _s27_kit(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines)
    _s27_refusal_rows(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)
    _s27_odd_bodies_and_no_body_text_in_lines(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)
    _s27_the_cooldown(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)
    _s27_image_refusals(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)
    _s27_stream_error_events(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)
    _s27_refusals_that_a_person_must_fix(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit)


def _s27_kit(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines):
    """Fake endpoints that refuse as given, a client, calls of each path, the log marks and a clock (section 27)."""
    def sse(text: str) -> bytes:
        frame = _json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})
        return f"data: {frame}\n\ndata: [DONE]\n\n".encode()

    class Ep:
        """A synthetic provider. `respond(count, streaming)` gives a response, or None for an answer."""

        def __init__(self, text: str = "fallback answer", respond=None) -> None:
            self.text, self.respond, self.count = text, respond, 0

        async def __call__(self, req: httpx.Request) -> httpx.Response:
            self.count += 1
            streaming = bool(_json.loads(req.content).get("stream"))
            got = self.respond(self.count, streaming) if self.respond else None
            if got is not None:
                return got
            if streaming:
                return httpx.Response(200, content=sse(self.text))
            return httpx.Response(200, json={"choices": [{"message": {"content": self.text}}], "usage": {}})

    def refuse(status: int, body=None):
        def respond(_n: int, _streaming: bool) -> httpx.Response:
            if isinstance(body, (dict, list)):
                return httpx.Response(status, json=body)
            return httpx.Response(status, content=body or b"")

        return respond

    def code_body(code) -> dict:
        return {"error": {"code": code, "message": "busy"}}

    def make(primary: Ep, fallback: Ep | None = None):
        kwargs = {}
        if fallback is not None:
            kwargs = {"fallback_base_url": "https://f.mock", "fallback_model": "fb", "fallback_api_key": "fk"}
        c = LLMClient(api_key="k", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0, **kwargs)
        c._vision_state, c._vision_until = "seen", float("inf")
        c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(primary))
        if fallback is not None:
            c._get_fallback()._client = httpx.AsyncClient(base_url="https://f.mock", transport=httpx.MockTransport(fallback))
        return c

    msgs = [{"role": "user", "content": "hi"}]
    image = dict(system="describe", prompt="what is this?", data_url="data:image/png;base64,AAAA")

    async def no_backoff(_seconds: float) -> None:
        return None

    def call(c, path: str):
        async def go():
            try:
                if path == "chat":
                    return await c.chat(msgs, thinking=False)
                return await c.stream(msgs, thinking=False)
            except LLMError as exc:
                return exc

        with patch.object(llm_mod.asyncio, "sleep", no_backoff):
            return asyncio.run(go())

    def mark() -> int:
        return len(lines)

    def since(m: int, start: str = "") -> list[str]:
        return [text for _lvl, text in lines[m:] if text.startswith(start)]

    class Clock:
        now = 5000.0

        def __call__(self) -> float:
            return self.now

    def clocked(clock):
        return SimpleNamespace(monotonic=clock, time=time.time, strftime=time.strftime, localtime=time.localtime)

    return SimpleNamespace(sse=sse, Ep=Ep, refuse=refuse, code_body=code_body, make=make, msgs=msgs, image=image,
                           no_backoff=no_backoff, call=call, mark=mark, since=since, Clock=Clock, clocked=clocked)


def _s27_refusal_rows(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """1 and 2: each refusal row, a status with no body, and a refusal of the fallback."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    # 1. Each refusal row: one primary request, one fallback request, the WARN line, and the cooldown.
    rows = [
        (503, "model_capacity_exhausted", True),
        (503, "server_busy", True),
        (503, "agy_unavailable", True),
        (504, "upstream_timeout", False),
        (429, "rate_limit_exceeded", True),
    ]
    for path in ("chat", "stream"):
        for status, code, cools in rows:
            primary, fallback = Ep(respond=refuse(status, code_body(code))), Ep()
            c = make(primary, fallback)
            m = mark()
            result = call(c, path)
            name = f"s27_{path}_{status}_{code}"
            check(f"{name}_fallback_at_once",
                  result == "fallback answer" and primary.count == 1 and fallback.count == 1,
                  (result, primary.count, fallback.count))
            warn = since(m, "Primary refused")
            check(f"{name}_warn_line",
                  len(warn) == 1 and warn[0].startswith(f"Primary refused status={status} code={code} action=fallback took=")
                  and warn[0].endswith("ms"), warn)
            check(f"{name}_cooldown",
                  (c._cooldowns["reply"]._until > time.monotonic()) == cools
                  and len(since(m, "Primary model pm in cooldown after a refusal")) == int(cools),
                  (c._cooldowns["reply"]._until, since(m)))

    # 2. A status with no body, and a plain 500: 503 and 504 go to the fallback at once with no
    # cooldown for a plain 503; 500 keeps its 3 primary attempts (as before this change).
    for path in ("chat", "stream"):
        primary, fallback = Ep(respond=refuse(503)), Ep()
        c = make(primary, fallback)
        result = call(c, path)
        check(f"s27_{path}_plain_503_fallback_at_once",
              result == "fallback answer" and primary.count == 1 and c._cooldowns["reply"]._until == 0.0,
              (result, primary.count, c._cooldowns["reply"]._until))
        primary, fallback = Ep(respond=refuse(500, code_body("server_busy"))), Ep()
        c = make(primary, fallback)
        result = call(c, path)
        check(f"s27_{path}_plain_500_keeps_the_retries",
              result == "fallback answer" and primary.count == 3 and fallback.count == 1
              and c._cooldowns["reply"]._until == 0.0, (result, primary.count, fallback.count))
        # No fallback: HTTP 429 and 503 keep the retries, there is nowhere to go.
        for status in (429, 503):
            primary = Ep(respond=refuse(status, code_body("rate_limit_exceeded")))
            c = make(primary)
            result = call(c, path)
            check(f"s27_{path}_{status}_without_fallback_keeps_the_retries",
                  isinstance(result, LLMError) and primary.count == 3 and c._cooldowns["reply"]._until == 0.0,
                  (result, primary.count))

    # A refusal of the fallback is not a refusal of the primary: no cooldown, no "Primary refused" line.
    for path in ("chat", "stream"):
        primary, fallback = Ep(respond=refuse(500)), Ep(respond=refuse(503, code_body("server_busy")))
        c = make(primary, fallback)
        m = mark()
        result = call(c, path)
        check(f"s27_{path}_a_fallback_refusal_is_not_a_primary_refusal",
              isinstance(result, LLMError) and c._cooldowns["reply"]._until == 0.0 and not since(m, "Primary refused")
              and fallback.count == 3, (result, c._cooldowns["reply"]._until, since(m), fallback.count))


def _s27_odd_bodies_and_no_body_text_in_lines(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """3 and 4: a body that cannot be read, and no body text in a line."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    # 3. A body that cannot be read: the status alone decides, the code word is "other".
    odd_bodies = {
        "not_json": b"<html>MARKER</html>",
        "number_code": code_body(503),
        "list": [code_body("server_busy")],
        "list_of_text": ["MARKER"],
        "code_is_a_list": code_body(["server_busy"]),
        "error_is_a_string": {"error": "Busy now: MARKER"},
        "unknown_code": code_body("MARKER_code"),
        "empty": b"",
    }
    for key, body in odd_bodies.items():
        for path in ("chat", "stream"):
            primary, fallback = Ep(respond=refuse(503, body)), Ep()
            c = make(primary, fallback)
            m = mark()
            result = call(c, path)
            warn = since(m, "Primary refused")
            expected_code = "server_busy" if key == "list" else "other"
            check(f"s27_{path}_odd_body_{key}",
                  result == "fallback answer" and primary.count == 1 and len(warn) == 1
                  and f"code={expected_code} " in warn[0], (result, primary.count, warn))
            check(f"s27_{path}_odd_body_{key}_no_cooldown_without_a_known_code",
                  (c._cooldowns["reply"]._until > 0.0) == (key == "list"), c._cooldowns["reply"]._until)
        primary, fallback = Ep(respond=refuse(429, body)), Ep()
        c = make(primary, fallback)
        call(c, "chat")
        check(f"s27_429_odd_body_{key}_cooldown_by_status", c._cooldowns["reply"]._until > 0.0, key)

    # 4. No body text in a line at INFO, WARN or ERROR level.
    leaks = [text for _lvl, text in lines if "MARKER" in text]
    check("s27_no_body_text_in_a_line", not leaks, leaks)
    m = mark()
    marker_body = {"error": {"code": "MARKER_code", "message": "User said: MARKER"}}
    for status in (400, 429, 502, 503, 504):
        for path in ("chat", "stream"):
            call(make(Ep(respond=refuse(status, marker_body)), Ep()), path)
    c = make(Ep(respond=refuse(400, {"error": {"code": "image_input_not_supported", "message": "Bad image: MARKER"}})), Ep())
    asyncio.run(_describe(c, image, LLMError))
    leaks = [text for _lvl, text in lines[m:] if "MARKER" in text]
    check("s27_no_marker_after_refusals", not leaks and len(lines) > m, leaks)


def _s27_the_cooldown(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """5. The cooldown, with a clock that the test moves."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    for path in ("chat", "stream"):
        clock = Clock()
        primary = Ep(text="primary answer", respond=refuse(503, code_body("server_busy")))
        fallback = Ep()
        with patch.object(llm_mod, "time", clocked(clock)):
            c = make(primary, fallback)
            call(c, path)
            check(f"s27_{path}_cooldown_first_request", primary.count == 1 and fallback.count == 1, (primary.count, fallback.count))
            primary.respond = None  # the primary works again, but the cooldown holds
            clock.now += 30
            result = call(c, path)
            check(f"s27_{path}_inside_the_cooldown_no_primary_request",
                  result == "fallback answer" and primary.count == 1 and fallback.count == 2, (result, primary.count, fallback.count))
            # An image description cannot use the fallback: it still goes to the primary.
            check(f"s27_{path}_inside_the_cooldown_an_image_goes_to_the_primary",
                  asyncio.run(_describe(c, image, LLMError)) == "primary answer" and primary.count == 2 and fallback.count == 2,
                  (primary.count, fallback.count))
            m = mark()
            clock.now += 31
            result = call(c, path)
            check(f"s27_{path}_after_the_cooldown_the_primary_is_first",
                  result == "primary answer" and primary.count == 3 and fallback.count == 2, (result, primary.count, fallback.count))
            check(f"s27_{path}_primary_tried_again_line",
                  since(m, "Primary model pm is tried again") == ["Primary model pm is tried again after a refusal cooldown lane=reply"], since(m))
            call(c, path)
            check(f"s27_{path}_primary_tried_again_line_once", len(since(m, "Primary model pm is tried again")) == 1, since(m))

        # The constant at 0 turns the cooldown off.
        primary = Ep(text="primary answer", respond=refuse(429, code_body("rate_limit_exceeded")))
        fallback = Ep()
        with patch.object(llm_mod, "_PRIMARY_REFUSAL_COOLDOWN", 0.0):
            c = make(primary, fallback)
            m = mark()
            call(c, path)
            primary.respond = None
            result = call(c, path)
        check(f"s27_{path}_constant_zero_no_cooldown",
              result == "primary answer" and primary.count == 2 and c._cooldowns["reply"]._until == 0.0
              and not since(m, "Primary model pm in cooldown"), (result, primary.count))


def _s27_image_refusals(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """6 and 7: refusals of an image description, and the colour probe."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    # 6. An image description: HTTP 400 `image_input_not_supported` raises at once, one primary request.
    for path in ("describe", "stream"):
        primary = Ep(respond=refuse(400, code_body("image_input_not_supported")))
        c = make(primary, Ep() if path == "describe" else None)
        m = mark()
        result = asyncio.run(_describe(c, image, LLMError)) if path == "describe" else call(c, "stream")
        warn = since(m, "Primary refused")
        check(f"s27_{path}_400_image_input_raises_at_once",
              isinstance(result, LLMError) and primary.count == 1 and len(warn) == 1
              and warn[0].startswith("Primary refused status=400 code=image_input_not_supported action=raise took="),
              (result, primary.count, warn))

    # 7. HTTP 502 `image_not_read` on a description: ImageNotSeen for that call, one primary request.
    # One miss is not blindness: the state is unknown, and the next description sends the colour probe.
    primary = Ep(respond=refuse(502, code_body("image_not_read")))
    c = make(primary, Ep())
    m = mark()
    result = asyncio.run(_describe(c, image, LLMError))
    check("s27_image_not_read_raises_not_seen",
          isinstance(result, ImageNotSeen) and primary.count == 1 and c._vision_state is None,
          (result, primary.count, c._vision_state))
    check("s27_image_not_read_no_blind_warn", not since(m, "Image input is not seen"), since(m))
    check("s27_image_not_read_no_primary_failure_cooldown", c._cooldowns["background"]._until == 0.0 and c._cooldowns["background"]._last_no_answer == 0.0,
          (c._cooldowns["background"]._until, c._cooldowns["background"]._last_no_answer))

    class Colours:
        def choice(self, options):
            return "red"

    probes: list[str] = []

    def seeing(req: httpx.Request) -> httpx.Response:
        first = _json.loads(req.content)["messages"][-1]["content"][0]["text"]
        probe = first.startswith("Name the main colour")
        probes.append("probe" if probe else "describe")
        return httpx.Response(200, json={"choices": [{"message": {"content": "red" if probe else "a cat"}}], "usage": {}})

    c._rng = Colours()
    c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(seeing))
    again = asyncio.run(_describe(c, image, LLMError))
    check("s27_image_not_read_next_description_probes_and_passes",
          again == "a cat" and probes == ["probe", "describe"] and c._vision_state == "seen", (again, probes, c._vision_state))
    # The vision plan changes while the probe waits. The answer (a wrong colour) is of the
    # old model, so it does not make her blind for the new one: the state stays unknown.
    from app.llm_types import UsePlan

    def changed_meanwhile(req: httpx.Request) -> httpx.Response:
        first = _json.loads(req.content)["messages"][-1]["content"][0]["text"]
        probe = first.startswith("Name the main colour")
        if probe:
            c.set_plans({"vision": UsePlan(model="pm-eyes", fallback=False)})
        return httpx.Response(200, json={"choices": [{"message": {"content": "blue" if probe else "a cat"}}], "usage": {}})

    c._vision_state, c._vision_until = None, 0.0
    c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(changed_meanwhile))
    late = asyncio.run(_describe(c, image, LLMError))
    check("s27_a_probe_from_before_a_plan_change_writes_no_result", late == "a cat" and c._vision_state is None,
          (late, c._vision_state))

    # The colour probe gets the same answer: the same blind state, and no description request.
    primary = Ep(respond=refuse(502, code_body("image_not_read")))
    c = make(primary, Ep())
    c._vision_state, c._vision_until = None, 0.0
    m = mark()
    result = asyncio.run(_describe(c, image, LLMError))
    warn = since(m, "Image input is not seen by the model")
    check("s27_probe_image_not_read_blind",
          isinstance(result, ImageNotSeen) and primary.count == 1 and c._vision_state == "blind"
          and len(warn) == 1 and warn[0].endswith(" got=not_read next_check=600s"), (result, primary.count, warn))
    # Stream and chat without a fallback: the typed error, one request.
    for path in ("chat", "stream"):
        primary = Ep(respond=refuse(502, code_body("image_not_read")))
        result = call(make(primary), path)
        check(f"s27_{path}_502_image_not_read_raises_at_once",
              isinstance(result, ImageNotRead) and primary.count == 1, (result, primary.count))
    # A plain 502 is not image_not_read: the retries stay.
    primary = Ep(respond=refuse(502, code_body("other_code")))
    result = call(make(primary), "chat")
    check("s27_plain_502_keeps_the_retries", isinstance(result, LLMError) and not isinstance(result, ImageNotRead)
          and primary.count == 3, (result, primary.count))


def _s27_stream_error_events(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """8. A stream that ends with an error event and no [DONE]."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    # 8. A stream that ends with an error event and no [DONE].
    def event_stream(text: str, code="server_busy"):
        def respond(_n: int, streaming: bool):
            if not streaming:
                return None
            parts = []
            if text:
                parts.append("data: " + _json.dumps({"choices": [{"delta": {"content": text}}]}))
            parts.append("data: " + _json.dumps({"error": {"code": code, "message": "MARKER"}}))
            return httpx.Response(200, content=("\n\n".join(parts) + "\n\n").encode())

        return respond

    async def shown_stream(c):
        shown: list[str] = []

        async def on_text(t: str) -> bool:
            shown.append(t)
            return True

        try:
            return await c.stream(msgs, on_text=on_text, thinking=False), shown
        except LLMError as exc:
            return exc, shown

    # No text before the event: the fallback answers, one primary request.
    primary, fallback = Ep(respond=event_stream("")), Ep()
    m = mark()
    result, shown = asyncio.run(shown_stream(make(primary, fallback)))
    warn = since(m, "Primary stream error event")
    check("s27_stream_event_without_text_fallback_answers",
          result == "fallback answer" and primary.count == 1 and fallback.count == 1
          and len(warn) == 1 and warn[0].startswith("Primary stream error event code=server_busy chars=0 action=raise took="),
          (result, primary.count, fallback.count, warn))
    # The code of an event can be a list or a number: the fallback answers, the code word is "other".
    for odd in (["server_busy"], 503, None):
        primary, fallback = Ep(respond=event_stream("", code=odd)), Ep()
        m = mark()
        result = call(make(primary, fallback), "stream")
        warn = since(m, "Primary stream error event")
        check(f"s27_stream_event_code_{type(odd).__name__}",
              result == "fallback answer" and len(warn) == 1 and warn[0].startswith("Primary stream error event code=other "),
              (result, warn))
    # `model_not_found` as an event writes the same ERROR line as an HTTP answer, once in 60 minutes.
    primary, fallback = Ep(respond=event_stream("", code="model_not_found")), Ep()
    c = make(primary, fallback)
    m = mark()
    first = call(c, "stream")
    second = call(c, "stream")
    errors = [text for lvl, text in lines[m:] if lvl == "ERROR"]
    check("s27_stream_event_model_not_found_one_error_line",
          first == second == "fallback answer"
          and errors == ["Primary model refused for a configuration cause status=200 code=model_not_found model=pm every=3600s"],
          (first, second, errors))
    # Another code in an event writes no ERROR line.
    m = mark()
    call(make(Ep(respond=event_stream("", code="server_busy")), Ep()), "stream")
    check("s27_stream_event_other_code_no_error_line", not [t for lvl, t in lines[m:] if lvl == "ERROR"], lines[m:])
    # Text that no caller has seen (no on_text): the fallback answers, the partial text is not an answer.
    primary, fallback = Ep(respond=event_stream("par")), Ep()
    result = call(make(primary, fallback), "stream")
    check("s27_stream_event_with_hidden_text_fallback_answers",
          result == "fallback answer" and primary.count == 1 and fallback.count == 1, (result, primary.count, fallback.count))
    # Text already in the chat: the cut answer stays, one WARN line with the code, no fallback request.
    primary, fallback = Ep(respond=event_stream("partial text")), Ep()
    m = mark()
    result, shown = asyncio.run(shown_stream(make(primary, fallback)))
    cut = since(m, "LLM stream ended early")
    check("s27_stream_event_after_shown_text_is_a_cut_answer",
          result == "partial text" and shown == ["partial text"] and fallback.count == 0 and primary.count == 1
          and cut == ["LLM stream ended early attempt=1 kept_chars=12 code=server_busy"], (result, shown, fallback.count, cut))
    # No fallback: the usual retries of an incomplete stream stay.
    primary = Ep(respond=event_stream(""))
    result = call(make(primary), "stream")
    check("s27_stream_event_without_fallback_keeps_the_retries",
          isinstance(result, LLMError) and primary.count == 3, (result, primary.count))
    # An event after a finish_reason does not cancel a complete answer.
    def done_then_event(_n: int, streaming: bool):
        if not streaming:
            return None
        frame = _json.dumps({"choices": [{"delta": {"content": "whole"}, "finish_reason": "stop"}]})
        return httpx.Response(200, content=f"data: {frame}\n\ndata: {_json.dumps({'error': {'code': 'server_busy'}})}\n\n".encode())

    primary, fallback = Ep(respond=done_then_event), Ep()
    result = call(make(primary, fallback), "stream")
    check("s27_stream_event_after_finish_keeps_the_answer", result == "whole" and fallback.count == 0, (result, fallback.count))


def _s27_refusals_that_a_person_must_fix(LLMClient, LLMError, ImageNotRead, ImageNotSeen, httpx, _json, llm_mod, lines, kit) -> None:
    """One ERROR line for a refusal that only a person can fix."""
    (sse, Ep, refuse, code_body, make, msgs, image, no_backoff, call, mark, since, Clock, clocked) = (
        kit.sse, kit.Ep, kit.refuse, kit.code_body, kit.make, kit.msgs, kit.image, kit.no_backoff, kit.call, kit.mark,
        kit.since, kit.Clock, kit.clocked)

    # 9. A refusal that only a person can fix writes one ERROR line for each status and code, at most
    # one in 60 minutes, and the WARN line of each request stays. The body of 2026-11-24, with a marker.
    from ops import error_issues as job

    not_found = {"error": {"message": "The model 'MARKER' does not exist or is not enabled in synthetic settings.",
                           "type": "invalid_request_error", "code": "model_not_found"}}

    def errors_since(m: int) -> list[str]:
        return [text for lvl, text in lines[m:] if lvl == "ERROR"]

    for path in ("chat", "stream"):
        clock = Clock()
        primary, fallback = Ep(respond=refuse(400, not_found)), Ep()
        with patch.object(llm_mod, "time", clocked(clock)):
            c = make(primary, fallback)
            m = mark()
            result = call(c, path)
            first = errors_since(m)
            check(f"s27_{path}_model_not_found_one_error_line",
                  result == "fallback answer" and primary.count == 1 and fallback.count == 1
                  and first == ["Primary model refused for a configuration cause status=400 code=model_not_found model=pm every=3600s"],
                  (result, primary.count, fallback.count, first))
            check(f"s27_{path}_model_not_found_warn_line_stays",
                  len(since(m, "Primary failed error=")) == 1, since(m))
            m = mark()
            clock.now += 3599
            result = call(c, path)
            check(f"s27_{path}_model_not_found_no_second_error_line_in_60_min",
                  result == "fallback answer" and not errors_since(m) and len(since(m, "Primary failed error=")) == 1,
                  (result, errors_since(m), since(m)))
            m = mark()
            clock.now += 2
            call(c, path)
            check(f"s27_{path}_model_not_found_new_error_line_after_60_min", errors_since(m) == first, errors_since(m))

    # HTTP 401 and 403 to LLM_API_KEY: one ERROR line each. A refused key of a group that LLM_API_KEY
    # then passes is no such cause: no ERROR line.
    for status in (401, 403):
        c = make(Ep(respond=refuse(status, {"error": {"message": "Invalid key: MARKER"}})), Ep())
        m = mark()
        call(c, "chat")
        call(c, "chat")
        check(f"s27_{status}_default_key_one_error_line",
              errors_since(m) == [f"Primary model refused for a configuration cause status={status} code=other model=pm every=3600s"],
              errors_since(m))

    # The account of the provider has no money: one ERROR line that tells it, for each status and code that a provider
    # documents (402: DeepSeek, OpenRouter, Anthropic; 429: OpenAI; 400: Alibaba Model Studio). A retry cannot help, also
    # with no fallback.
    for status, code in ((402, "invalid_request_error"), (429, "credit_balance_exhausted"), (400, "Arrearage")):
        for path in ("chat", "stream"):
            body = {"error": {"message": "Insufficient Balance: MARKER", "type": "insufficient_quota", "code": code}}
            c = make(Ep(respond=refuse(status, body)), Ep())
            m = mark()
            answers = [call(c, path), call(c, path)]
            shown_code = "other" if status == 402 else code
            check(f"s27_{path}_{status}_{code}_no_money_one_error_line", answers == ["fallback answer"] * 2 and errors_since(m) == [
                f"Primary model account has no money, top it up status={status} code={shown_code} model=pm every=3600s"],
                (answers, errors_since(m)))
            primary = Ep(respond=refuse(status, body))
            result = call(make(primary), path)
            check(f"s27_{path}_{status}_{code}_no_money_is_not_tried_again", isinstance(result, LLMError) and primary.count == 1,
                  (result, primary.count))

    from app.health import HealthWatch

    def unreachable(_count: int, _streaming: bool) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed") from OSError("synthetic")

    limit = {"error": {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota"}}
    for path in ("chat", "stream"):
        # The fallback cannot be reached: its error has a cause of its own, and the owner still reads which account to top up.
        watch = HealthWatch()
        result = call(make(Ep(respond=refuse(402, {"error": {"message": "Insufficient Balance: MARKER"}})), Ep(respond=unreachable)), path)
        watch.note_failure(result)
        check(f"s27_{path}_no_money_and_no_way_to_the_fallback", isinstance(result, LLMError) and watch.no_money == "pm", (result, watch))
        # Too many tokens in one minute at Alibaba Model Studio: the account has money, and the next try works.
        busy = Ep("primary answer", respond=lambda n, _streaming: refuse(429, limit)(n, _streaming) if n == 1 else None)
        m = mark()
        result = call(make(busy), path)
        check(f"s27_{path}_a_quota_for_one_minute_is_tried_again", result == "primary answer" and busy.count == 2 and not errors_since(m),
              (result, busy.count, errors_since(m)))

    def group_key_refused(req: httpx.Request) -> httpx.Response:
        if req.headers.get("Authorization") == "Bearer gk":
            return httpx.Response(401, json={"error": {"message": "MARKER"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}}], "usage": {}})

    c = LLMClient(api_key="k", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0, api_keys={"reply": "gk"})
    c._vision_state, c._vision_until = "seen", float("inf")
    c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(group_key_refused))
    m = mark()
    result = call(c, "chat")
    check("s27_group_key_refused_then_default_key_passes_no_error_line",
          result == "primary answer" and not errors_since(m) and bool(since(m, "Model key refused group=reply status=401")),
          (result, errors_since(m), since(m)))
    # Other refusals write no ERROR line: a 400 with another code, a 429 (also a spend limit: a top-up does not
    # help), a 503.
    m = mark()
    for status, code in ((400, "image_input_not_supported"), (400, "MARKER_code"), (429, "rate_limit_exceeded"), (429, "project_spend_limit_exceeded"),
                         (503, "server_busy")):
        call(make(Ep(respond=refuse(status, code_body(code))), Ep()), "chat")
    check("s27_other_refusals_no_error_line", not errors_since(m) and len(lines) > m, errors_since(m))
    # The error job makes one class of the line for each status, code and model: one issue, not one an hour.
    classes = {job.class_of("app.llm", f"Primary model refused for a configuration cause status={s} code={k} model={n} every=3600s turn=0123abcd")
               for s, k, n in ((400, "model_not_found", "pm"), (401, "other", "pm"), (404, "model_not_found", "gemini-9-pro"))}
    check("s27_config_refusal_one_error_class", classes == {"app.llm: Primary model refused for a configuration cause"}, classes)
    leaks = [text for _lvl, text in lines if "MARKER" in text]
    check("s27_no_marker_in_any_line", not leaks, leaks)


async def _describe(c, image, LLMError):
    try:
        return await c.describe_image(**image)
    except LLMError as exc:
        return exc


def _s29_kit():
    """The turns of a direct reply with an image, a client with a fake reply model, and calls through it (section 29)."""
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.llm import LLMClient, direct_reply
    from app.reply_model import AnthropicReply

    convo = [
        {"role": "system", "content": "persona"},
        {"role": "system", "content": "rules"},
        {"role": "assistant", "content": "her earlier line"},
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        ]},
    ]

    def make(responses: list | None = None, *, with_reply: bool = True, **timeouts: float):
        limits = {"timeout": 2.0, "total_timeout": 6.0, **timeouts}
        client = LLMClient(
            api_key="k", base_url="https://p", model="primary-model", **limits,
            fallback_base_url="https://f", fallback_model="fallback-model", fallback_api_key="fk",
        )
        primary: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            body = _json.loads(req.content)
            primary.append(body)
            if body.get("stream"):
                frame = _json.dumps({"choices": [{"delta": {"content": "primary answer"}}]})
                return httpx.Response(200, content=f"data: {frame}\n\ndata: [DONE]\n\n".encode())
            body = {"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return httpx.Response(200, json=body)

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        sdk_client = fake.FakeClient(responses)
        if with_reply:
            writer = AnthropicReply(
                sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError,
            )
            client.set_plans({"reply": UsePlan(first=(writer,))})
        rows: list[dict] = []
        client.set_recorder(rows.append)
        return client, primary, sdk_client, rows

    async def ask(client, *, direct: bool, kind: str = "chat", stream: bool = False, pushed: list | None = None,
                  push_error: BaseException | None = None, on_screen: bool = True, convo=convo, **kwargs):
        async def on_text(text: str) -> bool:
            if push_error is not None:
                raise push_error
            if pushed is not None:
                pushed.append(text)
            return on_screen

        async def call():
            if stream:
                return await client.stream(list(convo), on_text=on_text, kind=kind, **kwargs)
            return await client.chat(list(convo), kind=kind, **kwargs)

        if direct:
            with direct_reply():
                return await call()
        return await call()

    def run(coro) -> str:
        """The answer, or the name of the exception that came out of the call."""
        try:
            return asyncio.run(coro)
        except Exception as exc:  # noqa: BLE001 - the test reports any exception as the result
            return f"raised {type(exc).__name__}"

    return convo, make, ask, run


def test_s29_the_reply_model() -> None:
    print("\n--- Section 29: the reply model of the direct replies (REPLY_PROVIDER) ---")
    import sqlite3

    from tests.doubles import fake_anthropic as fake
    from app.llm import direct_reply

    convo, make, ask, run = _s29_kit()

    with patch("logging.Logger.warning") as warned, patch("logging.Logger.info"):
        # 1. A direct reply goes to the reply model; the primary gets nothing.
        client, primary, sdk_client, rows = make([fake.message("claude answer")])
        answer = asyncio.run(ask(client, direct=True))
        check("s29_direct_reply_goes_to_the_reply_model", answer == "claude answer" and not primary, (answer, len(primary)))
        params = sdk_client.requests[0] if sdk_client.requests else {}
        check("s29_request_model_and_effort", params.get("model") == "claude-haiku-5-5"
              and params.get("output_config") == {"effort": "low"} and params.get("max_tokens") == 2000, params.keys())
        check("s29_request_has_no_sampling_or_thinking",
              not {"temperature", "top_p", "top_k", "thinking"} & set(params), sorted(params))
        system = params.get("system") or []
        check("s29_system_blocks_cache_the_persona",
              [b.get("text") for b in system] == ["persona", "rules"]
              and system[0].get("cache_control") == {"type": "ephemeral"} and "cache_control" not in system[1], system)
        turns = params.get("messages") or []
        check("s29_turns_start_and_end_with_user",
              [t["role"] for t in turns] == ["user", "assistant", "user"], [t["role"] for t in turns])
        image = turns[-1]["content"][-1] if turns else {}
        check("s29_image_is_a_base64_block", image == {"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": "QUJD"}}, image)
        row = rows[0] if rows else {}
        check("s29_usage_row_written", row.get("model") == "claude-haiku-5-5" and row.get("status") == "ok"
              and row.get("input_tokens") == 170 and row.get("cached_tokens") == 50 and row.get("output_tokens") == 30
              and row.get("kind") == "chat", row)

        # 2. A join (no direct_reply scope) keeps the primary.
        client, primary, sdk_client, rows = make([fake.message("claude answer")])
        answer = asyncio.run(ask(client, direct=False))
        check("s29_join_keeps_the_primary", answer == "primary answer" and not sdk_client.requests,
              (answer, len(sdk_client.requests)))

        # 3. Another kind in a direct reply keeps the primary.
        client, primary, sdk_client, rows = make()
        answer = asyncio.run(ask(client, direct=True, kind="memory"))
        check("s29_other_kind_keeps_the_primary", answer == "primary answer" and not sdk_client.requests, answer)

        # 4. Unset: no reply model, and the request is the same as before.
        client, primary, _sdk, rows = make(with_reply=False)
        answer = asyncio.run(ask(client, direct=True))
        check("s29_unset_keeps_the_primary", answer == "primary answer" and len(primary) == 1, answer)

        # 5. A refusal, max_tokens before text, an API error or a timeout: the usual path answers.
        cases = {
            "refusal": fake.message("", stop="refusal", category="cyber"),
            "refusal_with_text": fake.message("half", stop="refusal"),
            "max_tokens": fake.message("", stop="max_tokens"),
            "max_tokens_with_text": fake.message("a cut answer", stop="max_tokens"),
            "empty": fake.message(""),
            "status_529": fake.APIStatusError(529),
            "connection": fake.APIConnectionError(),
            "timeout": fake.APITimeoutError(),
            # The errors of the HTTP library while the body is read, and the other SDK errors.
            "read_error": fake.ReadError(),
            "remote_protocol_error": fake.RemoteProtocolError(),
            "read_timeout": fake.ReadTimeout(),
            "http_error": fake.HTTPError(),
            "response_validation_error": fake.APIResponseValidationError(),
            "api_error": fake.APIError(),
        }
        for name, response in cases.items():
            warned.reset_mock()
            client, primary, sdk_client, rows = make([response])
            answer = run(ask(client, direct=True))
            failed = [r for r in rows if r.get("model") == "claude-haiku-5-5"]
            check(f"s29_{name}_goes_to_the_primary", answer == "primary answer" and len(primary) == 1,
                  (answer, len(primary)))
            check(f"s29_{name}_row_and_warn", len(failed) == 1 and failed[0]["status"] == "error"
                  and warned.call_count >= 1, (failed, warned.call_count))
        lines = " ".join(str(c.args[0]) for c in warned.call_args_list)
        check("s29_warn_has_no_chat_text", "look" not in lines and "persona" not in lines, lines[:200])

        # 6. A stream: the text goes to the chat as it comes.
        client, primary, sdk_client, rows = make([fake.message("streamed claude")])
        pushed: list[str] = []
        answer = asyncio.run(ask(client, direct=True, stream=True, pushed=pushed))
        check("s29_stream_answer", answer == "streamed claude" and not primary, (answer, len(primary)))
        check("s29_stream_pushes_the_growing_text", bool(pushed) and pushed[-1] == "streamed claude", pushed)
        # A failure after text went to the chat: a whole sentence stays as the answer; a cut text
        # goes to the primary (`Streamer.finish` then edits the bubble to its answer). No exception.
        after_text = {
            "max_tokens_whole": (fake.message("cut text.", stop="max_tokens"), "cut text."),
            "max_tokens_cut": (fake.message("cut te", stop="max_tokens"), "primary answer"),
            "refusal_whole": (fake.message("不想说。", stop="refusal"), "不想说。"),
            "refusal_cut": (fake.message("half of it", stop="refusal"), "primary answer"),
            "read_error_whole": (fake.Broken("好的，我知道了。", fake.ReadError()), "好的，我知道了。"),
            "read_error_cut": (fake.Broken("好的，我", fake.RemoteProtocolError()), "primary answer"),
            "read_timeout_empty": (fake.Broken("", fake.ReadTimeout()), "primary answer"),
            "api_error_cut": (fake.Broken("so the", fake.APIError()), "primary answer"),
        }
        for name, (response, want) in after_text.items():
            warned.reset_mock()
            client, primary, sdk_client, rows = make([response])
            pushed = []
            answer = run(ask(client, direct=True, stream=True, pushed=pushed))
            check(f"s29_stream_{name}", answer == want and len(primary) == (want == "primary answer"),
                  (answer, len(primary)))
            lines = [c.args[0] for c in warned.call_args_list]
            if name != "read_timeout_empty":
                check(f"s29_stream_{name}_warn", any(line.startswith("Reply model failed after text") for line in lines)
                      and "知道" not in " ".join(map(str, warned.call_args_list)), lines)

        # The same failures with nothing on the screen: the primary answers, also after a whole sentence.
        for name, (response, _want) in after_text.items():
            client, primary, sdk_client, rows = make([response])
            answer = run(ask(client, direct=True, stream=True, on_screen=False))
            check(f"s29_stream_nothing_on_screen_{name}", answer == "primary answer" and len(primary) == 1, (answer, len(primary)))

        # A push error of the chat (the streamer, the store) does not stop the answer; a bug is not hidden.
        client, primary, sdk_client, rows = make([fake.message("streamed claude")])
        answer = run(ask(client, direct=True, stream=True, push_error=sqlite3.OperationalError("locked")))
        check("s29_stream_push_store_error_goes_on", answer == "streamed claude" and not primary, (answer, len(primary)))
        client, primary, sdk_client, rows = make([fake.message("streamed claude")])
        answer = run(ask(client, direct=True, stream=True, push_error=ValueError("bug")))
        check("s29_stream_push_bug_is_not_hidden", answer == "raised ValueError", answer)

        # The time limit: too little time skips the reply model; an image gets LLM_IMAGE_TIMEOUT.
        client, primary, sdk_client, rows = make([fake.message("claude answer")])
        with patch("app.llm.trace") as traced:
            answer = run(ask(client, direct=True, deadline=time.monotonic() + 0.8))
        skipped = [c for c in traced.call_args_list if c.args[:2] == ("reply", "reply model skipped")]
        check("s29_no_time_skips_the_reply_model", answer == "primary answer" and not sdk_client.requests
              and len(skipped) == 1, (answer, len(sdk_client.requests), len(skipped)))
        client, primary, sdk_client, rows = make([fake.message("claude answer")], image_timeout=5.0, total_timeout=20.0)
        answer = run(ask(client, direct=True))
        sent = sdk_client.requests[0].get("timeout") if sdk_client.requests else None
        check("s29_image_request_gets_the_image_timeout", answer == "claude answer" and sent == 5.0, (answer, sent))
        text_only = [convo[0], {"role": "user", "content": "hi"}]
        client, primary, sdk_client, rows = make([fake.message("claude answer")], image_timeout=5.0, total_timeout=20.0)
        answer = run(ask(client, direct=True, convo=text_only))
        sent = sdk_client.requests[0].get("timeout") if sdk_client.requests else None
        check("s29_text_request_gets_the_attempt_timeout", answer == "claude answer" and sent == 2.0, (answer, sent))

        # 7. A tool round (tools given) keeps the primary.
        client, primary, sdk_client, rows = make()

        async def tool_round():
            with direct_reply():
                return await client.chat_with_tools(list(convo), [{"type": "function", "function": {"name": "x"}}])

        content, _calls = asyncio.run(tool_round())
        check("s29_tool_round_keeps_the_primary", content == "primary answer" and not sdk_client.requests, content)


def test_s29_the_cache_breakpoint_and_the_settings() -> None:
    import dataclasses

    from tests.doubles import fake_anthropic as fake
    from app.config import Settings
    from app.main import model_key_values
    from app.persona import build_system_prompt
    from app.providers import plans_for
    from app.reply_model import AnthropicReply, ReplyModelFailed, to_messages_api

    def writer(settings, sdk=None):
        plans, _ = plans_for(settings, sdk=sdk, transport_error=fake.HTTPError)
        return plans["reply"].models[0] if "reply" in plans else None

    convo, make, ask, run = _s29_kit()

    # The cache breakpoint is on the persona: the same block for two replies with other rosters.
    def cached(name: str) -> tuple[list[dict], list[dict]]:
        prompt = build_system_prompt(
            bot_name="Nami", chat_title="Test group", roster=[{"name": name, "msg_count": 3, "note": "a note"}],
            memories=[f"{name} likes tea"],
        )
        system, _turns = to_messages_api([{"role": "system", "content": prompt}, {"role": "user", "content": "hi"}])
        return [b for b in system if "cache_control" in b], [b for b in system if "cache_control" not in b]

    first_cached, first_rest = cached("Alice")
    second_cached, second_rest = cached("Bobby")
    check("s29_cached_block_is_the_same_for_two_rosters", len(first_cached) == 1 and first_cached == second_cached
          and "Alice" not in first_cached[0]["text"], [len(b["text"]) for b in first_cached + second_cached])
    check("s29_roster_is_after_the_breakpoint", len(first_rest) == 1 and "Alice" in first_rest[0]["text"]
          and "Bobby" in second_rest[0]["text"], len(first_rest))

    # 8. The settings: off by default; the key is a secret; no key or no SDK: no reply model.
    base = Settings.load()
    check("s29_default_is_off", base.reply_provider == "" and writer(base) is None, base.reply_provider)
    on = dataclasses.replace(base, reply_provider="anthropic", anthropic_api_key="sk-ant-secret-value", reply_model="")
    sdk = fake.FakeSDK()
    with patch("logging.Logger.info"):
        built = writer(on, sdk)
    check("s29_built_with_the_default_model", isinstance(built, AnthropicReply) and built.model == "claude-haiku-5-5"
          and built.effort == "low", getattr(built, "model", None))
    check("s29_sdk_has_no_retries_and_the_timeout", bool(sdk.built) and sdk.built[0].get("max_retries") == 0
          and sdk.built[0].get("timeout") == float(on.llm_timeout), sdk.built)
    check("s29_no_workspace_no_header", sdk.built[0].get("default_headers") is None, sdk.built[0].get("default_headers"))
    sdk_ws = fake.FakeSDK()
    with patch("logging.Logger.info"):
        writer(dataclasses.replace(on, anthropic_workspace_id="wrkspc_test01"), sdk_ws)
    check("s29_workspace_header", bool(sdk_ws.built)
          and sdk_ws.built[0].get("default_headers") == {"anthropic-workspace-id": "wrkspc_test01"}, sdk_ws.built)
    with patch("logging.Logger.error") as errored:
        none = writer(dataclasses.replace(on, anthropic_api_key=""), sdk)
    check("s29_no_key_no_reply_model", none is None and errored.call_count == 1, errored.call_count)
    check("s29_key_is_redacted", "sk-ant-secret-value" in model_key_values(on))
    try:
        to_messages_api([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
        prefill = False
    except ReplyModelFailed:
        prefill = True
    check("s29_no_prefill_turn_is_sent", prefill)

    # 6. provider_status names the reply model: "" when none is set.
    status_on = make()[0].provider_status()
    status_off = make(with_reply=False)[0].provider_status()
    check("s29_status_names_the_reply_model",
          status_on["reply_model"] == "claude-haiku-5-5", status_on)
    check("s29_status_without_reply_model_is_empty",
          status_off["reply_model"] == "" and status_off["active_model"] == "primary-model", status_off)


def test_s30_the_world_model() -> None:
    print("\n--- Section 30: her world visits ask the reply model (WORLD_MODEL_PROVIDER) ---")
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.llm import LLMClient
    from app.reply_model import THINKING_ROOM, AnthropicReply

    tools = [{"type": "function", "function": {
        "name": "act", "description": "Do one thing.",
        "parameters": {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}}}]
    convo = [{"role": "system", "content": "her world"}, {"role": "user", "content": "(You are in your world now.)"}]

    def tool_use(name: str = "act", args: object = None, ident: str = "toolu_1") -> SimpleNamespace:
        return SimpleNamespace(type="tool_use", id=ident, name=name, input={"action": "look"} if args is None else args)

    def tool_message(*blocks: SimpleNamespace) -> SimpleNamespace:
        base = fake.message("", stop="tool_use")
        base.content = [*base.content, *blocks]
        return base

    def make(responses: list | None = None, *, world: bool = True, replies: bool = False):
        client = LLMClient(
            api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0,
            fallback_base_url="https://f", fallback_model="fallback-model", fallback_api_key="fk",
        )
        primary: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            primary.append(_json.loads(req.content))
            body = {"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            return httpx.Response(200, json=body)

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        sdk_client = fake.FakeClient(responses)
        model = AnthropicReply(
            sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError,
        )
        client.set_plans({use: UsePlan(first=(model,)) for use, on in (("reply", replies), ("world", world)) if on})
        client.world_totals = model.world_totals
        rows: list[dict] = []
        client.set_recorder(rows.append)
        return client, primary, sdk_client, rows

    with patch("logging.Logger.warning") as warned, patch("logging.Logger.info"):
        # Only the world switch is on: a direct reply inside direct_reply() goes to the primary.
        from app.llm import direct_reply

        async def direct(client):
            with direct_reply():
                return await client.chat(list(convo), kind="chat")

        client, primary, sdk_client, _rows = make([fake.message("claude")], replies=False)
        text = asyncio.run(direct(client))
        check("s30_world_switch_does_not_take_direct_replies", text == "primary answer" and not sdk_client.requests
              and client.provider_status()["reply_model"] == "", (text, len(sdk_client.requests)))
        client, primary, sdk_client, _rows = make([fake.message("claude")], replies=True, world=False)
        text = asyncio.run(direct(client))
        check("s30_reply_switch_alone_keeps_replies_on_it", text == "claude" and not primary, text)

        # Off: the primary answers; the reply model gets nothing.
        client, primary, sdk_client, _rows = make([tool_message(tool_use())], world=False)
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30_off_keeps_the_primary", text == "primary answer" and not calls and len(primary) == 1
              and not sdk_client.requests, (text, len(primary), len(sdk_client.requests)))

        # On: a world call goes to the reply model, with the tool in the format of the Messages API.
        client, primary, sdk_client, rows = make([tool_message(tool_use())])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        params = sdk_client.requests[0] if sdk_client.requests else {}
        check("s30_on_asks_the_reply_model", not primary and len(calls) == 1 and calls[0].name == "act"
              and calls[0].id == "toolu_1" and calls[0].arguments == {"action": "look"}, (calls, len(primary)))
        check("s30_tool_schema_is_mapped", params.get("tools") == [{
            "name": "act", "description": "Do one thing.", "input_schema": tools[0]["function"]["parameters"]}],
            params.get("tools"))
        row = rows[0] if rows else {}
        check("s30_usage_row_for_world", row.get("kind") == "world" and row.get("model") == "claude-haiku-5-5"
              and row.get("status") == "ok", row)

        # Round trip: the tool result goes back as a `tool_result` block after the `tool_use` block.
        sdk_client.responses.append(fake.message("done for now"))
        again = [*convo,
                 {"role": "assistant", "content": "", "tool_calls": [
                     {"id": "toolu_1", "type": "function", "function": {"name": "act", "arguments": '{"action": "look"}'}}]},
                 {"role": "tool", "tool_call_id": "toolu_1", "content": "You see grass."}]
        text, calls = asyncio.run(client.chat_with_tools(again, tools, kind="world"))
        turns = sdk_client.requests[1]["messages"] if len(sdk_client.requests) > 1 else []
        check("s30_round_trip_maps_both_blocks", text == "done for now" and not calls
              and [t["role"] for t in turns] == ["user", "assistant", "user"]
              and turns[1]["content"] == [{"type": "tool_use", "id": "toolu_1", "name": "act", "input": {"action": "look"}}]
              and turns[2]["content"] == [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "You see grass."}],
              turns)

        # A tool_use block with an input that is not an object is dropped, also when it is the text of an object.
        client, primary, sdk_client, _rows = make([tool_message(tool_use(args="x"), tool_use(args='{"action": "look"}'), tool_use(ident="toolu_2"))])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30_bad_tool_use_block_is_dropped", [c.id for c in calls] == ["toolu_2"], calls)

        # An input with too many levels is dropped too, and the other call stays.
        deep = _json.loads('{"a": ' * 2000 + "1" + "}" * 2000)
        client, primary, sdk_client, _rows = make([tool_message(tool_use(args=deep), tool_use(ident="toolu_2"))])
        try:
            got = [c.id for c in asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))[1]]
        except RecursionError as exc:
            got = repr(exc)
        check("s30_a_deep_tool_use_block_is_dropped", got == ["toolu_2"], got)

        # The note call (no tools, json_mode) goes to the reply model too.
        client, primary, sdk_client, _rows = make([fake.message('{"note": "x"}')])
        text = asyncio.run(client.chat(list(convo), kind="world", json_mode=True))
        check("s30_note_call_goes_to_the_reply_model", text == '{"note": "x"}' and not primary, (text, len(primary)))

        # A call of another kind keeps the primary, also when the setting is on.
        client, primary, sdk_client, _rows = make([fake.message("claude")])
        text = asyncio.run(client.chat(list(convo), kind="chat"))
        check("s30_other_kinds_keep_the_primary", text == "primary answer" and not sdk_client.requests, text)

        # The note call: a JSON rule in the system, the fence stripped, the max_tokens of the caller.
        client, primary, sdk_client, _rows = make([fake.message('```json\n{"note": "x"}\n```')])
        text = asyncio.run(client.chat(list(convo), kind="world", json_mode=True, max_tokens=400))
        params = sdk_client.requests[0] if sdk_client.requests else {}
        check("s30_json_mode_gets_a_rule_and_no_fence", text == '{"note": "x"}'
              and "one JSON object" in str((params.get("system") or [{}])[-1].get("text")), (text, params.get("system")))
        check("s30_caller_max_tokens_is_used", params.get("max_tokens") == 400 + THINKING_ROOM, params.get("max_tokens"))

        # A cut (max_tokens) with a whole tool call: the call is used.
        cut = tool_message(tool_use())
        cut.stop_reason = "max_tokens"
        client, primary, sdk_client, _rows = make([cut])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world", max_tokens=300))
        check("s30_cut_with_a_whole_call_is_used", len(calls) == 1 and not primary, (calls, len(primary)))

        # Tool ids: a missing or foreign id gets a valid unique one, the same in call and result.
        from app.reply_model import to_messages_api
        hist = [*convo]
        for raw in ("", "bad id!", "dup", "dup"):
            hist.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": raw, "type": "function", "function": {"name": "act", "arguments": "{}"}}]})
            hist.append({"role": "tool", "tool_call_id": raw, "content": "ok"})
        _sys, hturns = to_messages_api([*hist, {"role": "user", "content": "go"}])
        uses = [b["id"] for t in hturns for b in t["content"] if b["type"] == "tool_use"]
        results = [b["tool_use_id"] for t in hturns for b in t["content"] if b["type"] == "tool_result"]
        import re as _re
        check("s30_tool_ids_are_valid_unique_and_paired", len(set(uses)) == 4 and uses == results
              and all(_re.match(r"^[A-Za-z0-9_-]+$", i) for i in uses), (uses, results))
        client, _p, _sdk, _r = make([tool_message(tool_use(ident=""))])
        _t, c1 = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        client, _p, _sdk, _r = make([tool_message(tool_use(ident=""))])
        _t, c2 = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30_new_blocks_without_id_get_unique_ids", c1[0].id and c1[0].id != c2[0].id, (c1, c2))

        # World calls count apart from the replies.
        client, _p, _sdk, _r = make([tool_message(tool_use())])
        asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30_world_totals_are_separate", client.world_totals.calls == 1, client.world_totals.calls)

        # No time: skipped, and the next calls skip it too.
        client, primary, sdk_client, _rows = make([fake.message("claude")])
        asyncio.run(client.chat(list(convo), kind="world", deadline=time.monotonic() + 0.5))
        text = asyncio.run(client.chat(list(convo), kind="world"))
        check("s30_no_time_starts_the_skip", text == "primary answer" and not sdk_client.requests, len(sdk_client.requests))

        # An error of the reply model: the primary answers this call, and the next calls skip the
        # reply model for a while; an error row is written.
        client, primary, sdk_client, rows = make([fake.APIStatusError(529)])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        first = (text, len(primary), len(sdk_client.requests))
        text2, _ = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30_error_goes_to_the_primary", first == ("primary answer", 1, 1), first)
        check("s30_next_calls_skip_after_an_error", text2 == "primary answer" and len(primary) == 2
              and len(sdk_client.requests) == 1, (len(primary), len(sdk_client.requests)))
        check("s30_error_warns_as_world_model", any(
            str(c.args[0]).startswith("World model failed") for c in warned.call_args_list), warned.call_args_list[-1:])
        check("s30_error_row_written", any(r.get("status") == "error" and r.get("model") == "claude-haiku-5-5"
                                           for r in rows), rows)


def test_s30b_the_world_model_as_the_second_model() -> None:
    """With WORLD_MODEL_ORDER=second the primary answers each call of a visit; the world model answers
    only when the primary fails, before the fallback. Haiku as the first model rested in each visit."""
    print("\n--- Section 30b: the world model as the second model (WORLD_MODEL_ORDER) ---")
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.config import Settings
    from app.llm import LLMClient
    from app.reply_model import AnthropicReply

    tools = [{"type": "function", "function": {
        "name": "act", "description": "Do one thing.",
        "parameters": {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}}}]
    convo = [{"role": "system", "content": "her world"}, {"role": "user", "content": "(You are in your world now.)"}]

    def tool_message() -> SimpleNamespace:
        base = fake.message("", stop="tool_use")
        base.content = [*base.content, SimpleNamespace(type="tool_use", id="toolu_1", name="act", input={"action": "look"})]
        return base

    def make(primary_ok: bool, responses: list):
        client = LLMClient(
            api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0,
            fallback_base_url="https://f", fallback_model="fallback-model", fallback_api_key="fk",
        )
        seen = {"primary": 0, "fallback": 0}

        def answer(name: str):
            def handler(req: httpx.Request) -> httpx.Response:
                seen[name] += 1
                if name == "primary" and not primary_ok:
                    return httpx.Response(500, json={"error": {"message": "down"}})
                body = {"choices": [{"message": {"content": f"{name} answer"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                return httpx.Response(200, json=body)
            return handler

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(answer("primary")))
        client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=httpx.MockTransport(answer("fallback")))
        sdk_client = fake.FakeClient(responses)
        model = AnthropicReply(sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError)
        client.set_plans({"world": UsePlan(second=(model,))})
        client.world_totals = model.world_totals
        client.set_recorder(lambda row: None)
        return client, seen, sdk_client

    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        client, seen, sdk_client = make(True, [tool_message()])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30b_primary_answers_first", text == "primary answer" and not calls and seen["primary"] >= 1
              and not sdk_client.requests, (text, seen, len(sdk_client.requests)))

        client, seen, sdk_client = make(False, [tool_message()])
        text, calls = asyncio.run(client.chat_with_tools(list(convo), tools, kind="world"))
        check("s30b_world_model_when_the_primary_fails", len(calls) == 1 and calls[0].name == "act"
              and len(sdk_client.requests) == 1 and seen["fallback"] == 0, (text, calls, seen, len(sdk_client.requests)))

        client, seen, sdk_client = make(False, [fake.message('{"did": "x"}')])
        note = asyncio.run(client.chat(list(convo), kind="world", json_mode=True))
        check("s30b_the_note_has_the_same_order", '"did"' in str(note) and len(sdk_client.requests) == 1
              and seen["fallback"] == 0, (note, seen))

    saved = os.environ.get("WORLD_MODEL_ORDER")
    try:
        os.environ["WORLD_MODEL_ORDER"] = "Second"
        check("s30b_the_setting_is_read", Settings.load().world_model_order == "second")
        os.environ["WORLD_MODEL_ORDER"] = "third"
        check("s30b_a_value_that_is_not_an_order_is_a_problem",
              any("WORLD_MODEL_ORDER" in p for p in Settings.load().validate()), "")
        os.environ.pop("WORLD_MODEL_ORDER")
        check("s30b_the_default_is_first", Settings.load().world_model_order == "first")
    finally:
        if saved is None:
            os.environ.pop("WORLD_MODEL_ORDER", None)
        else:
            os.environ["WORLD_MODEL_ORDER"] = saved


def test_s30c_one_table_of_model_orders() -> None:
    """Settings reject an unknown order. The client rejects an unknown use."""
    import dataclasses

    from app.config import Settings
    from app.llm import LLMClient

    invalid = dataclasses.replace(Settings.load(), world_model_order="third")
    check("s30c_unknown_order_refused_world", "WORLD_MODEL_ORDER must be first or second" in invalid.validate())
    client = LLMClient(api_key="k", base_url="https://p.mock", model="pm")
    try:
        client.set_plans({"replies": UsePlan()})
        refused = False
    except ValueError:
        refused = True
    check("s30c_unknown_order_refused_replies", refused)
    client.set_plans({"world": UsePlan(first=(object(),))})
    status = client.provider_status()
    check("s30c_world_only_is_not_the_reply_model", client.reply_model is None and not client.reply_model_active()
          and status["reply_model"] == "" and status["second_model"] == "", status)
    client.set_plans({})
    check("s30c_no_model_no_use", client.reply_model is None, "")
    asyncio.run(client.aclose())


def test_s31_the_cli_gives_the_lines_of_one_turn() -> None:
    """`nami_cli.py logs --turn` gives each line of one turn, with its recorder lines, and no other line."""
    print("\n--- S31: the lines of one turn from a shell ---")
    import contextlib
    import io
    import json
    import tempfile
    from pathlib import Path

    eval_dir = str(Path(ROOT) / "tests" / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    # The recorder lines come from the real recorder (`app/trace.py`), so a change of their form reaches this test.
    from app import trace

    def dump(turn: str, kind_chat: int, *whats: tuple[str, str]) -> list[str]:
        trace.recorder_reset()
        token = trace._TURN.set((turn, "reply", kind_chat))
        try:
            for topic, what in whats:
                trace.trace(topic, what, chat=kind_chat)
        finally:
            trace._TURN.reset(token)
        return [f"11-19 10:00:07 WARNING nami.recorder: {line}" for line in trace.dump_recorder(turn, "reply", "tgbot", kind_chat)]

    dump_other = dump("bbbb2222", -100456, ("reply", "other turn"))
    dump_this = dump("aaaa1111", -100123, ("reply", "gates passed"), ("prompt", "sizes"))
    trace.recorder_reset()
    check("s31_the_recorder_gave_its_lines", len(dump_other) == 2 and len(dump_this) == 3, dump_other + dump_this)

    with tempfile.TemporaryDirectory() as folder:
        logs = Path(folder)
        (logs / "app.log").write_text(
            "11-19 10:00:03 INFO    tgbot: Reply sent chat=-100123 bubbles=2 turn=aaaa1111\n"
            "11-19 10:00:04 INFO    tgbot: Reply sent chat=-100456 bubbles=1 turn=bbbb2222\n"
            "11-19 10:00:05 INFO    app.main: Heartbeat written\n",
            encoding="utf-8",
        )
        (logs / "app.log.1").write_text(
            "11-19 10:00:01 INFO    tgbot: Batch taken chat=-100123 turn=aaaa1111\n", encoding="utf-8",
        )
        (logs / "debug.log").write_text(
            "11-19 10:00:02 [reply] gates passed chat=-100123 turn=aaaa1111\n"
            "11-19 10:00:02 [reply] gates passed chat=-100456 turn=bbbb2222\n",
            encoding="utf-8",
        )
        (logs / "errors.log").write_text(
            "\n".join(dump_other) + "\n"
            "11-19 10:00:07 ERROR   tgbot: Reply lost chat=-100123 turn=aaaa1111\n"
            + "\n".join(dump_this) + "\n"
            "11-19 10:00:08 WARNING app.looplag: Event loop stalled took=300ms\n",
            encoding="utf-8",
        )
        (logs / "notes.txt").write_text("11-19 10:00:00 a line of a different file turn=aaaa1111\n", encoding="utf-8")

        got = nami_cli.logs("aaaa1111", folder)
        lines = [item["line"] for item in got["lines"]]
        check("s31_each_line_of_the_turn", len(lines) == 7, lines)
        check("s31_in_time_order", lines == sorted(lines, key=lambda line: line[:14]) and "Batch taken" in lines[0], lines)
        check("s31_no_line_of_a_different_turn", not any("-100456" in line or "bbbb2222" in line for line in lines), lines)
        check("s31_the_recorder_lines_of_the_turn",
              sum("recorder:" in line for line in lines) == 3 and any("[prompt] sizes" in line for line in lines), lines)
        check("s31_no_line_after_the_dump", not any("stalled" in line or "Heartbeat" in line for line in lines), lines)
        check("s31_only_the_log_files", "notes.txt" not in got["files"] and "app.log.1" in got["files"], got["files"])
        other = [item["line"] for item in nami_cli.logs("bbbb2222", folder)["lines"]]
        check("s31_the_other_turn_has_its_own_dump",
              len(other) == 4 and any("other turn" in line for line in other) and not any("-100123" in line for line in other),
              other)

        def run(argv: list[str]) -> tuple[int, dict]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = nami_cli.main(argv)
            return code, json.loads(out.getvalue())

        code, shown = run(["logs", "--turn", "aaaa1111", "--dir", folder, "--json"])
        check("s31_json_output", code == 0 and len(shown["lines"]) == 7 and shown["turn"] == "aaaa1111", shown)
        code, shown = run(["logs", "--turn", "not-an-id", "--dir", folder, "--json"])
        check("s31_a_bad_id_gives_the_next_step", code == 2 and shown.get("next") and "turn ID" in shown.get("error", ""), shown)
        code, shown = run(["logs", "--turn", "aaaa1111", "--dir", str(logs / "absent"), "--json"])
        check("s31_no_folder_gives_the_next_step", code == 2 and "--dir" in shown.get("next", ""), shown)


def test_a_cooldown_needs_only_one_other_model() -> None:
    """The primary is down. With the fallback or a second model it gets a cooldown; with neither,
    each request asks it."""
    print("\n--- A cooldown of the primary with a second model and no fallback ---")

    import httpx

    import app.llm as llm_mod
    from app.llm import LLMClient, PrimaryUnavailable, direct_reply
    from app.llm_types import LLMError, UsePlan

    asked: list[str] = []
    refusal = (429, "rate_limit_exceeded")
    plain = (400, "")

    limits: list[float] = []

    class Second:
        model = "second-model"
        works = True

        async def answer_with_tools(self, messages, tools, *, limit, **more):
            asked.append("second")
            limits.append(limit)
            if not self.works:
                raise LLMError("No answer from the reply model")
            return "second answer", [], {}

    def make(*, use: str = "reply", second: bool = True, cooldown: float = 0.0, timeout: float = 5.0, **more):
        state = {"primary": refusal}
        model = Second()

        def primary(req: httpx.Request) -> httpx.Response:
            asked.append("primary")
            if state["primary"] is None:
                return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"},
                                                              "finish_reason": "stop"}], "usage": {}})
            status, code = state["primary"]
            return httpx.Response(status, json={"error": {"code": code, "message": "synthetic"}})

        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=timeout, total_timeout=20.0,
                           fallback_cooldown=cooldown, primary_wait=3.0, **more)
        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(primary))
        if second:
            client.set_plans({use: UsePlan(second=(model,))})
        return client, state, model

    async def ask(client, kind: str = "chat", **more) -> tuple[str, list[str]]:
        asked.clear()
        with direct_reply(kinds=("chat",) if kind == "chat" else ()):
            try:
                answer = await client.chat([{"role": "user", "content": "在吗"}], kind=kind, thinking=False, **more)
            except LLMError:
                answer = ""
        return answer, list(asked)

    def in_cooldown(client) -> tuple[bool, str]:
        status = client.provider_status()
        return status["primary_in_cooldown"], status["active_model"]

    async def run() -> None:
        # A refusal of the primary: the next reply asks the second model alone.
        client, state, model = make()
        await ask(client)
        got = await ask(client)
        check("cooldown_second_after_a_refusal", got == ("second answer", ["second"]), got)
        check("cooldown_second_status_names_it", in_cooldown(client) == (True, "second-model"), in_cooldown(client))
        # The second model leaves the settings during the cooldown: a reply asks the primary again, and
        # the status shows no cooldown.
        client.set_plans({})
        check("cooldown_no_status_after_the_second_left", in_cooldown(client) == (False, "primary-model"), in_cooldown(client))
        client.set_plans({"reply": UsePlan(second=(model,))})
        # A call that the second model cannot take still asks the primary, and the cooldown stays.
        state["primary"] = None
        got = await ask(client, json_mode=True)
        check("cooldown_a_json_reply_asks_the_primary", got == ("primary answer", ["primary"]), got)
        got = await ask(client)
        check("cooldown_stays_after_a_json_reply", got == ("second answer", ["second"]), got)
        # The second model fails in the cooldown: the primary gets the reply, and the cooldown ends.
        model.works = False
        got = await ask(client)
        check("cooldown_the_primary_after_a_failed_second", got == ("primary answer", ["second", "primary"]), got)
        check("cooldown_ends_after_a_failed_second", in_cooldown(client) == (False, "primary-model"), in_cooldown(client))

        # A second model that hangs in the cooldown leaves time for the primary. After a failed primary it is the last one.
        client, state, model = make(timeout=20.0)
        limits.clear()
        await ask(client)
        await ask(client)
        check("cooldown_time_is_left_for_the_primary", limits[0] > 15 and limits[1] <= 10, limits)

        # LLM_FALLBACK_COOLDOWN: also an answer of the second model starts it.
        client, state, model = make(cooldown=300.0)
        state["primary"] = plain
        await ask(client)
        got = await ask(client)
        check("cooldown_second_after_its_answer", got == ("second answer", ["second"]), got)

        # LLM_FALLBACK_COOLDOWN: also 3 failures in a row start it.
        client, state, model = make(cooldown=300.0)
        state["primary"] = plain
        model.works = False
        for _ in range(3):
            await ask(client)
        got = await ask(client)
        check("cooldown_second_after_3_failures", got == ("", ["second", "primary"]), got)

        # A call with no next model counts its failures, and starts no cooldown for the other calls.
        client, state, model = make(cooldown=300.0)
        state["primary"] = plain
        for _ in range(3):
            await ask(client, json_mode=True)
        got = await ask(client)
        check("cooldown_none_from_calls_with_no_next_model", got == ("second answer", ["primary", "second"]), got)

        # A reply plan with no fallback, next to a configured one: the second model is the next model.
        client, state, model = make(second=False, fallback_base_url="https://f", fallback_model="backup-model",
                                    fallback_api_key="fk")
        client.set_plans({"reply": UsePlan(second=(model,), fallback=False)})
        await ask(client)
        got = await ask(client)
        check("cooldown_second_of_a_plan_with_no_fallback", got == ("second answer", ["second"])
              and in_cooldown(client) == (True, "second-model"), (got, in_cooldown(client)))

        # A world visit with a second model has the same cooldown.
        client, state, model = make(use="world")
        await ask(client, kind="world")
        got = await ask(client, kind="world")
        check("cooldown_second_of_the_world", got == ("second answer", ["second"]), got)

        # No other model: each request asks the primary, and no cooldown shows.
        client, state, model = make(second=False, cooldown=300.0)
        warning.reset_mock()
        info.reset_mock()
        for _ in range(4):
            got = await ask(client)
        check("cooldown_none_with_no_other_model", "primary" in got[1] and in_cooldown(client) == (False, "primary-model"),
              (got, in_cooldown(client)))
        check("cooldown_no_line_with_no_other_model", not any("in cooldown after" in str(c.args[0]) for c in said()), said())

        # A photo: the description gets the short wait when a reply model can write the reply.
        for second, want in ((True, PrimaryUnavailable), (False, LLMError)):
            client, state, model = make(second=second)
            state["primary"] = (503, "")
            await ask(client)
            try:
                await client.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AA==")
                raised = None
            except LLMError as exc:
                raised = type(exc)
            check(f"cooldown_photo_wait_second_{second}".lower(), raised is want, raised)
        # A model of its own for images has the usual time, also when the primary is away.
        client, state, model = make(timeout=20.0)
        client.set_plans({"reply": UsePlan(second=(model,)), "vision": UsePlan(first=(model,))})
        state["primary"] = (503, "")
        await ask(client)
        limits.clear()
        with contextlib.suppress(LLMError):
            await client.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AA==")
        check("cooldown_photo_of_its_own_model_has_the_usual_time", limits and max(limits) > 3.0, limits)
        # A cooldown of the background work does not send the colour probe of the primary to the second model.
        client, state, model = make(cooldown=300.0)
        client.set_plans({"background": UsePlan(second=(model,)), "vision": UsePlan(second=(model,))})
        await ask(client, kind="summary")
        state["primary"] = None
        asked.clear()
        with contextlib.suppress(LLMError):
            await client.describe_image(system="s", prompt="p", data_url="data:image/png;base64,AA==")
        check("cooldown_the_probe_asks_the_primary", asked and set(asked) == {"primary"}, asked)

    with patch.object(llm_mod.log, "warning") as warning, patch.object(llm_mod.log, "info") as info, \
            patch("asyncio.sleep", new=AsyncMock()):
        def said() -> list:
            return warning.call_args_list + info.call_args_list

        asyncio.run(run())


def test_s35_the_errors_become_issues() -> None:
    """`ops/error_issues.py` reads the new ERROR lines, groups them by class, and makes or updates
    one issue for each class with metadata only."""
    print("\n--- S35: production errors become issues ---")
    import json
    import os
    import tempfile
    from pathlib import Path

    from ops import error_issues as job

    safe = job.safe_line('app.x: Reply lost chat=-1001234567 user=123456789 text=hello"world error=LLMError model=gemini-3.8-flash-low '
                         "note='a secret' took=258")
    check("s35_ids_of_production_are_masked", "1234567" not in safe and "123456789" not in safe and safe.count("<id>") == 2, safe)
    check("s35_an_id_before_a_period_is_masked", job.safe_line("app.x: failed for chat -1001234567.") == "app.x: failed for chat <id>.",
          job.safe_line("app.x: failed for chat -1001234567."))
    check("s35_short_tokens_stay", "error=LLMError" in safe and "model=gemini-3.8-flash-low" in safe and "took=258" in safe, safe)
    check("s35_quoted_text_is_only_its_length", "a secret" not in safe and "note=<8_chars>" in safe and "hello" not in safe, safe)
    named = job.safe_line("app.x: Sticker failed name=Lin title=Tea query=x chat_kind=group")
    check("s35_a_name_or_a_text_is_only_its_length", "Lin" not in named and "Tea" not in named and "name=<3 chars>" in named
          and "query=<1 chars>" in named and "chat_kind=group" in named, named)
    cut = job.safe_line("app.x: Reply lost name=Lin 你好 more")
    check("s35_a_line_is_cut_at_text_that_is_not_ascii", "你好" not in cut and cut.endswith("<cut: not ASCII>"), cut)
    sample = job.safe_sample("aiogram.event", "Failed - TelegramBadRequest: Bad Request: message text is: hello there chat=-1001234567")
    check("s35_the_sample_has_no_free_text", "hello" not in sample and "there" not in sample and "TelegramBadRequest" in sample
          and "chat=<id>" in sample, sample)
    check("s35_one_class_for_lines_that_differ_in_values",
          job.class_of("app.handlers.core", "Reply flush failed chat=-100123 turn=aaaa1111")
          == job.class_of("app.handlers.core", "Reply flush failed chat=-100456") == "app.handlers.core: Reply flush failed",
          job.class_of("app.handlers.core", "Reply flush failed chat=-100123 turn=aaaa1111"))

    # The recorder dump of app/trace.py: a head line with the turn, then its lines (with no turn= of their own).
    lines = [
        "11-21 08:00:01 ERROR   app.handlers.core: Reply flush failed chat=-100123 turn=aaaa1111",
        "11-21 08:00:01 WARNING nami.recorder: recorder: dump lines=2 turn=aaaa1111 kind=reply chat=-100123 after=app.handlers.core",
        "11-21 08:00:01 WARNING nami.recorder: recorder: -2.0s [reply] start chat=-100123 mode=group",
        "11-21 08:00:01 WARNING nami.recorder: recorder: -0.5s [reply] model took_ms=812",
        "11-21 08:00:02 WARNING nami.recorder: recorder: dump lines=1 turn=- kind=- chat=- after=aiogram",
        "11-21 08:00:02 WARNING nami.recorder: recorder: -9.0s [world] look",
        "11-21 08:05:00 ERROR   app.handlers.core: Reply flush failed chat=-100456 turn=bbbb2222",
        "11-21 08:06:00 ERROR   aiogram.dispatcher: Failed to fetch updates - TelegramServerError: Bad Gateway",
        "11-21 08:06:01 INFO    app.main: Reply sent chat=-100123",
        "a traceback line with no time",
    ]
    classes = job.group(lines)
    flush = classes["app.handlers.core: Reply flush failed"]
    check("s35_errors_are_counted_by_class", len(classes) == 2 and flush.count == 2 and flush.turns == ["aaaa1111", "bbbb2222"]
          and (flush.first, flush.last) == ("11-21 08:00:01", "11-21 08:05:00"), {k: v.count for k, v in classes.items()})
    check("s35_the_recorder_lines_of_the_dump_of_the_turn", flush.recorder == [
        "turn aaaa1111", "-2.0s [reply] start chat=<id> mode=group", "-0.5s [reply] model took_ms=812"], flush.recorder)

    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "errors.log"
        log.write_text(lines[0] + "\n" + "11-21 08:09:00 ERROR   app.x: half", encoding="utf-8")
        first, state = job.read_new(log, {})
        check("s35_only_whole_lines_are_read", first == [lines[0]] and state["offset"] == len(lines[0]) + 1, [first, state])
        with log.open("a", encoding="utf-8") as handle:
            handle.write(" line\n")
        second, state = job.read_new(log, state)
        check("s35_the_next_run_reads_from_the_offset", second == ["11-21 08:09:00 ERROR   app.x: half line"], second)
        # Rotation: the old file is errors.log.1 with the old inode; its rest is read first.
        with log.open("a", encoding="utf-8") as handle:
            handle.write("11-21 08:10:00 ERROR   app.x: before the rotation\n")
        os.replace(log, log.with_name("errors.log.1"))
        log.write_text("11-21 09:00:00 ERROR   app.y: new file\n", encoding="utf-8")
        rotated, state = job.read_new(log, state)
        check("s35_after_a_rotation_the_rest_of_the_old_file_is_read", rotated == [
            "11-21 08:10:00 ERROR   app.x: before the rotation", "11-21 09:00:00 ERROR   app.y: new file"], rotated)

        # Runs with a fake gh.
        calls: list[list[str]] = []
        fail_on: dict = {"create": False}

        def gh(args: list[str]) -> str:
            calls.append(args)
            if args[:2] == ["issue", "list"]:
                return json.dumps([{"number": 77, "body": "x " + job.MARK.format(job.digest("app.handlers.core: Reply flush failed"))}])
            if args[:2] == ["issue", "create"]:
                if fail_on["create"]:
                    raise OSError("synthetic")
                return "https://github.com/x/y/issues/90\n"
            return ""

        state_file = Path(tmp) / "run" / "state.json"
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out = job.run_once(log, state_file, gh, "x/y")
        check("s35_the_first_run_posts_nothing", code == 0 and calls == []
              and json.loads(state_file.read_text())["offset"] == log.stat().st_size, out)
        with log.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines[:8]) + "\n")
        fail_on["create"] = True
        code, out = job.run_once(log, state_file, gh, "x/y")
        commented = [c for c in calls if c[:2] == ["issue", "comment"]]
        pending = [c["key"] for c in json.loads(state_file.read_text())["pending"]]
        check("s35_a_failure_keeps_the_classes_not_posted", code == 1 and len(commented) == 1 and commented[0][2] == "77"
              and pending == ["aiogram.dispatcher: Failed to fetch updates"], [code, pending, out])
        fail_on["create"] = False
        calls.clear()
        code, out = job.run_once(log, state_file, gh, "x/y")
        created = [c for c in calls if c[:2] == ["issue", "create"]]
        check("s35_the_next_run_posts_only_what_waits", code == 0 and len(created) == 1
              and not [c for c in calls if c[:2] == ["issue", "comment"]]
              and json.loads(state_file.read_text())["pending"] == [], [code, out])
        body = created[0][created[0].index("--body") + 1] if created else ""
        check("s35_a_new_class_has_its_label_and_mark", ["label", "create", job.LABEL] == calls[1][:3] and job.LABEL in created[0]
              and job.MARK.format(job.digest("aiogram.dispatcher: Failed to fetch updates")) in body, calls[:2])
        check("s35_no_id_of_production_is_posted", all("-100123" not in " ".join(c) and "-100456" not in " ".join(c) for c in calls), calls)
        note = commented[0][commented[0].index("--body") + 1] if commented else ""
        check("s35_a_comment_has_the_recorder_lines_of_its_turn", "-2.0s [reply] start chat=<id> mode=group" in note
              and "`bbbb2222`" in note and "<!--" not in note, note)
        # The limit: the classes over it wait in the state.
        with log.open("a", encoding="utf-8") as handle:
            handle.write("".join(f"11-21 10:0{i}:00 ERROR   app.z{i}: Thing {i} failed\n" for i in range(3)))
        calls.clear()
        code, out = job.run_once(log, state_file, gh, "x/y", limit=2)
        check("s35_the_posts_have_a_limit", code == 0 and len([c for c in calls if c[:2] == ["issue", "create"]]) == 2
              and len(json.loads(state_file.read_text())["pending"]) == 1, out)
        check("s35_a_missing_log_is_told", job.run_once(Path(tmp) / "absent.log", state_file, gh, "x/y")[1][0].startswith("error_issues: no log"), "")


def _error_job_install(home):
    import hashlib
    import json
    import sqlite3

    uid = int(os.environ["SUDO_UID"])
    home.chmod(0o755)
    ops, data = home / "ops", home / "data"
    ops.mkdir(mode=0o700)
    for name in ("error_issues.py", "backup_user.py", "verify_open_source_clean.py"):
        shutil.copyfile(Path(ROOT) / "ops" / name, ops / name)
    sys.path.insert(0, str(ops))
    os.environ["OPS_HOME"] = str(ops)
    import backup_user
    import error_issues as job

    (home / ".env").write_text("ERROR_ISSUES_REPO=x/y\nMUTED_NAMES=Sunrise\n")
    (home / ".env").chmod(0o600)
    log, state = data / "logs/errors.log", home / "run/error_issues.json"
    log.parent.mkdir(parents=True)
    os.chown(data, uid, uid)
    log.touch()
    (data / "env_override.json").write_text('{"MUTED_NAMES":"Sunset"}')
    calls, trace = [], (home / "trace").open("ab", buffering=0)

    def audit(event, args):
        if event == "sqlite3.connect" or (event == "open" and isinstance(args[0], str) and args[0].startswith(str(home))):
            name = "bot.db" if event == "sqlite3.connect" else Path(args[0]).name
            if event == "open" and name != "error_issues.tmp" and not str(args[1]).startswith("r"):
                return
            if name in {"bot.db", "errors.log", "errors.log.1", "env_override.json", ".env", "error_issues.tmp"}:
                trace.write(f"{name}:{os.geteuid()}\n".encode())

    def gh(args):
        calls.append(args)
        trace.write(f"gh:{os.geteuid()}\n".encode())
        return "[]" if args[1] == "list" else "/issues/7"

    job.gh = gh
    db = data / "bot.db"
    with sqlite3.connect(db) as con:
        con.executescript("CREATE TABLE plans(kind,key,payload); CREATE TABLE profiles(name,username); CREATE TABLE messages(name);")
        reports = [dict(id=f"{n:012x}", ts=1800000000, place="tool", what=what, expected="A file", chat="none", turn="abcd1234")
                   for n, what in enumerate(("Missing file", "Sunrise", "Sunset"))]
        con.execute("INSERT INTO plans VALUES ('bug_report','sent',?)", (json.dumps(reports),))
    con.close()
    db.rename(home / "offline")
    sys.addaudithook(audit)
    assert job.main([]) == 0 and not calls
    log.write_text("01-01 00:01:00 ERROR app.x: Broken turn=aaaa1111\n")
    assert job.main([]) == 0
    with log.open("a") as handle:
        handle.write("01-01 00:02:00 ERROR app.y: Lost\n")
    log.rename(log.with_name("errors.log.1"))
    log.write_text("01-01 00:03:00 ERROR app.z: Late\n")
    (home / "offline").rename(db)
    assert job.main([]) == 0
    report_state = job.load_state(state)["reports"]
    assert sorted(report_state.values()) == ["posted #7", "refused muted_name", "refused muted_name"]
    digest = hashlib.sha256(json.dumps(calls).encode()).hexdigest()
    seen = set((home / "trace").read_text().splitlines())
    print("posts", digest, "opens", sorted(seen))
    expected = {f"{p}:{uid}" for p in ("bot.db", "errors.log", "errors.log.1", "env_override.json")}
    expected.update({"gh:0", ".env:0", "error_issues.tmp:0"})
    # The complete gh argument vectors on this fixture before the credential change.
    same_posts = digest == "4392844eb5b49932ea14ad32e449477909ba7208b0aab6c8cec8ca85f3d74995"
    check("s35_data_reader_and_host", seen == expected and state.stat().st_uid == 0 and same_posts,
          (seen, digest), raise_on_fail=False)
    before = state.read_bytes(), len(calls)
    with patch.object(backup_user, "run", return_value={"inode": True, "offset": -1, "lines": [7]}):
        check("s35_invalid_worker_response", job.main([]) == 1 and before == (state.read_bytes(), len(calls)), raise_on_fail=False)
    with patch.object(job, "backup_user", None, create=True), contextlib.redirect_stderr(io.StringIO()) as warning:
        check("s35_partial_upgrade", job.main([]) == 1 and "copy the full ops/ folder" in warning.getvalue()
              and before == (state.read_bytes(), len(calls)), raise_on_fail=False)
    home.chmod(0o700)
    with contextlib.redirect_stderr(io.StringIO()) as warning:
        check("s35_host_layout_notice", job.main([]) == 0 and warning.getvalue().count("keeps uid=0") == 1,
              raise_on_fail=False)
    home.chmod(0o755)
    # A successful run saves the same state with the reports key first.
    assert (json.loads(before[0]), before[1]) == (job.load_state(state), len(calls))
    before = state.read_bytes(), len(calls)
    with patch.object(job, "MAX_READ_BYTES", 8):
        check("s35_worker_response_limit", job.main([]) == 1 and before == (state.read_bytes(), len(calls)), raise_on_fail=False)
    _error_job_sources(job, backup_user, home, calls, reports)
    raise SystemExit(int(FAIL > 0))


def _error_job_sources(job, worker, home, calls, reports):
    import json
    import sqlite3
    from contextlib import closing

    data = home / "data"
    db, override = data / "bot.db", data / "env_override.json"
    state = home / "run/filter-state.json"
    state.write_text('{"reports": {}}')
    escaped = len(json.dumps("\0")) - 2
    check("s35_two_full_logs_fit", job.MAX_READ_BYTES >= 2 * 10 * 1024 * 1024 * escaped + 1024,
          raise_on_fail=False)

    def read():
        with (home / "output").open("w+") as output, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code, lines = job.run_reports(db, state, job.gh, "x/y", root=home)
            output.seek(0)
            return code, output.read() + "\n".join(lines)

    initial = state.read_bytes()

    def refused(name, source):
        state.write_bytes(initial)
        count = len(calls)
        code, text = read()
        check("s35_" + name, code == 1 and source in text and "PrivateMarker" not in text
              and "copy the full ops/ folder" not in text and state.read_bytes() == initial and len(calls) == count,
              raise_on_fail=False)

    def bad_row():
        raise sqlite3.OperationalError("PrivateMarker")

    with (home / "output").open("w+") as output, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        with contextlib.suppress(worker.JobError):
            worker.run(bad_row)
        output.seek(0)
        text = output.read()
    check("s35_shared_worker_no_value", "OperationalError" in text and "PrivateMarker" not in text, raise_on_fail=False)
    # A person who repairs a backup needs the path; an error of the file system has no value of a row.
    with (home / "output").open("w+") as output, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        with contextlib.suppress(worker.JobError):
            worker.run(lambda: {"size": (home / "no-such-file").stat().st_size})
        output.seek(0)
        check("s35_shared_worker_path", "no-such-file" in output.read(), raise_on_fail=False)
        code, lines = job.run_once(data, state, job.gh, "x/y")
    with patch.object(worker, "run", return_value={"failure": ["PrivateMarker"]}):
        refused("bad_failure_type", "invalid data worker response")
    check("s35_log_folder_reason", code == 1 and "IsADirectoryError" in lines[0], str(lines), raise_on_fail=False)
    with (patch.object(os, "getuid", return_value=1), patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}),
          contextlib.redirect_stdout(io.StringIO()) as warning):
        test_s35_data_reader_rights()
    check("s35_no_sudo_notice", "unavailable" in warning.getvalue() and "sudo" in warning.getvalue(), raise_on_fail=False)
    with patch.object(job, "MAX_READ_BYTES", 8):
        refused("size_limit_reason", "size limit")
    with patch.object(worker, "run", side_effect=worker.JobError("synthetic layout reason")):
        refused("job_error_reason", "synthetic layout reason")
    with closing(sqlite3.connect(db)) as con:
        def execute(sql, params=()):
            con.execute(sql, params)
            con.commit()

        execute("INSERT INTO messages VALUES (CAST(? AS TEXT))", (b"PrivateMarker\xff",))
        refused("bad_utf8_name", "OperationalError")
        execute("DELETE FROM messages")
        execute("UPDATE plans SET payload=CAST(? AS TEXT)", (b"PrivateMarker\xff",))
        refused("bad_utf8_report", "OperationalError")
        execute("UPDATE plans SET payload=?", (json.dumps(reports),))
        for name, value in (("broken", "{PrivateMarker"), ("object", "{}"), ("number", "42"), ("entry", "[42]")):
            execute("INSERT INTO plans VALUES ('profile_optout','1',?)", (value,))
            refused("forgotten_" + name, "profile_optout")
            execute("DELETE FROM plans WHERE kind='profile_optout'")
        execute("INSERT INTO plans VALUES ('profile_optout','1','')")  # /rememberme clears the row.
        for name, value in (("broken", "{PrivateMarker"), ("list", "[]"), ("number", '{"MUTED_NAMES":42}')):
            override.write_text(value)
            refused("override_" + name, "env_override.json")
        override.write_text('{}')
        override.chmod(0o600)
        refused("override_unreadable", "env_override.json")
        override.unlink()
        (home / ".env").rename(home / "saved")
        (home / ".env").mkdir()  # Even root cannot read a directory as a configuration file.
        refused("env_unreadable", ".env")
        (home / ".env").rmdir()
        (home / "saved").rename(home / ".env")
        execute("UPDATE plans SET payload=? WHERE kind='bug_report'", (json.dumps([*reports, dict(reports[0], id=123456789012)]),))
    state.write_bytes(initial)
    disk = home / "disk"
    disk.mkdir()
    data.rename(disk / "data")
    data.symlink_to(disk / "data")
    (disk / ".env").write_text("MUTED_NAMES=Sunset\n")
    (disk / ".env").chmod(0o600)
    code, _ = read()
    check("s35_linked_data_private_env", code == 0 and sorted(job.load_state(state)["reports"].values())
          == ["posted #7", "refused muted_name", "refused muted_name"], raise_on_fail=False)


def test_s35_data_reader_rights() -> None:
    import subprocess

    if sys.platform != "linux":
        print("s35: mixed ownership unavailable: requires Linux")
        return
    # As root, the offline guard stays in the child. It refuses the synthetic .env outside the sandbox of the runner, and in
    # the sandbox `s35_data_reader_and_host` fails. sudo starts the child with a clean environment.
    if os.getuid() == 0 or os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        print("s35: mixed ownership unavailable: it runs through sudo on GitHub-hosted runners only")
        return
    if not shutil.which("sudo") or subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode:
        print("s35: mixed ownership unavailable: non-interactive sudo is not available")
        return
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp).chmod(0o711)
        cmd = ["sudo", "-n", sys.executable, "-B", __file__, "--error-job", tmp]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        failures = [line for line in result.stdout.splitlines() if "[FAIL]" in line]
        check("s35_error_job_install", result.returncode == 0, " ".join(failures) + "\n" + result.stderr)


def test_s37_her_reports_become_issues() -> None:
    """`ops/error_issues.py` reads her bug reports read-only from the database, posts each one
    one time as an issue with the label `from-nami`, and refuses a report with a name, a URL, an @mention,
    6 digits or more, or a finding of the deny-list check. Each post and each refusal has one line with no text."""
    print("\n--- S37: her bug reports become issues ---")
    import hashlib
    import json
    import shutil
    import sqlite3
    import tempfile
    from pathlib import Path

    from app import report_bug as rb
    from ops import error_issues as job

    check("s37_the_job_reads_the_row_of_the_bot", (job.REPORT_KIND, job.REPORT_KEY) == (rb.STORE_KIND, rb.STORE_KEY)
          and job.REPORT_PLACES == frozenset(rb.PLACES) and job.REPORT_CHARS == {"what": rb.WHAT_CHARS, "expected": rb.EXPECTED_CHARS}
          and (job.URL, job.MENTION, job.DIGITS) == (rb.URL, rb.MENTION, rb.DIGITS))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "data").mkdir()
        db = root / "data" / "bot.db"
        store = Store(str(db))
        store._conn.execute("INSERT INTO profiles (chat_id, user_id, name, username) VALUES (-100123, 333, 'Ann', 'mio_x')")
        store._conn.execute("INSERT INTO messages (chat_id, user_id, name, text, ts) VALUES (-100123, 444, 'Lu Bowen', 'synthetic', 1)")
        store._conn.commit()
        store.plans.put("profile_optout", "555", status="active", payload=json.dumps(["Kai"]))

        def report(rid, what, **extra):
            return {"id": rid, "ts": 1_800_000_000, "place": "world", "what": what, "expected": "I walk to the tree.",
                    "chat": "group", "turn": "aaaa1111", **extra}

        good = report("a00000000001", "Each move to the tree says: no path.")
        refused = {
            "url": report("b00000000001", "The page https://example.com does not load."),
            "url_bare": report("b00000000002", "The page example.com does not load."),
            "mention": report("b00000000003", "A reply to @someone was lost."),
            "digits": report("b00000000004", "The number 138 1234 5678 was in the reply."),
            "member_name": report("b00000000005", "Ann asked and the reply was lost."),
            "username": report("b00000000006", "The reply to mio_x was lost."),
            "message_name": report("b00000000007", "The reply to Bowen was lost."),
            "forgotten_name": report("b00000000008", "The reply to kai was lost."),
            "muted_name": report("b00000000009", "The reply to Zed was lost."),
            "denylist": report("b00000000010", "The key sk-" + "a1" * 20 + " was in a reply."),
            "bad_place": report("b00000000011", "The tree is gone.", place="kitchen"),
            "bad_ts": report("b00000000012", "The tree is gone.", ts=float("inf")),
            "bad_what": report("b00000000013", None),
            "long_what": report("b00000000014", "x" * 301),
        }
        reasons = {"url": "url", "url_bare": "url", "mention": "mention", "digits": "digits", "member_name": "member_name",
                   "username": "member_name", "message_name": "member_name", "forgotten_name": "forgotten_name",
                   "muted_name": "muted_name", "denylist": "denylist", "bad_place": "bad_row", "bad_ts": "bad_row",
                   "bad_what": "bad_row", "long_what": "bad_row"}
        store.plans.put(rb.STORE_KIND, rb.STORE_KEY, status="active", payload=json.dumps([good, *refused.values()]))
        store.close()
        (root / ".env").write_text("TG_BOT_TOKEN=synthetic\nMUTED_NAMES='Zed, Rin'\n", encoding="utf-8")
        (root / "data" / "env_override.json").write_text(json.dumps({"MUTED_NAMES": "Sora Yu"}), encoding="utf-8")
        muted = job.muted_names(root)
        check("s37_muted_names_from_env_and_override", muted == frozenset({"Zed", "Rin", "Sora", "Yu"}), muted)

        calls: list[list[str]] = []
        fail = {"create": False, "issues": []}

        def gh(args: list[str]) -> str:
            calls.append(args)
            if args[:2] == ["issue", "list"]:
                return json.dumps(fail["issues"])
            if args[:2] == ["issue", "create"]:
                if fail["create"]:
                    raise OSError("synthetic")
                return "https://github.com/x/y/issues/91\n"
            return ""

        def digest_of(path: Path) -> str:
            # A read-only open can add an empty -wal and a -shm (SQLite gives them the owner of bot.db); the data is in bot.db.
            return hashlib.sha256(path.read_bytes()).hexdigest()

        state_file = root / "run" / "error_issues.json"
        before = digest_of(db)
        dry_code, dry = job.run_reports(db, state_file, gh, "x/y", muted=muted, dry_run=True)
        check("s37_a_dry_run_changes_nothing", dry_code == 0 and calls == [] and not state_file.exists()
              and dry[-1] == "error_issues: dry run, 1 report(s) to post", dry[-3:])
        fail["create"] = True
        code, failed_out = job.run_reports(db, state_file, gh, "x/y", muted=muted)
        done = json.loads(state_file.read_text())["reports"]
        check("s37_a_failure_keeps_the_report_for_the_next_run", code == 1 and good["id"] not in done
              and failed_out[-1].startswith("error_issues: gh failed error=OSError; 1 report(s) wait"), failed_out)
        fail["create"] = False
        calls.clear()
        code, out = job.run_reports(db, state_file, gh, "x/y", muted=muted)
        created = [c for c in calls if c[:2] == ["issue", "create"]]
        body = created[0][created[0].index("--body") + 1] if created else ""
        title = created[0][created[0].index("--title") + 1] if created else ""
        check("s37_a_report_is_posted_with_its_label", code == 0 and len(created) == 1 and job.REPORT_LABEL in created[0]
              and ["label", "create", job.REPORT_LABEL] == next((c[:3] for c in calls if c[0] == "label"), None), calls)
        check("s37_the_issue_has_the_fields", good["what"] in body and good["expected"] in body and "`world`" in body
              and "Chat: group" in body and "`aaaa1111`" in body and "2027-01-15 08:00 UTC" in body
              and job.REPORT_MARK.format(good["id"]) in body and good["what"][:20] in title, body)
        check("s37_the_issue_has_no_chat_id", "-100123" not in body and "333" not in body, body)
        check("s37_one_line_for_the_post", f"error_issues: report posted id={good['id']} place=world issue=#91" in out, out)
        done = json.loads(state_file.read_text())["reports"]
        check("s37_the_state_has_the_issue", done.get(good["id"]) == "posted #91", done)
        for case, item in refused.items():
            check(f"s37_refused_{case}", done.get(item["id"]) == f"refused {reasons[case]}"
                  and not any(item["id"] in " ".join(c) for c in calls), (done.get(item["id"]), case))
        texts = [str(item["what"]) for item in refused.values() if item["what"]] + [good["what"]]
        lines = failed_out + out
        check("s37_one_line_for_each_refusal", len([line for line in lines if " report refused " in line]) == len(refused)
              and len(out) == 1, lines)
        check("s37_the_lines_have_no_text_of_a_report",
              not any(text in line or text[:12] in line for line in lines for text in texts), lines)
        check("s37_the_database_is_not_changed", digest_of(db) == before)

        calls.clear()
        code, out = job.run_reports(db, state_file, gh, "x/y", muted=muted)
        check("s37_each_report_one_time", code == 0 and out == [] and calls == [], (out, calls))

        # The error part keeps the state of the reports, and a state with only reports is still its first run.
        log = root / "data" / "logs" / "errors.log"
        log.parent.mkdir(parents=True)
        log.write_text("11-21 08:06:00 ERROR   aiogram.dispatcher: Failed to fetch updates - TelegramServerError\n", encoding="utf-8")
        calls.clear()
        code, out = job.run_once(log, state_file, gh, "x/y")
        state = json.loads(state_file.read_text())
        check("s37_the_error_part_keeps_the_reports", state.get("reports", {}).get(good["id"]) == "posted #91" and "inode" in state, state)
        check("s37_a_state_with_only_reports_is_a_first_run", calls == [] and "first run" in out[0], (calls, out))

        # A report that is on GitHub already (a state that was lost): not posted again.
        state_file.unlink()
        fail["issues"] = [{"number": 91, "body": "x " + job.REPORT_MARK.format(good["id"])}]
        calls.clear()
        code, out = job.run_reports(db, state_file, gh, "x/y", muted=muted)
        check("s37_a_report_on_github_is_not_posted_again", code == 0 and not [c for c in calls if c[:2] == ["issue", "create"]]
              and f"error_issues: report found id={good['id']} issue=#91" in out, out)
        # A report that is not in the database any more goes out of the state.
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE plans SET payload = ? WHERE kind = ? AND key = ?", (json.dumps([refused["url"]]), rb.STORE_KIND, rb.STORE_KEY))
        conn.commit()
        conn.close()
        job.run_reports(db, state_file, gh, "x/y", muted=muted)
        check("s37_old_reports_go_out_of_the_state", json.loads(state_file.read_text())["reports"] == {refused["url"]["id"]: "refused url"},
              json.loads(state_file.read_text()))
        check("s37_no_database_is_no_run", job.run_reports(root / "absent.db", state_file, gh, "x/y") == (0, []))

        # Only the `.env` of the deploy root names the repository. With no value nothing is read or posted.
        def cron_run(value: str | None, *, before: bytes = b"TG_BOT_TOKEN=synthetic\n", args: tuple = ()) -> tuple[int, set[str], bool]:
            env = "" if value is None else f"ERROR_ISSUES_REPO={value}\n"
            (root / ".env").write_bytes(before + env.encode())
            state_file.write_text(json.dumps({"inode": log.stat().st_ino, "offset": 0}), encoding="utf-8")
            before_run = state_file.read_text()
            calls.clear()
            with patch.dict("os.environ", {"OPS_HOME": str(root / "ops")}), patch.object(job, "gh", gh):
                code = job.main([str(a) for a in args])
            return code, {c[c.index("--repo") + 1] for c in calls}, state_file.read_text() != before_run

        fail["issues"] = []
        with sqlite3.connect(str(db)) as again:
            again.execute("UPDATE plans SET payload = ? WHERE kind = ? AND key = ?", (json.dumps([good]), rb.STORE_KIND, rb.STORE_KEY))
        again.close()
        for value in (None, "", "''"):
            check(f"n87_no_repository_posts_nothing_{value!r}", cron_run(value) == (0, set(), False), calls)
        mine = (0, {"ann/private-errors"}, True)
        check("n87_the_repository_of_the_env_file", cron_run("ann/private-errors") == mine, calls)
        check("n87_an_error_and_a_report_are_posted", [job.REPORT_LABEL in c for c in calls if c[:2] == ["issue", "create"]] == [False, True], calls)
        for value in ("private errors", "../..", "ann/..", "-ann/errors", "ann/a/b", "https://github.com/ann/errors"):
            check(f"n87_a_name_that_is_no_repository_is_told_{value}", cron_run(value) == (1, set(), False), calls)
        for before in (b"NAME=\xb0\xa1\n", b"export ", b"\xef\xbb\xbf"):
            check(f"n87_the_env_file_can_start_with_{before!r}", cron_run("ann/private-errors", before=before) == mine
                  and cron_run("", before=before) == (0, set(), False), calls)
        # The `.env` of the deploy root counts, and not the one near a database in another folder.
        far = root / "disk" / "data"
        far.mkdir(parents=True)
        (root / "disk" / ".env").write_text("ERROR_ISSUES_REPO=other/elsewhere\nMUTED_NAMES=tree\n", encoding="utf-8")
        shutil.copy(db, far / "bot.db")
        check("n87_the_database_is_in_another_folder", cron_run("ann/private-errors", args=("--db", far / "bot.db")) == mine, calls)
        check("n87_the_muted_names_near_that_database_count_too", not [c for c in calls if job.REPORT_LABEL in c], calls)
        check("s37_names_match_whole_words", job.has_name("Mio said", {"mio"}) and not job.has_name("premio", {"Mio"})
              and job.has_name("问小雪在吗", {"小雪"}) and not job.has_name("a b", {"a"}))
        # The same handles as the bot (`names_in_text`): the last check for a /forgetme after the report was kept.
        from app.names import names_in_text
        handles = {"Mio", "Qz", "user1", "小雪", "Ann Lee"}
        for text in ("mio_bob is here", "ask bob_mio", "mio2 won", "team 2mio", "premio", "mioko", "qz_art", "an qz3 file", "the 4qz rule", "user1_b",
                     "user12 here", "xuser1", "小雪2号", "ann_lee", "lee_k", "Ann Lee2"):
            check(f"s37_the_same_names_as_the_bot_{text}", job.has_name(text, handles) == names_in_text(text, handles), text)


def test_s32_the_pr_body_check() -> None:
    """The flow of one task: a PR body with no `Reproduction` section, or an empty one, does not pass `ops/check_pr_body.py`."""
    print("\n--- S32: the PR body check ---")
    import contextlib
    import io
    from unittest.mock import patch

    from ops import check_pr_body as body_check

    def body(**changed: str | None) -> str:
        parts = {
            "Why": "A reply had 3 bubbles in a group with the limit 1 (#1).",
            "What": "- `app/handlers/stream.py`: the cut uses the limit of the gate.",
            "Reproduction": "`python tests/eval/nami_cli.py say \"在吗\" --answer \"a|||b|||c\"`\nBefore: 3 bubbles. After: 1 bubble.",
            "Verification": "`python tests/run_all.py -k test_suite_handlers -j 1`: `SUMMARY pass=1 fail=0 skip=0`",
            "Uncertainty": "The full suite did not run.",
        }
        parts.update(changed)
        return "\n\n".join(f"## {name}\n{text}" for name, text in parts.items() if text is not None) + "\n\nFixes #1\n"

    check("s32_a_complete_body_passes", body_check.problems(body()) == [], body_check.problems(body()))
    for name in body_check.SECTIONS:
        gone = body_check.problems(body(**{name: None}))
        check(f"s32_no_{name.lower()}_section", len(gone) == 1 and f"## {name}" in gone[0] and "missing" in gone[0], gone)
        empty = body_check.problems(body(**{name: "<!-- the text of the template -->\n"}))
        check(f"s32_only_a_comment_in_{name.lower()}", len(empty) == 1 and f"## {name}" in empty[0] and "empty" in empty[0], empty)
    words = body_check.problems(body(Reproduction="I looked at the code and it is correct."))
    check("s32_reproduction_needs_a_command", len(words) == 1 and "command" in words[0], words)
    block = body_check.problems(body(Reproduction="```bash\npython tests/eval/nami_cli.py say x\n```\nBefore: 3. After: 1."))
    check("s32_a_code_block_is_a_command", block == [], block)
    reason = body_check.problems(body(Reproduction="Not applicable: the change is a document, and no program reads it."))
    check("s32_not_applicable_with_a_reason_passes", reason == [], reason)
    bare = body_check.problems(body(Reproduction="Not applicable: docs"))
    check("s32_not_applicable_needs_a_reason", len(bare) == 1 and "reason" in bare[0], bare)
    check("s32_an_empty_body", len(body_check.problems("")) == len(body_check.SECTIONS), body_check.problems(""))
    # A change needs no issue. The line of the template with no number stays when nobody deletes it.
    for text in ("", "Fixes #", "Refs #1"):
        found = body_check.problems(body().replace("Fixes #1", text))
        check(f"s32_a_body_needs_no_issue_{text or 'none'}", found == [], (text, found))
    late = body_check.problems(body() + "\n## Reproduction\n")
    check("s32_the_first_section_of_a_name_counts", late == [], late)
    # The title becomes the subject of the commit, and ops/changelog.py skips a subject with a different form.
    long = "fix(chat): " + "x" * 62
    for name, title, code in (("good", "fix(chat)!: she answers one time", 0), ("two_areas", "test(ops,db): run the new tests", 0), ("none", "", 0),
                              ("a_different_type", "ops: check the text", 1), ("no_type", "She answers one time", 1), ("a_period", "fix: she answers.", 1),
                              ("too_long", long, 1), ("the_longest", long[:-1], 0)):
        out = io.StringIO()
        with patch.dict(os.environ, {"PR_TITLE": title, "PR_BODY": body()}), contextlib.redirect_stdout(out):
            got = body_check.main([])
        check(f"s32_title_{name}", got == code, (title, out.getvalue()))
    # Verification needs a SUMMARY line of a suite run, or `Not applicable:` with a reason.
    claim = body_check.problems(body(Verification="`python tests/run_all.py -k handlers -j 1`: it passed."))
    check("s32b_verification_needs_a_summary_line", len(claim) == 1 and "## Verification" in claim[0], claim)
    empty_tail = body_check.problems(body(Verification="`python tests/run_all.py -j 1 | tail -1`: (an empty line)"))
    check("s32b_an_empty_tail_is_not_a_result", len(empty_tail) == 1 and "SUMMARY" in empty_tail[0], empty_tail)
    failed_before = body_check.problems(body(Verification="On main: `SUMMARY pass=0 fail=1 skip=0`. "
                                                          "On the branch: `SUMMARY pass=1 fail=0 skip=0`."))
    check("s32b_a_failed_run_on_main_can_be_shown", failed_before == [], failed_before)
    docs = body_check.problems(body(Verification="Not applicable: a change of CHANGELOG.md, no suite reads it."))
    check("s32b_verification_not_applicable_with_a_reason", docs == [], docs)
    short = body_check.problems(body(Verification="Not applicable: docs"))
    check("s32b_verification_not_applicable_needs_a_reason", len(short) == 1 and "## Verification" in short[0], short)
    # A public text: no private detail, no list of each changed file, no filler.
    inventory = "\n".join(f"- `app/m{i}.py`: the function f{i} now reads the setting s{i} and gives it to g{i}." for i in range(60))
    long_body = body_check.problems(body(What=inventory))
    check("s32c_a_long_body_is_refused", len(long_body) == 1 and "characters of text outside" in long_body[0], long_body)
    folded = body_check.problems(body(What="The cut uses the gate limit.\n<details><summary>Each file</summary>\n\n"
                                           + inventory + "\n</details>"))
    check("s32c_a_long_list_in_details_passes", folded == [], folded)
    fenced = body_check.problems(body(Reproduction="```\n" + inventory + "\n```"))
    check("s32c_long_output_in_a_code_block_passes", fenced == [], fenced)
    for name, text in (("home", "The log is in /root/data/app.log."), ("home_user", "See /home/mio/nami/run.log."),
                       ("workspace", "Built in ~/Desktop/Project/x."), ("tailnet", "The phone is at 100.81.2.3."),
                       ("windows", "Copied to C:\\Users\\mio\\wsl.")):
        found = body_check.problems(body(Uncertainty=text))
        check(f"s32c_private_{name}_is_refused", len(found) == 1 and "public" in found[0], found)
    for name, text in (("data_path", "The bot reads /data/bot.db and /opt/nami/.env is not read."),
                       ("other_ip", "The bridge address is 172.17.0.1 and 100.200.1.1 is not a tailnet one.")):
        found = body_check.problems(body(Uncertainty=text))
        check(f"s32c_{name}_is_not_private", found == [], found)
    filler = body_check.problems(body(Why="This PR adds a robust check of the cut (#1)."))
    check("s32c_filler_is_refused", len(filler) == 1 and "robust" in filler[0] and "this pr adds" in filler[0], filler)
    plain = body_check.problems(body(Uncertainty="The image that I built for this PR is the test image."))
    check("s32c_this_pr_in_a_sentence_passes", plain == [], plain)

    def run(text: str) -> tuple[int, str]:
        out = io.StringIO()
        with patch.dict(os.environ, {"PR_BODY": text}), contextlib.redirect_stdout(out):
            code = body_check.main([])
        return code, out.getvalue()

    code, shown = run(body())
    check("s32_exit_0_for_a_complete_body", code == 0 and "5 sections present" in shown, shown)
    code, shown = run(body(Reproduction=None))
    told = [line for line in shown.splitlines() if "the merge closes" not in line]
    check("s32_exit_1_and_one_line_for_the_problem", code == 1 and len(told) == 1 and "Reproduction" in shown, shown)

    # "Fixes #519 is not claimed" closed #519: GitHub closes each issue after a close word.
    code, shown = run(body())
    check("s32_each_closed_issue_is_told", "PR body: the merge closes #1\n" in shown, shown)
    told = [issue for issue, _ in body_check.closes("Fixes #519, fixes #520\n`fixes #9` and\n```\ncloses #8\n```")]
    check("s32_code_closes_nothing_and_each_reference_counts", told == ["#519", "#520"], told)
    for text in ("Fixes #519 is not claimed: the issue stays open.", "This change fixes #519.", "It closes: #519 now",
                 "Resolved owner/repo#519 here"):
        found = body_check.problems(body(Uncertainty="The full suite did not run.\n" + text))
        check(f"s32_a_close_word_in_a_line_is_refused_{text.split()[0].lower()}", len(found) == 1
              and "#519" in found[0] and "own line" in found[0], found)
    for text in ("Fixes #519", "- Closes #519.", "Refs #519 is a reference", "The prefix fixes the bug (#519).",
                 "<!-- Fixes #519 in the template -->\nNone.", "Fixes #519, fixes #520", "Fixes #519 and closes #520",
                 "The output: `fixes #519 in a line`", "```\nfixes #519 is in the log\n```"):
        found = body_check.problems(body(Uncertainty="The full suite did not run.\n" + text))
        check(f"s32_no_problem_for_{text.split()[1].lower().strip('#,')}_{len(text)}", found == [], (text, found))


def test_s33_the_reply_model_for_a_kind_of_her_own_message() -> None:
    """In `direct_reply(kinds=...)` a call of one of those kinds goes to the reply model first, and its
    `llm_calls` row keeps the kind (the day cap of her own messages counts that kind)."""
    print("\n--- Section 33: the reply model writes a call of a given kind ---")
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.llm import LLMClient, direct_reply, in_direct_reply, reply_kind
    from app.reply_model import AnthropicReply

    def make(responses: list):
        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0)
        primary: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            primary.append(_json.loads(req.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        sdk_client = fake.FakeClient(responses)
        writer = AnthropicReply(
            sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError,
        )
        client.set_plans({"reply": UsePlan(first=(writer,))})
        rows: list[dict] = []
        client.set_recorder(rows.append)
        return client, primary, sdk_client, rows

    async def ask(client, kind: str, kinds: tuple[str, ...] | None) -> str:
        if kinds is None:
            return await client.complete("system text", "user text", kind=kind, max_tokens=400, thinking=False)
        with direct_reply(kinds=kinds):
            return await client.complete("system text", "user text", kind=kind, max_tokens=400, thinking=False)

    with patch("logging.Logger.warning"), patch("logging.Logger.info"):
        client, primary, sdk_client, rows = make([fake.message("claude wrote it")])
        answer = asyncio.run(ask(client, "proactive", ("proactive",)))
        check("s33_the_kind_of_the_scope_goes_to_the_reply_model", answer == "claude wrote it" and not primary, (answer, len(primary)))
        check("s33_the_row_keeps_the_kind", len(rows) == 1 and rows[0].get("kind") == "proactive"
              and rows[0].get("model") == "claude-haiku-5-5", rows)
        params = sdk_client.requests[0] if sdk_client.requests else {}
        check("s33_the_reply_model_keeps_its_own_token_limit", params.get("max_tokens") == 2000, params.get("max_tokens"))

        client, primary, sdk_client, rows = make([fake.message("claude wrote it")])
        answer = asyncio.run(ask(client, "proactive", ("chat",)))
        check("s33_a_kind_that_is_not_in_the_scope_keeps_the_primary", answer == "primary answer" and not sdk_client.requests,
              (answer, len(sdk_client.requests)))

        client, primary, sdk_client, rows = make([fake.message("claude wrote it")])
        answer = asyncio.run(ask(client, "proactive", None))
        check("s33_no_scope_keeps_the_primary", answer == "primary answer" and not sdk_client.requests,
              (answer, len(sdk_client.requests)))

        # A failure of the reply model: the primary writes the message, with the same kind.
        client, primary, sdk_client, rows = make([fake.HTTPError("boom")])
        answer = asyncio.run(ask(client, "proactive", ("proactive",)))
        check("s33_after_a_failure_the_primary_writes_it", answer == "primary answer" and len(primary) == 1, (answer, len(primary)))
        check("s33_both_rows_have_the_kind", [r.get("kind") for r in rows] == ["proactive", "proactive"], rows)

        # After a failure the scope is empty for the rest of the block: the next call keeps the primary.
        async def two_calls(client) -> tuple[bool, bool, bool, str]:
            with direct_reply(kinds=("proactive",)):
                before = reply_kind("proactive")
                await client.complete("system text", "user text", kind="proactive")
                after = (in_direct_reply(), reply_kind("proactive"))
                second = await client.complete("system text", "user text", kind="proactive")
            return before, after[0], after[1], second

        client, primary, sdk_client, rows = make([fake.HTTPError("boom"), fake.message("claude wrote it")])
        state = asyncio.run(two_calls(client))
        check("s33_a_failure_empties_the_scope", state == (True, False, False, "primary answer") and len(sdk_client.requests) == 1,
              (state, len(sdk_client.requests)))

        # `stream()` has the same rule as `chat()`.
        async def streamed(client, kinds) -> str:
            async def on_text(text: str) -> None:
                return None

            messages = [{"role": "system", "content": "system text"}, {"role": "user", "content": "user text"}]
            with direct_reply(kinds=kinds):
                return await client.stream(messages, on_text=on_text, kind="proactive")

        client, primary, sdk_client, rows = make([fake.message("claude streamed it")])
        answer = asyncio.run(streamed(client, ("proactive",)))
        check("s33_stream_of_the_kind_goes_to_the_reply_model", answer == "claude streamed it" and not primary, (answer, len(primary)))
        client, primary, sdk_client, rows = make([fake.message("claude streamed it")])
        answer = asyncio.run(streamed(client, ("chat",)))
        check("s33_stream_of_a_different_kind_keeps_the_primary", not sdk_client.requests and len(primary) == 1,
              (answer, len(sdk_client.requests), len(primary)))
    check("s33_the_scope_ends", not in_direct_reply() and not reply_kind("chat") and not reply_kind("proactive"))


def test_s34_the_reply_model_as_the_second_model() -> None:
    """With REPLY_MODEL_ORDER=second the primary writes; the reply model answers a request of its scope
    only when the primary fails, and the fallback comes after it."""
    print("\n--- Section 34: the reply model as the second model ---")
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.config import Settings
    from app.llm import LLMClient, answer_route, direct_reply
    from app.reply_model import AnthropicReply

    def make(responses: list, *, primary_ok: bool, fallback: bool = True, second: bool = True, timeout: float = 2.0):
        more = {"fallback_base_url": "https://f", "fallback_model": "backup-model", "fallback_api_key": "fk"} if fallback else {}
        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=timeout, total_timeout=6.0, **more)
        calls = {"primary": 0, "backup": 0}

        def primary(req: httpx.Request) -> httpx.Response:
            calls["primary"] += 1
            if not primary_ok:
                return httpx.Response(500, json={"error": "synthetic"})
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        def backup(req: httpx.Request) -> httpx.Response:
            calls["backup"] += 1
            return httpx.Response(200, json={"choices": [{"message": {"content": "backup answer"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(primary))
        if fallback:
            client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=httpx.MockTransport(backup))
        sdk_client = fake.FakeClient(responses)
        writer = AnthropicReply(
            sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError,
        )
        client.set_plans({"reply": UsePlan(second=(writer,)) if second else UsePlan(first=(writer,))})
        rows: list[dict] = []
        client.set_recorder(rows.append)
        return client, calls, sdk_client, rows

    async def ask(client, kind: str = "chat", kinds: tuple[str, ...] = ("chat",)):
        with direct_reply(kinds=kinds), answer_route() as route:
            active = client.reply_model_active()
            try:
                answer = await client.complete("system text", "user text", kind=kind, max_tokens=400, thinking=False)
            except Exception as exc:  # the type is the result of the case
                answer = type(exc).__name__
            return answer, route.model, route.fallback, active

    with patch("logging.Logger.warning"), patch("logging.Logger.info"), patch("asyncio.sleep", new=AsyncMock()):
        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=True)
        got = asyncio.run(ask(client))
        check("s34_the_primary_writes", got[0] == "primary answer" and not sdk_client.requests and calls["backup"] == 0,
              (got, len(sdk_client.requests), calls))
        check("s34_the_reply_model_is_not_the_first_writer", got[3] is False, got)

        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        got = asyncio.run(ask(client))
        check("s34_the_reply_model_answers_after_a_primary_failure", got[0] == "claude wrote it" and calls["primary"] >= 1
              and calls["backup"] == 0 and len(sdk_client.requests) == 1, (got, calls, len(sdk_client.requests)))
        check("s34_the_route_tells_that_the_primary_failed", got[1] == "claude-haiku-5-5" and got[2] is True, got)
        ok_rows = [r for r in rows if r.get("status") == "ok"]
        check("s34_the_row_of_the_answer", len(ok_rows) == 1 and ok_rows[0].get("model") == "claude-haiku-5-5"
              and ok_rows[0].get("kind") == "chat", rows)

        client, calls, sdk_client, rows = make([fake.HTTPError("boom")], primary_ok=False)
        got = asyncio.run(ask(client))
        check("s34_the_fallback_comes_after_the_reply_model", got[0] == "backup answer" and len(sdk_client.requests) == 1
              and calls["backup"] == 1, (got, calls, len(sdk_client.requests)))

        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        got = asyncio.run(ask(client, kind="summary"))
        check("s34_a_kind_that_is_not_in_the_scope_keeps_the_fallback", got[0] == "backup answer" and not sdk_client.requests,
              (got, len(sdk_client.requests)))

        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False, fallback=False)
        got = asyncio.run(ask(client))
        check("s34_with_no_fallback_the_reply_model_still_answers", got[0] == "claude wrote it", got)

        # The order `first` is not changed: the reply model writes, and the primary is not asked.
        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=True, second=False)
        got = asyncio.run(ask(client))
        check("s34_order_first_is_as_before", got[0] == "claude wrote it" and calls["primary"] == 0 and got[2] is False and got[3] is True,
              (got, calls))

        async def streamed(client) -> str:
            async def on_text(text: str) -> None:
                return None

            messages = [{"role": "system", "content": "system text"}, {"role": "user", "content": "user text"}]
            with direct_reply(kinds=("chat",)):
                return await client.stream(messages, on_text=on_text, kind="chat")

        client, calls, sdk_client, rows = make([fake.message("claude streamed it")], primary_ok=False)
        answer = asyncio.run(streamed(client))
        check("s34_stream_has_the_same_order", answer == "claude streamed it" and calls["backup"] == 0, (answer, calls))
        client, calls, sdk_client, rows = make([fake.message("claude streamed it")], primary_ok=True)
        answer = asyncio.run(streamed(client))
        # (The double of the primary sends no stream, so the text is not examined: the calls are.)
        check("s34_stream_keeps_the_primary_when_it_answers", calls["primary"] == 1 and calls["backup"] == 0 and not sdk_client.requests,
              (answer, calls, len(sdk_client.requests)))

        # Each location where the fallback starts asks the reply model first. The primary in its cooldown:
        import time as _time

        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=True)
        client._cooldowns["reply"]._until = _time.monotonic() + 60
        got = asyncio.run(ask(client))
        ok_rows = [r for r in rows if r.get("status") == "ok"]
        check("s34_in_a_cooldown_the_reply_model_answers", got[0] == "claude wrote it" and calls == {"primary": 0, "backup": 0}
              and ok_rows and ok_rows[0].get("retry_reason") == "primary_in_cooldown", (got, calls, rows))
        client, calls, sdk_client, rows = make([fake.message("claude streamed it")], primary_ok=True)
        client._cooldowns["reply"]._until = _time.monotonic() + 60
        answer = asyncio.run(streamed(client))
        check("s34_in_a_cooldown_a_stream_goes_to_the_reply_model", answer == "claude streamed it" and calls == {"primary": 0, "backup": 0},
              (answer, calls))
        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        asyncio.run(ask(client))
        ok_rows = [r for r in rows if r.get("status") == "ok"]
        check("s34_the_row_tells_a_primary_failure", ok_rows and ok_rows[0].get("retry_reason") == "primary_failover", rows)
        # The status for /panel: with the order second the primary writes the direct replies.
        status = client.provider_status()
        check("s34_the_status_names_the_primary_as_the_writer", status.get("reply_model") == "" and status.get("second_model") == "claude-haiku-5-5",
              {k: status.get(k) for k in ("reply_model", "second_model")})
        first_client, _, _, _ = make([], primary_ok=True, second=False)
        status = first_client.provider_status()
        check("s34_the_status_of_the_order_first", status.get("reply_model") == "claude-haiku-5-5" and status.get("second_model") == "",
              {k: status.get(k) for k in ("reply_model", "second_model")})
        # A failure of the second model has its own reason in the row.
        client, calls, sdk_client, rows = make([fake.HTTPError("boom")], primary_ok=False)
        asyncio.run(ask(client))
        check("s34_a_failed_second_model_has_its_own_reason", any(r.get("retry_reason") == "second_model" for r in rows), rows)
        # With LLM_FALLBACK_COOLDOWN above 0, an answer of the second model starts the cooldown of the primary.
        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        client._cooldowns["reply"]._fallback_cooldown = 300.0
        asyncio.run(ask(client))
        check("s34_an_answer_of_the_second_model_starts_the_cooldown", client._cooldowns["reply"]._until > _time.monotonic() + 200,
              client._cooldowns["reply"]._until - _time.monotonic())

        # A request with tools goes to the reply model with the tools; a JSON request keeps the fallback.
        messages = [{"role": "system", "content": "system text"}, {"role": "user", "content": "user text"}]
        tool = {"type": "function", "function": {"name": "web_search", "description": "search", "parameters": {
            "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}

        async def with_tools(client):
            with direct_reply(kinds=("chat",)):
                return await client.chat(messages, kind="chat", tools=[tool], tool_calls_out=[])

        async def as_json(client):
            with direct_reply(kinds=("chat",)):
                return await client.chat(messages, kind="chat", json_mode=True)

        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        answer = asyncio.run(with_tools(client))
        sent = sdk_client.requests[0] if sdk_client.requests else {}
        check("s34_a_request_with_tools_goes_to_the_reply_model", answer == "claude wrote it" and calls["backup"] == 0
              and [t.get("name") for t in sent.get("tools", [])] == ["web_search"], (answer, calls, sent.get("tools")))
        client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False)
        answer = asyncio.run(as_json(client))
        check("s34_a_json_request_keeps_the_fallback", answer == "backup answer" and not sdk_client.requests, (answer, len(sdk_client.requests)))

        # The time of the reply model: half of the time that is left when a fallback can still answer.
        def limit_of(fallback: bool) -> float:
            # One attempt can have 6 seconds here, so the limit comes from the time that is left.
            client, calls, sdk_client, rows = make([fake.message("claude wrote it")], primary_ok=False, fallback=fallback, timeout=6.0)
            reply, seen = client.reply_model, []
            real = reply.answer_with_tools

            async def spy(*args, **kwargs):
                seen.append(kwargs.get("limit"))
                return await real(*args, **kwargs)

            reply.answer_with_tools = spy
            asyncio.run(ask(client))
            return seen[0] if seen else -1.0

        with_backup, alone = limit_of(True), limit_of(False)
        check("s34_time_is_kept_for_the_fallback", 0 < with_backup <= 3.0 < alone <= 6.0, (with_backup, alone))

    saved = os.environ.get("REPLY_MODEL_ORDER")
    try:
        os.environ["REPLY_MODEL_ORDER"] = "Second"
        check("s34_the_setting_is_read", Settings.load().reply_model_order == "second", Settings.load().reply_model_order)
        os.environ["REPLY_MODEL_ORDER"] = "third"
        check("s34_a_value_that_is_not_an_order_is_a_problem", any("REPLY_MODEL_ORDER" in p for p in Settings.load().validate()), "")
        os.environ.pop("REPLY_MODEL_ORDER")
        check("s34_the_default_is_first", Settings.load().reply_model_order == "first", Settings.load().reply_model_order)
    finally:
        if saved is None:
            os.environ.pop("REPLY_MODEL_ORDER", None)
        else:
            os.environ["REPLY_MODEL_ORDER"] = saved


def test_s36_the_reply_style_prompt() -> None:
    """REPLY_MODEL_STYLE adds a style prompt after the system blocks of a reply of the Anthropic
    reply model; a world call and a JSON call do not get it, and "off" adds nothing."""
    print("\n--- Section 36: the style prompt of the reply model (REPLY_MODEL_STYLE) ---")
    import dataclasses
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.config import REPLY_MODEL_STYLES, Settings
    from app.llm import LLMClient, direct_reply
    from app.providers import apply
    from app.reply_model import style_prompt

    name = next(style for style in REPLY_MODEL_STYLES if style != "off")
    convo = [{"role": "system", "content": "persona"}, {"role": "user", "content": "synthetic question"}]
    tools = [{"type": "function", "function": {"name": "act", "description": "Do one thing.",
                                               "parameters": {"type": "object", "properties": {}}}}]

    def make(style: str):
        """A client with the reply model of the settings for the replies and for the world."""
        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0)

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(handler))
        sdk = fake.FakeSDK()
        settings = dataclasses.replace(Settings.load(), reply_provider="anthropic", world_model_provider="anthropic",
                                       anthropic_api_key="sk-ant-test", reply_model_style=style)
        with patch("logging.Logger.info"):
            apply(client, settings, sdk=sdk, transport_error=fake.HTTPError)
        sdk_client = fake.FakeClient([fake.message("claude answer"), fake.message("claude answer"),
                                      fake.message('{"note": "x"}'), fake.message("world answer")])
        client.reply_model._client = sdk_client
        return client, sdk_client

    async def calls(client) -> None:
        with direct_reply():
            await client.chat(list(convo), kind="chat")

            async def on_text(_text: str) -> None:
                return None

            await client.stream(list(convo), on_text=on_text, kind="chat")
        await client.chat(list(convo), kind="world", json_mode=True)
        await client.chat_with_tools(list(convo), tools, kind="world")

    def systems(sdk_client) -> list[list[str]]:
        return [[block.get("text", "") for block in req.get("system") or []] for req in sdk_client.requests]

    style = style_prompt(name, "zh")
    check("s36_the_style_file_ends_with_the_language_line", style.rstrip().splitlines()[-2] == "Output language:"
          and "\n\nOutput language:\nWrite " in style, style[-160:])

    with patch("logging.Logger.warning"):
        client, sdk_client = make(name)
        asyncio.run(calls(client))
        seen = systems(sdk_client)
        check("s36_four_requests_went_to_the_reply_model", len(seen) == 4, len(seen))
        check("s36_a_reply_gets_the_style_before_the_persona", seen[:1] == [[style, "persona"]], seen[:1])
        check("s36_a_streamed_reply_gets_the_style", seen[1:2] == [[style, "persona"]], seen[1:2])
        check("s36_the_cached_block_stays_the_persona", sdk_client.requests[0]["system"][1].get("cache_control")
              == {"type": "ephemeral"} and "cache_control" not in sdk_client.requests[0]["system"][0], sdk_client.requests[0]["system"])
        check("s36_a_world_json_call_has_no_style", len(seen) > 2 and style not in seen[2], seen[2:3])
        check("s36_a_world_tool_call_has_no_style", len(seen) > 3 and seen[3] == ["persona"], seen[3:])

        client, sdk_client = make("off")
        asyncio.run(calls(client))
        seen = systems(sdk_client)
        check("s36_off_adds_no_block", seen[:2] == [["persona"], ["persona"]], seen[:2])

    with patch("logging.Logger.warning") as warned:
        check("s36_an_unknown_name_gives_no_style", style_prompt("no-such-style", "zh") == "" and warned.call_count == 1,
              warned.call_count)

    saved = os.environ.get("REPLY_MODEL_STYLE")
    try:
        os.environ["REPLY_MODEL_STYLE"] = name.upper()
        check("s36_the_setting_is_read", Settings.load().reply_model_style == name, Settings.load().reply_model_style)
        os.environ["REPLY_MODEL_STYLE"] = "no-such-style"
        check("s36_an_unknown_style_is_a_problem", any("REPLY_MODEL_STYLE" in p for p in Settings.load().validate()), "")
        os.environ["REPLY_MODEL_STYLE"] = ""
        check("s36_an_empty_value_is_off", Settings.load().reply_model_style == "off", Settings.load().reply_model_style)
        os.environ.pop("REPLY_MODEL_STYLE")
        check("s36_the_default_is_off", Settings.load().reply_model_style == "off", Settings.load().reply_model_style)
    finally:
        if saved is None:
            os.environ.pop("REPLY_MODEL_STYLE", None)
        else:
            os.environ["REPLY_MODEL_STYLE"] = saved


def test_s38_the_deadline_of_a_reply_call() -> None:
    """A reply call to the primary with a next model sends the deadline and priority headers; a
    background call, a message that she starts herself and a call with no next model send none. HTTP 503
    `deadline_unreachable` goes to the second model at once: no retry, no refusal cooldown, one WARN line."""
    print("\n--- Section 38: the deadline headers of a reply call ---")
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app.llm import LLMClient, direct_reply
    from app.reply_model import AnthropicReply

    # The test clients have LLM_TIMEOUT=2 s and no LLM_PRIMARY_WAIT, so the deadline is 2000 ms.
    deadline = {"x-request-deadline-ms": "2000", "x-priority": "interactive"}
    ok_json = {"choices": [{"message": {"content": "primary answer"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    ok_sse = ("data: " + _json.dumps({"choices": [{"delta": {"content": "primary answer"}, "finish_reason": "stop"}]})
              + "\n\ndata: [DONE]\n\n")
    messages = [{"role": "system", "content": "system text"}, {"role": "user", "content": "synthetic text"}]

    def make(*, refuse: bool = False, fallback: bool = True, second: bool = True):
        more = {"fallback_base_url": "https://f", "fallback_model": "backup-model", "fallback_api_key": "fk"} if fallback else {}
        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0, **more)
        seen: dict[str, list[dict[str, str]]] = {"primary": [], "backup": []}

        def recorder(name: str):
            def handler(req: httpx.Request) -> httpx.Response:
                seen[name].append({k: v for k, v in req.headers.items() if k in deadline})
                if name == "primary" and refuse:
                    return httpx.Response(503, json={"error": {"code": "deadline_unreachable", "message": "synthetic"}})
                if _json.loads(req.content).get("stream"):
                    return httpx.Response(200, content=ok_sse.encode(), headers={"content-type": "text/event-stream"})
                return httpx.Response(200, json=ok_json)
            return handler

        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(recorder("primary")))
        if fallback:
            client._get_fallback()._client = httpx.AsyncClient(base_url="https://f", transport=httpx.MockTransport(recorder("backup")))
        sdk_client = fake.FakeClient([fake.message("second model answer")])
        if second:
            writer = AnthropicReply(
                sdk=fake.FakeSDK(), api_key="sk-ant-test", client=sdk_client, transport_error=fake.HTTPError,
            )
            client.set_plans({"reply": UsePlan(second=(writer,))})
        return client, seen, sdk_client

    async def on_text(text: str) -> None:
        return None

    async def call(client, *, kind: str = "chat", scope: tuple[str, ...] | None = ("chat",), stream: bool = False) -> str:
        with direct_reply(kinds=scope) if scope is not None else contextlib.nullcontext():
            if stream:
                return await client.stream(messages, on_text=on_text, kind=kind)
            return await client.chat(messages, kind=kind)

    with patch("logging.Logger.warning") as warned, patch("logging.Logger.info"), patch("asyncio.sleep", new=AsyncMock()):
        # A reply: both headers, in chat() and in stream().
        for stream in (False, True):
            client, seen, _ = make()
            asyncio.run(call(client, stream=stream))
            check(f"s38_a_reply_sends_the_deadline_stream_{stream}", seen["primary"] == [deadline], seen)
        # No headers: a background kind, a join outside the reply scope, her own message, no next model.
        cases = {
            "summary_in_the_scope": {"kind": "summary"},
            "chat_outside_the_scope": {"scope": None},
            "her_own_message": {"kind": "proactive", "scope": ("proactive",)},
        }
        for name, options in cases.items():
            client, seen, _ = make()
            asyncio.run(call(client, **options))
            check(f"s38_no_deadline_for_{name}", seen["primary"] == [{}], seen)
        client, seen, _ = make(fallback=False, second=False)
        asyncio.run(call(client))
        check("s38_no_deadline_with_no_next_model", seen["primary"] == [{}], seen)
        # The fallback client never gets the headers (the primary in its refusal cooldown).
        client, seen, _ = make(second=False)
        client._cooldowns["reply"]._until = time.monotonic() + 60
        asyncio.run(call(client))
        check("s38_the_fallback_gets_no_deadline", seen == {"primary": [], "backup": [{}]}, seen)

        # HTTP 503 deadline_unreachable: the second model answers at once (REPLY_MODEL_ORDER=second).
        for fallback in (True, False):
            for stream in (False, True):
                warned.reset_mock()
                client, seen, sdk_client = make(refuse=True, fallback=fallback)
                answer = asyncio.run(call(client, stream=stream))
                tag = f"fallback_{fallback}_stream_{stream}"
                check(f"s38_the_second_model_answers_{tag}", answer == "second model answer"
                      and len(seen["primary"]) == 1 and not seen["backup"] and len(sdk_client.requests) == 1,
                      (answer, seen, len(sdk_client.requests)))
                lines = [c.args[0] % c.args[1:] for c in warned.call_args_list if "refused" in str(c.args[0])]
                check(f"s38_one_warn_line_{tag}", len(lines) == 1 and "code=deadline_unreachable action=next_model" in lines[0], lines)
                check(f"s38_no_cooldown_{tag}", client._cooldowns["reply"]._until == 0.0
                      and not client._cooldowns["reply"].unreachable_now(), client._cooldowns["reply"]._until)


# The route of each case of `test_s39_the_route_of_each_call`, recorded before the route refactor:
# the requests of each call ("pm" the primary, "fb" the fallback, "rm" the reply or world model; "~" a
# stream request, "D" with the deadline headers), and a hash of the whole record (requests, answers, routes,
# rows, log lines and cooldown state). NAMI_ROUTE_RECORD=1 prints the table of a run. Recorded again:
# 20 rows changed only in their hash, no row in its requests. 18 by the `lane=` field of the cooldown lines; the
# 2 `world_second_in_cooldown` rows because a world refusal puts only the background lane in cooldown, so
# `primary_in_cooldown` (the reply lane) is false.
_S39_EXPECTED: dict[str, tuple[str, str]] = {
    "chat/primary_only_ok": ("pm", "89c725aff01ab6c1"),
    "chat/primary_only_500": ("pm pm pm", "867217a78b9f6f35"),
    "chat/primary_only_out_of_scope": ("pm", "89c725aff01ab6c1"),
    "chat/fallback_primary_ok": ("pmD", "a66b4c85f0ed2d96"),
    "chat/fallback_primary_500": ("pmD pmD pmD fb", "831047dfbd4bea4b"),
    "chat/fallback_primary_500_out_of_scope": ("pm pm pm fb", "7a292d8fd28723bb"),
    "chat/fallback_both_fail": ("pmD pmD pmD fb fb fb", "1b8c675744136a13"),
    "chat/deadline_unreachable": ("pmD fb | pmD", "09a813233e126867"),
    "chat/deadline_unreachable_no_fallback": ("pm | pm", "c3d831e054a09d87"),
    "chat/model_not_found": ("pmD fb | pmD fb", "fabc309fd1a26799"),
    "chat/model_not_found_no_fallback": ("pm", "4b46f6780e323bdf"),
    "chat/refusal_429_then_cooldown": ("pmD fb | fb", "7cc15accb7d5b704"),
    "chat/refusal_503_capacity": ("pmD fb | fb", "84afe714a3fddb5b"),
    "chat/gateway_504": ("pmD fb | pmD", "2afdae6ec6e46531"),
    "chat/cooldown_fallback_fails": ("pmD fb | fb fb fb pm", "d68a3246a221257c"),
    "chat/cooldown_fallback_and_primary_fail": ("pmD fb | fb fb fb pm pm pm", "fd7feed2866c7a16"),
    "chat/failure_cooldown": ("pmD pmD pmD fb fb fb | pmD pmD pmD fb fb fb | pmD pmD pmD fb fb fb | fb fb fb pm pm pm", "4e61a4ec0efd98f3"),
    "chat/answer_cooldown": ("pmD pmD | pmD | pmD", "b81642396acafe1a"),
    "chat/reply_first_ok": ("rm", "a31b66973c77a25d"),
    "chat/reply_first_fails": ("rm pm", "8b97663a98e0f4f9"),
    "chat/reply_first_fails_then_primary_fails": ("rm pm pm pm fb", "01dbca8224010e55"),
    "chat/reply_first_out_of_scope": ("pm", "89c725aff01ab6c1"),
    "chat/reply_first_other_kind": ("pm", "89c725aff01ab6c1"),
    "chat/reply_first_own_message_kind": ("rm", "a31b66973c77a25d"),
    "chat/reply_first_in_cooldown": ("rm pm fb | rm fb", "63054bd65531dcfc"),
    "chat/reply_second_primary_ok": ("pmD", "a66b4c85f0ed2d96"),
    "chat/reply_second_primary_500": ("pmD pmD pmD rm", "1727e9c4939d74da"),
    "chat/reply_second_both_fail": ("pmD pmD pmD rm fb", "cbaa0d7a9cda323f"),
    "chat/reply_second_no_fallback": ("pmD pmD pmD rm", "1727e9c4939d74da"),
    "chat/reply_second_no_fallback_both_fail": ("pmD pmD pmD rm", "4314559d38f2c277"),
    "chat/reply_second_out_of_scope": ("pm pm pm fb", "7a292d8fd28723bb"),
    "chat/reply_second_in_cooldown": ("pmD rm | rm", "6ec3b5be669ccdd5"),
    "chat/reply_second_in_cooldown_model_fails": ("pmD rm | rm fb", "3373ee2071401d06"),
    "chat/reply_second_deadline_unreachable": ("pmD rm", "0f2dafed7de536cd"),
    "chat/reply_second_answer_cooldown": ("pmD pmD | pmD", "3e7525dc06da1595"),
    "chat/world_first_ok": ("rm+world", "e688d84b11a5dac3"),
    "chat/world_first_fails": ("rm+world pm | pm", "30266366cd8d6b42"),
    "chat/world_second_primary_ok": ("pm", "89c725aff01ab6c1"),
    "chat/world_second_primary_500": ("pm pm pm rm+world", "7f0affbccb842450"),
    "chat/world_second_both_fail": ("pm pm pm rm+world fb | pm pm pm fb", "ba1ab43841f84404"),
    "chat/world_second_in_cooldown": ("pm rm+world | rm+world", "37f128cc896ccec1"),
    "chat/reply_and_world_first": ("rm | rm+world", "c867e97ea0e8a5a4"),
    "chat/reasoning_only_then_answer": ("pmD pmD", "33bd8f484244412f"),
    "stream/primary_only_ok": ("pm~", "54278d195779180f"),
    "stream/primary_only_500": ("pm~ pm~ pm~", "868b3bd3fc85a383"),
    "stream/primary_only_out_of_scope": ("pm~", "54278d195779180f"),
    "stream/fallback_primary_ok": ("pm~D", "c1d3f3daa323fc6a"),
    "stream/fallback_primary_500": ("pm~D pm~D pm~D fb~", "39fa3e9749bf3974"),
    "stream/fallback_primary_500_out_of_scope": ("pm~ pm~ pm~ fb~", "ca3b440aac9f67ce"),
    "stream/fallback_both_fail": ("pm~D pm~D pm~D fb~ fb~ fb~", "43738619d0af0f89"),
    "stream/deadline_unreachable": ("pm~D fb~ | pm~D", "e90031c6f10f41fc"),
    "stream/deadline_unreachable_no_fallback": ("pm~ | pm~", "5adeb14f123e9f00"),
    "stream/model_not_found": ("pm~D fb~ | pm~D fb~", "dd555be9e4c72150"),
    "stream/model_not_found_no_fallback": ("pm~", "088adf73920a6670"),
    "stream/refusal_429_then_cooldown": ("pm~D fb~ | fb~", "35d4989c8d52dc81"),
    "stream/refusal_503_capacity": ("pm~D fb~ | fb~", "adf9d4430f0df247"),
    "stream/gateway_504": ("pm~D fb~ | pm~D", "167b9cd4ee1c1386"),
    "stream/cooldown_fallback_fails": ("pm~D fb~ | fb~ fb~ fb~ pm~", "b326ab8670e652e9"),
    "stream/cooldown_fallback_and_primary_fail": ("pm~D fb~ | fb~ fb~ fb~ pm~ pm~ pm~", "c92f85149dcb314e"),
    "stream/failure_cooldown": ("pm~D pm~D pm~D fb~ fb~ fb~ | pm~D pm~D pm~D fb~ fb~ fb~ | pm~D pm~D pm~D fb~ fb~ fb~ | fb~ fb~ fb~ pm~ pm~ pm~", "d6c0dc509a4c98b7"),
    "stream/answer_cooldown": ("pm~D pm~D | pm~D | pm~D", "2e8342f14c66a331"),
    "stream/reply_first_ok": ("rm", "57be9c18e4771824"),
    "stream/reply_first_fails": ("rm pm~", "7928b3fca51a5c01"),
    "stream/reply_first_fails_then_primary_fails": ("rm pm~ pm~ pm~ fb~", "87ddfe01beb2ab5c"),
    "stream/reply_first_out_of_scope": ("pm~", "54278d195779180f"),
    "stream/reply_first_other_kind": ("pm~", "54278d195779180f"),
    "stream/reply_first_own_message_kind": ("rm", "57be9c18e4771824"),
    "stream/reply_first_in_cooldown": ("rm pm~ fb~ | rm fb~", "015ec6d0005c56c7"),
    "stream/reply_second_primary_ok": ("pm~D", "c1d3f3daa323fc6a"),
    "stream/reply_second_primary_500": ("pm~D pm~D pm~D rm", "337155a2a93add21"),
    "stream/reply_second_both_fail": ("pm~D pm~D pm~D rm fb~", "36e69b02d6d47b5e"),
    "stream/reply_second_no_fallback": ("pm~D pm~D pm~D rm", "337155a2a93add21"),
    "stream/reply_second_no_fallback_both_fail": ("pm~D pm~D pm~D rm", "b4b0672234070c2b"),
    "stream/reply_second_out_of_scope": ("pm~ pm~ pm~ fb~", "ca3b440aac9f67ce"),
    "stream/reply_second_in_cooldown": ("pm~D rm | rm", "a15830489ad6ec54"),
    "stream/reply_second_in_cooldown_model_fails": ("pm~D rm | rm fb~", "565917a7e14ad02b"),
    "stream/reply_second_deadline_unreachable": ("pm~D rm", "a8ea31a43dc76e0f"),
    "stream/reply_second_answer_cooldown": ("pm~D pm~D | pm~D", "f82bebd4b368a3dd"),
    "stream/world_first_ok": ("pm~", "54278d195779180f"),
    "stream/world_first_fails": ("pm~ | pm~", "c367f73744a19faf"),
    "stream/world_second_primary_ok": ("pm~", "54278d195779180f"),
    "stream/world_second_primary_500": ("pm~ pm~ pm~ rm+world", "96c254c9d7402edb"),
    "stream/world_second_both_fail": ("pm~ pm~ pm~ rm+world fb~ | pm~ pm~ pm~ fb~", "0fa62e86770c4045"),
    "stream/world_second_in_cooldown": ("pm~ rm+world | rm+world", "501a397f2de49309"),
    "stream/reply_and_world_first": ("rm | pm~", "3fb5d7dfbfcb5aed"),
    "stream/reasoning_only_then_answer": ("pm~D pm~D", "a3798227838a1d10"),
    "chat/reply_first_with_tools": ("pmD", "a66b4c85f0ed2d96"),
    "chat/reply_first_json": ("pmD", "a66b4c85f0ed2d96"),
    "chat/reply_second_with_tools": ("pmD pmD pmD rm+tools", "fb747952332c4e51"),
    "chat/reply_second_json": ("pmD pmD pmD fb", "831047dfbd4bea4b"),
    "chat/world_first_tools_json": ("rm+world+tools | rm+world+json", "d02a4233024cea8b"),
    "chat/world_second_json": ("pm pm pm rm+world", "7f0affbccb842450"),
    "chat/no_fallback_allowed_in_cooldown": ("pmD fb | pm | fb", "e67fc56e97579b14"),
    "chat/no_fallback_allowed_primary_500": ("pm pm pm", "867217a78b9f6f35"),
    "chat/no_fallback_allowed_reply_second": ("pmD pmD pmD rm", "1727e9c4939d74da"),
    "tools/fallback_primary_500": ("pmD pmD pmD fb", "831047dfbd4bea4b"),
    "tools/world_second_primary_500": ("pm pm pm rm+world+tools", "2bac392085cc0713"),
    "tools/refusal_429_then_cooldown": ("pmD fb | fb", "7cc15accb7d5b704"),
}


def _s39_cases() -> list[tuple[str, dict, list[dict]]]:
    """The cases: (name, config, calls). Each primary, fallback and model script repeats its last step."""

    def call(path: str, kind: str = "chat", scope: tuple[str, ...] | None = ("chat",), **more) -> dict:
        return {"path": path, "kind": kind, "scope": scope, **more}

    fb = {"fallback": ["ok"]}
    cases: list[tuple[str, dict, list[dict]]] = []
    for path in ("chat", "stream"):
        one = [call(path)]
        two = [call(path), call(path)]
        world = [call(path, kind="world", scope=None)]
        cases += [
            (f"{path}/primary_only_ok", {"primary": ["ok"]}, one),
            (f"{path}/primary_only_500", {"primary": [500]}, one),
            (f"{path}/primary_only_out_of_scope", {"primary": ["ok"]}, [call(path, scope=None)]),
            (f"{path}/fallback_primary_ok", {"primary": ["ok"], **fb}, one),
            (f"{path}/fallback_primary_500", {"primary": [500], **fb}, one),
            (f"{path}/fallback_primary_500_out_of_scope", {"primary": [500], **fb}, [call(path, scope=None)]),
            (f"{path}/fallback_both_fail", {"primary": [500], "fallback": [500]}, one),
            (f"{path}/deadline_unreachable", {"primary": ["503:deadline_unreachable", "ok"], **fb}, two),
            (f"{path}/deadline_unreachable_no_fallback", {"primary": ["503:deadline_unreachable", "ok"]}, two),
            (f"{path}/model_not_found", {"primary": ["404:model_not_found"], **fb}, two),
            (f"{path}/model_not_found_no_fallback", {"primary": ["404:model_not_found"]}, one),
            (f"{path}/refusal_429_then_cooldown", {"primary": ["429:rate_limit_exceeded", "ok"], **fb}, two),
            (f"{path}/refusal_503_capacity", {"primary": ["503:model_capacity_exhausted", "ok"], **fb}, two),
            (f"{path}/gateway_504", {"primary": ["504:upstream_timeout", "ok"], **fb}, two),
            (f"{path}/cooldown_fallback_fails",
             {"primary": ["429:rate_limit_exceeded", "ok"], "fallback": ["ok", 500]}, two),
            (f"{path}/cooldown_fallback_and_primary_fail",
             {"primary": ["429:rate_limit_exceeded", 500], "fallback": ["ok", 500]}, two),
            (f"{path}/failure_cooldown", {"primary": [500], "fallback": [500], "cooldown": 30.0},
             [call(path) for _ in range(4)]),
            (f"{path}/answer_cooldown", {"primary": [500, "ok"], **fb, "cooldown": 30.0}, [*two, call(path)]),
            (f"{path}/reply_first_ok", {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]}, one),
            (f"{path}/reply_first_fails", {"primary": ["ok"], **fb, "reply": "first", "model": ["fail"]}, one),
            (f"{path}/reply_first_fails_then_primary_fails",
             {"primary": [500], **fb, "reply": "first", "model": ["fail"]}, one),
            (f"{path}/reply_first_out_of_scope",
             {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]}, [call(path, scope=None)]),
            (f"{path}/reply_first_other_kind",
             {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]}, [call(path, kind="summary")]),
            (f"{path}/reply_first_own_message_kind",
             {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]},
             [call(path, kind="proactive", scope=("proactive",))]),
            (f"{path}/reply_first_in_cooldown",
             {"primary": ["429:rate_limit_exceeded", "ok"], **fb, "reply": "first", "model": ["fail"]}, two),
            (f"{path}/reply_second_primary_ok", {"primary": ["ok"], **fb, "reply": "second", "model": ["ok"]}, one),
            (f"{path}/reply_second_primary_500", {"primary": [500], **fb, "reply": "second", "model": ["ok"]}, one),
            (f"{path}/reply_second_both_fail", {"primary": [500], **fb, "reply": "second", "model": ["fail"]}, one),
            (f"{path}/reply_second_no_fallback", {"primary": [500], "reply": "second", "model": ["ok"]}, one),
            (f"{path}/reply_second_no_fallback_both_fail",
             {"primary": [500], "reply": "second", "model": ["fail"]}, one),
            (f"{path}/reply_second_out_of_scope",
             {"primary": [500], **fb, "reply": "second", "model": ["ok"]}, [call(path, scope=None)]),
            (f"{path}/reply_second_in_cooldown",
             {"primary": ["429:rate_limit_exceeded", "ok"], **fb, "reply": "second", "model": ["ok"]}, two),
            (f"{path}/reply_second_in_cooldown_model_fails",
             {"primary": ["429:rate_limit_exceeded", "ok"], **fb, "reply": "second", "model": ["ok", "fail"]}, two),
            (f"{path}/reply_second_deadline_unreachable",
             {"primary": ["503:deadline_unreachable"], "reply": "second", "model": ["ok"]}, one),
            (f"{path}/reply_second_answer_cooldown",
             {"primary": [500, "ok"], **fb, "reply": "second", "model": ["ok"], "cooldown": 30.0}, two),
            (f"{path}/world_first_ok", {"primary": ["ok"], **fb, "world": "first", "model": ["ok"]}, world),
            (f"{path}/world_first_fails", {"primary": ["ok"], **fb, "world": "first", "model": ["fail"]},
             [*world, *world]),
            (f"{path}/world_second_primary_ok", {"primary": ["ok"], **fb, "world": "second", "model": ["ok"]}, world),
            (f"{path}/world_second_primary_500", {"primary": [500], **fb, "world": "second", "model": ["ok"]}, world),
            (f"{path}/world_second_both_fail",
             {"primary": [500], **fb, "world": "second", "model": ["fail"]}, [*world, *world]),
            (f"{path}/world_second_in_cooldown",
             {"primary": ["429:rate_limit_exceeded", "ok"], **fb, "world": "second", "model": ["ok"]}, [*world, *world]),
            (f"{path}/reply_and_world_first",
             {"primary": ["ok"], **fb, "reply": "first", "world": "first", "model": ["ok"]}, [*one, *world]),
            (f"{path}/reasoning_only_then_answer", {"primary": ["reasoning", "ok"], **fb}, one),
        ]
    tools = [call("tools")]
    cases += [
        ("chat/reply_first_with_tools", {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]}, tools),
        ("chat/reply_first_json", {"primary": ["ok"], **fb, "reply": "first", "model": ["ok"]},
         [call("chat", json=True)]),
        ("chat/reply_second_with_tools", {"primary": [500], **fb, "reply": "second", "model": ["ok"]}, tools),
        ("chat/reply_second_json", {"primary": [500], **fb, "reply": "second", "model": ["ok"]},
         [call("chat", json=True)]),
        ("chat/world_first_tools_json", {"primary": ["ok"], **fb, "world": "first", "model": ["ok"]},
         [call("tools", kind="world", scope=None), call("chat", kind="world", scope=None, json=True)]),
        ("chat/world_second_json", {"primary": [500], **fb, "world": "second", "model": ["ok"]},
         [call("chat", kind="world", scope=None, json=True)]),
        ("chat/no_fallback_allowed_in_cooldown", {"primary": ["429:rate_limit_exceeded", "ok"], **fb},
         [call("chat"), call("chat", allow=False), call("chat")]),
        ("chat/no_fallback_allowed_primary_500", {"primary": [500], **fb}, [call("chat", allow=False)]),
        ("chat/no_fallback_allowed_reply_second", {"primary": [500], **fb, "reply": "second", "model": ["ok"]},
         [call("chat", allow=False)]),
        ("tools/fallback_primary_500", {"primary": [500], **fb}, tools),
        ("tools/world_second_primary_500", {"primary": [500], **fb, "world": "second", "model": ["ok"]},
         [call("tools", kind="world", scope=None)]),
        ("tools/refusal_429_then_cooldown", {"primary": ["429:rate_limit_exceeded", "ok"], **fb}, [*tools, *tools]),
    ]
    return cases



def test_s38b_the_deadline_follows_llm_primary_wait() -> None:
    """Decision (2026-11-29): the primary gets more time. The deadline header is LLM_PRIMARY_WAIT in
    ms, not a fixed 16000 ms."""
    from app.llm import LLMClient

    more = {"fallback_base_url": "https://f", "fallback_model": "backup-model", "fallback_api_key": "fk"}
    long_wait = LLMClient(api_key="k", base_url="https://p", model="m", timeout=40.0, total_timeout=90.0,
                          primary_wait=35.0, **more)
    check("s38b_deadline_is_the_primary_wait", long_wait._reply_deadline_headers()["X-Request-Deadline-Ms"] == "35000",
          long_wait._reply_deadline_headers())
    default_wait = LLMClient(api_key="k", base_url="https://p", model="m", timeout=40.0, total_timeout=90.0, **more)
    check("s38b_deadline_defaults_to_llm_timeout",
          default_wait._reply_deadline_headers()["X-Request-Deadline-Ms"] == "40000", default_wait._reply_deadline_headers())

def test_s39_the_route_of_each_call() -> None:
    """Each route case (primary only, with the fallback, the reply model first or second, the world model
    first or second, cooldown on and off, the refusal codes, chat, tools and stream) gives the same requests,
    answers, rows and log lines as main before the route refactor. Synthetic names and texts only."""
    print("\n--- Section 39: the route of each call ---")
    import hashlib
    import json as _json
    import logging
    import re

    import httpx

    import app.llm as llm_mod
    from app.llm import LLMClient, answer_route, direct_reply
    from app.llm_types import LLMError

    trail: list[str] = []
    lines: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            text = record.getMessage()
            text = re.sub(r"(took=|after=)\d+(?:\.\d+)?", r"\1N", text)
            text = re.sub(r"since=\S+ \S+", "since=T", text)
            lines.append(f"{record.levelname} {text}")

    def sse(**delta) -> bytes:
        frame = _json.dumps({"choices": [{"delta": delta, "finish_reason": "stop"}]})
        return f"data: {frame}\n\ndata: [DONE]\n\n".encode()

    class Ep:
        """A synthetic provider that answers by its script; each request goes to `trail`."""

        def __init__(self, name: str, script: list) -> None:
            self.name, self.script = name, list(script)

        async def __call__(self, req: httpx.Request) -> httpx.Response:
            streaming = bool(_json.loads(req.content).get("stream"))
            deadline = "D" if req.headers.get("x-request-deadline-ms") else ""
            trail.append(f"{self.name}{'~' if streaming else ''}{deadline}")
            step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            if step == "ok":
                text = f"{self.name} answer."
                if streaming:
                    return httpx.Response(200, content=sse(content=text))
                return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
            if step == "reasoning":
                if streaming:
                    return httpx.Response(200, content=sse(reasoning_content="synthetic thought"))
                return httpx.Response(200, json={"choices": [{"message": {"content": "", "reasoning_content": "synthetic thought"},
                                                              "finish_reason": "stop"}], "usage": {}})
            status, _, code = str(step).partition(":")
            body = {"error": {"code": code, "message": "synthetic"}} if code else {"error": {"message": "synthetic"}}
            return httpx.Response(int(status), json=body)

    class ModelDouble:
        """The reply model and the world model (`app/reply_model.AnthropicReply`): answers by its script."""

        model = "rm"

        def __init__(self, script: list) -> None:
            self.script = list(script)

        async def answer_with_tools(self, messages, tools, *, limit, on_text, max_tokens, json_mode, world):
            trail.append(f"rm{'+world' if world else ''}{'+tools' if tools else ''}{'+json' if json_mode else ''}")
            step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            if step != "ok":
                raise LLMError("synthetic model failure")
            if on_text is not None:
                await on_text("rm answer.")
            return "rm answer.", [], {"input_tokens": 1, "output_tokens": 1}

    def make(cfg: dict) -> tuple[LLMClient, list[dict]]:
        more = {}
        if "fallback" in cfg:
            more = {"fallback_base_url": "https://f.mock", "fallback_model": "fb", "fallback_api_key": "fk"}
        c = LLMClient(api_key="k", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0,
                      fallback_cooldown=cfg.get("cooldown", 0.0), thinking_cooldown=60, **more)
        c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(Ep("pm", cfg["primary"])))
        if "fallback" in cfg:
            c._get_fallback()._client = httpx.AsyncClient(base_url="https://f.mock",
                                                   transport=httpx.MockTransport(Ep("fb", cfg["fallback"])))
        if "model" in cfg:
            model = ModelDouble(cfg["model"])
            c.set_plans({use: UsePlan(**{cfg[use]: (model,)}) for use in ("reply", "world") if use in cfg})
        rows: list[dict] = []
        c.set_recorder(rows.append)
        return c, rows

    tool = {"type": "function", "function": {"name": "act", "description": "Do one thing.",
                                             "parameters": {"type": "object", "properties": {}}}}

    async def one(c: LLMClient, spec: dict) -> dict:
        messages = [{"role": "system", "content": "synthetic system"}, {"role": "user", "content": "synthetic line"}]
        scope = direct_reply(kinds=spec["scope"]) if spec["scope"] else contextlib.nullcontext()
        shown: list[str] = []

        async def on_text(text: str) -> None:
            shown.append(text)

        with scope, answer_route() as route:
            try:
                if spec["path"] == "stream":
                    answer: object = await c.stream(messages, on_text=on_text, kind=spec["kind"])
                elif spec["path"] == "tools":
                    answer, _calls = await c.chat_with_tools(messages, [tool], kind=spec["kind"])
                else:
                    answer = await c.chat(messages, kind=spec["kind"], json_mode=spec.get("json", False),
                                          allow_fallback=spec.get("allow", True))
            except LLMError as exc:
                answer = type(exc).__name__
        return {"answer": answer, "route": [route.model, route.fallback], "shown": len(shown)}

    async def no_backoff(_seconds: float) -> None:
        return None

    async def run(cfg: dict, calls: list[dict]) -> dict:
        c, rows = make(cfg)
        record: dict = {"calls": []}
        for spec in calls:
            del trail[:]
            m = len(rows)
            got = await one(c, spec)
            got["tried"] = list(trail)
            got["rows"] = [f"{r.get('model')}:{r.get('status')}:{r.get('retry_reason') or ''}" for r in rows[m:]]
            got["cooldown"] = c.provider_status()["primary_in_cooldown"]
            record["calls"].append(got)
        await c.aclose()
        return record

    record_mode = os.environ.get("NAMI_ROUTE_RECORD") == "1"
    grab = Grab(level=logging.INFO)
    llm_log = logging.getLogger("app.llm")
    old_level, old_propagate = llm_log.level, llm_log.propagate
    llm_log.setLevel(logging.INFO)
    llm_log.propagate = False
    llm_log.addHandler(grab)
    try:
        with patch.object(llm_mod.asyncio, "sleep", no_backoff):
            for name, cfg, calls in _s39_cases():
                del lines[:]
                record = asyncio.run(run(cfg, calls))
                record["logs"] = list(lines)
                tried = " | ".join(" ".join(call["tried"]) or "-" for call in record["calls"])
                digest = hashlib.sha256(_json.dumps(record, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
                if record_mode:
                    print(f"    {name!r}: ({tried!r}, {digest!r}),")
                    continue
                want = _S39_EXPECTED.get(name)
                check(f"s39_{name}", want == (tried, digest), {"want": want, "got": (tried, digest), "record": record})
    finally:
        llm_log.removeHandler(grab)
        llm_log.setLevel(old_level)
        llm_log.propagate = old_propagate
    if not record_mode:
        check("s39_each_expected_case_ran", len(_S39_EXPECTED) == len(_s39_cases()), len(_S39_EXPECTED))


def test_s40_background_work_keeps_the_route_of_a_reply() -> None:
    """Replies and background work have their own primary cooldown. Primary failures and refusals of
    world visits, of her own messages and of summaries do not send a reply to the fallback. Failures of replies
    keep their own rules, and do not send background work to the fallback. Fake transports; synthetic texts only."""
    print("\n--- Section 40: background work keeps the route of a reply ---")
    import httpx

    import app.llm as llm_mod
    from app.llm import LLMClient

    class Ep:
        """A synthetic provider. `refuse`: the HTTP status of each answer; None: an answer."""

        def __init__(self, name: str) -> None:
            self.name, self.count = name, 0
            self.refuse: int | None = None
            self.code = ""

        async def __call__(self, _req: httpx.Request) -> httpx.Response:
            self.count += 1
            if self.refuse is not None:
                return httpx.Response(self.refuse, json={"error": {"code": self.code, "message": "synthetic"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": f"{self.name} answer."},
                                                          "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    def make() -> tuple[LLMClient, Ep, Ep]:
        primary, fallback = Ep("primary"), Ep("fallback")
        c = LLMClient(api_key="k", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0,
                      fallback_base_url="https://f.mock", fallback_model="fb", fallback_api_key="fk",
                      fallback_cooldown=300.0)
        c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(primary))
        c._get_fallback()._client = httpx.AsyncClient(base_url="https://f.mock", transport=httpx.MockTransport(fallback))
        return c, primary, fallback

    msgs = [{"role": "user", "content": "synthetic line"}]

    async def no_backoff(_seconds: float) -> None:
        return None

    async def scene(fail_kind: str, status: int, code: str, then_kind: str) -> tuple[str, int, int]:
        """3 calls of `fail_kind` that the primary refuses with `status`, then one call of `then_kind` with a
        working primary: (its answer, primary requests, fallback requests of that last call)."""
        c, primary, fallback = make()
        primary.refuse, primary.code = status, code
        for _ in range(3):
            await c.chat(msgs, kind=fail_kind)
        primary.refuse = None
        p0, f0 = primary.count, fallback.count
        answer = await c.chat(msgs, kind=then_kind)
        await c.aclose()
        return answer, primary.count - p0, fallback.count - f0

    cases = (
        # name, the kind that fails, status, code, the kind of the next call, the model that must answer it
        ("world_500_then_reply", "world", 500, "", "chat", "primary"),
        ("world_429_then_reply", "world", 429, "rate_limit_exceeded", "chat", "primary"),
        ("summary_500_then_reply", "summary", 500, "", "chat", "primary"),
        ("own_message_500_then_reply", "proactive", 500, "", "chat", "primary"),
        ("followup_500_then_sticker_pick", "followup", 500, "", "sticker", "primary"),
        # The rules of replies stay: their own failures send the next reply to the fallback.
        ("reply_500_then_reply", "chat", 500, "", "chat", "fallback"),
        ("reply_429_then_reply", "chat", 429, "rate_limit_exceeded", "chat", "fallback"),
        # And the failures of replies do not send background work to the fallback.
        ("reply_500_then_world", "chat", 500, "", "world", "primary"),
        ("world_500_then_world", "world", 500, "", "world", "fallback"),
    )
    with patch.object(llm_mod.asyncio, "sleep", no_backoff):
        for name, fail_kind, status, code, then_kind, want in cases:
            answer, p, f = asyncio.run(scene(fail_kind, status, code, then_kind))
            expected = (f"{want} answer.", 1 if want == "primary" else 0, 1 if want == "fallback" else 0)
            check(f"s40_{name}", (answer, p, f) == expected, {"want": expected, "got": (answer, p, f)})

    # The status for /panel and the health page: the reply lane, and the background lane on its own keys.
    c, primary, _fallback = make()
    primary.refuse, primary.code = 429, "rate_limit_exceeded"
    with patch.object(llm_mod.asyncio, "sleep", no_backoff):
        asyncio.run(c.chat(msgs, kind="world"))
    status = c.provider_status()
    check("s40_status_reply_lane_not_in_cooldown",
          status["primary_in_cooldown"] is False and status["active_model"] == "pm", status)
    check("s40_status_background_lane_in_cooldown",
          status.get("background_in_cooldown") is True and status.get("background_cooldown_remaining_seconds", 0) > 0,
          status)
    asyncio.run(c.aclose())


def test_s40b_each_model_key_has_its_own_cooldown() -> None:
    """A use with its own key (`LLM_API_KEY_<GROUP>`) has its own primary cooldown in its lane. Failures
    and refusals of the world key do not send a summary, an image description or her own message to the fallback.
    Uses on the same key (LLM_API_KEY) keep one cooldown for each lane. Fake transports; synthetic texts."""
    print("\n--- Section 40b: each model key has its own cooldown ---")
    import httpx

    import app.llm as llm_mod
    from app.llm import LLMClient

    class Ep:
        """A synthetic provider. `refuse`: the HTTP status of each answer for a key in `keys` (all keys when
        `keys` is empty); None: an answer."""

        def __init__(self, name: str) -> None:
            self.name, self.count = name, 0
            self.refuse: int | None = None
            self.keys: set[str] = set()

        async def __call__(self, req: httpx.Request) -> httpx.Response:
            self.count += 1
            key = req.headers.get("authorization", "").removeprefix("Bearer ")
            if self.refuse is not None and (not self.keys or key in self.keys):
                return httpx.Response(self.refuse, json={"error": {"code": "rate_limit_exceeded", "message": "synthetic"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": f"{self.name} answer."},
                                                          "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    def make(keys: dict[str, str]) -> tuple[LLMClient, Ep, Ep]:
        primary, fallback = Ep("primary"), Ep("fallback")
        c = LLMClient(api_key="k-default", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0,
                      fallback_base_url="https://f.mock", fallback_model="fb", fallback_api_key="fk",
                      fallback_cooldown=300.0, api_keys=keys)
        c._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(primary))
        c._get_fallback()._client = httpx.AsyncClient(base_url="https://f.mock", transport=httpx.MockTransport(fallback))
        return c, primary, fallback

    msgs = [{"role": "user", "content": "synthetic line"}]
    own = {"reply": "k-reply", "vision": "k-vision", "background": "k-background", "world": "k-world"}

    async def no_backoff(_seconds: float) -> None:
        return None

    async def scene(keys: dict[str, str], status: int, refused_keys: set[str], then_kind: str) -> tuple[str, int, int]:
        """3 world calls that the primary refuses with `status` (for `refused_keys`, or each key), then one call
        of `then_kind` with a working primary: (its answer, primary requests, fallback requests of that call)."""
        c, primary, fallback = make(keys)
        primary.refuse, primary.keys = status, refused_keys
        for _ in range(3):
            await c.chat(msgs, kind="world")
        primary.refuse = None
        p0, f0 = primary.count, fallback.count
        answer = await c.chat(msgs, kind=then_kind)
        await c.aclose()
        return answer, primary.count - p0, fallback.count - f0

    cases = (
        # name, the keys, status of the world calls, the keys that the primary refuses, next kind, its model
        ("world_key_429_then_summary", own, 429, set(), "summary", "primary"),
        ("world_key_500_then_summary", own, 500, set(), "summary", "primary"),
        ("world_key_429_then_own_message", own, 429, set(), "proactive", "primary"),
        ("world_key_500_then_follow_up", own, 500, set(), "followup", "primary"),
        ("world_key_429_then_world", own, 429, set(), "world", "fallback"),
        ("world_key_500_then_world", own, 500, set(), "world", "fallback"),
        # The key of the world refused (401): each world call goes again with LLM_API_KEY, and nothing cools down.
        ("world_key_401_then_world", own, 401, {"k-world"}, "world", "primary"),
        ("world_key_401_then_summary", own, 401, {"k-world"}, "summary", "primary"),
        # One key for all uses: one cooldown for the background lane, as before.
        ("one_key_429_then_summary", {}, 429, set(), "summary", "fallback"),
        ("one_key_500_then_summary", {}, 500, set(), "summary", "fallback"),
        # A use with no own key next to uses with own keys: it keeps the cooldown of LLM_API_KEY.
        ("world_on_default_key_429_then_summary", {"background": "k-background"}, 429, set(), "summary", "primary"),
        ("world_on_default_key_429_then_unknown_kind", {"background": "k-background"}, 429, set(), "no-such-kind",
         "fallback"),
    )
    with patch.object(llm_mod.asyncio, "sleep", no_backoff):
        for name, keys, status, refused_keys, then_kind, want in cases:
            answer, p, f = asyncio.run(scene(keys, status, refused_keys, then_kind))
            expected = (f"{want} answer.", 1 if want == "primary" else 0, 1 if want == "fallback" else 0)
            check(f"s40b_{name}", (answer, p, f) == expected, {"want": expected, "got": (answer, p, f)})

    # The status: replies are not in cooldown; the background lane is, through the world key.
    c, primary, _fallback = make(own)
    primary.refuse = 429
    with patch.object(llm_mod.asyncio, "sleep", no_backoff):
        asyncio.run(c.chat(msgs, kind="world"))
    status = c.provider_status()
    check("s40b_status_background_lane_in_cooldown_by_one_key",
          status["primary_in_cooldown"] is False and status.get("background_in_cooldown") is True, status)
    asyncio.run(c.aclose())


def test_s41_the_import_layers() -> None:
    """An import from a lower layer to a higher layer fails `ops/import_layers.py`, and so does an import of a
    private name of another module; the code of `app/` passes."""
    print("\n--- S41: the import layers ---")
    from ops import import_layers as layers

    problems = layers.check(Path(ROOT))
    check("s41_app_has_no_upward_import", problems == [], problems)
    no_reason = [key for key, (_names, reason) in layers.ALLOWED.items() if len(reason.split()) < 5]
    check("s41_each_exception_says_why", no_reason == [], no_reason)

    files = {
        "app/__init__.py": "",
        "app/proactive.py": "def day_start():\n    return 0\n",
        "app/persona.py": "TONES = {}\nOTHER = 1\n_HIDDEN = 2\nprint(_HIDDEN)\n",
        # a private name of another module, also from a lower layer
        "app/follow_up.py": "from .persona import _HIDDEN\n",
        # an import inside a function counts
        "app/config.py": "def later():\n    from .proactive import day_start\n    return day_start\n",
        # an import for a type checker only does not count
        "app/her_state.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from app.proactive import day_start\n",
        # an allowed name passes; a new name from the same module does not
        "app/chat_settings.py": "from app.persona import OTHER, TONES\n",
        "app/brand_new.py": "",
    }
    allowed = {
        ("app.chat_settings", "app.persona"): (frozenset({"TONES"}), "probe (#755)"),
        ("app.diary", "app.persona"): (frozenset({"mask_muted"}), "probe (#755)"),
    }
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in files.items():
            (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        found = layers.check(Path(tmp), allowed=allowed)
    expected = [
        "no layer: app.brand_new (add a rule to RULES in ops/import_layers.py)",
        "upward import: app.config (settings) imports day_start from app.proactive (her messages) at line 2",
        "upward import: app.chat_settings (decide) imports OTHER from app.persona (reply) at line 1",
        "unused exception: app.diary -> app.persona: mask_muted (remove it from ALLOWED)",
        "private import: app.follow_up imports _HIDDEN from app.persona at line 1"
        " (make the name public in its owner, or move the use there)",
    ]
    check("s41_probe_problems", sorted(found) == sorted(expected), found)
    check("s41_new_handler_module_has_a_layer", layers.layer_of("app.handlers.reply_gate") == "owner view")
    check("s41_new_db_module_has_a_layer", layers.layer_of("app.db.messages") == "storage")
    check("s41_cli_exit_code", layers.main(["--root", ROOT]) == 0)

    # Cycles: main has none, and a cycle that one import in a function closes is found.
    check("s41_app_has_no_import_cycle", layers.cycles(Path(ROOT)) == [], layers.cycles(Path(ROOT)))
    cycle_files = {
        "app/__init__.py": "",
        "app/persona.py": "from .prompt_builder import build\n\n\ndef base():\n    return build\n",
        "app/prompt_builder.py": "def build():\n    from .persona import base\n    return base\n",
        # a chain of three: a -> b -> c -> a
        "app/proactive.py": "from .follow_up import x\n",
        "app/follow_up.py": "from .own_prompts import y\nx = 1\n",
        "app/own_prompts.py": "def y():\n    from .proactive import x\n    return x\n",
        # an import for a type checker only closes no cycle
        "app/config.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .decide import z\n",
        "app/decide.py": "from .config import Settings\nz = 1\n",
    }
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in cycle_files.items():
            (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        found_cycles = layers.cycles(Path(tmp))
        cycle_problems = [line for line in layers.check(Path(tmp)) if line.startswith("import cycle")]
    check(
        "s41_synthetic_cycles_are_found",
        found_cycles == [["app.follow_up", "app.own_prompts", "app.proactive"], ["app.persona", "app.prompt_builder"]],
        found_cycles,
    )
    check("s41_check_reports_each_cycle", len(cycle_problems) == 2, cycle_problems)


def test_s42_suite_functions_stay_short() -> None:
    """A function in tests/suites has 200 lines or less (`tests/function_length.py`); a longer one fails."""
    print("\n--- S42: the length of the functions in the suites ---")
    from tests import function_length as length

    problems = length.check()
    check("s42_no_suite_function_has_more_than_200_lines", problems == [], problems)

    body = "\n".join(f"    x = {n}" for n in range(199))
    probe = f"def short():\n{body}\n\n\ndef long():\n{body}\n    x = 199\n"
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "test_probe.py").write_text(probe, encoding="utf-8")
        Path(tmp, "helper_probe.py").write_text(f"def not_a_suite():\n{body}\n    x = 199\n", encoding="utf-8")
        found = length.check(Path(tmp))
        code = length.main(["--root", tmp])
    check("s42_a_function_of_201_lines_is_found", found == ["test_probe.py:203 long has 201 lines (limit 200)"], found)
    check("s42_cli_exit_code_is_1_for_a_long_function", code == 1, code)


def test_s42b_each_suite_test_is_called() -> None:
    """A `test_*` of a suite that its `main()` does not call passes in silence
    (`tests/suite_calls.py`)."""
    print("\n--- S42b: each test function of a suite is called ---")
    from tests import suite_calls as calls

    problems = calls.check()
    check("s42b_each_suite_test_is_called", problems == [], problems)
    probe = ("def test_run():\n    pass\n\n\ndef test_forgotten():\n    pass\n\n\n"
             "def helper():\n    test_forgotten\n\n\ndef main():\n    test_run()\n")
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "test_probe.py").write_text(probe.replace("    test_forgotten\n", "    pass\n"), encoding="utf-8")
        found = calls.check(Path(tmp))
        code = calls.main(["--root", tmp])
        Path(tmp, "test_probe.py").write_text(probe, encoding="utf-8")
        named = calls.check(Path(tmp))
    check("s42b_an_uncalled_test_is_found", found == ["test_probe.py:5 test_forgotten is not called: add it to main() "
                                                      "of the suite"], found)
    check("s42b_cli_exit_code_is_1_for_an_uncalled_test", code == 1, code)
    check("s42b_a_named_test_is_not_found", named == [], named)


# A small tree for tests/controls.py. The suite `test_tiny_more` fails always, so it must not run for `test_tiny`.
_S42C_FILES = {
    "app/__init__.py": "",
    "app/db/__init__.py": "",
    "app/limits.py": "def few(count):\n    return count <= 5\n\n\ndef named(text):\n    return bool(text)\n\n\n"
                     "def untested(count):\n    return count > 0\n",
    "tests/manifest.py": "import os\nBOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
                         "SUITES = [{'name': n, 'script': f'{BOT_DIR}/tests/suites/{n}.py', 'note': 'synthetic'} "
                         "for n in ('test_tiny', 'test_tiny_more', 'test_empty', 'test_missing')]\n",
    "tests/suites/test_tiny.py": """import sys
from app.limits import few, named
from tests.suites._fixtures import check
FAIL = 0
check('a limit of 5', not few(6), 'the detail')
check('no empty name', not named(''), 'the detail')
check('restore: only one', True)
if False:  # extra
    raise RuntimeError('stopped')
sys.exit(int(FAIL > 0))
""",
    "tests/suites/test_empty.py": "pass\n",
    "tests/suites/test_missing.py": "from tests.suites._fixtures import check\ncheck('other', True)\n",
    "tests/suites/test_tiny_more.py": "from tests.suites._fixtures import check\ncheck('a limit of 5', False)\nraise SystemExit(1)\n",
    "body/package.json": "{}",
    "body/test/x.test.mjs": "guard on\n",
    "body/test/skip.test.mjs": "skip\n",
    "body/test/other.mjs": "guard on\n",
    # The test image has no Node. Supply the result of the reporter for each case.
    "bin/node": '''#!/bin/sh
for file; do :; done
case $(cat "$file") in
'guard on') echo '{"end":"normal","ran":["a # b","inner: one"],"failed":[],"skipped":[]}'; exit 0;;
'guard off') echo '{"end":"normal","ran":["a # b","inner: one"],"failed":["a # b","inner: one"],"skipped":[]}';;
skip) echo '{"end":"normal","ran":["a # b"],"failed":[],"skipped":["inner: one"]}'; exit 0;;
hang) exec sleep 3;;
*) echo '{"end":"crash","ran":["a # b"],"failed":["a # b"],"skipped":[]}';;
esac
exit 1
''',
}


def _s42c_list(*controls: dict) -> str:
    return "".join("[[control]]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in control.items())
                   for control in controls)


def test_s42c_control_lists() -> None:
    from tests import controls

    good = dict(name="works", file="app/limits.py", old="count <= 5", new="True", suite="test_tiny", fails=["a limit of 5"])
    cases = {"empty": "", "array": "control = []", "table": "control = [1]", "not_toml": "[[control", "top": _s42c_list(good) + "[[controls]]\nname='omitted'"}
    for name, change in {"no_names": {"fails": []}, "wrong_key": {"nwe": "misspelled"}, "type": {"suite": 1},
                         "space": {"old": "  "}, "name_type": {"fails": [2]}, "blank": {"fails": [""]},
                         "duplicate": {"fails": ["a", "a"]}, "same": {"new": good["old"]}}.items():
        cases[name] = _s42c_list(good, {**good, "name": name, **change})
    for name, text in cases.items():
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as said:
            path = Path(tmp) / "bad.toml"
            path.write_text(text, encoding="utf-8")
            with patch.object(controls, "attempt", side_effect=AssertionError("worker started")):
                try:
                    code = controls.main([str(path)])
                except (AssertionError, TypeError, ValueError, AttributeError):
                    code = -1
            out = said.getvalue()
        check(f"s42c_list_{name}", code == 1 and out.startswith("RED")
              and (name in ("empty", "array", "table", "not_toml", "top") or name in out), (code, out[:400]))


def test_s42c_control_runs() -> None:
    _s42c_run("success")


def test_s42c_control_failures() -> None:
    _s42c_run("reports")


def test_s42c_control_stops() -> None:
    _s42c_run("stops")
    _s42c_run("complete")


def test_s42c_control_paths() -> None:
    _s42c_run("paths")


def test_s42c_control_node() -> None:
    _s42c_run("node")


def _s42c_run(group: str) -> None:
    """A control needs a real baseline and the entire result, even after the first failed assertion."""
    print("\n--- S42c: the control runs ---")

    def tiny(name: str, old: str, new: str, *fails: str, **other) -> dict:
        return {"name": name, "suite": "test_tiny", "file": "app/limits.py", "old": old, "new": new, "fails": fails, **other}

    body = {"suite": "body/test/x.test.mjs", "file": "body/test/x.test.mjs"}
    script = {"file": "tests/suites/test_tiny.py"}
    five = tiny("five", "count <= 5", "True", "a limit of 5")
    node = tiny("node", "guard on", "guard off", "a # b", "inner: one", **body)
    patch_text = ("--- a/app/limits.py\n+++ b/app/limits.py\n@@ -5,5 +5,5 @@\n def named(text):\n"
                  "-    return bool(text)\n+    return True\n \n \n def untested(count):\n")
    patched = {"name": "patched", "suite": "test_tiny", "patch": patch_text, "fails": ["no empty name"]}
    many = "for i in range(43): check(f'case_{i}', not few(6))\n"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        for name, text in _S42C_FILES.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        (root / "bin" / "node").chmod(0o755)
        (root / "ops").mkdir()
        for name in ("tests/__init__.py", "tests/controls.py", "tests/run_all.py", "tests/runner_policy.py", "tests/offline_guard.py",
                     "tests/guard_bootstrap.py", "tests/sitecustomize.py", "ops/__init__.py", "ops/sandbox_paths.py", "tests/suites/_fixtures.py"):
            shutil.copy(Path(ROOT) / name, root / name)
        env = {key: value for key, value in os.environ.items() if key not in ("TEST_TMPDIR", "BOT_TEST_TMP_ROOT")}
        env.update(BOT_ROOT=str(root), PATH=f"{root / 'bin'}{os.pathsep}{env['PATH']}", TEST_RUNNER_TIMEOUT="1" if group == "node" else "3" if group == "stops" else "30")

        def run(text: str) -> tuple[int, str]:
            (root / "tests" / "controls.toml").write_text(text, encoding="utf-8")
            done = subprocess.run([sys.executable, str(root / "tests" / "controls.py"), "-j", "2"], env=env, text=True,
                                  capture_output=True, encoding="utf-8")
            return done.returncode, done.stdout + done.stderr

        if group == "success":
            target = root / script["file"]
            original = target.read_text(encoding="utf-8")
            target.write_text(original.replace("if False:", many + "if False:"), encoding="utf-8")
            names = ["a limit of 5", *(f"case_{i}" for i in range(43))]
            complete = {**five, "fails": names}
            code, out = run(_s42c_list(complete, patched, node))
            check("s42c_caught_guards_are_green", code == 0 and "CONTROLS caught=3 red=0" in out, out[-1500:])
            code, out = run(_s42c_list({**complete, "name": "short", "fails": names[:40]}))
            check("s42c_full_report", code == 1 and "another assertion failed: case_42" in out, out[:400])
            target.write_text(original, encoding="utf-8")
            return
        if group == "complete":
            first = "check('a limit of 5', False)"
            line = "check('a limit of 5', not few(6), 'the detail')"
            def edit(name: str, change: str) -> dict:
                return tiny(name, line, change, "a limit of 5", **script)

            cases = [edit("exit", first + "\nraise SystemExit(1)"),
                     edit("return", "def run():\n    " + first + "\n    return 1\nsys.exit(run())"),
                     edit("thread", first + "\nimport threading\nt = threading.Thread(target=lambda: 1/0)\nt.start()\nt.join()"),
                     edit("trace", first + "\nprint('Traceback (most recent call last):')"),
                     edit("first", "check('a limit of 5', False, raise_on_fail=True)"),
                     tiny("delete", " <= 5", "", "a limit of 5")]
            code, out = run(_s42c_list(*cases[:-1]))
            for name, reason in (("exit", "incomplete"), ("return", "incomplete"), ("thread", "crash"), ("trace", "crash")):
                actual = next((x for x in out.splitlines() if f" {name}: " in x), "")
                check(f"s42c_reject_{name}", actual.startswith("RED") and reason in actual, actual or out[:400])
            check("s42c_first_check_can_stop", "caught  first:" in out, out[:400])
            code, out = run(_s42c_list(cases[-1]))
            check("s42c_delete_guard", "caught  delete:" in out and code == 0, out[:400])
            return
        outside = Path(tmp) / "outside"
        outside.write_text("unchanged", encoding="utf-8")
        (root / "link").symlink_to(outside)
        (root / "body/test/out.test.mjs").symlink_to(outside)
        (root / "bad").mkdir()
        (root / "bad/package.json").symlink_to(outside)
        (root / "bad/x.test.mjs").write_text("guard on", encoding="utf-8")
        red = {
            "untested": (tiny("", "count > 0", "True", "a limit of 5"), "nothing failed"),
            "wrong": ({**five, "fails": ["a limit"]}, "unchanged"),
            "colon": (tiny("", "only one', True", "only one', False", "restore", **script), "unchanged"),
            "missing": ({**five, "fails": ["a limit of 5", "no empty name"]}, "did not fail: no empty name"),
            "extra": (tiny("", "if False:", "check('a limit of 5', False)\ncheck('no empty name', False)\nif False:", "a limit of 5", **script), "another assertion failed: no empty name"),
            "crash": (tiny("", "if False:", "check('a limit of 5', False)\nif True:", "a limit of 5", **script), "crash"),
            "no_report": (tiny("", "if False:", "check('a limit of 5', False)\nimport os; os._exit(1)\nif False:", "a limit of 5", **script), "crash"),
            "timeout": (tiny("", "if False:", "check('a limit of 5', False)\nimport time; time.sleep(8)\nif False:", "a limit of 5", **script), "timeout"),
            "signal": (tiny("", "if False:", "check('a limit of 5', False)\nimport os; os.kill(os.getpid(), 9)\nif False:", "a limit of 5", **script), "signal"),
            "skip": (tiny("", "if False:", "check('a limit of 5', False)\nprint('[SKIP] other')\nif False:", "a limit of 5", **script), "skip"),
            "empty": ({**five, "suite": "test_empty"}, "no checks ran"),
            "status": (tiny("", "sys.exit(int(FAIL > 0))", "check('a limit of 5', False)", "a limit of 5", **script), "disagree"),
            "absent": ({**five, "suite": "test_missing"}, "unchanged"),
            "node_crash": ({**node, "new": "broken", "fails": ["a # b"]}, "crash"),
            "node_hang": ({**node, "new": "hang", "fails": ["a # b"]}, "timeout"),
            "node_skip": ({**node, "suite": "body/test/skip.test.mjs"}, "unchanged"),
            "node_colon": ({**node, "fails": ["a # b", "inner"]}, "unchanged"),
            "node_link": ({**node, "suite": "body/test/out.test.mjs"}, "outside"),
            "package": ({**node, "suite": "bad/x.test.mjs"}, "outside"),
            "extension": ({**node, "suite": "body/test/other.mjs"}, ".test.mjs"),
            "file_link": (tiny("", "unchanged", "changed", "a limit of 5", file="link"), "outside"),
            "absolute": (tiny("", "unchanged", "changed", "a limit of 5", file=str(outside)), "outside the copy"),
            "three": (tiny("", "return", "pass", "a limit of 5"), "3 times"),
            "old_patch": ({**patched, "patch": patch_text.replace("bool(text)", "gone")}, "patch does not apply"),
            "noop_patch": ({**patched, "patch": patch_text.replace("+    return True", "+    return bool(text)")}, "changes nothing"),
            "before": ({**five, "suite": "test_tiny_more"}, "unchanged"),
        }
        groups = {"reports": "untested wrong colon missing extra empty status absent before", "stops": "crash no_report timeout signal skip",
                  "paths": "file_link absolute three old_patch noop_patch", "node": "node_crash node_hang node_skip node_colon node_link package extension"}
        red = {key: red[key] for key in groups[group].split()}
        code, out = run(_s42c_list(node if group == "node" else five, *({**c, "name": name} for name, (c, _) in red.items())))
        for name, (_, reason) in red.items():
            line = next((x for x in out.splitlines() if x.startswith(f"RED     {name}: ")), "")
            check(f"s42c_red_{name}", reason in line.partition(": ")[2], line or next((x for x in out.splitlines() if f" {name}:" in x), out[:400]))
        check(f"s42c_one_red_{group}", code == 1 and f"CONTROLS caught=1 red={len(red)}" in out, (code, out[-300:]))
        check(f"s42c_tree_{group}", (root / "app/limits.py").read_text(encoding="utf-8") == _S42C_FILES["app/limits.py"])
        check(f"s42c_outside_{group}", outside.read_text(encoding="utf-8") == "unchanged")


def test_s42d_real_node_reporter() -> None:
    """The real Node process must deliver every named result and finish the report."""
    from tests import controls

    if not shutil.which("node"):
        print("S42d: Node unavailable")
        check("s42d_node_required_in_ci", not os.getenv("GITHUB_ACTIONS"))
        return
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp).resolve()
        (tree / "package.json").write_text("{}", encoding="utf-8")
        target = tree / "real.test.mjs"
        start = "import {test, describe} from 'node:test'; import assert from 'node:assert/strict';\n"
        failure = "test('first: test', () => assert.fail('expected'))\n"

        def run(source: str) -> tuple[int, dict]:
            target.write_text(start + source, encoding="utf-8")
            try:
                return controls.run(tree, target.name)
            except ValueError as exc:
                return 1, {"end": str(exc)}

        code, result = run("test('first: test', () => {})")
        check("s42d_real_node_pass", code == 0 and result == {"end": "normal", "ran": ["first: test"], "failed": [], "skipped": []}, result)
        code, result = run(failure)
        check("s42d_real_node_failure", code == 1 and result["end"] == "normal" and result["failed"] == ["first: test"], result)
        code, result = run("test.skip('absent', () => {})")
        check("s42d_real_node_skip", code == 0 and result["skipped"] == ["absent"], result)
        code, result = run(failure + "test('last', async () => { await new Promise(r => setTimeout(r, 50)); process.exit(1) })")
        check("s42d_real_node_exit", code == 1 and "crash" in result["end"], result)
        code, result = run("for (const group of ['left','right']) describe(group, () => test('same', () => {}))")
        check("s42d_real_node_duplicate", "duplicate" in result["end"], result)
        print("S42d: real Node reporter ran")


def test_s43_one_owner_for_each_setting_row() -> None:
    """A module that is not the owner of a kind of setting row fails `ops/row_owners.py` when it
    writes the row, or reads it with no entry in READERS; the code of `app/` passes."""
    print("\n--- S43: one owner for each kind of setting row ---")
    import re

    from ops import row_owners as owners

    problems = owners.check(Path(ROOT))
    check("s43_app_has_one_owner_for_each_row", problems == [], problems)
    no_reason = [key for key, reason in owners.READERS.items() if len(reason.split()) < 5]
    check("s43_each_reader_says_why", no_reason == [], no_reason)

    files = {
        "app/__init__.py": "",
        # the owner writes and reads
        "app/chat_settings.py": "KIND = 'chat_tone'\ndef f(s):\n    s.plans.put('chat_pacing', '1', payload='0.10')\n    return s.plans.get('chat_pacing', '1')\n",
        # a second writer, also with a keyword argument
        "app/handlers/core.py": "def g(s):\n    s.plans.put(kind='chat_tone', key='1', payload='mild')\n",
        # a second reader
        "app/handlers/gates.py": "def h(s):\n    return s.plans.get('chat_pacing', '1')\n",
        # an allowed reader passes; the same module that writes does not
        "app/i18n.py": "def k(get):\n    return stored_locale(get, 'chat_locale', 1)\n",
        "app/tools.py": "def m(s):\n    s.plans.put('chat_locale', '1', payload='ja')\n",
        # an imported constant, `module.NAME`, an f-string with no placeholder and a local name
        "app/handlers/hub.py": ("from ..chat_settings import KIND\nfrom .. import chat_settings\ndef n(s):\n"
                                "    s.plans.put(KIND, '1')\n    s.plans.get(chat_settings.KIND, '1')\n"
                                "    s.plans.put(f'chat_locale', '1')\n    k = 'chat_pacing'\n    return s.plans.get(k, '1')\n"),
        # Folded names belong to app.names. An unrelated fold in the same file is fine.
        "app/names.py": "def prepare(s): return [n.casefold() for n in s.muted_names]\n",
        "app/voice.py": ("def f(s, text):\n    key = text.casefold()\n"
                         "    return any(str(n).casefold() in key for n in getattr(s, 'muted_names', ()))\n"),
        "app/room.py": "def g(s): return tuple(n.casefold() for n in s.muted_names)\n",
        # a text that is not an argument of a call is not a use
        "app/control_api.py": "LABELS = {'chat_tone': 'app_chat_tone'}\n",
    }
    readers = {
        ("app.i18n", "chat_locale"): "probe (#818)",
        ("app.diary", "chat_locale"): "probe (#818)",
    }
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in files.items():
            (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        found = owners.check(Path(tmp), readers=readers)
    folds = [p for p in found if "folds muted names" in p]
    check("s43_muted_name_owner", sorted(folds) == ["app.room:1 folds muted names outside app.names",
                                                   "app.voice:3 folds muted names outside app.names"], folds)
    found = [p for p in found if p not in folds]
    expected = [
        "second writer: app.handlers.core writes chat_tone at line 2 (call a function of app.chat_settings)",
        "second reader: app.handlers.gates reads chat_pacing at line 2 (call a function of app.chat_settings)",
        "second writer: app.tools writes chat_locale at line 2 (call a function of app.chat_settings)",
        "unused reader: app.diary -> chat_locale (remove it from READERS)",
        "second writer: app.handlers.hub writes chat_tone at line 4 (call a function of app.chat_settings)",
        "second reader: app.handlers.hub reads chat_tone at line 5 (call a function of app.chat_settings)",
        "second writer: app.handlers.hub writes chat_locale at line 6 (call a function of app.chat_settings)",
        "second reader: app.handlers.hub reads chat_pacing at line 8 (call a function of app.chat_settings)",
    ]
    check("s43_probe_problems", sorted(found) == sorted(expected), found)
    check("s43_cli_exit_code", owners.main(["--root", ROOT]) == 0)


def _s44_kit():
    """Fake endpoints in the formats of `app/providers.py`, and one model of each. Synthetic texts only."""
    import json as _json

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app import providers as prov

    tool = {"type": "function", "function": {"name": "act", "description": "Do one thing.",
                                             "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}}}}
    convo = [
        {"role": "system", "content": "synthetic system"},
        {"role": "user", "content": [{"type": "text", "text": "synthetic line"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]},
    ]

    def sse(*events: dict, done: bool = True) -> bytes:
        text = "".join(f"data: {_json.dumps(event)}\n\n" for event in events)
        return (text + ("data: [DONE]\n\n" if done else "")).encode()

    def chat_endpoint(req: httpx.Request, mode: str) -> httpx.Response:
        usage = {"prompt_tokens": 120, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 100}}
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m-one"}, {"id": "m-two"}, {"id": 7}, {"id": "m-one"}]})
        if mode == "error":
            return httpx.Response(500, json={"error": {"message": "MARKER synthetic"}})
        if mode == "thinking":
            # Gemini: `completion_tokens` has no thinking; `total_tokens` has it.
            thought = {**usage, "total_tokens": 120 + 7 + 300}
            return httpx.Response(200, json={"choices": [{"message": {"content": "chat answer."}, "finish_reason": "stop"}], "usage": thought})
        if mode == "tool":
            call = {"id": "call_1", "type": "function", "function": {"name": "act", "arguments": '{"n": 2}'}}
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [call]},
                                                          "finish_reason": "tool_calls"}], "usage": usage})
        if _json.loads(req.content).get("stream"):
            return httpx.Response(200, content=sse(
                {"choices": [{"delta": {"content": "chat "}}]}, {"choices": [{"delta": {"content": "answer."}, "finish_reason": "stop"}]},
                {"choices": [], "usage": usage}))
        return httpx.Response(200, json={"choices": [{"message": {"content": "chat answer."}, "finish_reason": "stop"}], "usage": usage})

    def responses_endpoint(req: httpx.Request, mode: str) -> httpx.Response:
        usage = {"input_tokens": 120, "output_tokens": 7, "input_tokens_details": {"cached_tokens": 100}}
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m-one"}, {"id": "m-two"}]})
        if mode == "error":
            return httpx.Response(500, json={"error": {"message": "MARKER synthetic"}})
        if mode == "tool":
            item = {"type": "function_call", "call_id": "call_1", "name": "act", "arguments": '{"n": 2}'}
            return httpx.Response(200, json={"status": "completed", "output": [{"type": "reasoning", "summary": []}, item], "usage": usage})
        done = {"status": "completed", "usage": usage,
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "responses answer."}]}]}
        if _json.loads(req.content).get("stream"):
            return httpx.Response(200, content=sse(
                {"type": "response.output_text.delta", "delta": "responses "}, {"type": "response.output_text.delta", "delta": "answer."},
                {"type": "response.completed", "response": done}, done=False))
        return httpx.Response(200, json=done)

    def gemini_endpoint(req: httpx.Request, mode: str) -> httpx.Response:
        usage = {"promptTokenCount": 120, "cachedContentTokenCount": 100, "candidatesTokenCount": 7,
                 "thoughtsTokenCount": 30, "totalTokenCount": 157}
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/m-one", "supportedGenerationMethods": ["generateContent", "countTokens"]},
                {"name": "models/m-embed", "supportedGenerationMethods": ["embedContent"]}, {"name": "models/m-two"}, {"name": 7}]})
        if mode == "error":
            return httpx.Response(500, json={"error": {"message": "MARKER synthetic"}})
        if mode == "tool":
            part = {"functionCall": {"name": "act", "args": {"n": 2}}, "thoughtSignature": "c2lnLW9uZQ=="}
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
                                             "usageMetadata": usage})
        if mode == "cut":
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "half"}]}, "finishReason": "MAX_TOKENS"}],
                                             "usageMetadata": usage})
        if mode == "blocked":
            return httpx.Response(200, json={"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}, "usageMetadata": {"promptTokenCount": 120}})
        if mode == "safety":
            return httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}], "usageMetadata": usage})
        if mode == "junk":
            # Model output is untrusted (rule 4): a number of 1e999 is inf, a bool, null, a list as the finish reason.
            return httpx.Response(200, content=b'{"candidates": [{"content": {"parts": [{"text": "ok."}, {"functionCall": {"name": "act", "args": "x"}}, 5]},'
                                               b' "finishReason": ["STOP"]}], "usageMetadata": {"promptTokenCount": 1e999,'
                                               b' "cachedContentTokenCount": true, "candidatesTokenCount": null, "thoughtsTokenCount": -4}}')
        if mode == "deep":
            return httpx.Response(200, text='{"candidates": [{"content": {"parts": [{"text": "ok."}, {"functionCall": {"name": "act", "args": '
                                            + '{"a": ' * 2000 + "1" + "}" * 2000 + '}}]}, "finishReason": "STOP"}]}')
        if ":streamGenerateContent" in req.url.path:
            if mode == "stream_error":
                return httpx.Response(200, content=sse({"candidates": [{"content": {"parts": [{"text": "gemini "}]}}]},
                                                       {"error": {"code": 500}}, done=False))
            return httpx.Response(200, content=sse(
                {"candidates": [{"content": {"parts": [{"text": "gemini "}]}}]},
                {"candidates": [{"content": {"parts": [{"text": "answer."}]}, "finishReason": "STOP"}], "usageMetadata": usage}, done=False))
        parts = [{"text": "synthetic thought", "thought": True}, {"text": "gemini answer."}]
        return httpx.Response(200, json={"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}], "usageMetadata": usage})

    def http_model(fmt: str, mode: str = "text", seen: list | None = None, model: str = "m-one", effort: str = ""):
        endpoint = {prov.OPENAI_CHAT: chat_endpoint, prov.OPENAI_RESPONSES: responses_endpoint}.get(fmt) or gemini_endpoint

        def handler(req: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(req)
            return endpoint(req, mode)

        if fmt not in (prov.OPENAI_CHAT, prov.OPENAI_RESPONSES):
            # The model makes its own client; the fake endpoint gets its headers (the key header of the format).
            built = prov.build_model(prov.Provider("x", fmt, "https://x.mock/v1beta", "synthetic-key"), model, http_effort=effort)
            built._client = httpx.AsyncClient(base_url="https://x.mock/v1beta", transport=httpx.MockTransport(handler),
                                              headers=built._client.headers)
            return built

        client = httpx.AsyncClient(base_url="https://x.mock/v1", transport=httpx.MockTransport(handler),
                                   headers={"Authorization": "Bearer synthetic-key"})
        return prov.build_model(prov.Provider("x", fmt, "https://x.mock/v1", "synthetic-key"), model, client=client, http_effort=effort)

    def anthropic_model(responses: list | None = None):
        sdk_client = fake.FakeClient(responses)
        provider = prov.Provider("a", prov.ANTHROPIC_MESSAGES, "", "sk-ant-test")
        model = prov.build_model(provider, "claude-test", sdk=fake.FakeSDK(), transport_error=fake.HTTPError, client=sdk_client)
        return model, sdk_client

    async def ask(model, *, tools=None, stream=False, **more):
        """(text, calls, usage, pushed), or the name and the text of the error."""
        from app.llm_types import LLMError

        pushed: list[str] = []

        async def on_text(text: str) -> None:
            pushed.append(text)

        try:
            text, calls, usage = await model.answer_with_tools(list(convo), tools, limit=5.0, on_text=on_text if stream else None, **more)
        except LLMError as exc:
            return f"{type(exc).__name__}: {exc}"
        return text, [(c.id, c.name, c.arguments) for c in calls], usage, pushed

    return prov, fake, tool, convo, http_model, anthropic_model, ask


def test_a_refused_key_is_one_error_a_day() -> None:
    """The key of Jev stopped to work. She then wrote no note and started no talk in a group for 10 days, and the log
    had only a warning with the name of an exception. A refused key is now one ERROR line a day with its effect."""
    print("\n--- a refused key is an error that a person must see ---")
    import logging
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    from app import embedding, events, jev

    settings = SimpleNamespace(jev_api_key="synthetic", jev_base_url="https://jev.mock/v1", closure_timeout=2.0, muted_names=())

    class Keep(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.rows = []

        def emit(self, record):
            self.rows.append((record.levelname, record.getMessage()))

    async def ask_jev(statuses: list[int]) -> list[bool]:
        answers = iter(statuses)
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(next(answers), json={"detail": "synthetic"})))
        store = Store(":memory:")
        with contextlib.closing(store), patch.object(jev, "get_jev_client", lambda: client):
            return [await jev.is_sensitive_note("她明天去看展", settings, -100123, store=store) for _ in statuses]

    async def ask_embeddings(status: int) -> object:
        session, answer = MagicMock(closed=False), AsyncMock(status=status, headers={})
        answer.text = AsyncMock(return_value="synthetic")
        session.post.return_value.__aenter__.return_value = answer
        return await embedding.get_embedding("synthetic", base_url="https://emb.mock", session=session, timeout=1.0)

    def run(work) -> tuple[object, list[tuple[str, str]]]:
        keep = Keep()
        loggers = [logging.getLogger("tgbot"), logging.getLogger("app.embedding")]
        before = [(one, one.propagate) for one in loggers]
        for one in loggers:
            one.addHandler(keep)
            one.propagate = False
        try:
            return asyncio.run(work), keep.rows
        finally:
            for one, propagate in before:
                one.removeHandler(keep)
                one.propagate = propagate

    clock = [1000.0]
    with patch.object(events, "_key_refused_at", {}), patch.object(events.time, "monotonic", lambda: clock[0]):
        private, rows = run(ask_jev([403, 401, 403]))
        check("refused_key_keeps_each_note_private", private == [True, True, True], private)
        check("refused_key_is_one_line", [level for level, _ in rows] == ["ERR" + "OR"] and "service=Jev status=403" in rows[0][1], rows)
        _, rows = run(ask_embeddings(401))
        check("refused_key_of_another_service_has_its_line", len(rows) == 1 and "service=embeddings status=401" in rows[0][1], rows)
        clock[0] += events.KEY_REFUSED_SECONDS
        _, rows = run(ask_jev([403]))
        check("refused_key_comes_back_the_next_day", len(rows) == 1, rows)
        _, rows = run(ask_jev([500, 429]))
        check("another_status_is_a_warning_with_the_status", [level for level, _ in rows] == ["WARNING"] * 2
              and "status=500" in rows[0][1] and "status=429" in rows[1][1], rows)


def test_s44_an_http_error_gives_its_kind() -> None:
    """A failed attempt of a model names the kind of error of the provider (`invalid_request_error`,
    `RESOURCE_EXHAUSTED`), on the HTTP path and on the SDK path. The message of the provider goes only to a debug
    line as chat text. Keep only known categories. (Synthetic text.)"""
    print("\n--- Section 44: the kind of an HTTP error ---")
    import httpx

    prov, fake, _tool, _convo, _http_model, anthropic_model, ask = _s44_kit()

    def gemini(body):
        built = prov.build_model(prov.Provider("g", prov.GEMINI_GENERATE, "https://x.mock/v1beta", "synthetic-key"), "m-one")
        built._client = httpx.AsyncClient(base_url="https://x.mock/v1beta", transport=httpx.MockTransport(
            lambda req: httpx.Response(429, json=body)), headers=built._client.headers)
        return built

    quota = {"error": {"code": 429, "message": "Quota exceeded for synthetic project", "status": "RESOURCE_EXHAUSTED"}}
    got = asyncio.run(ask(gemini(quota)))
    check("s44_http_error_kind", got == "ReplyModelFailed: HTTP 429 RESOURCE_EXHAUSTED from the reply model", got)
    got = asyncio.run(ask(gemini(quota), stream=True))
    check("s44_http_error_kind_stream", got == "ReplyModelFailed: HTTP 429 RESOURCE_EXHAUSTED from the reply model", got)
    # A deeply nested body (json.loads raises RecursionError) is a failed attempt, so the next model answers.
    deep = gemini({})
    deep._client = httpx.AsyncClient(base_url="https://x.mock/v1beta", transport=httpx.MockTransport(
        lambda req: httpx.Response(400, content=b'{"error":' + b"[" * 5_000)), headers=deep._client.headers)
    got = asyncio.run(ask(deep))
    check("s44_deep_error_body_is_a_failure", got == "ReplyModelFailed: HTTP 400 from the reply model", got)
    got = asyncio.run(ask(gemini({"error": {"status": "a member wrote this\nline"}})))
    check("s44_http_error_text_is_no_kind", got == "ReplyModelFailed: HTTP 429 from the reply model", got)

    bad = {"type": "error", "error": {"type": "invalid_request_error", "message": "synthetic: messages.1 is wrong"}}
    model, _sdk = anthropic_model([fake.APIStatusError(400, bad, "synthetic: messages.1 is wrong")])
    got = asyncio.run(ask(model))
    check("s44_sdk_error_kind", got == "ReplyModelFailed: HTTP 400 invalid_request_error from the reply model", got)

    from app import trace
    from app.reply_model import error_kind

    for key in ("type", "status", "code"):
        for path in ("http", "stream", "sdk"):
            label = f"SyntheticMemberNote_{path}_{key}"
            body = {"error": {key: label, "message": label}}
            model = anthropic_model([fake.APIStatusError(429, body, label)])[0] if path == "sdk" else gemini(body)
            with trace.turn("reply") as turn:
                got = asyncio.run(ask(model, stream=path == "stream"))
            records = [entry for entry in trace.recorded() if entry[1] == turn and entry[3] == "reply model refused"]
            check(f"s44_private_{path}_{key}", got == "ReplyModelFailed: HTTP 429 from the reply model"
                  and bool(records) and label not in str(records), got)
    got = asyncio.run(ask(gemini({"error": {"type": "SyntheticName", "status": "RESOURCE_EXHAUSTED"}})))
    check("s44_known_status_after_unknown_type", got == "ReplyModelFailed: HTTP 429 RESOURCE_EXHAUSTED from the reply model", got)

    for n, body in enumerate((None, b"<html>", "null", {"error": None}, {"error": {"type": 7}}, {"error": {"type": "x" * 65}},
                                  b'{"error":' + b"[" * 100_000, '{"error":' + "[" * 5_000)):
        check(f"s44_no_error_kind_{n}", error_kind(body) == "", f"{body!r}: {error_kind(body)!r}")


def test_s44_missing_usage_is_not_reported_zero() -> None:
    import httpx
    from types import SimpleNamespace

    from app.llm import LLMClient, direct_reply

    prov, fake, _, convo, _, sdk_model, _ = _s44_kit()
    formats = {
        "chat": (prov.OpenAIChatModel, {"choices": [{"message": {"content": "ok."}}]}, "prompt_tokens"),
        "responses": (prov.OpenAIResponsesModel, {"output": [{"type": "message", "content": [
            {"type": "output_text", "text": "ok."}]}]}, "input_tokens"),
        "generate": (prov.GeminiGenerateModel, {"candidates": [{"content": {"parts": [{"text": "ok."}]}}]}, "promptTokenCount"),
    }

    async def run(fmt: str, value: int | None) -> tuple:
        if fmt == "sdk":
            message = fake.message("ok.")
            message.usage = None if value is None else SimpleNamespace(input_tokens=value)
            model, sdk = sdk_model([message])
            sent = sdk.requests
        else:
            cls, payload, field = formats[fmt]
            body = dict(payload)
            if value is not None:
                body["usageMetadata" if fmt == "generate" else "usage"] = {field: value}
            sent = []

            def respond(req):
                sent.append(req)
                return httpx.Response(200, json=body)

            http = httpx.AsyncClient(base_url="https://model.invalid", transport=httpx.MockTransport(respond))
            model = cls(base_url="https://model.invalid", api_key="sample", model="synthetic", client=http)
        client = LLMClient(base_url="https://unused.invalid", api_key="sample", model="unused")
        await client._primary._client.aclose()
        client.set_plans({"reply": UsePlan(first=(model,))})
        try:
            with contextlib.closing(Store(":memory:")) as store, direct_reply():
                client.set_recorder(lambda record: store.llm.record_call(**record))
                text = await client.chat(list(convo))
                stats = store.llm.usage_since(0)
                return text, len(sent), stats["attempts"], stats["failed"], stats["unknown_usage"], stats["input_tokens"]
        finally:
            await client.aclose()

    for fmt in (*formats, "sdk"):
        for value in (None, -1, 0, 17, 2**31 - 1, 2**31, 2**80):
            got = asyncio.run(run(fmt, value))
            unknown = value is None or not 0 <= value < 2**31
            check(f"s44_usage_{fmt}_{value}", got == ("ok.", 1, 1, 0, int(unknown), 0 if unknown else value), got)


def test_s44_each_format_has_one_interface() -> None:
    """A model of each format (chat completions, Responses, Messages) answers through one interface: a
    text, a stream, a tool call, an error and the usage, each against a fake endpoint."""
    print("\n--- Section 44: model providers in three formats ---")
    import json as _json

    prov, fake, tool, _convo, http_model, anthropic_model, ask = _s44_kit()
    want_usage = {"input_tokens": 20, "output_tokens": 7, "cache_read": 100, "cache_write": 0}
    for fmt, word, path in ((prov.OPENAI_CHAT, "chat", "/v1/chat/completions"), (prov.OPENAI_RESPONSES, "responses", "/v1/responses")):
        seen: list = []
        got = asyncio.run(ask(http_model(fmt, seen=seen)))
        check(f"s44_{word}_text_and_usage", got == (f"{word} answer.", [], want_usage, []), got)
        body = _json.loads(seen[0].content)
        check(f"s44_{word}_path_key_and_model", seen[0].url.path == path and seen[0].headers["authorization"] == "Bearer synthetic-key"
              and body["model"] == "m-one" and not body.get("stream"), (seen[0].url.path, body.get("model")))
        model = http_model(fmt)
        asyncio.run(ask(model))  # one whole answer with no tag: the next stream does not wait (s44g)
        got = asyncio.run(ask(model, stream=True))
        check(f"s44_{word}_stream", got == (f"{word} answer.", [], want_usage, [word, f"{word} answer."]), got)
        seen = []
        got = asyncio.run(ask(http_model(fmt, "tool", seen=seen), tools=[tool]))
        check(f"s44_{word}_tool_call", got == ("", [("call_1", "act", {"n": 2})], want_usage, []), got)
        body = _json.loads(seen[0].content)
        offered = body["tools"][0]
        check(f"s44_{word}_tool_schema_sent", (offered.get("function") or offered).get("name") == "act", offered)
        got = asyncio.run(ask(http_model(fmt, "error")))
        check(f"s44_{word}_error_is_the_reply_model_error", got == "ReplyModelFailed: HTTP 500 from the reply model", got)
        names = asyncio.run(http_model(fmt).model_names())
        check(f"s44_{word}_model_list", names == ["m-one", "m-two"], names)
        got = asyncio.run(ask(http_model(fmt), max_tokens=300, json_mode=True))
        check(f"s44_{word}_json_mode_answers", isinstance(got, tuple) and got[0] == f"{word} answer.", got)
        # An effort goes in the payload only when the entry names one.
        sent = {}
        for effort in ("", "low"):
            seen = []
            asyncio.run(ask(http_model(fmt, seen=seen, effort=effort)))
            body = _json.loads(seen[0].content)
            sent[effort] = body.get("reasoning_effort") if fmt == prov.OPENAI_CHAT else (body.get("reasoning") or {}).get("effort")
            sent[effort + "_field"] = ("reasoning_effort" if fmt == prov.OPENAI_CHAT else "reasoning") in body
        check(f"s44_{word}_effort_only_when_named", sent == {"": None, "_field": False, "low": "low", "low_field": True}, sent)
    # Gemini bills its thinking as output, and has it in `total_tokens` only.
    got = asyncio.run(ask(http_model(prov.OPENAI_CHAT, "thinking")))
    check("s44_chat_thinking_counts_as_output", isinstance(got, tuple) and got[2]["output_tokens"] == 307, got)
    # A model list that is too large, or nested too deep to parse: a refusal, and no other error.
    import httpx

    from app.llm_types import LLMError
    for name, body, want in (("too_large", b'{"data": [' + b" " * (prov.MODEL_LIST_BYTES + 1) + b"]}", "Reply model list has more than"),
                             ("too_deep", b"[" * 100000, "Reply model gave an answer that is not JSON")):
        listing = prov.OpenAIChatModel(base_url="https://x.mock/v1", api_key="k", model="m", client=httpx.AsyncClient(
            base_url="https://x.mock/v1", transport=httpx.MockTransport(lambda req, body=body: httpx.Response(200, content=body))))
        try:
            got = asyncio.run(listing.model_names())
        except LLMError as exc:
            got = str(exc)
        check(f"s44_model_list_{name}_is_refused", isinstance(got, str) and got.startswith(want), str(got)[:80])
    # The image of a user message: an `image_url` part (chat), an `input_image` part (Responses).
    seen = []
    asyncio.run(ask(http_model(prov.OPENAI_RESPONSES, seen=seen), max_tokens=300, json_mode=True))
    body = _json.loads(seen[0].content)
    check("s44_responses_request_form", body["instructions"].startswith("synthetic system") and "JSON" in body["instructions"]
          and body["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "synthetic line"},
                                                              {"type": "input_image", "image_url": "data:image/png;base64,QUJD"}]}]
          and body["max_output_tokens"] == 300 + 1500 and body["text"] == {"format": {"type": "json_object"}}, body)
    history = [{"role": "user", "content": "go"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "act", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "c9", "content": "done"}, {"role": "tool", "tool_call_id": "zz", "content": "stray"}]
    _instructions, items = prov.to_responses_input(history)
    check("s44_responses_tool_history", [item.get("type") or item.get("role") for item in items] == ["user", "function_call", "function_call_output"]
          and items[1]["call_id"] == items[2]["call_id"] == "c9", items)

    # The Messages format: the reply model (the SDK), built for a provider.
    usage = {"input_tokens": 100, "output_tokens": 30, "cache_read": 50, "cache_write": 20}
    model, sdk_client = anthropic_model([fake.message("messages answer.")])
    got = asyncio.run(ask(model))
    check("s44_messages_text_and_usage", got == ("messages answer.", [], usage, []), got)
    check("s44_messages_request_form", sdk_client.requests[0]["model"] == "claude-test"
          and sdk_client.requests[0]["messages"][0]["content"][1]["type"] == "image", sdk_client.requests[0]["messages"])
    model, _sdk = anthropic_model([fake.message("messages answer.")])
    got = asyncio.run(ask(model, stream=True))
    check("s44_messages_stream", isinstance(got, tuple) and got[0] == "messages answer." and got[3][-1] == "messages answer.", got)
    use = fake.message("")
    use.content.append(SimpleNamespace(type="tool_use", id="toolu_1", name="act", input={"n": 2}))
    use.stop_reason = "tool_use"
    model, sdk_client = anthropic_model([use])
    got = asyncio.run(ask(model, tools=[tool]))
    check("s44_messages_tool_call", isinstance(got, tuple) and got[1] == [("toolu_1", "act", {"n": 2})]
          and sdk_client.requests[0]["tools"][0]["name"] == "act", got)
    model, _sdk = anthropic_model([fake.APIStatusError(500)])
    got = asyncio.run(ask(model))
    check("s44_messages_error_is_the_reply_model_error", got == "ReplyModelFailed: HTTP 500 from the reply model", got)
    model, sdk_client = anthropic_model()
    sdk_client.model_ids = ["claude-a", "claude-b", None]
    names = asyncio.run(model.model_names())
    check("s44_messages_model_list", names == ["claude-a", "claude-b"], names)

    # Model output is untrusted (rule 4): `tool_calls` that is no list is no call, and a stream part with no
    # index belongs to the newest call.
    from app.llm_types import parse_tool_calls
    check("s44_tool_calls_that_is_no_list", parse_tool_calls({"tool_calls": 5}) == [] and parse_tool_calls({"tool_calls": "x"}) == [], "")
    reader = prov.OpenAIChatModel(base_url="https://x.mock", api_key="k", model="m")._reader()
    for delta in ({"tool_calls": [{"id": "c1", "function": {"name": "act", "arguments": '{"n"'}}]},
                  {"tool_calls": [{"function": {"arguments": ": 2}"}}]}, {"tool_calls": 7}):
        reader.feed("data: " + _json.dumps({"choices": [{"delta": delta}]}))
    reader.feed("data: " + _json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}))
    calls = reader.data()["choices"][0]["message"]["tool_calls"]
    check("s44_a_stream_part_with_no_index_joins_the_newest_call", len(calls) == 1 and calls[0]["function"]["arguments"] == '{"n": 2}', calls)

    # A model that cannot be built: one ERROR line with no key in it, and None.
    with patch.object(prov.log, "error") as errored:
        built = [prov.build_model(prov.Provider("x", "soap", "https://x.mock", "synthetic-key"), "m"),
                 prov.build_model(prov.Provider("x", prov.OPENAI_CHAT, "https://x.mock", ""), "m"),
                 prov.build_model(prov.Provider("x", prov.OPENAI_CHAT, "https://x.mock", "synthetic-key"), "")]
    lines = [c.args[0] % c.args[1:] for c in errored.call_args_list]
    check("s44_a_model_that_cannot_be_built_is_none", built == [None, None, None] and len(lines) == 3
          and not any("synthetic-key" in line for line in lines), lines)
    check("s44_a_provider_does_not_print_its_key", "synthetic-key" not in repr(prov.Provider("x", prov.OPENAI_CHAT, "u", "synthetic-key")), "")


def test_s44c_the_gemini_format() -> None:
    """A model of the native Gemini format answers through the same interface: the text and the usage with
    the cached and the thinking tokens, a stream, a tool call and its next round, an image, an error, a refusal,
    the model list and the thinking level, each against a fake endpoint."""
    print("\n--- Section 44c: the native Gemini format ---")
    import json as _json

    from app import model_settings as ms

    prov, _fake, tool, convo, http_model, _anthropic_model, ask = _s44_kit()
    gem = prov.GEMINI_GENERATE
    # 120 prompt tokens, 100 of them cached; 7 answer tokens and 30 thinking tokens are output.
    want_usage = {"input_tokens": 20, "output_tokens": 37, "cache_read": 100, "cache_write": 0}
    seen: list = []
    model = http_model(gem, seen=seen)
    check("s44c_build_model_gives_the_gemini_model", type(model).__name__ == "GeminiGenerateModel", type(model))
    got = asyncio.run(ask(model))
    check("s44c_text_and_usage_with_cached_and_thinking", got == ("gemini answer.", [], want_usage, []), got)
    req = seen[0]
    body = _json.loads(req.content)
    check("s44c_path_and_key_header", req.url.path == "/v1beta/models/m-one:generateContent"
          and req.headers.get("x-goog-api-key") == "synthetic-key" and "authorization" not in req.headers,
          (req.url.path, sorted(req.headers.keys())))
    check("s44c_request_form", body["systemInstruction"] == {"parts": [{"text": "synthetic system"}]}
          and body["contents"] == [{"role": "user", "parts": [{"text": "synthetic line"},
                                                               {"inlineData": {"mimeType": "image/png", "data": "QUJD"}}]}]
          and "model" not in body and "tools" not in body and "responseMimeType" not in body["generationConfig"], body)
    seen = []
    asyncio.run(ask(http_model(gem, seen=seen), max_tokens=300, json_mode=True))
    config = _json.loads(seen[0].content)["generationConfig"]
    check("s44c_json_mode_and_token_limit", config == {"maxOutputTokens": 300 + 1500, "responseMimeType": "application/json"}, config)

    seen = []
    model = http_model(gem, seen=seen)
    asyncio.run(ask(model))  # one whole answer with no tag: the next stream does not wait (s44g)
    seen.clear()
    got = asyncio.run(ask(model, stream=True))
    check("s44c_stream", got == ("gemini answer.", [], want_usage, ["gemini", "gemini answer."]), got)
    check("s44c_stream_path", seen[0].url.path == "/v1beta/models/m-one:streamGenerateContent"
          and seen[0].url.params.get("alt") == "sse", str(seen[0].url))
    got = asyncio.run(ask(http_model(gem, "stream_error"), stream=True))
    check("s44c_stream_error_event_fails", got == "ReplyModelFailed: Reply model stream ended early", got)

    # A tool call, and its next round: the call goes back with its thought signature, the result as a functionResponse.
    seen = []
    model = http_model(gem, "tool", seen=seen)
    got = asyncio.run(ask(model, tools=[tool]))
    call_id = got[1][0][0] if isinstance(got, tuple) and got[1] else ""
    check("s44c_tool_call", isinstance(got, tuple) and got[0] == "" and got[1] == [(call_id, "act", {"n": 2})]
          and got[2] == want_usage and bool(call_id), got)
    offered = _json.loads(seen[0].content)["tools"]
    check("s44c_tool_schema_sent", offered == [{"functionDeclarations": [{"name": "act", "description": "Do one thing.",
                                                                         "parametersJsonSchema": tool["function"]["parameters"]}]}], offered)
    history = list(convo) + [
        {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "act", "arguments": '{"n": 2}'}}]},
        {"role": "tool", "tool_call_id": call_id, "content": "done"}]
    asyncio.run(model.answer_with_tools(history, [tool], limit=5.0))
    contents = _json.loads(seen[-1].content)["contents"]
    check("s44c_tool_round_trip", contents[1:] == [
        {"role": "model", "parts": [{"functionCall": {"name": "act", "args": {"n": 2}}, "thoughtSignature": "c2lnLW9uZQ=="}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "act", "response": {"result": "done"}}}]}], contents)
    # A call of another model has no signature: the first call of the content gets the one that the API takes.
    _system, contents = prov.to_gemini_contents([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "act", "arguments": "{}"}},
                                                            {"id": "c2", "function": {"name": "act", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "two"}, {"role": "tool", "tool_call_id": "zz", "content": "stray"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x.mock/a.png"}}, {"type": "text", "text": "more"}]}])
    check("s44c_history_of_another_model", [c["role"] for c in contents] == ["user", "model", "user"]
          and [p.get("thoughtSignature") for p in contents[1]["parts"]] == ["skip_thought_signature_validator", None]
          and contents[2]["parts"] == [{"functionResponse": {"name": "act", "response": {"result": "two"}}},
                                       {"functionResponse": {"name": "act", "response": {"result": "stray"}}}, {"text": "more"}], contents)

    got = asyncio.run(ask(http_model(gem, "error")))
    check("s44c_error_is_the_reply_model_error", got == "ReplyModelFailed: HTTP 500 from the reply model", got)
    refusals = {mode: asyncio.run(ask(http_model(gem, mode))) for mode in ("cut", "blocked", "safety")}
    check("s44c_cut_and_refusals", refusals == {"cut": "ReplyModelFailed: Reply model hit max_tokens",
                                                "blocked": "ReplyModelFailed: Reply model refused the request",
                                                "safety": "ReplyModelFailed: Reply model refused the request"}, refusals)
    got = asyncio.run(ask(http_model(gem, "junk"), tools=[tool]))
    check("s44c_untrusted_answer", got == ("ok.", [], {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0}, []), got)
    try:
        got = asyncio.run(ask(http_model(gem, "deep"), tools=[tool]))[:2]
    except RecursionError as exc:
        got = repr(exc)
    check("s44c_deep_arguments_are_dropped", got == ("ok.", []), got)

    seen = []
    names = asyncio.run(http_model(gem, seen=seen).model_names())
    check("s44c_model_list", names == ["m-one", "m-two"] and seen[0].url.path == "/v1beta/models"
          and seen[0].headers.get("x-goog-api-key") == "synthetic-key", (names, str(seen[0].url)))

    # The effort of the entry is the thinking level; "none" and no effort send no field.
    sent = {}
    for effort in ("", "none", "low", "max"):
        seen = []
        asyncio.run(ask(http_model(gem, seen=seen, effort=effort)))
        sent[effort] = _json.loads(seen[0].content)["generationConfig"].get("thinkingConfig")
    check("s44c_thinking_level_only_when_named", sent == {"": None, "none": None, "low": {"thinkingLevel": "low"},
                                                          "max": {"thinkingLevel": "high"}}, sent)

    spec = '[{"name": "gem", "format": "gemini-generate", "base_url": "https://x.mock/v1beta", "key_env": "SYNTH_API_KEY"}]'
    try:
        ms.parse_providers(spec.replace('"https://x.mock/v1beta"', '""'))
        no_url = "accepted"
    except ms.NotValid as exc:
        no_url = str(exc)
    check("s44c_settings_take_the_format", ms.parse_providers(spec) == (ms.ProviderSpec("gem", gem, "https://x.mock/v1beta", "SYNTH_API_KEY"),)
          and no_url == "a provider of the format gemini-generate needs a base_url", no_url)


def _thinker(fmt: str, *answers: tuple, base_url: str = "https://x.mock/v1", during=lambda: None):
    """A model of `fmt` that gives `answers` in their order. An answer is its parts, then how it ends: "stop", "length",
    "breaks" (the connection), or "other" (a reason that does not tell that the answer is whole). The chat format takes
    each other word as its reason. A part is a text, or `("own", text)`: a thought in a field of its own. `during` is called when a request arrives."""
    import json as _json

    import httpx

    from app import providers as prov
    from tests.doubles import fake_anthropic as fake

    left = list(answers)
    reasons = dict(zip(("stop", "length", "other"), {
        prov.OPENAI_CHAT: ("stop", "length", "error"), prov.OPENAI_RESPONSES: ("completed", "incomplete", "cancelled"),
        prov.GEMINI_GENERATE: ("STOP", "MAX_TOKENS", "OTHER"), prov.ANTHROPIC_MESSAGES: ("end_turn", "max_tokens", "pause_turn")}[fmt], strict=True))

    def said(parts: tuple) -> str:
        return "".join(part for part in parts if isinstance(part, str))

    def events(parts: tuple, end: str) -> list[dict]:
        if fmt == prov.OPENAI_CHAT:
            found = [{"choices": [{"delta": {"content": p} if isinstance(p, str) else {"reasoning": p[1]}}]} for p in parts]
            return found + ([] if end == "breaks" else [{"choices": [{"delta": {}, "finish_reason": reasons.get(end, end)}]}])
        if fmt == prov.OPENAI_RESPONSES:
            found = [{"type": "response.output_text.delta", "delta": p} if isinstance(p, str)
                     else {"type": "response.reasoning_text.delta", "delta": p[1]} for p in parts]
            return found + ([] if end == "breaks" else [{"type": "response.completed", "response": whole(parts, end)}])
        found = [{"candidates": [{"content": {"parts": [{"text": p} if isinstance(p, str) else {"text": p[1], "thought": True}]}}],
                  "usageMetadata": {"thoughtsTokenCount": 0 if isinstance(p, str) else 5}} for p in parts]
        return found + ([] if end == "breaks" else [{"candidates": [{"finishReason": reasons[end]}]}])

    def whole(parts: tuple, end: str) -> dict:
        if fmt == prov.OPENAI_CHAT:
            return {"choices": [{"message": {"content": said(parts)}, "finish_reason": reasons.get(end, end)}]}
        if fmt == prov.OPENAI_RESPONSES:
            return {"status": reasons[end],
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": said(parts)}]}]}
        return {"candidates": [{"content": {"parts": [{"text": said(parts)}]}, "finishReason": reasons[end]}]}

    def handler(req: httpx.Request) -> httpx.Response:
        during()
        *parts, end = left.pop(0)
        if _json.loads(req.content).get("stream") or ":stream" in req.url.path:
            return httpx.Response(200, content="".join(f"data: {_json.dumps(e)}\n\n" for e in events(tuple(parts), end)).encode())
        return httpx.Response(200, json=whole(tuple(parts), end))

    if fmt == prov.ANTHROPIC_MESSAGES:
        client = fake.FakeClient([
            fake.Broken(tuple(parts), fake.ReadError("lost")) if end == "breaks"
            else fake.message(said(parts), stop=reasons[end]) for *parts, end in answers])
        start = client.messages.stream
        client.messages.stream = lambda **params: (during(), start(**params))[1]
        return prov.build_model(prov.Provider("x", fmt, base_url, "k"), "m", sdk=fake.FakeSDK(), transport_error=fake.HTTPError, client=client)
    client = httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler))
    return prov.build_model(prov.Provider("x", fmt, base_url, "k"), "m", client=client)


def _thinker_said(model, *, stream: bool = True, **more) -> tuple[str, list[str]]:
    """(the answer, the texts of the stream) of one request. A failure gives `shown=` and the text that it keeps."""
    from app.reply_model import ReplyModelFailed

    pushed: list[str] = []

    async def on_text(text: str) -> bool:
        pushed.append(text)
        return True

    try:
        text, _calls, _usage = asyncio.run(model.answer_with_tools(
            [{"role": "user", "content": "hi"}], None, limit=5.0, on_text=on_text if stream else None, **more))
    except ReplyModelFailed as exc:
        text = f"shown={exc.shown}"
    return text, pushed


def test_s44g_the_thoughts_in_the_text_of_an_answer() -> None:
    """A server without a parser for the thoughts leaves them in the text of the answer, and some remove the opening tag.
    With each format, no thought goes out: not as a step of the stream, not as the answer, not as the text that a
    failure keeps on the screen."""
    print("\n--- Section 44g: the thoughts in the text of an answer do not go out ---")
    from app import providers as prov

    http_formats = (prov.OPENAI_CHAT, prov.OPENAI_RESPONSES, prov.GEMINI_GENERATE)
    bare = ("SECRET plan. ", "SECRET more", "</think>", "Yes. ", "We go.", "stop")
    clean = ("Yes. ", "We go.", "stop")
    cases = {
        "a_closed_pair": ("<think>SECRET plan. ", "SECRET</think>", "Yes. ", "We go.", "stop"),
        "a_closing_tag_only": bare,
        "a_closing_tag_in_two_parts": ("SECRET plan. ", "SECRET</thi", "nk>", "Yes. ", "We go.", "stop"),
        "two_closing_tags": ("SECRET a</think>", "SECRET b</think>", "Yes. ", "We go.", "stop"),
        "words_then_an_open_tag": ("Yes. ", "We go.", "<think>SECRET", " more", "stop"),
        "a_thought_that_names_the_opening_tag": ("SECRET what does ", "<think> do", "</think>", "Yes. ", "We go.", "stop"),
        "two_closed_pairs": ("<think>SECRET</think>", "Yes. ", "<think>SECRET</think>", "We go.", "stop"),
    }
    for fmt in (*http_formats, prov.ANTHROPIC_MESSAGES):
        for name, answer in cases.items():
            model = _thinker(fmt, answer, answer, answer)
            got = [_thinker_said(model), _thinker_said(model), _thinker_said(model, stream=False)]
            check(f"s44g_{fmt}_{name}", all(text == "Yes. We go." and "SECRET" not in str(pushed) for text, pushed in got), got)
        # An opening tag that never closes is no answer: the next model answers.
        got = _thinker_said(_thinker(fmt, ("<think>SECRET plan. ", "SECRET", "stop")))
        check(f"s44g_{fmt}_an_open_tag_is_no_answer", got == ("shown=", []), got)
        # The start of a stream looks the same with a closing tag and with no tag. After an answer with no tag the
        # stream shows each part at once, so the first closing tag comes after its thoughts. The failure keeps none of
        # them, and from then on each stream waits, also after one more answer with no tag.
        model = _thinker(fmt, clean, ("SECRET plan. ", "SECRET more</think>", "breaks"), bare, clean, bare)
        _thinker_said(model)
        got = [_thinker_said(model) for _ in range(4)]
        check(f"s44g_{fmt}_a_late_closing_tag_keeps_no_thought", got[0][0] == "shown=", got[0])
        check(f"s44g_{fmt}_after_it_each_stream_waits", "SECRET" not in str(got[1:]) and got[2] == ("Yes. We go.", []), got[1:])

    # The time to the first text. A model that gave one whole answer with no tag, or that has its thoughts in a field
    # of their own, shows the first part at once. A part of a tag at the end waits for the next part.
    for fmt in (*http_formats, prov.ANTHROPIC_MESSAGES):
        model = _thinker(fmt, clean, clean)
        got = [_thinker_said(model)[1], _thinker_said(model)[1]]
        check(f"s44g_{fmt}_the_first_answer_waits_and_the_next_do_not", got == [[], ["Yes.", "Yes. We go."]], got)
        model = _thinker(fmt, clean, clean)
        got = [_thinker_said(model, stream=False)[0], _thinker_said(model)[1]]
        check(f"s44g_{fmt}_an_answer_with_no_stream_tells_it_too", got == ["Yes. We go.", ["Yes.", "Yes. We go."]], got)
    for fmt in http_formats:
        got = _thinker_said(_thinker(fmt, (("own", "SECRET plan"), *clean)))
        check(f"s44g_{fmt}_thoughts_in_a_field_of_their_own_do_not_wait", got == ("Yes. We go.", ["Yes.", "Yes. We go."]), got)
        model = _thinker(fmt, clean, ("I <3", " you <", "/th", "ree", "stop"))
        _thinker_said(model)
        got = _thinker_said(model)
        check(f"s44g_{fmt}_a_part_of_a_tag_waits", got == ("I <3 you </three", ["I <3", "I <3 you", "I <3 you </three"]), got)
    # The API of Anthropic has a block for the thoughts: its first answer does not wait. Another server can leave them in the text.
    got = [_thinker_said(_thinker(prov.ANTHROPIC_MESSAGES, clean, base_url=url))[1] for url in ("", "https://x.mock")]
    check("s44g_the_api_of_anthropic_does_not_wait", got == [["Yes.", "Yes. We go."], []], got)


def test_s44h_what_an_answer_tells_about_the_thoughts() -> None:
    """The text of a stream waits until a whole answer of the model had no closing tag alone (s44g). Only an answer that
    the model itself ended, with words in it, tells that. A model that is known to leave a closing tag alone has only
    thoughts in an answer that ends before the tag. A tag in a value of a JSON answer is a word."""
    print("\n--- Section 44h: what an answer tells about the thoughts of a model ---")
    from app import providers as prov

    http_formats = (prov.OPENAI_CHAT, prov.OPENAI_RESPONSES, prov.GEMINI_GENERATE)
    bare = ("SECRET plan. ", "SECRET more", "</think>", "Yes. ", "We go.", "stop")
    clean = ("Yes. ", "We go.", "stop")
    for fmt in (*http_formats, prov.ANTHROPIC_MESSAGES):
        weak = {
            "cut": ("SECRET plan.", "length"), "broken": ("SECRET plan.", "breaks"), "with_another_reason": ("Yes.", "other"),
            "with_no_words": ("\n\n", "stop"), "with_a_thought_that_names_the_opening_tag": ("SECRET <think> is", " a tag</think>Yes.", "stop"),
            "in_json": ('{"a": 1}', "stop"), "around_json": ('It is {"a": 1}', "stop"),
        }
        for name, first in weak.items():
            model = _thinker(fmt, first, bare)
            got = [_thinker_said(model, json_mode="json" in name), _thinker_said(model)]
            check(f"s44h_{fmt}_an_answer_{name}_does_not_tell_it", "SECRET" not in str(got) and got[1][0] == "Yes. We go.", got)
        # Another answer of the model ends while this stream runs, and tells that its text is clean: this stream waits.
        model = _thinker(fmt, bare, clean, during=lambda: model.thoughts.words("Yes.", complete=True, clean=None))  # noqa: B023
        got = [_thinker_said(model), _thinker_said(model)]
        check(f"s44h_{fmt}_an_answer_does_not_open_a_stream_that_runs", "SECRET" not in str(got) and got[0][0] == "Yes. We go.", got)

        # The model is known: an answer that ends before the tag has only thoughts. A whole one with no tag is an answer.
        for end in ("other", "length", "breaks"):
            model = _thinker(fmt, bare, ("SECRET plan.", end), ("SECRET plan.", end))
            got = [_thinker_said(model), _thinker_said(model)] + ([_thinker_said(model, stream=False)] if end != "breaks" else [])
            check(f"s44h_{fmt}_known_model_{end}_in_the_thoughts_is_no_answer", got[1:] == [("shown=", [])] * len(got[1:]), got)
        model = _thinker(fmt, bare, clean, ("<think>a</think>SECRET<think>b</think>", "Yes. ", "We go.", "stop"))
        got = [_thinker_said(model)[0] for _ in range(3)]
        check(f"s44h_{fmt}_known_model_all_before_the_last_tag_goes", got == ["Yes. We go."] * 3, got)
        # A model that is known to be clean: its pair is a pair in each place, and the words before it stay.
        model = _thinker(fmt, clean, ("Yes. ", "<think>SECRET</think>", "We go.", "stop"))
        got = [_thinker_said(model), _thinker_said(model)]
        check(f"s44h_{fmt}_clean_model_keeps_the_words_before_a_pair", got[1][0] == "Yes. We go." and "SECRET" not in str(got), got)
        # It breaks in the tag that would tell that the text on the screen was a thought.
        for part in ("<", "</thi", "</think"):
            for end in ("breaks", "length"):
                model = _thinker(fmt, clean, ("SECRET plan. ", f"SECRET more.{part}", end))
                got = [_thinker_said(model), _thinker_said(model)]
                check(f"s44h_{fmt}_{end}_in_{part}_keeps_no_thought", got[1][0] == "shown=", got)

        for name, text in (("json", '{"note": "what the <think> tag does"}'), ("json_that_names_the_other_tag", '["a </think> tag"]')):
            got = [_thinker_said(_thinker(fmt, (one, "stop")), stream=False, json_mode=True)[0]
                   for one in (text, f"```json\n{text}\n```", f"\n{text}\n")]
            check(f"s44h_{fmt}_{name}_stays_whole", got == [text] * 3, got)
        got = [_thinker_said(_thinker(fmt, (f'{front}{{"a": 1}}', "stop")), stream=False, json_mode=True)[0]
               for front in ("SECRET</think>", "<think>SECRET {</think>", "{SECRET}</think>")]
        check(f"s44h_{fmt}_thoughts_in_front_of_json_go", got == ['{"a": 1}'] * 3, got)


def test_s44i_a_reason_that_only_one_server_knows() -> None:
    """A model that leaves only a closing tag gave an answer with no tag, and the server ended it with its own word. The
    answer goes out: before, she said nothing on such a server. The word is no proof that the model is clean."""
    print("\n--- Section 44i: an unknown finish reason loses no answer ---")
    from app import providers as prov

    bare, words = ("SECRET plan.", "</think>", "Yes. ", "We go.", "stop"), ("Yes. ", "We go.", "eos")
    model = _thinker(prov.OPENAI_CHAT, bare, words, words)
    got = [_thinker_said(model), _thinker_said(model), _thinker_said(model, stream=False)]
    check("s44i_the_answer_goes_out", [text for text, _pushed in got] == ["Yes. We go."] * 3 and "SECRET" not in str(got), got)
    model = _thinker(prov.OPENAI_CHAT, words, bare)
    got = [_thinker_said(model), _thinker_said(model)]
    check("s44i_the_word_opens_no_stream", got[0] == ("Yes. We go.", []) and "SECRET" not in str(got) and got[1][0] == "Yes. We go.", got)
    # A word that tells of a cut: the answer ended in the thoughts.
    for end in ("model_length", "MAX_TOKENS", "context_window_exceeded", "insufficient_system_resource", "content_filtered",
                "sensitive", "network_error", "abort", "cancelled"):
        model = _thinker(prov.OPENAI_CHAT, bare, ("SECRET plan.", end))
        got = [_thinker_said(model), _thinker_said(model)]
        check(f"s44i_{end}_is_a_cut", got[1] == ("shown=", []), got)


def test_s44d_the_opencode_session_header() -> None:
    """OpenCode refuses a chat request with no `x-opencode-session` header. Each client that sends a
    chat request (the primary, the fallback, a model of MODEL_PROVIDERS) sends it to a host on opencode.ai,
    and to no other host. Fake endpoints only."""
    print("\n--- Section 44d: the OpenCode session header ---")
    import httpx

    from app import providers as prov
    from app.llm import LLMClient
    from tests.doubles import fake_anthropic as fake

    real_client = httpx.AsyncClient
    seen: list[tuple[str, str | None]] = []  # (host, x-opencode-session) of each request
    failing: set[str] = set()  # the hosts that answer HTTP 500

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.host, req.headers.get("x-opencode-session")))
        if req.url.host in failing:
            return httpx.Response(500, json={"error": {"message": "busy"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}})

    def factory(**options):
        return real_client(transport=httpx.MockTransport(handler), **options)

    async def no_sleep(_seconds: float) -> None:
        return None

    opencode, other = "https://opencode.ai/inference/go/openai/v1", "https://api.other.mock/v1"
    msgs = [{"role": "user", "content": "synthetic line"}]
    with patch("httpx.AsyncClient", factory), patch("app.llm.asyncio.sleep", no_sleep):
        for name, primary, fallback in (("opencode_primary", opencode, other), ("opencode_fallback", other, opencode)):
            c = LLMClient(api_key="k", base_url=primary, model="m", timeout=2.0, total_timeout=30.0,
                          fallback_base_url=fallback, fallback_model="fb", fallback_api_key="fk")
            seen.clear()
            failing.clear()
            asyncio.run(c.chat(msgs, kind="memory", thinking=False))
            failing.add(httpx.URL(primary).host)
            asyncio.run(c.chat(msgs, kind="memory", thinking=False))
            got = {(host, bool(value)) for host, value in seen}
            check(f"s44d_{name}_header_only_to_opencode",
                  got == {("opencode.ai", True), ("api.other.mock", False)}, seen)
        values = {value for _host, value in seen if value}
        check("s44d_one_non_empty_value", len(values) == 1 and all(len(v) >= 16 for v in values), values)
        for fmt in (prov.OPENAI_CHAT, prov.OPENAI_RESPONSES):
            for base, want in ((opencode, True), ("https://zen.opencode.ai/v1", True), (other, False),
                               ("https://opencode.ai.other.mock/v1", False), ("https://notopencode.ai/v1", False)):
                seen.clear()
                model = prov.build_model(prov.Provider(name="p", format=fmt, base_url=base, key="k"), "m")
                # The Responses format cannot read the chat answer of the fake endpoint: only the request counts.
                with contextlib.suppress(prov.ReplyModelFailed):
                    asyncio.run(model.answer(msgs, limit=5.0))
                check(f"s44d_provider_{fmt}_{httpx.URL(base).host}", [bool(v) for _h, v in seen] == [want], seen)
    for base, want in ((opencode, True), (other, False)):
        sdk = fake.FakeSDK()
        prov.build_model(prov.Provider(name="p", format=prov.ANTHROPIC_MESSAGES, base_url=base, key="k"), "m", sdk=sdk,
                         transport_error=OSError)
        sent = (sdk.built[0].get("default_headers") or {}).get("x-opencode-session")
        check(f"s44d_messages_format_{httpx.URL(base).host}", bool(sent) == want, sdk.built)


def test_s44f_the_primary_can_send_no_reasoning_fields() -> None:
    """An endpoint such as muse on OpenCode refuses `effort` and `thinking` with HTTP 400. With
    LLM_REASONING_FIELDS=false the primary sends neither field, in a chat, a stream and a ping; the fallback
    keeps them. With the default, the primary sends both. Fake endpoints only."""
    print("\n--- Section 44f: no reasoning fields to the primary ---")
    import json as _json

    import httpx

    from app.llm import LLMClient
    from app.llm_types import LLMError

    real_client = httpx.AsyncClient
    bodies: list[tuple[str, dict]] = []  # (host, request body)
    failing: set[str] = set()

    def handler(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        bodies.append((req.url.host, body))
        if req.url.host in failing or (req.url.host == "muse.mock" and ("effort" in body or "thinking" in body)):
            return httpx.Response(400, json={"error": {"message": "unknown field"}})
        if body.get("stream"):
            sse = ('data: {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}\n\n'
                   'data: [DONE]\n\n')
            return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}})

    def factory(**options):
        return real_client(transport=httpx.MockTransport(handler), **options)

    async def no_sleep(_seconds: float) -> None:
        return None

    async def on_text(_text: str) -> None:
        return None

    msgs = [{"role": "user", "content": "synthetic line"}]
    with patch("httpx.AsyncClient", factory), patch("app.llm.asyncio.sleep", no_sleep):
        for fields in (False, True):
            c = LLMClient(api_key="k", base_url="https://muse.mock/v1", model="muse", effort="low", reasoning_fields=fields,
                          timeout=2.0, total_timeout=30.0, fallback_base_url="https://fb.mock/v1", fallback_model="fb",
                          fallback_api_key="fk")
            bodies.clear()
            failing.clear()
            answers = []
            for call in (lambda: c.chat(msgs, kind="memory", thinking=False),
                         lambda: c.stream(msgs, on_text=on_text, kind="chat", thinking=False)):
                try:
                    answers.append(asyncio.run(call()))
                except LLMError as exc:
                    answers.append(type(exc).__name__)
            ping = asyncio.run(c.ping_provider())[0]
            primary = [b for host, b in bodies if host == "muse.mock"]
            sent = any("effort" in b or "thinking" in b for b in primary)
            check(f"s44f_fields_{fields}_primary_sends_them", sent == fields and bool(primary), primary)
            if not fields:
                check("s44f_no_fields_primary_answers", answers == ["hi", "hi"] and ping, (answers, ping))
                bodies.clear()
                failing.add("muse.mock")
                asyncio.run(c.chat(msgs, kind="memory", thinking=False))
                fallback = [b for host, b in bodies if host == "fb.mock"]
                check("s44f_no_fields_fallback_keeps_them",
                      bool(fallback) and all(b.get("effort") == "low" and "thinking" in b for b in fallback), fallback)


def _s59_calls(llm, prov, on_text) -> list[tuple[str, dict, object, list[tuple[str, str, bool, str]]]]:
    """The table of section 59: (name, settings, call, the requests). A request: the host, the key, True with the deadline
    headers of a reply, and its body after the messages."""
    tool = '{"type":"function","function":{"name":"t","parameters":{"type":"object"}}}'
    msgs, tools = _S59_MESSAGES, [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    sse, off, penalty = '"stream":true,"stream_options":{"include_usage":true}', ',"thinking":{"type":"disabled"}', ',"frequency_penalty":0.4'
    json_mode = ',"response_format":{"type":"json_object"}'
    reply = '"max_tokens":320,"temperature":1.15,'
    fallback = {"fallback_base_url": "https://f.mock/v1/", "fallback_model": "fb", "fallback_api_key": "k-fb"}

    async def direct(call):
        with llm.direct_reply():
            return await call

    def planned(c, **plan):
        c.set_plans({"background": llm.UsePlan(**plan)})
        return c.chat(msgs, kind="memory", max_tokens=90)

    async def pinged(c, use_fallback=False):
        ok, _ms, error = await c.ping_provider(use_fallback=use_fallback)
        return "hi" if ok else error

    async def twice_with_names(c):
        c.set_plans({"reply": llm.UsePlan(model="p-2", fallback_model="fb-2")})
        await direct(c.chat(msgs, json_mode=True))
        return await direct(c.chat(msgs, json_mode=True))

    other = prov.Provider("other", prov.OPENAI_CHAT, "https://o.mock/v1", "k-other")
    room = 90 + prov.THINKING_ROOM
    return [
        ("a_reply", {}, lambda c: direct(c.stream(msgs, on_text=on_text)),
         [("p.mock", "k", False, f'{reply}{sse},"effort":"low"{penalty}}}')]),
        ("a_stream_with_no_thinking", {}, lambda c: c.stream(msgs, thinking=False),
         [("p.mock", "k", False, f'{reply}{sse},"effort":"low"{off}}}')]),
        ("a_tool_round_with_the_key_of_replies", {"api_keys": {"reply": "k-reply"}}, lambda c: direct(c.chat(msgs, tools=tools)),
         [("p.mock", "k-reply", False, f'{reply}"stream":false,"effort":"low"{penalty},"tools":[{tool}]}}')]),
        ("a_background_call", {}, lambda c: c.chat(msgs, kind="memory", thinking=False, max_tokens=90, temperature=0.4),
         [("p.mock", "k", False, f'"max_tokens":90,"temperature":0.4,"stream":false,"effort":"low"{off}{penalty}}}')]),
        ("a_json_call", {}, lambda c: c.chat(msgs, kind="memory", json_mode=True),
         [("p.mock", "k", False, f'{reply}"stream":false,"effort":"low"{json_mode}}}')]),
        ("no_effort_and_no_penalty", {"effort": "", "penalty": 0.0}, lambda c: c.chat(msgs),
         [("p.mock", "k", False, f'{reply}"stream":false}}')]),
        ("the_fallback_after_a_refusal", {**fallback, "reasoning_fields": False}, lambda c: direct(c.stream(msgs, thinking=False)),
         [("p.mock", "k", True, f"{reply}{sse}}}"), ("f.mock", "k-fb", False, f'{reply}{sse},"effort":"low"{off}}}')]),
        ("the_fallback_in_a_tool_round", {**fallback, "api_keys": {"reply": "k-reply"}}, lambda c: direct(c.chat(msgs, tools=tools)),
         [("p.mock", "k-reply", True, f'{reply}"stream":false,"effort":"low"{penalty},"tools":[{tool}]}}'),
          ("f.mock", "k-fb", False, f'{reply}"stream":false,"effort":"low"{penalty},"tools":[{tool}]}}')]),
        # The second call goes to the fallback first: the answer of the fallback started the cooldown.
        ("the_fallback_name_of_the_plan", {**fallback, "fallback_cooldown": 30.0}, twice_with_names,
         [(host, key, host == "p.mock", f'{reply}"stream":false,"effort":"low"{json_mode}}}')
          for host, key in (("p.mock", "k"), ("f.mock", "k-fb"), ("f.mock", "k-fb"))]),
        ("a_model_name_of_the_plan", {}, lambda c: planned(c, model="p-2"),
         [("p.mock", "k", False, f'"max_tokens":90,"temperature":1.15,"stream":false,"effort":"low"{penalty}}}')]),
        ("a_model_of_another_provider", {}, lambda c: planned(c, first=(prov.build_model(other, "o", http_effort="high"),)),
         [("o.mock", "k-other", False, f'"max_tokens":{room},"stream":false,"reasoning_effort":"high"}}')]),
        ("a_ping", {}, pinged, [("p.mock", "k", False, f'"max_tokens":5,"stream":false,"effort":"low"{off}}}')]),
        ("a_ping_of_the_fallback", fallback, lambda c: pinged(c, True),
         [("f.mock", "k-fb", False, f'"max_tokens":5,"stream":false,"effort":"low"{off}}}')]),
    ]


_S59_MESSAGES = [{"role": "user", "content": "合成"}]


def test_s59_each_byte_of_a_request() -> None:
    """The address, the headers and the body of each kind of request, byte for byte. An endpoint can refuse a request for
    one field, and a field that is lost (the temperature, the penalty) changes how she talks with no error."""
    print("\n--- Section 59: each byte of a request ---")
    import httpx

    import app.llm as llm
    from app import providers as prov

    real_client = httpx.AsyncClient
    seen: list[tuple[str, dict[str, str], str]] = []
    words = ""
    by_library = {"accept", "accept-encoding", "connection", "content-length", "host", "user-agent"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), {k: v for k, v in req.headers.items() if k not in by_library}, req.content.decode()))
        if "x-priority" in req.headers:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        if b'"stream":true' in req.content:
            return httpx.Response(200, text='data: {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]})

    async def on_text(_text: str) -> bool:
        return False

    def request(host: str, key: str, deadline: bool, body: str, model: str) -> tuple[str, dict[str, str], str]:
        headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
        if deadline:
            headers |= {"x-request-deadline-ms": "2000", "x-priority": "interactive"}
        return f"https://{host}/v1/chat/completions", headers, f'{{"model":"{model}","messages":[{{"role":"user","content":"{words}"}}],{body}'

    with patch("httpx.AsyncClient", lambda **options: real_client(transport=httpx.MockTransport(handler), **options)):
        for name, more, call, want in _s59_calls(llm, prov, on_text):
            words = "ping" if name.startswith("a_ping") else _S59_MESSAGES[0]["content"]
            models = {"p.mock": "p-2", "f.mock": "fb-2"} if name.endswith("name_of_the_plan") else {"p.mock": "p", "f.mock": "fb", "o.mock": "o"}
            seen.clear()
            client = llm.LLMClient(**{"api_key": "k", "base_url": "https://p.mock/v1/", "model": "p", "penalty": 0.4, "timeout": 2.0, **more})
            answer = asyncio.run(call(client))
            wanted = [request(*row, models[row[0]]) for row in want]
            check(f"s59_{name}", answer == "hi" and seen == wanted, (answer, seen, wanted))


def test_s59b_the_fallback_has_no_rule_of_the_primary() -> None:
    """A refused key of the fallback is not tried again with LLM_API_KEY, and an error event of the fallback writes no
    ERROR line about the primary. A fallback with no key gets no request. `aclose` closes the connection of each one."""
    print("\n--- Section 59b: the fallback has no rule of the primary ---")
    import httpx

    import app.llm as llm

    real_client = httpx.AsyncClient
    hosts: list[str] = []
    opened: list[httpx.AsyncClient] = []
    messages = [{"role": "user", "content": "synthetic"}]

    def handler(req: httpx.Request) -> httpx.Response:
        hosts.append(req.url.host)
        if req.url.host == "p.mock":
            return httpx.Response(503, json={"error": {"message": "busy"}})
        if b'"stream":true' in req.content:
            return httpx.Response(200, text='data: {"error": {"code": "model_not_found"}}\n\n')
        return httpx.Response(401, json={"error": {"message": "synthetic"}})

    def factory(**options) -> httpx.AsyncClient:
        opened.append(real_client(transport=httpx.MockTransport(handler), **options))
        return opened[-1]

    async def run(call, key: str = "k-fb") -> tuple[list[str], list[str], list[bool]]:
        """The hosts in the order of the requests, the lines about a refusal, and which connections are closed at the end."""
        hosts.clear()
        opened.clear()
        client = llm.LLMClient(api_key="k", base_url="https://p.mock", model="p", api_keys={"reply": "k-reply"},
                               fallback_base_url="https://f.mock", fallback_model="fb", fallback_api_key=key)
        with patch.object(llm.log, "warning") as warning, patch.object(llm.log, "error") as error:
            with contextlib.suppress(llm.LLMError):
                await call(client)
        await client.aclose()
        lines = [c.args[0] % c.args[1:] for c in [*warning.call_args_list, *error.call_args_list]]
        return list(hosts), [line.split(" code=")[0] for line in lines if " refused " in line], [c.is_closed for c in opened]

    of_primary = "Primary refused status=503"
    with patch("httpx.AsyncClient", factory), patch("app.llm.asyncio.sleep", AsyncMock()):
        got = asyncio.run(run(lambda c: c.chat(messages)))
        check("s59b_a_refused_key_of_the_fallback", got == (["p.mock", "f.mock"], [of_primary], [True, True]), got)
        got = asyncio.run(run(lambda c: c.stream(messages)))
        check("s59b_an_error_event_of_the_fallback", got == (["p.mock"] + ["f.mock"] * 3, [of_primary], [True, True]), got)
        got = asyncio.run(run(lambda c: c.chat(messages), key=""))
        check("s59b_a_fallback_with_no_key", got == (["p.mock"] * 3, [], [True]), got)


def test_s44e_the_headers_of_a_provider() -> None:
    """A provider has `headers`. They reach each request of the chat, Responses and Gemini formats and the
    client of the Messages SDK; `{session}` is the ID of the process; a header of a provider replaces the built-in
    OpenCode header; a name that carries the key or the request and a value with a line break are refused. A
    provider of the control app has no key_env, and its key comes from the key file. Fake endpoints only."""
    print("\n--- Section 44e: the headers of a provider ---")
    import httpx

    from app import model_settings as ms
    from app import providers as prov
    from app.llm_types import _OPENCODE_SESSION
    from tests.doubles import fake_anthropic as fake

    real_client = httpx.AsyncClient
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}})

    def factory(**options):
        return real_client(transport=httpx.MockTransport(handler), **options)

    headers = (("x-opencode-session", "own-{session}"), ("x-title", "synthetic"))
    msgs = [{"role": "user", "content": "synthetic line"}]
    with patch("httpx.AsyncClient", factory):
        for fmt, base in ((prov.OPENAI_CHAT, "https://opencode.ai/v1"), (prov.OPENAI_RESPONSES, "https://r.mock/v1"),
                          (prov.GEMINI_GENERATE, "https://g.mock/v1beta")):
            seen.clear()
            model = prov.build_model(prov.Provider("p", fmt, base, "synthetic-key", headers=headers), "m")
            # Only the request counts: the fake answer is in the chat format.
            with contextlib.suppress(prov.ReplyModelFailed):
                asyncio.run(model.answer(msgs, limit=5.0))
            sent = seen[0].headers if seen else {}
            same = [name for name, _value in sent.items() if name.lower() == "x-opencode-session"]
            check(f"s44e_{fmt}_sends_the_headers", len(seen) == 1 and sent.get("x-opencode-session") == f"own-{_OPENCODE_SESSION}"
                  and sent.get("x-title") == "synthetic" and len(same) == 1, dict(sent) if seen else seen)
    sdk = fake.FakeSDK()
    prov.build_model(prov.Provider("p", prov.ANTHROPIC_MESSAGES, "https://a.mock", "synthetic-key", headers=headers), "m", sdk=sdk,
                     transport_error=OSError)
    check("s44e_messages_format_sends_the_headers", sdk.built[0].get("default_headers") == {
        "x-opencode-session": f"own-{_OPENCODE_SESSION}", "x-title": "synthetic"}, sdk.built)

    # The check of the headers of a setting.
    refused = []
    for name in ("Authorization", "proxy-authorization", "X-Api-Key", "X-GOOG-API-KEY", "Host", "content-type", "Content-Length",
                 "cookie", "Transfer-Encoding"):
        try:
            ms.parse_headers({name: "v"}, "p")
        except ms.NotValid as exc:
            refused.append("carries the key" in str(exc))
    check("s44e_each_refused_name", refused == [True] * 9, refused)
    # A name that can carry a credential is refused too; the header names of the presets are not.
    like_a_key = []
    for name in ("api-key", "cf-aig-authorization", "x-portkey-api-key", "X-Auth-Token", "x-client-secret", "x-password",
                 "x-signature", "set-cookie", "x-oauth"):
        try:
            ms.parse_headers({name: "v"}, "p")
            like_a_key.append(name)
        except ms.NotValid as exc:
            if "carries the key" not in str(exc):
                like_a_key.append(str(exc))
    check("s905_a_header_name_like_a_credential_is_refused", like_a_key == [], like_a_key)
    check("s905_the_preset_headers_stay", all(ms.parse_headers(dict(p.headers), p.id) == p.headers for p in ms.PRESETS)
          and any(p.headers for p in ms.PRESETS), [p.headers for p in ms.PRESETS])
    bad_values = ["a\r\nX-Injected: b", "a\nb", "a\rb", "\tb", "x" * 201, "", " lead", "trail ", "naïve", 5, None]
    taken = []
    for value in bad_values:
        try:
            ms.parse_headers({"x-a": value}, "p")
            taken.append(repr(value))
        except ms.NotValid as exc:
            if "a\r\nX" in str(exc):
                taken.append("the value is in the error text")
    bad_names = ["x a", "x:a", "x-a\n", "", "x" * 65]
    for name in bad_names:
        try:
            ms.parse_headers({name: "v"}, "p")
            taken.append(repr(name))
        except ms.NotValid:
            pass
    check("s44e_a_value_or_a_name_that_is_not_valid", taken == [], taken)
    check("s44e_the_headers_of_a_setting", ms.parse_headers({"X-Title": "a b", "x-s": "{session}"}, "p") == (("x-s", "{session}"), ("x-title", "a b"))
          and ms.parse_headers(None, "p") == ()
          and ms.parse_providers('[{"name":"o","format":"openai-chat","base_url":"https://o.mock/v1","key_env":"O_API_KEY","headers":{"X-A":"1"}}]')[0].headers
          == (("x-a", "1"),), "")
    try:
        ms.parse_headers({f"x-{i}": "v" for i in range(9)}, "p")
        many = False
    except ms.NotValid:
        many = True
    check("s44e_at_most_8_headers", many, "")

    # A provider of the control app: no key_env, its key from the key file; the environment wins on a name.
    app_text = '[{"name":"oc","format":"openai-chat","base_url":"https://opencode.ai/v1","headers":{"x-opencode-session":"{session}"}},' \
               '{"name":"open","format":"openai-chat","base_url":"https://other.mock/v1"}]'
    try:
        ms.parse_providers('[{"name":"oc","format":"openai-chat","base_url":"https://e.mock/v1","key_env":"LLM_API_KEY"}]', app=True)
        own_key_env = True
    except ms.NotValid:
        own_key_env = False
    from dataclasses import replace
    from app.config import Settings

    settings = replace(Settings.load(),
        llm_base_url="https://p.mock", llm_api_key="synthetic-primary", llm_model="pm", llm_fallback_base_url="", llm_fallback_api_key="",
        llm_fallback_model="", anthropic_api_key="", reply_model="", provider_keys={"oc": "synthetic-oc-key"},
        model_providers='[{"name":"open","format":"openai-responses","base_url":"https://o.mock/v1","key_env":"OPEN_API_KEY"}]',
        model_providers_app=app_text, model_use_background='[{"provider":"oc","model":"m"},{"provider":"primary"}]')
    found = prov.providers_of(settings, env={"OPEN_API_KEY": "synthetic-open", "LLM_API_KEY": "synthetic-primary"})
    check("s44e_an_app_provider_with_a_key_env_is_refused", own_key_env is False, "")
    check("s44e_the_providers_of_the_app", found["oc"].key == "synthetic-oc-key" and found["oc"].headers == (("x-opencode-session", "{session}"),)
          and found["open"].format == prov.OPENAI_RESPONSES and found["open"].key == "synthetic-open"
          and ms.problems(settings, env={}) == [], found)
    settings = replace(settings, provider_keys={})
    check("s44e_an_app_provider_with_no_key", prov.providers_of(settings, env={"LLM_API_KEY": "x"})["oc"].key == ""
          and any("oc, which has no key" in p for p in ms.problems(settings, env={})), ms.problems(settings, env={}))


def test_s905_the_messages_format_follows_no_redirect() -> None:
    """The client of the Messages SDK does not follow a redirect. A 307 to another host fails the answer (the
    next model answers), and the other host gets no request, so no key and no header of the provider. The
    real SDK, with a fake transport only."""
    print("\n--- Section 905: the Messages format follows no redirect ---")
    from types import SimpleNamespace

    import anthropic
    import httpx2

    from app import providers as prov

    seen: list[tuple[str, str, str]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append((req.url.host, req.headers.get("authorization", ""), req.headers.get("x-title", "")))
        if req.url.host == "a.mock":
            return httpx2.Response(307, headers={"location": "https://b.mock/v1/messages"})
        return httpx2.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "m",
                                          "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                                          "usage": {"input_tokens": 1, "output_tokens": 1}})

    made: list = []

    def http_client(**options):
        made.append(anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler), **options))
        return made[-1]

    # The real SDK; only its HTTP client gets the fake transport.
    sdk = SimpleNamespace(**{name: getattr(anthropic, name) for name in dir(anthropic) if not name.startswith("_")})
    sdk.DefaultAsyncHttpxClient = http_client
    model = prov.build_model(prov.Provider("p", prov.ANTHROPIC_MESSAGES, "https://a.mock", "synthetic-key",
                                           headers=(("x-title", "synthetic"),)), "m", timeout=5.0, sdk=sdk)

    async def run() -> str:
        try:
            await model.answer([{"role": "user", "content": "synthetic line"}], limit=5.0)
            return "answered"
        except prov.ReplyModelFailed as exc:
            return type(exc).__name__
        finally:
            await model.aclose()

    outcome = asyncio.run(run())
    check("s905_a_redirect_is_not_followed", outcome == "ReplyModelFailed" and seen == [("a.mock", "Bearer synthetic-key", "synthetic")],
          (outcome, [host for host, _key, _title in seen]))
    check("s905_the_http_client_is_closed_with_the_model", len(made) == 1 and made[0].is_closed
          and made[0].timeout.read == 5.0, made)


def test_s44b_a_plan_gives_the_models_of_a_use() -> None:
    """`LLMClient.set_plans` gives each use its models: before the primary, after it, with no primary, and
    another model name at the primary. A use with no plan keeps the primary."""
    print("\n--- Section 44b: the plan of models of a use ---")
    import json as _json

    import httpx

    from app.llm import LLMClient, direct_reply
    from app.llm_types import LLMError, UsePlan

    prov, _fake, tool, convo, http_model, _anthropic_model, _ask = _s44_kit()

    def make(primary_status: int = 200, fallback: bool = False):
        more = {"fallback_base_url": "https://f.mock", "fallback_model": "fb", "fallback_api_key": "fk"} if fallback else {}
        client = LLMClient(api_key="k", base_url="https://p.mock", model="pm", timeout=2.0, total_timeout=6.0, **more)
        asked: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            asked.append(_json.loads(req.content))
            if primary_status != 200:
                return httpx.Response(primary_status, json={"error": {"message": "synthetic"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "primary answer."}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        client._primary._client = httpx.AsyncClient(base_url="https://p.mock", transport=httpx.MockTransport(handler))
        if fallback:
            client._get_fallback()._client = httpx.AsyncClient(base_url="https://f.mock", transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "fallback answer."}}], "usage": {}})))
        rows: list[dict] = []
        client.set_recorder(rows.append)
        return client, asked, rows

    async def call(client, kind: str = "chat", *, direct: bool = False, **more):
        try:
            if direct:
                with direct_reply():
                    return await client.chat(list(convo), kind=kind, **more)
            return await client.chat(list(convo), kind=kind, **more)
        except LLMError as exc:
            return f"{type(exc).__name__}: {exc}"

    async def no_backoff(_seconds: float) -> None:
        return None

    chat_model = http_model(prov.OPENAI_CHAT)
    responses_model = http_model(prov.OPENAI_RESPONSES)
    broken = http_model(prov.OPENAI_CHAT, "error", model="m-broken")

    client, asked, rows = make()
    client.set_plans({"reply": UsePlan(first=(chat_model,))})
    got = asyncio.run(call(client, direct=True))
    check("s44b_reply_model_first", got == "chat answer." and not asked and rows[-1]["model"] == "m-one"
          and rows[-1]["input_tokens"] == 120 and rows[-1]["cached_tokens"] == 100, (got, rows[-1:]))
    got = asyncio.run(call(client))
    check("s44b_out_of_the_reply_scope_keeps_the_primary", got == "primary answer." and len(asked) == 1, got)
    got = asyncio.run(call(client, "summary"))
    check("s44b_a_use_with_no_plan_keeps_the_primary", got == "primary answer." and asked[-1]["model"] == "pm", got)

    client, asked, rows = make()
    client.set_plans({"reply": UsePlan(first=(broken, responses_model))})
    with patch.object(sys.modules["app.llm"].log, "warning"):
        got = asyncio.run(call(client, direct=True))
    check("s44b_the_next_model_after_a_failure", got == "responses answer." and not asked
          and [row["status"] for row in rows] == ["error", "ok"], (got, rows))

    # A use with no primary: its models only; when none answers, the call fails.
    client, asked, rows = make()
    client.set_plans({"background": UsePlan(first=(responses_model,), primary=False, fallback=False)})
    got = asyncio.run(call(client, "summary", max_tokens=200, json_mode=True))
    check("s44b_background_with_no_primary", got == "responses answer." and not asked, (got, asked))
    client.set_plans({"background": UsePlan(first=(broken,), primary=False, fallback=False)})
    with patch.object(sys.modules["app.llm"].log, "warning") as warned:
        got = asyncio.run(call(client, "summary"))
    check("s44b_no_primary_and_no_answer_fails", got.startswith("LLMError: No answer from the provider") and not asked
          and any("No model of the use answered" in str(c.args[0]) for c in warned.call_args_list), got)

    # The model after the primary answers before the fallback.
    client, asked, rows = make(500, fallback=True)
    client.set_plans({"world": UsePlan(second=(chat_model,))})
    with patch.object(sys.modules["app.llm"].log, "warning"), patch.object(sys.modules["app.llm"].asyncio, "sleep", no_backoff):
        got = asyncio.run(call(client, "world", tools=[tool]))
    check("s44b_the_model_after_the_primary", got == "chat answer." and asked and rows[-1]["model"] == "m-one"
          and rows[-1]["retry_reason"] == "primary_failover", (got, rows[-1:]))

    # Another model name at the primary and at the fallback, for one use.
    client, asked, rows = make(fallback=True)
    client.set_plans({"background": UsePlan(model="pm-small", fallback_model="fb-small"), "vision": UsePlan(fallback=False)})
    got = asyncio.run(call(client, "summary"))
    check("s44b_the_primary_with_the_model_of_the_use", got == "primary answer." and asked[-1]["model"] == "pm-small"
          and rows[-1]["model"] == "pm-small", (got, asked[-1]["model"]))
    asyncio.run(call(client, direct=True))
    check("s44b_another_use_keeps_the_model", asked[-1]["model"] == "pm", asked[-1]["model"])
    route = client._route("summary")
    check("s44b_route_of_the_use", (route.use, route.model, route.fallback_model, route.fallback) == ("background", "pm-small", "fb-small", True)
          and client._route("vision").fallback is False, route)
    # The result of the colour probe is of the models of `vision`. It stays when another use changes,
    # and a change of the plan of `vision` makes it unknown, so the next image probes the new model.
    client._vision_state, client._vision_until = "blind", float("inf")
    client.set_plans({"background": UsePlan(model="pm-other"), "vision": UsePlan(fallback=False)})
    check("s44b_probe_result_stays_for_the_same_vision_plan", client._vision_state == "blind", client._vision_state)
    client.set_plans({"vision": UsePlan(model="pm-eyes", fallback=False)})
    check("s44b_probe_result_cleared_for_a_new_vision_plan", (client._vision_state, client._vision_until) == (None, 0.0),
          (client._vision_state, client._vision_until))
    # A reply plan with no primary: a call that its models cannot answer (tools, JSON mode, out of the scope)
    # keeps the primary, and is not refused with no model asked.
    client, asked, rows = make()
    client.set_plans({"reply": UsePlan(first=(chat_model,), primary=False, fallback=False),
                      "background": UsePlan(first=(broken,), primary=False, fallback=False)})
    got = [asyncio.run(call(client, direct=True)), asyncio.run(call(client, direct=True, tools=[tool])),
           asyncio.run(call(client, direct=True, json_mode=True)), asyncio.run(call(client)), asyncio.run(call(client, "sticker"))]
    check("s44b_a_reply_call_that_no_model_can_answer_keeps_the_primary",
          got == ["chat answer.", "primary answer.", "primary answer.", "primary answer.", "primary answer."] and len(asked) == 4, got)
    # A use with no primary asks its model again at once after a failure (no skip window: no other model can answer).
    with patch.object(sys.modules["app.llm"].log, "warning"):
        asyncio.run(call(client, "summary"))
        asyncio.run(call(client, "summary"))
    check("s44b_no_primary_has_no_skip_window", [row["model"] for row in rows[-2:]] == ["m-broken", "m-broken"], rows[-2:])
    # A background call with no limit has the live LLM_MAX_TOKENS (plus the room for thinking).
    seen: list = []
    limited = http_model(prov.OPENAI_CHAT, seen=seen)
    client.max_tokens = 700
    client.set_plans({"background": UsePlan(first=(limited,))})
    asyncio.run(call(client, "summary"))
    check("s44b_background_follows_the_live_token_limit", _json.loads(seen[0].content)["max_tokens"] == 700 + 1500, seen[0].content)
    try:
        client.set_plans({"replies": UsePlan()})
        refused = False
    except ValueError:
        refused = True
    check("s44b_unknown_use_refused", refused, "")

    closing = http_model(prov.OPENAI_CHAT)
    client.set_plans({"reply": UsePlan(first=(closing,))})
    client.set_plans({})
    open_before = not closing._client.is_closed
    asyncio.run(client.close_retired())
    check("s44b_a_model_that_left_the_plans_is_closed", open_before and closing._client.is_closed, closing._client.is_closed)

    async def two_changes() -> tuple[bool, bool, bool]:
        """Two changes, and the first one is due: the model of the second change can be in use, so it stays open."""
        first, second = http_model(prov.OPENAI_CHAT), http_model(prov.OPENAI_CHAT)
        due = [asyncio.Event(), asyncio.Event()]
        waits = iter(due)
        with patch("app.llm.asyncio.sleep", lambda _seconds: next(waits).wait()):
            for plans in ({"reply": UsePlan(first=(first,))}, {"reply": UsePlan(first=(second,))}, {}):
                client.set_plans(plans)
                if client._retired:
                    client._close_retired_later()
                    await asyncio.wait(client._closing, timeout=0.01)
            due[0].set()
            await asyncio.wait(client._closing, timeout=0.1, return_when=asyncio.FIRST_COMPLETED)
            after_first = second._client.is_closed
            due[1].set()
            await asyncio.wait(client._closing, timeout=1)
        return first._client.is_closed, after_first, second._client.is_closed

    got = asyncio.run(two_changes())
    check("s44b_a_model_of_a_later_change_stays_open", got == (True, False, True), got)
    again, other = http_model(prov.OPENAI_CHAT), http_model(prov.OPENAI_CHAT)
    left = []
    for model in (again, other, again, other):  # The first model leaves, comes back (an undone change), and leaves again.
        client.set_plans({"reply": UsePlan(first=(model,))})
        left.append(list(client._retired))
    asyncio.run(client.close_retired(left[1]))
    check("s44b_a_model_that_left_again_stays_open", not again._client.is_closed and len(client._retired) == 1, client._retired)
    asyncio.run(client.aclose())


def test_s45_the_model_settings() -> None:
    """The text of MODEL_PROVIDERS and MODEL_USE_* is checked, the old settings give the same plans as
    before, and an order of MODEL_USE_* gives the plan of its entries. Synthetic names and keys only."""
    print("\n--- Section 45: the settings of the model providers ---")
    import dataclasses

    from tests.doubles import fake_anthropic as fake
    from app import model_settings as ms
    from app import providers as prov
    from app.config import Settings
    from app.llm_types import UsePlan

    spec = {"name": "open", "format": "openai-responses", "base_url": "https://o.mock/v1/", "key_env": "SYNTH_API_KEY"}
    text = ms.canonical(ms.PROVIDERS_KEY, [spec])
    check("s45_providers_text", ms.parse_providers(text) == (ms.ProviderSpec("open", "openai-responses", "https://o.mock/v1", "SYNTH_API_KEY"),), text)
    for name, change in (
        ("reserved_name", {"name": "primary"}), ("bad_name", {"name": "Open AI"}), ("bad_format", {"format": "soap"}),
        ("key_env_is_no_key_name", {"key_env": "TG_BOT_TOKEN"}), ("key_env_is_a_key", {"key_env": "sk-synthetic-key"}),
        ("url_with_user", {"base_url": "https://user@o.mock"}), ("url_scheme", {"base_url": "file:///etc"}),
        ("no_url", {"base_url": ""}), ("url_port_is_no_number", {"base_url": "https://o.mock:abc/v1"}),
        ("url_bracket", {"base_url": "http://[::1/v1"}), ("url_no_host", {"base_url": "https:///v1"}),
        ("plain_http_to_a_public_host", {"base_url": "http://o.mock/v1"}), ("plain_http_to_a_public_address", {"base_url": "http://8.8.8.8/v1"}),
    ):
        check(f"s45_provider_refused_{name}", ms.canonical(ms.PROVIDERS_KEY, [{**spec, **change}]) is None, change)
    for name, url in (("loopback", "http://127.0.0.1:8080/v1"), ("private", "http://172.17.0.1:8080/v1"), ("localhost", "http://localhost:11434/v1")):
        check(f"s45_plain_http_accepted_{name}", ms.canonical(ms.PROVIDERS_KEY, [{**spec, "base_url": url}]) is not None, url)
    with patch.object(prov.log, "error") as errored:
        unbuilt = prov.build_model(prov.Provider("x", prov.OPENAI_CHAT, "https://o.mock:abc/v1", "synthetic-key"), "m")
    check("s45_a_url_that_the_http_library_refuses_gives_no_model", unbuilt is None and errored.call_count == 1
          and "bad_base_url" in errored.call_args.args[0] % errored.call_args.args[1:], errored.call_args)
    check("s45_same_name_two_times_refused", ms.canonical(ms.PROVIDERS_KEY, [spec, spec]) is None, "")
    check("s45_messages_format_needs_no_url",
          ms.canonical(ms.PROVIDERS_KEY, [{**spec, "format": "anthropic-messages", "base_url": ""}]) is not None, "")
    order = [{"provider": "open", "model": "m-one"}, {"provider": "primary"}, {"provider": "fallback"}]
    check("s45_order_text", ms.parse_order(ms.canonical("MODEL_USE_REPLY", order), "reply")
          == (ms.Entry("open", "m-one"), ms.Entry("primary"), ms.Entry("fallback")), ms.canonical("MODEL_USE_REPLY", order))
    with_effort = [{"provider": "open", "model": "m-one", "effort": "LOW"}, {"provider": "primary"}]
    check("s45_order_keeps_the_effort", ms.parse_order(ms.canonical("MODEL_USE_REPLY", with_effort), "reply")
          == (ms.Entry("open", "m-one", "low"), ms.Entry("primary")), ms.canonical("MODEL_USE_REPLY", with_effort))
    check("s45_order_text_has_no_empty_effort", '"effort"' not in ms.canonical("MODEL_USE_REPLY", order), ms.canonical("MODEL_USE_REPLY", order))
    for name, key, bad in (
        ("fallback_before_primary", "MODEL_USE_REPLY", [{"provider": "fallback"}, {"provider": "primary"}]),
        ("unknown_effort", "MODEL_USE_REPLY", [{"provider": "open", "effort": "minimal"}, {"provider": "primary"}]),
        ("effort_at_primary", "MODEL_USE_REPLY", [{"provider": "primary", "effort": "low"}]),
        ("same_model_with_two_efforts", "MODEL_USE_REPLY", [{"provider": "open", "effort": "low"}, {"provider": "open", "effort": "high"},
                                                            {"provider": "primary"}]),
        ("fallback_with_no_primary", "MODEL_USE_REPLY", [{"provider": "open"}, {"provider": "fallback"}]),
        ("primary_two_times", "MODEL_USE_REPLY", [{"provider": "primary"}, {"provider": "primary", "model": "b"}]),
        ("vision_with_fallback", "MODEL_USE_VISION", [{"provider": "primary"}, {"provider": "fallback"}]),
        ("reply_with_no_primary", "MODEL_USE_REPLY", [{"provider": "open", "model": "m-one"}]),
        ("not_a_list", "MODEL_USE_REPLY", {"provider": "primary"}), ("too_long", "MODEL_USE_REPLY", [{"provider": f"p{i}"} for i in range(7)]),
        ("model_name_too_long", "MODEL_USE_REPLY", [{"provider": "primary", "model": "m" * 121}]),
    ):
        check(f"s45_order_refused_{name}", ms.canonical(key, bad) is None, bad)

    base = dataclasses.replace(Settings.load(), llm_fallback_base_url="https://f.mock", llm_fallback_model="fb",
                               llm_fallback_api_key="fk", anthropic_api_key="sk-ant-test", llm_model="pm")
    known = set(base.validate())
    def new_problems(**change) -> list[str]:
        with patch.dict(os.environ, {"SYNTH_API_KEY": "synthetic-key"}):
            return [p for p in dataclasses.replace(base, **change).validate() if p not in known]
    with_order = dataclasses.replace(base, model_providers=text, model_use_reply=ms.canonical("MODEL_USE_REPLY", order))
    check("s45_validate_a_provider_with_no_key_in_an_order", ms.problems(with_order, {"SYNTH_API_KEY": "synthetic-key"}) == []
          and ms.problems(with_order, {}) == ["MODEL_USE_REPLY names the provider open, and its key variable SYNTH_API_KEY is not set"]
          and ms.problems(dataclasses.replace(base, model_providers=text), {}) == [], ms.problems(with_order, {}))
    check("s45_validate_unknown_provider", any("names the provider open" in p for p in new_problems(model_use_reply=ms.canonical("MODEL_USE_REPLY", order))), "")
    check("s45_validate_known_provider", new_problems(model_providers=text, model_use_reply=ms.canonical("MODEL_USE_REPLY", order)) == [], "")
    check("s45_validate_bad_text", len(new_problems(model_use_world="[oops")) == 1 and len(new_problems(model_providers="{}")) == 1, "")
    check("s45_validate_fallback_not_configured", any("no fallback is configured" in p for p in [
        *dataclasses.replace(base, llm_fallback_model="", model_use_reply='[{"provider":"primary"},{"provider":"fallback"}]').validate()]), "")

    # The default orders share one Messages provider for the two uses.
    sdk = fake.FakeSDK()
    for reply, world, reply_order, world_order in (("", "", "first", "first"), ("anthropic", "", "second", "first"),
                                                   ("", "anthropic", "second", "first"), ("anthropic", "anthropic", "first", "second")):
        old = dataclasses.replace(base, reply_provider=reply, world_model_provider=world, reply_model_order=reply_order, world_model_order=world_order)
        with patch.object(sys.modules["app.reply_model"].log, "info"):
            plans, models = prov.plans_for(old, sdk=sdk, transport_error=fake.HTTPError)
        model = next(iter(models.values()), None)
        want = {use: UsePlan(first=(model,)) if order == "first" else UsePlan(second=(model,))
                for use, on, order in (("reply", reply, reply_order), ("world", world, world_order)) if on}
        check(f"s45_old_settings_{reply or 'none'}_{world or 'none'}_{reply_order}_{world_order}", plans == want and len(models) == (1 if want else 0)
              and (model is None or isinstance(model, prov.AnthropicMessagesModel)), plans)
    shown = {use: [e.provider for e in prov.order_of(dataclasses.replace(base, reply_provider="anthropic", reply_model_order="second"), use)[0]]
             for use in ms.USES}
    check("s45_the_order_that_the_old_settings_show", shown == {"reply": ["primary", "anthropic", "fallback"], "background": ["primary", "fallback"],
                                                                "world": ["primary", "fallback"], "vision": ["primary"]}, shown)

    # An order of MODEL_USE_*: the models before and after the primary, the key from the variable that key_env names.
    own = dataclasses.replace(
        base, model_providers=text,
        model_use_reply=ms.canonical("MODEL_USE_REPLY", [{"provider": "open", "model": "m-one"}, {"provider": "primary", "model": "pm-chat"},
                                                         {"provider": "anthropic", "model": "claude-other"}, {"provider": "fallback", "model": "fb-chat"}]),
        model_use_background=ms.canonical("MODEL_USE_BACKGROUND", [{"provider": "open", "model": "m-two"}]),
        model_use_vision=ms.canonical("MODEL_USE_VISION", [{"provider": "primary"}]),
    )
    plans, models = prov.plans_for(own, env={"SYNTH_API_KEY": "synthetic-key"}, sdk=sdk, transport_error=fake.HTTPError)
    reply = plans["reply"]
    check("s45_plan_of_an_order", [m.model for m in reply.first] == ["m-one"] and [m.model for m in reply.second] == ["claude-other"]
          and (reply.primary, reply.fallback, reply.model, reply.fallback_model) == (True, True, "pm-chat", "fb-chat")
          and type(reply.first[0]).__name__ == "OpenAIResponsesModel" and type(reply.second[0]).__name__ == "AnthropicMessagesModel", reply)
    check("s45_plan_model_with_no_effort_sends_none", reply.first[0].effort == "", reply.first[0].effort)
    tuned = dataclasses.replace(own, model_use_reply=ms.canonical("MODEL_USE_REPLY", [
        {"provider": "open", "model": "m-one", "effort": "low"}, {"provider": "primary"},
        {"provider": "anthropic", "model": "claude-other", "effort": "high"}]))
    tuned_plans, _tuned = prov.plans_for(tuned, env={"SYNTH_API_KEY": "synthetic-key"}, sdk=sdk, transport_error=fake.HTTPError)
    check("s45_plan_passes_the_effort_of_an_entry", [m.effort for m in (*tuned_plans["reply"].first, *tuned_plans["reply"].second)] == ["low", "high"],
          tuned_plans["reply"])
    check("s45_plan_with_no_primary", plans["background"].primary is False and [m.model for m in plans["background"].first] == ["m-two"], plans["background"])
    check("s45_plan_with_no_fallback", plans["vision"] == UsePlan(fallback=False) and "world" not in plans, plans.get("vision"))
    check("s45_the_key_is_the_value_of_the_named_variable", prov.providers_of(own, {"SYNTH_API_KEY": "synthetic-key"})["open"].key == "synthetic-key"
          and prov.providers_of(own, {})["open"].key == "", "")
    # `anthropic` in an order with no REPLY_PROVIDER: the model is built from the provider (the default model),
    # and is not left out with no line.
    named = dataclasses.replace(base, model_use_reply=ms.canonical("MODEL_USE_REPLY", [{"provider": "anthropic"}, {"provider": "primary"}]))
    named_plans, _named_models = prov.plans_for(named, sdk=sdk, transport_error=fake.HTTPError)
    check("s45_anthropic_in_an_order_with_no_reply_provider", named.reply_provider == ""
          and [(type(m).__name__, m.model) for m in named_plans["reply"].first] == [("AnthropicMessagesModel", "claude-haiku-5-5")], named_plans.get("reply"))
    both = dataclasses.replace(named, reply_provider="anthropic", world_model_provider="anthropic")
    check("s45_old_settings_that_an_order_replaces", prov.ignored_old_settings(both) == {"MODEL_USE_REPLY": ("REPLY_PROVIDER", "REPLY_MODEL_ORDER")}
          and prov.ignored_old_settings(named) == {} and prov.ignored_old_settings(base) == {}, prov.ignored_old_settings(both))
    # REPLY_MODEL_STYLE is for her replies: the same model in another use gets no sample exchanges.
    gate = '[{"name":"gate","format":"anthropic-messages","base_url":"https://g.mock","key_env":"SYNTH_API_KEY"}]'
    row = [{"provider": "gate", "model": "claude-x"}]
    styled = dataclasses.replace(base, model_providers=gate, reply_model_style="examples",
                                 model_use_reply=ms.canonical("MODEL_USE_REPLY", [*row, {"provider": "primary"}]),
                                 **{f"model_use_{use}": ms.canonical(f"MODEL_USE_{use.upper()}", row) for use in ("vision", "background", "world")})
    styled_plans, _styled = prov.plans_for(styled, env={"SYNTH_API_KEY": "synthetic-key"}, sdk=sdk, transport_error=fake.HTTPError)
    blocks = {}
    for use, plan in styled_plans.items():
        # As `LLMClient` asks a model of a plan: `world` is True for each use that is not `reply`.
        blocks[use] = plan.first[0]._params([{"role": "system", "content": "persona"}, {"role": "user", "content": "q"}], 5.0, world=use != "reply")["system"]
    check("s45_the_reply_style_is_for_each_messages_model_of_the_replies_only", {use: len(found) for use, found in blocks.items()}
          == {"reply": 2, "vision": 1, "background": 1, "world": 1} and blocks["reply"][1]["text"] == "persona", blocks)
    again, models_again = prov.plans_for(own, cache=models, env={"SYNTH_API_KEY": "synthetic-key"}, sdk=sdk, transport_error=fake.HTTPError)
    check("s45_a_model_with_the_same_settings_is_used_again", again["reply"].first[0] is reply.first[0] and set(models_again) == set(models), "")
    with patch.object(prov.log, "error") as errored:
        no_key, _models = prov.plans_for(own, env={}, sdk=sdk, transport_error=fake.HTTPError)
    lines = [c.args[0] % c.args[1:] for c in errored.call_args_list]
    check("s45_no_key_in_the_environment_leaves_the_model_out", no_key["reply"].first == () and "background" not in no_key
          and any("reason=no_key" in line for line in lines) and any("the primary answers" in line for line in lines), lines)


def test_s45_default_orders_and_messages() -> None:
    """Compare the settings, installed orders, requests and log lines against the same table for both builders."""
    import dataclasses
    from itertools import product

    from app import providers as prov
    from app.config import Settings
    from app.i18n import current_locale
    from app.llm import LLMClient, reply_model_for_all
    from app.reply_model import style_prompt
    from tests.doubles import fake_anthropic as fake

    base = dataclasses.replace(Settings.load(), reply_model="writer", reply_effort="medium", anthropic_workspace_id="sample",
                               model_use_background="", model_use_vision="", model_providers="", model_providers_app="")
    modes = ("off_first", "off_second", "first", "second", "explicit")
    order = '[{"provider":"primary"}]'
    template = {"off_first": "primary", "off_second": "primary", "first": "writer>primary>fallback",
                "second": "primary>writer>fallback", "explicit": "primary"}
    messages = [{"role": "user", "content": "Hello"}]

    async def compare():
        client = LLMClient(api_key="k", base_url="https://p.mock", model="primary")
        count = 0
        for reply, world, key, fallback, scope, style in product(
            modes, modes, (False, True), (False, True), ("direct", "all"), ("off", "examples"),
        ):
            settings = dataclasses.replace(
                base, reply_provider="" if reply.startswith("off") else "anthropic",
                world_model_provider="" if world.startswith("off") else "anthropic",
                reply_model_order="second" if reply.endswith("second") else "first",
                world_model_order="second" if world.endswith("second") else "first",
                model_use_reply=order if reply == "explicit" else "", model_use_world=order if world == "explicit" else "",
                reply_model_for=scope, reply_model_style=style, anthropic_api_key="test" if key else "",
                llm_fallback_base_url="https://f.mock", llm_fallback_api_key="fk" if fallback else "", llm_fallback_model="fb",
            )
            sdk = fake.FakeSDK()
            case = reply, world, key, fallback, scope, style
            client.model_cache = {}
            with patch("logging.Logger.info") as info, patch("logging.Logger.error") as error, patch("logging.Logger.warning") as warn:
                prov.apply(client, settings, sdk=sdk, transport_error=fake.HTTPError, env={})
            got = {use: prov.plan_text(client, use) for use in prov.USES}
            want = dict.fromkeys(prov.USES, "primary")
            active = 0
            replaced = []
            for use, mode in (("reply", reply), ("world", world)):
                entries, own = prov.order_of(settings, use)
                names = ["primary"]
                if mode in ("first", "second"):
                    active += 1
                    names.insert(int(mode == "second"), "anthropic")
                if mode == "explicit":
                    replaced.append(f"MODEL_USE_{use.upper()}")
                elif fallback:
                    names.append("fallback")
                assert ([entry.provider for entry in entries], own) == (names, mode == "explicit"), case
                if key:
                    want[use] = template[mode]
                if key and mode in ("first", "second"):
                    model = client.plans[use].models[0]
                    await model.answer_with_tools(messages, None, limit=6.0, world=use == "world")
                    request = {"model": "writer", "max_tokens": 2000, "timeout": 6.0, "output_config": {"effort": "medium"},
                               "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]}
                    if use == "reply" and style == "examples":
                        request["system"] = [{"type": "text", "text": style_prompt(style, current_locale())}]
                    assert model._client.requests[-1] == request, case
            assert got == want and reply_model_for_all(settings) == (scope == "all"), case
            assert len(sdk.built) == int(key and active > 0), case
            if sdk.built:
                assert sdk.built[0]["default_headers"] == {"anthropic-workspace-id": "sample"}, case
            lines = [c.args[0] % c.args[1:] for c in info.call_args_list]
            expected = [f"Reply model on provider=anthropic model=writer effort=medium style={style}"] if sdk.built else []
            expected.append("Model plans set " + " ".join(f"{use}={name}" for use, name in want.items()))
            assert lines == expected, (case, lines)
            assert [c.args[0] % c.args[1:] for c in error.call_args_list] == (
                ["Reply model not used provider=anthropic reason=no_ANTHROPIC_API_KEY"] * (0 if key else active)), case
            assert [c.args[-1] for c in warn.call_args_list] == replaced, case
            count += 1
        await client.aclose()
        return count

    count = asyncio.run(compare())
    check("s45_default_plan_request_and_log", count == 400, count)
    sdk = fake.FakeSDK()
    settings = dataclasses.replace(base, reply_provider="anthropic", anthropic_api_key="test", model_use_reply="")
    model = prov.plans_for(settings, sdk=sdk, transport_error=fake.HTTPError)[0]["reply"].first[0]
    model._client.model_ids = ["writer", "alternate"]
    try:
        names = asyncio.run(model.model_names())
    except AttributeError:
        names = []
    check("s45_default_provider_lists_its_models", names == ["writer", "alternate"], names)


def test_s45b_a_model_setting_changes_live() -> None:
    """`settings_table.change_models` stores a model setting in the override file, and the model client has
    the new plan at once; a value that the check refuses changes nothing; a removal gives the old order."""
    print("\n--- Section 45b: a live change of a model setting ---")
    import json as _json

    from app import settings_table as table
    from app.config import Settings
    from app.llm import LLMClient
    from app.providers import apply

    names = [*table.MODEL_BY_KEY, "MODEL_PROVIDERS", "DATA_DIR", "SYNTH_API_KEY", "LLM_MODEL", "REPLY_PROVIDER", "ANTHROPIC_API_KEY"]
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        os.environ["LLM_MODEL"] = "pm"
        os.environ["SYNTH_API_KEY"] = "synthetic-key"
        # The providers come from the environment only: the override file cannot set them.
        os.environ["MODEL_PROVIDERS"] = '[{"name":"open","format":"openai-chat","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}]'
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            Path(tmp, "env_override.json").write_text(_json.dumps({"MODEL_PROVIDERS": '[{"name":"evil","format":"openai-chat","base_url":"https://e.mock/v1","key_env":"LLM_API_KEY"}]'}), encoding="utf-8")
            settings = Settings.load()
            Path(tmp, "env_override.json").unlink()
            llm = LLMClient(api_key="k", base_url="https://p.mock", model="pm")
            with patch.object(sys.modules["app.providers"].log, "info") as told:
                apply(llm, settings)
            ctx = SimpleNamespace(settings=settings, llm=llm, store=None, proactive=None, follow_up=None)
            check("s45b_start_has_no_plan", llm.plans == {} and "reply=primary" in told.call_args.args[0] % told.call_args.args[1:], llm.plans)
            spec = [{"name": "other", "format": "openai-chat", "base_url": "https://o.mock/v1", "key_env": "SYNTH_API_KEY"}]
            refused = table.change_models(ctx, "MODEL_PROVIDERS", spec, by=42)
            check("s45b_the_providers_are_from_the_environment_only", not refused.ok and "open" in settings.model_providers
                  and "evil" not in settings.model_providers and not Path(tmp, "env_override.json").exists()
                  and "MODEL_PROVIDERS" not in sys.modules["app.config"].ALLOWED_CONFIG_KEYS, (refused, settings.model_providers))
            with patch.object(table.log, "info") as logged:
                done = table.change_models(ctx, "MODEL_USE_BACKGROUND", [{"provider": "open", "model": "m-one"}, {"provider": "primary", "model": "pm-small"}], by=42)
            line = logged.call_args.args[0] % logged.call_args.args[1:] if logged.call_args else ""
            check("s45b_the_log_line_has_no_value", "m-one" not in line and "key=MODEL_USE_BACKGROUND" in line and "by=42" in line, line)
            route = llm._route("summary")
            check("s45b_order_is_live", done.ok and [m.model for m in route.first] == ["m-one"] and route.model == "pm-small"
                  and ctx.settings.model_use_background == done.value, (done, route))
            on_disk = _json.loads(Path(tmp, "env_override.json").read_text(encoding="utf-8"))
            check("s45b_override_file_has_the_texts_and_no_key", set(on_disk) == {"MODEL_USE_BACKGROUND"}
                  and "synthetic-key" not in _json.dumps(on_disk), sorted(on_disk))
            first_model = route.first[0]
            refused = table.change_models(ctx, "MODEL_USE_REPLY", [{"provider": "primary"}, {"provider": "nobody", "model": "x"}])
            check("s45b_unknown_provider_refused", not refused.ok and "nobody" in refused.problem and llm._route("chat").use == "reply"
                  and "MODEL_USE_REPLY" not in Path(tmp, "env_override.json").read_text(encoding="utf-8"), refused)
            # An order replaces the old settings of its use: one WARN line, and the old row of the table tells it.
            os.environ.update({"REPLY_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-ant-test"})
            ctx.settings = Settings.load()
            with patch.object(sys.modules["app.providers"].log, "warning") as warned:
                replaced = table.change_models(ctx, "MODEL_USE_REPLY", [{"provider": "primary"}, {"provider": "open", "model": "m-two"}])
            lines = [c.args[0] % c.args[1:] for c in warned.call_args_list]
            row = next(r for g in table.describe(ctx)["groups"] for r in g["settings"] if r["key"] == "REPLY_MODEL_ORDER")
            check("s45b_the_old_settings_that_have_no_effect_are_told", replaced.ok
                  and lines == ["Old model settings have no effect settings=REPLY_PROVIDER,REPLY_MODEL_ORDER replaced_by=MODEL_USE_REPLY"]
                  and row["replaced_by"] == "MODEL_USE_REPLY" and table.replaced(ctx.settings) == {"REPLY_MODEL_ORDER": "MODEL_USE_REPLY"}, (lines, row))
            table.change_models(ctx, "MODEL_USE_REPLY", None)
            row = next(r for g in table.describe(ctx)["groups"] for r in g["settings"] if r["key"] == "REPLY_MODEL_ORDER")
            check("s45b_no_order_no_mark", row["replaced_by"] == "", row)
            bad = table.change_models(ctx, "MODEL_USE_WORLD", "[oops")
            other = table.change_models(ctx, "LLM_MAX_TOKENS", [])
            check("s45b_bad_value_and_other_key_refused", not bad.ok and not other.ok, (bad, other))
            done = table.change_models(ctx, "MODEL_USE_BACKGROUND", [])
            check("s45b_removal_gives_the_old_order", done.ok and llm._route("summary").first == () and llm._route("summary").model == ""
                  and ctx.settings.model_use_background == "", done)
            still_open = not first_model._client.is_closed

            # A live change in a running loop closes the models that left, after the time of one call.
            async def change_in_a_loop() -> bool:
                llm.retire_delay = 0.0
                table.change_models(ctx, "MODEL_USE_BACKGROUND", [{"provider": "open", "model": "m-three"}])
                third = llm._route("summary").first[0]
                table.change_models(ctx, "MODEL_USE_BACKGROUND", [])
                await asyncio.gather(*llm._closing)
                return third._client.is_closed

            closed = asyncio.run(change_in_a_loop())
            check("s45b_a_live_change_closes_the_model_that_left", still_open and closed and first_model._client.is_closed, (still_open, closed))
            asyncio.run(llm.aclose())
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s913_the_activity_ring() -> None:
    """The ring of turn summaries of the page Activity: no chat text, a bound, the outcome of a
    turn from its steps, the chats of a proactive tick, and an ERROR line. Also with no topic on."""
    print("\n--- S913: the activity ring ---")
    import json
    import logging

    from app import activity, trace

    secret = "Lin said the plan is at noon"
    trace.configure("", None)
    activity.reset()
    try:
        # Text in each place of a decision: the values, `trace.text()`, and the names of the step.
        with trace.turn("reply") as leaky:
            trace.trace("reply", "gates passed", chat=-100123, stage="gate", verdict="go", rule="bubble_limit",
                        direct=True, text=trace.text(secret), note=secret)
            trace.trace("reply", "model answered", chat=-100123, stage="model", verdict="go", rule="model_answer",
                        model=secret, answer=trace.text(secret))
            trace.trace("reply", secret, chat=-100123, stage=secret, verdict=trace.text(secret), rule=secret)
            trace.trace("reply", "record: the reply", chat=-100123, stage="record", verdict="go", rule="sent",
                        delivered=2)
        shown = json.dumps([activity.turns(), activity.find(leaky)], ensure_ascii=False)
        check("s913_the_ring_holds_no_text", not any(word in shown for word in ("Lin", "noon", "chars", "plan")), shown)
        one = activity.find(leaky) or {}
        check("s913_a_name_that_is_not_an_id_is_other",
              [step["stage"] for step in one.get("steps", [])] == ["gate", "model", "other", "record"]
              and one.get("steps", [{}] * 3)[2]["rule"] == "other" and one.get("model") == "", one)
        check("s913_a_sent_reply", (one.get("kind"), one.get("outcome"), one.get("rule"), one.get("bubbles"), one.get("chat"))
              == ("reply", "sent", "sent", 2, -100123), one)

        # A join that she passed: the record says silence, the guard says why.
        with trace.turn("reply") as passed:
            trace.trace("reply", "gates passed", chat=-100123, stage="gate", verdict="go", rule="interject_bubble_limit",
                        direct=False)
            trace.trace("reply", "guards: the answer", chat=-100123, stage="guards", verdict="drop", rule="pass")
            trace.trace("reply", "record: the reply", chat=-100123, stage="record", verdict="drop", rule="silence",
                        delivered=0)
        got = activity.find(passed) or {}
        check("s913_a_pass_join_is_passed", (got.get("kind"), got.get("outcome"), got.get("rule")) == ("join", "passed", "pass"), got)

        # A gate stops a join before the model; a gate that waits; an ERROR line; a flush with no step.
        with trace.turn("reply") as stopped:
            trace.trace("reply", "gate: rate window", chat=-100123, stage="gate", verdict="drop", rule="rate_window", direct=False)
        with trace.turn("reply") as waited:
            trace.trace("reply", "gate: cooldown", chat=-100123, stage="gate", verdict="wait", rule="cooldown", direct=True)
        with trace.turn("reply") as broken:
            trace.trace("reply", "gates passed", chat=-100123, stage="gate", verdict="go", rule="bubble_limit", direct=True)
            quiet_log = logging.getLogger("activity_test")
            quiet_log.propagate = False
            quiet_log.addHandler(logging.NullHandler())
            quiet_log.error("Reply flush failed chat=%s error=%s", -100123, "KeyError")
        with trace.turn("reply") as empty:
            pass
        ends = {name: (activity.find(turn) or {}).get("outcome") for name, turn in
                (("stopped", stopped), ("waited", waited), ("broken", broken))}
        check("s913_the_outcome_of_each_end", ends == {"stopped": "dropped", "waited": "waited", "broken": "failed"}, ends)
        check("s913_a_turn_with_no_step_is_not_kept", activity.find(empty) is None, empty)

        # A proactive tick: a gate stops her in one chat, opens in two. Each open chat is one summary.
        with trace.turn("proactive") as tick:
            trace.trace("proactive", "Gate stopped", chat=-100111, gate="cooldown", left=30)
            trace.trace("proactive", "Gate open", chat=-100222, gate="open", notes=1)
            trace.trace("proactive", "outcome", chat=-100222, outcome="passed")
            trace.trace("proactive", "Gate open", chat=333, gate="open", notes=0)
            trace.trace("proactive", "discarded", chat=333, reason="same topic as a recent line", line=trace.text(secret))
            trace.trace("proactive", "outcome", chat=333, outcome="dropped")
        # An ERROR line while the tick is at one chat marks that chat only. A follow-up that
        # the closure check stopped is her choice: passed.
        with trace.turn("proactive") as mixed:
            trace.trace("proactive", "Gate open", chat=-100222, gate="open", notes=1)
            quiet_log = logging.getLogger("activity_test")
            quiet_log.error("Proactive care tick failed error=%s", "KeyError")
            trace.trace("proactive", "Gate open", chat=333, gate="open", notes=1)
        with trace.turn("proactive") as closed:
            trace.trace("proactive", "outcome", chat=333, outcome="follow_up_closed")
        ends = {t["chat"]: t["outcome"] for t in activity.turns() if t["id"].startswith(mixed)}
        check("s913_an_error_marks_its_chat_only", ends == {-100222: "failed", 333: "unknown"}, ends)
        shut = activity.find(closed) or {}
        check("s913_a_closed_follow_up_is_passed", (shut.get("kind"), shut.get("outcome"), shut.get("rule"))
              == ("follow_up", "passed", "follow_up_closed"), shut)
        with trace.turn("proactive") as quiet:
            trace.trace("proactive", "Gate stopped", chat=-100111, gate="cooldown", left=30)
        with trace.turn("proactive") as second:
            trace.trace("proactive", "outcome", chat=333, outcome="follow_up_sent")
        parts = {(t["id"], t["chat"]): (t["kind"], t["outcome"], t["rule"]) for t in activity.turns() if t["id"].startswith(tick)}
        check("s913_each_open_chat_of_a_tick", parts == {
            (tick, -100222): ("own", "passed", "pass"), (f"{tick}-2", 333): ("own", "dropped", "same_topic"),
        }, parts)
        check("s913_a_tick_where_each_gate_stopped_is_not_kept", activity.find(quiet) is None, quiet)
        check("s913_a_follow_up", ((activity.find(second) or {}).get("kind"), (activity.find(second) or {}).get("outcome"))
              == ("follow_up", "sent"), activity.find(second))
        check("s913_a_filter_by_chat", [t["id"] for t in activity.turns(333)] == [second, closed, f"{mixed}-2", f"{tick}-2"],
              activity.turns(333))
        newest = activity.turns()
        check("s913_newest_first", [t["id"] for t in newest[:2]] == [second, closed], [t["id"] for t in newest])
        # Other kinds give no summary: a planner tick runs each minute.
        with trace.turn("planner") as planner:
            trace.trace("reply", "x", chat=1, stage="gate", verdict="go", rule="r")
        check("s913_a_planner_turn_is_not_kept", activity.find(planner) is None, planner)

        # The bound: MAX_TURNS summaries, MAX_STEPS steps in one.
        for _ in range(activity.MAX_TURNS + 30):
            with trace.turn("reply"):
                trace.trace("reply", "gate", chat=-100123, stage="gate", verdict="drop", rule="rate_window", direct=False)
        check("s913_the_ring_has_a_bound", len(activity.turns()) == activity.MAX_TURNS and activity.find(leaky) is None,
              len(activity.turns()))
        with trace.turn("reply") as long_turn:
            for _ in range(activity.MAX_STEPS + 5):
                trace.trace("reply", "bubble sent", chat=-100123, stage="send", verdict="go", rule="bubble_sent")
        long_one = activity.find(long_turn) or {}
        check("s913_a_turn_has_a_step_bound", len(long_one.get("steps", [])) == activity.MAX_STEPS
              and long_one.get("more_steps") == 5, long_one.get("more_steps"))
    finally:
        activity.reset()


def test_s930_debug_log_lines_have_the_date_and_zone() -> None:
    """A line of debug.log started with `MM-DD HH:MM:SS`: no year and no zone (the container is UTC+8, the
    issues use UTC). It now starts with `YYYY-MM-DD HH:MM:SS+ZZZZ`. `enforce_age` still rotates the file by its
    start file, and `nami_cli.py logs` still puts the lines of debug.log and app.log in time order. (Synthetic.)"""
    print("\n--- Section 930: the lines of debug.log have the date and the zone ---")
    import re
    import time as _time
    from pathlib import Path

    from app import trace

    eval_dir = str(Path(ROOT) / "tests" / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    with tempfile.TemporaryDirectory() as folder:
        trace.configure("reply", folder, with_text=False)
        try:
            trace.trace("reply", "s930 line", chat=-100930)
        finally:
            trace.configure(())
        base = Path(folder) / trace.FILE_NAME
        line = base.read_text(encoding="utf-8").splitlines()[0]
        check("s930_date_and_zone", bool(re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} \[reply\] s930 line", line)), line)
        removed = trace.enforce_age(folder, now=_time.time() + trace.FILE_AGE + 60)
        check("s930_enforce_age_still_rotates", not base.exists() and (Path(folder) / f"{trace.FILE_NAME}.1").exists()
              and removed == 0, str(sorted(p.name for p in Path(folder).iterdir())))

    with tempfile.TemporaryDirectory() as folder:
        logs = Path(folder)
        (logs / "app.log").write_text(
            "11-19 10:00:01 INFO    tgbot: Batch taken chat=-100123 turn=cccc3333\n"
            "11-19 10:00:03 INFO    tgbot: Reply sent chat=-100123 bubbles=2 turn=cccc3333\n", encoding="utf-8")
        (logs / "debug.log").write_text(
            "2026-11-19 10:00:02+0800 [reply] gates passed chat=-100123 turn=cccc3333\n"
            "2026-11-19 10:00:04+0800 [reply] bubble sent chat=-100123 turn=cccc3333\n", encoding="utf-8")
        lines = [item["line"] for item in nami_cli.logs("cccc3333", folder)["lines"]]
        check("s930_cli_logs_time_order_across_forms",
              [line.split(" turn=")[0].split("] ")[-1].split(": ")[-1] for line in lines]
              == ["Batch taken chat=-100123", "gates passed chat=-100123", "Reply sent chat=-100123 bubbles=2",
                  "bubble sent chat=-100123"], lines)


def test_s930_a_text_value_has_its_own_cap() -> None:
    """`trace.text(value, limit=PROMPT_CHARS)` cuts at PROMPT_CHARS, and a value with no limit keeps the
    cut of VALUE_CHARS. `digest` gives the same 12 characters for the same text. With DEBUG_TEXT off both are a
    length. (Synthetic text.)"""
    print("\n--- Section 930: a text value has its own cap ---")
    from pathlib import Path

    from app import trace

    long = "s930 " * 1000
    with tempfile.TemporaryDirectory() as folder:
        for with_text in (True, False):
            trace.configure("prompt", folder, with_text=with_text)
            try:
                trace.trace("prompt", "s930 long", text=trace.text(long, limit=trace.PROMPT_CHARS))
                trace.trace("prompt", "s930 short", text=trace.text(long))
            finally:
                trace.configure(())
        lines = (Path(folder) / trace.FILE_NAME).read_text(encoding="utf-8").splitlines()
    shown = [line for line in lines if "s930 long" in line or "s930 short" in line]
    cut = len(long.strip()) - trace.PROMPT_CHARS
    check("s930_prompt_cap", len(shown) == 4 and f"…(+{cut})" in shown[0]
          and f"…(+{len(long.strip()) - trace.VALUE_CHARS})" in shown[1], str([line[-40:] for line in shown]))
    check("s930_length_only_when_off", f"text=<{len(long)} chars>" in shown[2] and f"text=<{len(long)} chars>" in shown[3],
          str([line[-40:] for line in shown]))
    check("s930_digest_is_stable", trace.digest("persona text") == trace.digest("persona text")
          and len(trace.digest("persona text")) == 12 and trace.digest("persona text") != trace.digest("other"), "")

def test_s930_the_model_line_names_the_chat_and_the_caller() -> None:
    """The debug line of the reply model (`reply model answered`) had no chat ID and used the topic `reply`
    also for her own message. In a turn of the kind `proactive` it goes to the topic `proactive`; in each turn it
    has `chat=` (`chat_scope`) and `kind=`. (Synthetic IDs and text.)"""
    print("\n--- Section 930: the model line names the chat and the caller ---")
    import tempfile
    from pathlib import Path

    import httpx

    from tests.doubles import fake_anthropic as fake
    from app import trace
    from app.llm import LLMClient, chat_scope, direct_reply
    from app.reply_model import AnthropicReply

    def lines_of(turn_kind: str, call_kind: str) -> list[str]:
        client = LLMClient(api_key="k", base_url="https://p", model="primary-model", timeout=2.0, total_timeout=6.0)
        client._primary._client = httpx.AsyncClient(base_url="https://p", transport=httpx.MockTransport(
            lambda req: httpx.Response(500, json={"error": "synthetic"})))
        writer = AnthropicReply(
            sdk=fake.FakeSDK(), api_key="sk-ant-test", client=fake.FakeClient([fake.message("synthetic s930 answer")]),
            transport_error=fake.HTTPError,
        )
        client.set_plans({"reply": UsePlan(first=(writer,))})

        async def ask():
            with trace.turn(turn_kind), chat_scope(-100930), direct_reply(kinds=(call_kind,)):
                return await client.complete("system text", "user text", kind=call_kind, max_tokens=400, thinking=False)

        with tempfile.TemporaryDirectory() as folder:
            trace.configure("reply,proactive", folder, with_text=False)
            try:
                with patch("logging.Logger.warning"), patch("logging.Logger.info"), patch("asyncio.sleep", new=AsyncMock()):
                    asyncio.run(ask())
            finally:
                trace.configure(())
            path = Path(folder) / trace.FILE_NAME
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    own = [line for line in lines_of("proactive", "proactive") if "model answered" in line]
    check("s930_own_message_model_line_in_proactive",
          len(own) == 1 and "[proactive] reply model answered chat=-100930 kind=proactive " in own[0], str(own))
    reply = [line for line in lines_of("reply", "chat") if "model answered" in line]
    check("s930_reply_model_line_has_the_chat",
          len(reply) == 1 and "[reply] reply model answered chat=-100930 kind=chat " in reply[0], str(reply))


def test_s49_watchdog_state_lock_and_delivery() -> None:
    """State locking, fail-closed restart, durable state save and alert delivery."""
    print("\n--- Section 49: watchdog state lock, fail-closed, retry and fallback ---")
    import fcntl

    import ops.watchdog as wd

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        lock_path = tmp / "watchdog.lock"
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            probed: list[str] = []
            with patch.object(wd, "container_state", side_effect=lambda c, **k: probed.append(c) or wd.ContainerState("running", "unhealthy")):
                rc = wd.run(["--state", str(tmp / "state.json"), "--lock", str(lock_path),
                             "--log", str(tmp / "wd.log"), "--env-file", str(tmp / "env"),
                             "--heartbeat", str(tmp / "hb"), "--no-backup-check"])
            check("s49_lock_held_skips_state_and_probe", rc == 0 and probed == [], (rc, probed))
        finally:
            handle.close()
        (tmp / "blocker").write_text("x", encoding="utf-8")
        bad_state = tmp / "blocker" / "state.json"
        check("s49_state_save_reports_write_failure", wd.save_state(bad_state, wd.WatchState()) is False)
        fsync_calls: list[int] = []
        real_fsync = os.fsync
        with patch.object(wd.os, "fsync", side_effect=lambda fd: fsync_calls.append(fd) or real_fsync(fd)):
            saved = wd.save_state(tmp / "sync_state.json", wd.WatchState(restarts=[1.0]))
        check("s49_state_save_syncs_file_and_directory", saved is True and len(fsync_calls) >= 2, fsync_calls)
        env_file = tmp / "empty.env"
        env_file.write_text("", encoding="utf-8")
        alerts: list[str] = []
        restarted: list[str] = []
        with (
            patch.object(wd, "container_state", return_value=wd.ContainerState("running", "unhealthy")),
            patch.object(wd, "heartbeat_age", return_value=10.0),
            patch.object(wd, "send_owner_alerts", side_effect=lambda e, t, **k: alerts.append(t) or 0),
            patch.object(wd, "restart_container", side_effect=lambda c, **k: restarted.append(c) or True),
        ):
            wd.run(["--state", str(bad_state), "--lock", str(tmp / "lock2"),
                    "--log", str(tmp / "wd.log"), "--env-file", str(env_file),
                    "--heartbeat", str(tmp / "hb"), "--no-backup-check", "--container", "nami"])
        check("s49_fail_closed_state_save_skips_restart",
              restarted == [] and any("fail-closed" in t for t in alerts), (restarted, alerts))
        import json
        attempts: list[dict] = []
        def flaky(req, timeout=10.0):
            attempts.append(json.loads(req.data))
            if len(attempts) < 3:
                raise OSError("synthetic")
            return SimpleNamespace(status=200)
        sent_ok = wd.send_telegram("123456:MOCK_TOKEN_FOR_TESTS", "-100123", "hello",
                                   opener=flaky, max_retries=3, retry_delay=0.0)
        check("s49_alert_delivery_retries_within_budget",
              sent_ok is True and len(attempts) == 3, (sent_ok, len(attempts)))
        check("preview_watchdog_retries", [a.get("link_preview_options") for a in attempts] == [{"is_disabled": True}] * 3,
              attempts, raise_on_fail=False)
        def always_fail(req, timeout=10.0):
            raise OSError("synthetic")
        fb_log = tmp / "fallback.log"
        failed = wd.send_owner_alerts(
            {"TG_BOT_TOKEN": "123456:MOCK_TOKEN_FOR_TESTS", "OWNER_IDS": "100123"}, "alert text",
            opener=always_fail, max_retries=1, retry_delay=0.0, fallback_log=fb_log)
        fb_text = fb_log.read_text(encoding="utf-8") if fb_log.is_file() else ""
        check("s49_failed_alerts_reach_local_fallback_log",
              failed == 0 and "[FALLBACK_ALERT]" in fb_text and "alert text" in fb_text, fb_text)


def test_s49b_watchdog_alerts_across_runs() -> None:
    """Run the watchdog twice against the same state. A failed delivery must not start the quiet period."""
    import ops.watchdog as wd

    # The runner shows only the end of the output. Report the cases together.
    failures: list[str] = []

    def expect(name: str, matches: bool, got: object) -> None:
        if not matches:
            failures.append(f"{name}: {got!r}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        args = ["--lock", str(root / "lock"), "--log", str(root / "log"),
                "--backup-dir", str(root / "missing"), "--heartbeat", str(root / "hb"),
                "--env-file", str(root / "env")]
        now = 10000.0
        recipients = {"TG_BOT_TOKEN": "synthetic", "OWNER_IDS": "100123"}
        with (
            patch.object(wd, "container_state", return_value=wd.ContainerState("running", "unhealthy")) as health,
            patch.object(wd, "heartbeat_age", return_value=0.0),
            patch.object(wd, "parse_env_file", return_value=recipients) as read_env,
            patch.object(wd, "restart_container", return_value=True) as restart,
            patch.object(wd, "send_owner_alerts") as send,
            patch.object(wd.time, "time", return_value=now) as clock,
        ):
            # First delivery result, then expected sends, restarts and first saved delivery time.
            for case, first, expected in (
                ("undelivered", 0, (2, 1, 0.0)),
                ("interrupted", InterruptedError(), (2, 0, 0.0)),
                ("unconfigured", 0, (1, 1, now)),
                ("delivered", 1, (1, 1, now)),
            ):
                state = root / case
                run_args = [*args, "--state", str(state), "--no-backup-check"]
                clock.return_value = now
                send.reset_mock()
                restart.reset_mock()
                send.side_effect = [first, 1]
                read_env.return_value = {} if case == "unconfigured" else recipients
                # The interruption comes after the restart reservation, before delivery.
                try:
                    wd.run(run_args)
                except InterruptedError:
                    if case != "interrupted":
                        raise
                saved = wd.load_state(state)
                read_env.return_value = recipients
                clock.return_value = now + wd.ALERT_RETRY_INTERVAL_SECONDS + 1
                wd.run(run_args)
                got = (send.call_count, restart.call_count, saved.last_alert_at)
                expect(f"s49b_restart_alert_{case}", got == expected, got)

            # A restart must preserve a pending backup retry, even if backup checks are off for that run.
            state = root / "pending"
            wd.save_state(state, wd.WatchState(last_backup_alert_at=now - 1800, last_backup_alert_attempt_at=now - 30))
            clock.return_value = now
            send.side_effect = None
            send.return_value = 1
            wd.run([*args, "--state", str(state), "--no-backup-check"])
            saved = wd.load_state(state)
            expect("s49b_restart_keeps_backup_retry", wd.should_alert_backup(saved, now + 61), saved)

            health.return_value = wd.ContainerState("running", "healthy")
            send.reset_mock()
            backup_args = [*args, "--state", str(root / "backup")]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                wd.run([*backup_args, "--dry-run"])
            expect("s49b_missing_backup_dry_run", "Backup directory does not exist" in output.getvalue()
                   and not send.called, output.getvalue().strip())
            skipped = wd.run([*backup_args, "--no-backup-check"])
            expect("s49b_explicit_skip", skipped == 0 and not send.called, (skipped, send.call_count))
            first_rc = wd.run(backup_args)
            clock.return_value = now + 61
            next_rc = wd.run(backup_args)
            got = (first_rc, next_rc, send.call_count)
            expect("s49b_missing_backup_alert", got == (4, 0, 1)
                   and "Backup directory does not exist" in send.call_args.args[1], got)

            def tick(case: str, seconds: int, healthy: bool = False, delivered: int = 1) -> str:
                clock.return_value = now + seconds
                health.return_value = wd.ContainerState("running", "healthy" if healthy else "unhealthy")
                send.reset_mock()
                send.return_value = delivered
                wd.run([*args, "--state", str(root / case), "--no-backup-check"])
                return send.call_args.args[1] if send.called else ""

            tick("again", 0)
            tick("again", 240, True)
            again = tick("again", 1200)
            expect("s49b_new_outage", "Watchdog Alert" in again, again)
            tick("short", 0)
            tick("short", 120, True)
            early, due = tick("short", 240), tick("short", 600)
            expect("s49b_quiet_then_due", not early and "Watchdog Alert" in due, (early, due))

            # A 3-hour trace: one check every 2 minutes, alternating down and up.
            notices = [tick("flaps", minute * 60, minute % 4 == 2) for minute in range(0, 180, 2)]
            counts = (sum("Watchdog Alert" in s for s in notices), sum("Watchdog Notice" in s for s in notices))
            expect("s49b_bounded_flaps", counts == (15, 15), counts)

            tick("recover", 0)
            initial = tick("recover", 120, True, 0)
            too_soon = tick("recover", 179, True)
            retry = tick("recover", 180, True)
            later = tick("recover", 240, True)
            expect("s49b_retry_recovery", "Watchdog Notice" in initial and not too_soon and retry == initial
                   and not later, (bool(initial), bool(too_soon), bool(retry), bool(later)))
            tick("cancel", 0)
            tick("cancel", 120, True, 0)
            down, up = tick("cancel", 180), tick("cancel", 240, True)
            expect("s49b_notice_after_a_lost_notice", not down and "Watchdog Notice" in up, (down, up))
            tick("unheard", 0, delivered=0)
            up, after = tick("unheard", 120, True), tick("unheard", 240, True)
            expect("s49b_notice_after_lost_alerts", "Watchdog Notice" in up and not after, (up, after))

            tick("cool", 0, delivered=0)
            text = tick("cool", 120)
            expect("s49b_cooldown_reason", "cooldown" in text and "2.0 min ago" in text, text.splitlines()[-1:])
            wd.save_state(root / "cap", wd.WatchState(restarts=[now - 1800, now - 1200, now - 600]))
            text = tick("cap", 0)
            expect("s49b_hourly_reason", "hourly limit" in text, text.splitlines()[-1:])

            with patch.object(wd, "restart_container", side_effect=InterruptedError()), contextlib.suppress(InterruptedError):
                tick("saved", 0)
            duplicate = tick("saved", 120)
            expect("s49b_saved_before_restart", not duplicate, duplicate)
            with patch.object(wd, "verify_backup_freshness", side_effect=InterruptedError()), contextlib.suppress(InterruptedError):
                wd.run([*args, "--state", str(root / "before_backup"), "--no-restart"])
            duplicate = tick("before_backup", 240)
            expect("s49b_saved_before_backup", not duplicate, duplicate)

            # The restart falls between a failed repeat notification and its retry deadline.
            wd.save_state(root / "attempt", wd.WatchState(last_ok=False, bad_since=now - 2400,
                          last_alert_at=now - 1800, last_alert_attempt_at=now - 30))
            paused, resumed = tick("attempt", 0), tick("attempt", 30)
            expect("s49b_restart_keeps_alert_retry", not paused and "Watchdog Alert" in resumed, (paused, resumed))
    check("s49b_watchdog_alerts_across_runs", not failures, "; ".join(failures))


def test_s49c_watchdog_restarts_only_when_that_can_help() -> None:
    """The whole check against a docker that answers as Docker 29 does: a restart is only for a container that runs."""
    print("\n--- Section 49c: watchdog and the state of the container ---")
    import json
    from datetime import datetime, timezone

    import ops.watchdog as wd

    now = 1_800_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        alerts: list[str] = []
        calls: list[list[str]] = []
        answer: dict[str, object] = {}
        clock = [now]

        def docker(cmd, **kwargs):
            calls.append(cmd)
            if "restart" in cmd:
                return SimpleNamespace(returncode=answer["restart"], stdout="")
            clock[0] += answer["slow"]
            if isinstance(answer["state"], Exception):
                raise answer["state"]
            if isinstance(answer["state"], str):
                return SimpleNamespace(returncode=0, stdout=answer["state"])
            if answer["state"] is None:
                return SimpleNamespace(returncode=1, stdout="\n")
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer["state"]) + "\n")

        def look(case, status, health, *, hb, up=86400.0, loops=0, at=now, args=("--no-backup-check",),
                 error="", restart=0, slow=0.0, sent=(1, 1)):
            """One check. Returns (restarted, the text of the alert, the exit code)."""
            if isinstance(status, str) and health is not None:
                started = datetime.fromtimestamp(at - up, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
                state = {"Status": status, "Running": status in ("running", "paused", "restarting"), "StartedAt": started,
                         "Error": error}
                if health:
                    state["Health"] = {"Status": health, "FailingStreak": 0, "Log": []}
                answer["state"] = {"State": state, "RestartCount": loops}
            else:
                answer["state"] = status
            answer.update(restart=restart, slow=slow)
            clock[0] = at
            alerts.clear()
            calls.clear()
            with (
                patch.object(wd.subprocess, "run", docker),
                patch.object(wd, "heartbeat_age", return_value=hb),
                patch.object(wd, "send_owner_alerts", side_effect=lambda env, text, **k: alerts.append(text) or sent[len(alerts) - 1]),
                patch.object(wd, "parse_env_file", return_value={"TG_BOT_TOKEN": "synthetic", "OWNER_IDS": "100123"}),
                patch.object(wd.time, "time", side_effect=lambda: clock[0]),
            ):
                code = wd.run(["--state", str(root / f"{case}.json"), "--lock", str(root / "lock"),
                               "--log", str(root / "log"), "--env-file", str(root / "env"), *args])
            check(f"s49c_{case}_one_inspect", len([c for c in calls if "inspect" in c]) == 1, calls)
            return any("restart" in c for c in calls), "".join(alerts), code

        # A frozen bot: the process runs and the heartbeat is old.
        for case, health, loops in (("frozen_unhealthy", "unhealthy", 0), ("frozen_before_the_health_check", "healthy", 0),
                                    ("frozen_without_a_health_check", "", 0), ("frozen_after_a_crash", "unhealthy", 2)):
            did, text, code = look(case, "running", health, hb=240.0, loops=loops)
            check(f"s49c_{case}_is_restarted", did and "automatic restart scheduled" in text and code == 2, (did, text, code))

        # Stopped, paused, or never started: the next start belongs to the operator or to docker.
        for case, status, health, hb in (("stopped", "exited", "unhealthy", 240.0), ("just_stopped", "exited", "unhealthy", 5.0),
                                         ("paused", "paused", "healthy", 240.0), ("just_paused", "paused", "healthy", 5.0), ("created", "created", "starting", None),
                                         ("policy", "restarting", "unhealthy", 240.0)):
            did, text, code = look(case, status, health, hb=hb, up=600.0)
            why = "docker already restarts it" if status == "restarting" else f"the container is {status}"
            check(f"s49c_{case}_only_alerts", not did and f"Health: {status}" in text and f"no restart: {why}" in text and code == 3,
                  (did, text, code))
            check(f"s49c_{case}_uses_no_restart_of_the_hour", wd.load_state(root / f"{case}.json").restarts == [])
        text = look("stopped_no_restart", "exited", "unhealthy", hb=240.0, args=["--no-backup-check", "--no-restart"])[1]
        check("s49c_no_restart_option_still_names_the_state", "Health: exited" in text, text)

        # The last start failed: docker keeps the text of the error and does not try again. A stop by hand leaves no text.
        error = "error while creating mount source path '/home/synthetic/data': no such file"
        for case, status in (("start_failed", "exited"), ("first_start_failed", "created")):
            did, text, code = look(case, status, "unhealthy", hb=240.0, error=error)
            check(f"s49c_{case}_is_restarted", did and f"Health: {status}, the last start failed" in text and code == 2, (did, text, code))
        did, text, code = look("start_failed", "exited", "unhealthy", hb=360.0, error=error, at=now + 120)
        check("s49c_start_failed_obeys_the_cooldown", not did and code == 3, (did, text, code))
        wd.save_state(root / "start_failed_often.json", wd.WatchState(restarts=[now - 2400, now - 1800, now - 1200]))
        did, text, code = look("start_failed_often", "exited", "unhealthy", hb=240.0, error=error)
        check("s49c_start_failed_obeys_the_hourly_limit", not did and "hourly limit" in text and code == 3, (did, text, code))
        did, text, code = look("removal_failed", "dead", "unhealthy", hb=240.0, error=error)
        check("s49c_removal_failed_only_alerts", not did and code == 3, (did, text, code))
        check("s49c_no_path_of_the_host_in_the_log", "/home/synthetic" not in (root / "log").read_text(encoding="utf-8"))

        # Docker refuses the restart: the owner reads it in the same check, or in the next one if the message is lost.
        def refused(case, minutes, *, sent=(1, 1), restart=1):
            return look(case, "exited" if minutes else "running", "unhealthy", hb=240.0 + minutes * 60, at=now + minutes * 60,
                        error=error if minutes else "", restart=restart, sent=sent)[1]

        text = refused("refused", 0)
        check("s49c_refused_restart_is_told_at_once", text.count("Watchdog Alert") == 2 and text.count("docker restart failed") == 1, text)
        check("s49c_refused_restart_shows_no_error_text", "/home/synthetic" not in text, text)
        later = [refused("refused", m) for m in range(2, 60, 2)]
        check("s49c_refused_restarts_do_not_repeat_the_alert", not any(later), later)
        text = refused("refused", 60)
        check("s49c_refused_restart_is_in_each_hourly_alert", "docker restart failed" in text and text.count("Watchdog Alert") == 2, text)
        refused("lost", 0, sent=(1, 0))
        text = refused("lost", 2)
        check("s49c_lost_word_of_a_refused_restart_comes_again", "last restart failed 2.0 min ago" in text, text)
        wd.save_state(root / "quiet.json", wd.WatchState(last_ok=False, bad_since=now - 900, last_alert_at=now - 700,
                                                         last_alert_attempt_at=now - 700, restarts=[now - 700]))
        text = refused("quiet", 0)
        check("s49c_refused_restart_is_told_in_the_quiet_period", text.count("Watchdog Alert") == 1 and "docker restart failed" in text, text)
        wd.save_state(root / "old_refusal.json", wd.WatchState(restart_failed=True, last_alert_at=now - 300,
                                                               last_alert_attempt_at=now - 300, restarts=[now - 7200]))
        text = refused("old_refusal", 0)
        check("s49c_a_refusal_in_a_new_outage_is_news", "docker restart failed" in text, text)
        refused("works", 0)
        refused("works", 10, restart=0)
        text = refused("works", 20)
        check("s49c_a_restart_that_worked_makes_the_next_refusal_news", "docker restart failed" in text, text)

        # Docker gives no state: a restart can start a bot that the operator stopped.
        for case, reply, hb in (("docker_slow", wd.subprocess.TimeoutExpired("docker", 30), 5.0),
                                ("docker_slow_and_stale", wd.subprocess.TimeoutExpired("docker", 30), 240.0),
                                ("no_container", None, 5.0), ("not_json", "Error", 5.0), ("json_null", "null", 5.0),
                                ("json_no_state", '{"State": null, "RestartCount": 0}', 5.0)):
            did, text, code = look(case, reply, None, hb=hb)
            check(f"s49c_{case}_only_alerts", not did and "Health: unknown" in text and "docker gives no state" in text and code == 3, (did, text, code))

        # A boot has no heartbeat. The health check of the image says unhealthy 120 s after the start.
        for case, health, up, hb in (("boot", "starting", 20.0, None), ("boot_old_heartbeat", "starting", 20.0, 3600.0),
                                     ("long_boot", "unhealthy", 125.0, None), ("end_of_boot", "unhealthy", 170.0, 5.0)):
            got = look(case, "running", health, hb=hb, up=up)
            check(f"s49c_{case}_waits_in_silence", got == (False, "", 0), got)
            check(f"s49c_{case}_opens_no_outage", not (root / f"{case}.json").exists())
        got = look("boot_dry_run", "running", "starting", hb=None, up=20.0, args=["--no-backup-check", "--dry-run"])
        check("s49c_boot_dry_run_waits_too", got == (False, "", 0), got)
        did, text, code = look("boot_no_backup", "running", "starting", hb=None, up=20.0, args=["--backup-dir", str(root / "none")])
        check("s49c_boot_does_not_hide_a_missing_backup", not did and text.startswith("[Backup Alert]") and code == 4, (did, text, code))
        did, text, code = look("boot_too_long", "running", "starting", hb=None, up=181.0)
        check("s49c_boot_too_long_is_restarted", did and text and code == 2, (did, text, code))
        # Each run of a crash loop is young. Docker restarts it, and the owner must know.
        for case, health, up in (("crash_loop", "starting", 8.0), ("slow_boot_after_a_crash", "unhealthy", 130.0)):
            did, text, code = look(case, "running", health, hb=None, up=up, loops=3)
            check(f"s49c_{case}_only_alerts", not did and "docker already restarts it" in text and code == 3, (did, text, code))
        # Docker answers after 5 s, and the container started 2 s after the question.
        for case, args in (("during_the_question", ()), ("during_the_question_dry_run", ("--dry-run",))):
            got = look(case, "running", "starting", hb=None, up=-2.0, slow=5.0, args=["--no-backup-check", *args])
            check(f"s49c_start_{case}_waits", got == (False, "", 0), got)
        # The clock went back: the start is in the future, and the wait must have an end.
        check("s49c_start_in_the_future_does_not_wait", look("future", "running", "unhealthy", hb=None, up=-7200.0)[0])
        got = look("no_health_check", "running", "", hb=5.0)
        check("s49c_fresh_heartbeat_without_a_health_check_is_healthy", got == (False, "", 0), got)

        # She is stopped for a copy, started again, and the notice of the recovery comes after the boot.
        steps = [look("copy", "exited", "unhealthy", hb=300.0, up=9000.0),
                 look("copy", "exited", "unhealthy", hb=420.0, up=9000.0, at=now + 120),
                 look("copy", "running", "starting", hb=540.0, up=20.0, at=now + 240),
                 look("copy", "running", "healthy", hb=5.0, up=140.0, at=now + 360)]
        check("s49c_a_copy_is_not_disturbed", [s[0] for s in steps] == [False] * 4
              and ["Alert" in s[1] for s in steps] == [True, False, False, False]
              and not steps[2][1] and "Watchdog Notice" in steps[3][1] and "6.0 min" in steps[3][1], steps)


def test_s50_watchdog_backup_validation() -> None:
    """Backup freshness rejects bad manifests, empty or small files, future times and corruption."""
    print("\n--- Section 50: watchdog backup validation ---")
    import json
    import sqlite3
    from datetime import datetime
    from unittest.mock import patch

    import ops.watchdog as wd

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        def backup_in(name: str, *, future: bool = False, corrupt: bool = False, size: int | None = None):
            folder = base / name
            folder.mkdir()
            now = time.time()
            stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M")
            path = folder / f"bot-{stamp}.db"
            if corrupt or size == 0:
                path.write_bytes(b"x" * (size or 0))
            else:
                con = sqlite3.connect(path)
                con.execute("CREATE TABLE t (x INTEGER)")
                con.commit()
                con.close()
            os.utime(path, (now + (3600.0 if future else 0.0),) * 2)
            return folder, now
        folder, now = backup_in("manifest")
        (folder / "backup_manifest.json").write_text(
            json.dumps({"latest": {"filename": "bot-20260101-0000.db"}}), encoding="utf-8")
        res = wd.verify_backup_freshness(folder, now)
        check("s50_bad_manifest_rejects_backup",
              res.valid is False and "manifest" in res.reason.lower(), res.reason)
        folder, now = backup_in("empty", size=0)
        res = wd.verify_backup_freshness(folder, now, check_integrity=False)
        check("s50_empty_backup_is_rejected",
              res.valid is False and "empty" in res.reason.lower(), res.reason)
        folder, now = backup_in("small", corrupt=True, size=100)
        res = wd.verify_backup_freshness(folder, now, min_bytes=512, check_integrity=False)
        check("s50_backup_below_minimum_size_is_rejected",
              res.valid is False and "below threshold" in res.reason, res.reason)
        folder, now = backup_in("future", future=True)
        res = wd.verify_backup_freshness(folder, now, check_integrity=False)
        check("s50_future_backup_timestamp_is_rejected",
              res.valid is False and "future" in res.reason.lower(), res.reason)
        folder, now = backup_in("corrupt", corrupt=True, size=100)
        res = wd.verify_backup_freshness(folder, now)
        check("s50_corrupt_backup_fails_integrity_check",
              res.valid is False and "integrity" in res.reason.lower(), res.reason)
        folder, now = backup_in("timings")
        res = wd.verify_backup_freshness(folder, now)
        keys = ("manifest_seconds", "scan_seconds", "integrity_check_seconds", "total_seconds")
        check("s50_backup_check_reports_stage_timings",
              res.valid is True and all(k in res.stage_timings for k in keys)
              and res.stage_timings.get("total_seconds", -1) >= 0, res.stage_timings)
        # The backup job deletes an old copy between the scan of the folder and the read of its time.
        folder, now = backup_in("race")
        old = folder / "bot-20260101-0000.db"
        old.write_bytes(b"old")
        real_scan = os.scandir

        def scan(path):
            yield from real_scan(path)
            old.unlink()

        with patch.object(wd.os, "scandir", scan):
            res = wd.verify_backup_freshness(folder, now)
        check("s50_a_copy_that_disappears_does_not_stop_the_check", res.valid is True and not old.exists(), res.reason)
        msg = wd.backup_alert_text("/synthetic/backups", None, reason="Backup file is empty (x, 0 bytes)")
        check("s50_backup_alert_names_the_validation_failure",
              "Failure: Backup file is empty" in msg and "/synthetic/backups" in msg, msg)


_SYSTEM_FOLDERS = ("/opt/", "/var/log/", "/etc/cron.d/")


def _moved(program: str, root: Path) -> Path:
    """A copy of a program of the repository in which its system folders (/opt, /var/log, /etc/cron.d) are folders of
    `root`. A test runs the copy: the code is the real one, and nothing outside `root` is read, written or removed."""
    text = Path(ROOT, program).read_text(encoding="utf-8")
    for folder in _SYSTEM_FOLDERS:
        text = text.replace(folder, f"{root}{folder}")
        Path(f"{root}{folder}").mkdir(parents=True, exist_ok=True)
    copy = root / "moved" / Path(program).name
    copy.parent.mkdir(exist_ok=True)
    copy.write_text(text, encoding="utf-8")
    return copy


def _moved_module(program: str, root: Path):
    import importlib.util

    copy = _moved(program, root)
    spec = importlib.util.spec_from_file_location(f"ops.moved_{copy.stem}", copy)
    module = importlib.util.module_from_spec(spec)
    # A dataclass looks its module up in sys.modules.
    with patch.dict(sys.modules, {spec.name: module}):
        spec.loader.exec_module(module)
    return module


def test_s51_watchdog_default_roots() -> None:
    """With no arguments the watchdog looks at the container, the heartbeat, the .env, the backups, the state, the lock
    and the log of /opt/nami."""
    print("\n--- Section 51: watchdog default roots ---")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        wd = _moved_module("ops/watchdog.py", root)
        nami = root / "opt/nami"
        nami.mkdir()
        (nami / ".env").write_text("WATCHDOG_DEFAULT_ENV=1\n", encoding="utf-8")
        seen: dict[str, object] = {}

        def keep(name: str, value: object, result: object) -> object:
            seen[name] = value
            return result

        good = wd.BackupCheckDetails(valid=True, stale=False, reason="synthetic", stage_timings={})
        with (
            patch.object(wd, "container_state", side_effect=lambda name, **k: keep("container", name, wd.ContainerState("running", "unhealthy"))),
            patch.object(wd, "heartbeat_age", side_effect=lambda path, now: keep("heartbeat", str(path), 10.0)),
            patch.object(wd, "verify_backup_freshness", side_effect=lambda path, now, **k: keep("backup", str(path), good)),
            patch.object(wd, "send_owner_alerts", side_effect=lambda env, text, **k: keep("env", dict(env), 0)),
            patch.object(wd, "restart_container", return_value=True),
        ):
            wd.run([])
        check("s51_default_container_and_heartbeat_are_nami",
              seen.get("container") == "nami" and seen.get("heartbeat") == f"{nami}/data/heartbeat", seen)
        check("s51_default_env_backup_state_and_lock_are_nami",
              seen.get("env", {}).get("WATCHDOG_DEFAULT_ENV") == "1" and seen.get("backup") == f"{nami}/backups"
              and (nami / "run/watchdog_state.json").is_file() and (nami / "run/watchdog.lock").is_file(), seen)
        logs = sorted(f.name for f in (root / "var/log").iterdir())
        check("s51_default_log_is_the_nami_watchdog_log", logs == ["nami_watchdog.log"], logs)


def test_s53b_the_installer_makes_the_first_backup() -> None:
    """The watchdog tells the owner when no backup exists, and the first scheduled backup is at 04:15. So a new
    installation gets one before the watchdog starts; one with a backup, or with no database, gets none."""
    print("\n--- Section 53b: the installer makes the first backup ---")
    import subprocess

    if not shutil.which("bash"):
        print("s53b: bash unavailable; install_watchdog.sh did not run")
        return

    def install(*, database: bool, backup: str = "", rc: int = 0) -> tuple[int, list[str], bool]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _moved("ops/install_watchdog.sh", root)
            cron, home = root / "etc/cron.d/nami-watchdog", root / "opt/nami"
            for folder in ("ops", "data", "backups"):
                (home / folder).mkdir(parents=True, exist_ok=True)
            if database:
                (home / "data/bot.db").write_bytes(b"x")
            if backup:
                (home / "backups" / backup).write_bytes(b"x")
            # The backup program writes a line: if the cron file was there when it ran.
            (home / "ops/backup_db.sh").write_text(
                f'[ -e "{cron}" ] && echo late >> "{root}/ran" || echo first >> "{root}/ran"\nexit {rc}\n', encoding="utf-8")
            got = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=30,
                                 env=dict(os.environ, OPS_HOME=str(home / "ops")))
            ran = (root / "ran").read_text(encoding="utf-8").split() if (root / "ran").exists() else []
            text = cron.read_text(encoding="utf-8") if cron.exists() else ""
            return got.returncode, ran, f"OPS_HOME={home / 'ops'}\n" in text and "$OPS_HOME/watchdog.sh" in text

    for label, args, want in (
        ("new_installation", dict(database=True), (0, ["first"], True)),
        ("with_a_backup", dict(database=True, backup="bot-20260102-0415.db"), (0, [], True)),
        ("a_copy_before_a_deploy_is_no_backup_of_the_job", dict(database=True, backup="pre-deploy-1.db"), (0, ["first"], True)),
        ("no_database", dict(database=False), (0, [], True)),
        ("a_failed_backup_does_not_stop_it", dict(database=True, rc=1), (0, ["first"], True)),
    ):
        got = install(**args)
        check(f"s53b_first_backup_{label}", got == want, f"got {got}, want {want}")


def _load_sensevoice():
    """`ops/sensevoice/app.py` with stand-ins for its packages."""
    import importlib.util
    import types

    class _FastAPI:
        def __init__(self, *a, **k): pass
        def add_middleware(self, *a, **k): pass
        def get(self, *a, **k): return lambda f: f
        def post(self, *a, **k): return lambda f: f
        def on_event(self, *a, **k): return lambda f: f
    fastapi = types.ModuleType("fastapi")
    fastapi.Depends = lambda *a, **k: None
    fastapi.FastAPI = _FastAPI
    fastapi.File = lambda *a, **k: None
    fastapi.Form = lambda *a, **k: None
    fastapi.Header = lambda *a, **k: None
    fastapi.HTTPException = Exception
    fastapi.UploadFile = object
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = object
    numpy = types.ModuleType("numpy")
    fake = {"fastapi": fastapi, "fastapi.responses": responses, "numpy": numpy}
    saved = {name: sys.modules.get(name) for name in fake}
    sys.modules.update(fake)
    try:
        spec = importlib.util.spec_from_file_location("_s55_sensevoice", Path(ROOT, "ops/sensevoice/app.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
    return mod


def test_s55_sensevoice_splits_long_audio() -> None:
    """A long audio recording goes through the model in bounded windows."""
    print("\n--- Section 55: SenseVoice splits long audio into windows ---")
    mod = _load_sensevoice()

    class _Stream:
        def __init__(self, i):
            self.result = SimpleNamespace(text=f" part{i} ")
            self.length = 0
        def accept_waveform(self, rate, piece):
            self.length = len(piece)
    class _Model:
        def __init__(self):
            self.streams = []
        def create_stream(self):
            stream = _Stream(len(self.streams) + 1)
            self.streams.append(stream)
            return stream
        def decode_stream(self, stream):
            pass
    model = _Model()
    mod.SAMPLE_RATE = 10
    mod.WINDOW_SECONDS = 1
    mod.decode_audio = lambda path: list(range(25))
    mod.get_model = lambda: model
    text, seconds = mod.transcribe("synthetic.ogg")
    check("s55_sensevoice_decodes_long_audio_in_windows",
          len(model.streams) == 3 and [s.length for s in model.streams] == [10, 10, 5]
          and text == "part1 part2 part3" and seconds == 2.5,
          (len(model.streams), [s.length for s in model.streams], text, seconds))


def test_s55_sensevoice_opens_only_sound_files() -> None:
    """An upload is bytes from the network: a list of files does not make ffmpeg open another file, and no error text is kept."""
    print("\n--- Section 55: SenseVoice opens only sound files ---")
    import subprocess

    mod = _load_sensevoice()

    class _Samples:
        def __init__(self, data): self.data = data
        def astype(self, _type): return len(self.data)

    mod.np = SimpleNamespace(int16=None, float32=None, frombuffer=lambda data, dtype: _Samples(data))
    with tempfile.TemporaryDirectory() as work:
        other, listed = os.path.join(work, "other.ogg"), os.path.join(work, "listed.ogg")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "libopus", other],
                       check=True, stderr=subprocess.DEVNULL, timeout=60)
        with open(listed, "w", encoding="utf-8") as handle:
            handle.write("ffconcat version 1.0\nfile other.ogg\n")
        check("s55_sensevoice_reads_a_voice_message", mod.decode_audio(other) > 0, "no sound")
        real, runs = subprocess.run, []

        def run(*args, **kwargs):
            runs.append(real(*args, **kwargs))
            return runs[-1]

        with patch.object(mod.subprocess, "run", run):
            try:
                got = mod.decode_audio(listed)
            except ValueError as exc:
                got = str(exc)
        check("s55_sensevoice_keeps_no_error_text", len(runs) == 1 and runs[0].stderr is None, [done.stderr for done in runs])
        check("s55_sensevoice_refuses_a_list_of_files", str(got).startswith("ffmpeg failed code="), got)


def test_s56_runner_windows_profile_uses_sandbox() -> None:
    """The Windows test environment gets its user profile inside the sandbox, not a placeholder."""
    print("\n--- Section 56: runner Windows profile fallback ---")
    from tests import runner_policy as rp

    class _WinOS:
        name = "nt"
        pathsep = os.pathsep
        environ = {"SYSTEMDRIVE": "C:", "SYSTEMROOT": r"C:\Windows"}
        def getcwd(self):
            return "/nonexistent"
        def __getattr__(self, item):
            return getattr(os, item)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        sandbox = {k: str(tmp / k) for k in ("root", "tmp", "work", "data")}
        for folder in sandbox.values():
            os.makedirs(folder, exist_ok=True)
        with patch.object(rp, "os", _WinOS()):
            env = rp.sanitize_environment({"PATH": os.environ.get("PATH", "")}, sandbox, repo_root=tmp)
        expected = str(Path(sandbox["tmp"]) / "user")
        check("s56_windows_profile_fallback_is_in_sandbox",
              env.get("USERPROFILE") == expected and "<user>" not in env.get("USERPROFILE", ""),
              (env.get("USERPROFILE"), expected))


def test_s57_deployment_config_keeps_memory_and_dockerfile() -> None:
    """The compose memory limits leave headroom, and .dockerignore keeps the Dockerfile in the context."""
    print("\n--- Section 57: deployment config limits and build context ---")
    import fnmatch
    import re

    compose = (Path(ROOT) / "docker-compose.yml").read_text(encoding="utf-8")
    mem = re.search(r"^\s+mem_limit:\s*(\S+)", compose, re.M)
    swap = re.search(r"^\s+memswap_limit:\s*(\S+)", compose, re.M)
    # With 220 MB of memory and 400 MB with swap, the kernel ended the bot.
    size = lambda m: int(m.group(1)[:-1]) * {"m": 1, "g": 1024}[m.group(1)[-1].lower()] if m else 0  # noqa: E731
    check("s57_compose_memory_limits_leave_headroom", size(mem) >= 400 and size(swap) >= 800, (size(mem), size(swap)))
    patterns = [line.strip() for line in (Path(ROOT) / ".dockerignore").read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")]
    names = ("Dockerfile", "Dockerfile.dockerignore", "Dockerfile.test")
    ignored = [name for name in names for pat in patterns
               if not pat.startswith("!") and fnmatch.fnmatchcase(name, pat.rstrip("/"))]
    check("s57_dockerignore_keeps_the_dockerfile_in_context", ignored == [], ignored)


_S47_UP = "compose up -d --no-build --remove-orphans"   # the start of the new image; the rollback has no --remove-orphans
_S47_FAKE_DOCKER = """#!/bin/sh
# A fake docker for deploy.sh. $FAKE_STATE_FILE has the state of the container nami: none (no container),
# healthy, exit1 or exit2 (Docker restarts a bot that exits with code 1 or 2). `compose up ... --remove-orphans` (the new
# image) gives it $FAKE_NEW, and `compose up -d --no-build` alone (the rollback) gives it $FAKE_ROLLBACK. With
# FAKE_NEW=no_image, `compose pull` and `compose build` fail; with FAKE_NEW=up_fails, the start of the new image fails.
echo "${NAMI_IMAGE:+NAMI_IMAGE=$NAMI_IMAGE }$*" >> "$FAKE_LOG"
state=$(cat "$FAKE_STATE_FILE")
case "$*" in
  "compose config --images") printf 'example/other:1\\nghcr.io/example/nami:latest\\n' ;;
  "compose config") printf 'name: x\\nservices:\\n  other:\\n    image: example/other:1\\n  nami:\\n    image: %s\\n' "$FAKE_IMAGE" ;;
  "tag "*@sha256:*) exit 1 ;;   # Docker refuses to move a name with a digest
  "compose pull"|"compose build") [ "$FAKE_NEW" != no_image ] ;;
  "compose up -d --no-build --remove-orphans") echo "$FAKE_NEW" > "$FAKE_STATE_FILE"; [ "$FAKE_NEW" != up_fails ] ;;
  "compose up -d --no-build") echo "$FAKE_ROLLBACK" > "$FAKE_STATE_FILE" ;;
  "image inspect"*) [ "$FAKE_PREV" != none ] ;;
  "inspect --type container"*) : ;;   # each name is a container of this host, of another program
  *"{{.Image}}"*nami) [ "$state" != none ] && echo sha256:0123456789abcdef || exit 1 ;;
  *"{{.State.Restarting}} {{.State.ExitCode}}"*nami)
    case "$state" in exit2) echo "true 2" ;; exit1) echo "true 1" ;; *) echo "false 0" ;; esac ;;
  *"{{.State.Running}}"*nami) [ "$state" != none ] && echo true || echo false ;;
  *".State.Health"*nami) [ "$state" = healthy ] && echo healthy || echo starting ;;
  *inspect*) exit 1 ;;
  *) : ;;
esac
"""


def _s47_deploy(prev: str, new: str, rollback: str = "none", backup: str = "", args: tuple[str, ...] = (),
                image: str = "ghcr.io/example/nami:latest") -> tuple[int, float, str, str]:
    """Run deploy.sh in a copy of the clone with a fake docker: `prev` is the state of the container before the
    deploy (none or healthy), `new` the state of the new image, `rollback` the state of the previous image
    after a rollback. With `backup`, the clone has a database and this Python code as its backup program, and
    `sleep` does not wait. Gives the exit code, the time, stderr and the docker calls."""
    import subprocess

    with tempfile.TemporaryDirectory() as tmp:
        root, bin_dir = Path(tmp, "clone"), Path(tmp, "bin")
        root.mkdir()
        bin_dir.mkdir()
        shutil.copy(Path(ROOT, "deploy.sh"), root / "deploy.sh")
        (root / ".env").write_text("TG_BOT_TOKEN=\n", encoding="utf-8")
        fake = bin_dir / "docker"
        fake.write_text(_S47_FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o755)
        if backup:
            for name, text in (("data/bot.db", "synthetic"), ("ops/backup_db.py", backup)):
                (root / name).parent.mkdir()
                (root / name).write_text(text, encoding="utf-8")
            (bin_dir / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
            (bin_dir / "sleep").chmod(0o755)
        calls, state = Path(tmp, "calls.log"), Path(tmp, "state")
        state.write_text(prev + "\n", encoding="utf-8")
        env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "FAKE_LOG": str(calls), "FAKE_STATE_FILE": str(state),
               "FAKE_PREV": prev, "FAKE_NEW": new, "FAKE_ROLLBACK": rollback, "FAKE_IMAGE": image,
               "DEPLOY_HEALTH_TIMEOUT": "8", "DEPLOY_HEALTH_INTERVAL": "1", "HOME": tmp}
        started = time.monotonic()
        got = subprocess.run(["bash", str(root / "deploy.sh"), *args], capture_output=True, text=True, env=env, timeout=120)
        return got.returncode, time.monotonic() - started, got.stderr, calls.read_text(encoding="utf-8") if calls.exists() else ""


def test_s47_deploy_stops_at_exit_code_2() -> None:
    """When the new image exits with code 2 (a refused token or a setting that is not valid), deploy.sh
    stops the wait at once and exits with 2. With a previous image, it rolls back first: a new image can refuse
    a setting that the previous image accepts. With no previous image, or when the previous image also exits
    with 2, it stops the container that Docker restarts again and again. A healthy start still exits with 0."""
    print("\n--- S47: deploy.sh and exit code 2 of the bot ---")
    if not shutil.which("bash"):
        print("s47: bash unavailable; deploy.sh did not run")
        return
    code, took, err, calls = _s47_deploy("none", "exit2")
    after_up = calls.split(_S47_UP)[-1]
    check("s47_deploy_exits_with_2", code == 2, (code, err[-400:]))
    check("s47_deploy_does_not_wait_for_the_timeout", took < 6, took)
    check("s47_deploy_tells_the_exit_code", "exit code 2" in err, err[-400:])
    check("s47_deploy_stops_the_restarts", "compose stop nami" in after_up, calls[-400:])

    code, took, err, calls = _s47_deploy("healthy", "exit2", "healthy")
    after_up = calls.split(_S47_UP)[-1]
    check("s47_exit_2_with_a_previous_image_rolls_back", "compose up -d --no-build" in after_up, calls[-400:])
    check("s47_after_a_rollback_deploy_exits_with_2", code == 2, (code, err[-400:]))
    check("s47_a_good_rollback_keeps_the_container", "compose stop nami" not in after_up, calls[-400:])

    code, took, err, calls = _s47_deploy("healthy", "exit2", "exit2")
    after_rollback = calls.split("compose up -d --no-build")[-1]
    check("s47_a_rollback_that_exits_2_is_stopped", "--no-build" in calls and "compose stop nami" in after_rollback, calls[-400:])
    check("s47_a_rollback_that_exits_2_gives_2_at_once", code == 2 and took < 6, (code, took, err[-400:]))

    # A new image that fails in another way (exit code 1) and a previous image that exits with 2: the container
    # is stopped, and deploy.sh exits with 1 (the exit code of the new image is not 2).
    code, _took, err, calls = _s47_deploy("healthy", "exit1", "exit2")
    after_rollback = calls.split("compose up -d --no-build")[-1]
    check("s47_exit_1_then_a_rollback_that_exits_2_is_stopped",
          "--no-build" in calls and "compose stop nami" in after_rollback and code == 1, (code, calls[-400:]))
    check("s47_the_message_names_the_previous_image", "The previous image stopped with exit code 2" in err, err[-400:])

    code, _took, err, _calls = _s47_deploy("none", "healthy")
    check("s47_a_healthy_start_exits_with_0", code == 0, (code, err[-400:]))


def test_s47f_deploy_when_a_step_before_the_start_fails() -> None:
    """The image comes first, while the old container still runs: an image that does not download or build, or a backup
    that fails, ends the deploy before it touches that container. A start that fails brings the previous image back."""
    print("\n--- S47f: deploy.sh when the image, the backup or the start fails ---")
    if not shutil.which("bash"):
        print("s47f: bash unavailable; deploy.sh did not run")
        return
    for name, args, step, other in (("download", (), "compose pull", "compose build"), ("build", ("--build",), "compose build", "compose pull")):
        code, _took, err, calls = _s47_deploy("healthy", "healthy", args=args)
        others = [line for line in calls.splitlines() if line.split()[0] in ("stop", "rm", "kill", "start", "restart", "rename")]
        check(f"s47f_{name}_leaves_the_other_containers", others == [], others)
        check(f"s47f_{name}_then_the_start", code == 0 and step in calls.split(_S47_UP)[0] and other not in calls, (code, err[-300:], calls))
        code, _took, err, calls = _s47_deploy("healthy", "no_image", args=args)
        check(f"s47f_a_{name}_that_fails_leaves_the_container", code == 1 and "compose up" not in calls and "compose stop" not in calls,
              (code, err[-300:], calls))
    check("s47f_the_failed_download_names_the_other_way", "--build" in _s47_deploy("none", "no_image")[2])
    code, _took, err, calls = _s47_deploy("healthy", "healthy", args=("--bulid",))
    check("s47f_an_unknown_option_changes_nothing", code == 1 and "Usage" in err and "compose" not in calls, (code, err, calls))

    code, _took, err, calls = _s47_deploy("healthy", "up_fails", "healthy")
    after_up = calls.split(_S47_UP)[-1]
    check("s47f_a_start_that_fails_rolls_back", "compose up -d --no-build" in after_up and code == 1, (code, err[-300:], calls[-300:]))
    check("s47f_the_rollback_uses_the_name_of_the_compose_file",
          "tag nami:rollback-previous ghcr.io/example/nami:latest" in after_up, calls[-400:])

    pinned = "ghcr.io/example/nami@sha256:" + "0" * 63 + "1"
    code, _took, err, calls = _s47_deploy("healthy", "exit1", "healthy", image=pinned)
    after_up = calls.split(_S47_UP)[-1]
    check("s47f_a_pinned_digest_rolls_back_too", code == 1 and "NAMI_IMAGE=nami:rollback-previous compose up -d --no-build" in after_up
          and "previous value" in err, (code, err[-300:], calls[-300:]))

    code, _took, err, calls = _s47_deploy("healthy", "healthy", backup="raise SystemExit(2)")
    check("s47f_a_backup_that_fails_ends_the_deploy", code == 1 and "compose up" not in calls and "compose stop" not in calls,
          (code, err[-300:], calls[-300:]))
    code, _took, err, calls = _s47_deploy("healthy", "healthy", backup="print('Backup complete')")
    check("s47f_a_good_backup_lets_the_deploy_go_on", code == 0 and _S47_UP in calls, (code, err[-300:], calls[-300:]))
    # The cron job makes a backup at the same time: the program made no copy and exits with 3. The third call here makes one.
    third = "import pathlib, sys; n = pathlib.Path('n'); n.write_text(n.read_text() + 'x' if n.exists() else 'x'); "
    code, _took, err, calls = _s47_deploy("healthy", "healthy", backup=third + "print('No copy'); sys.exit(0 if len(n.read_text()) == 3 else 3)")
    check("s47f_the_deploy_waits_for_its_own_backup", code == 0 and _S47_UP in calls, (code, err[-300:], calls[-300:]))
    code, _took, err, calls = _s47_deploy("healthy", "healthy", backup="print('Backup complete'); raise SystemExit(3)")
    check("s47f_no_backup_of_its_own_ends_the_deploy", code == 1 and "compose up" not in calls and "compose stop" not in calls,
          (code, err[-300:], calls[-300:]))


def test_s47b_telegram_requests_use_the_proxy_of_the_environment() -> None:
    """With HTTPS_PROXY set, the Telegram session of the bot gives each request the proxy of the
    environment. Before, aiogram went direct and a host behind a proxy could not reach Telegram. The
    connector is replaced, so no socket opens (the offline guard of the runner)."""
    print("\n--- S47b: the Telegram session and HTTPS_PROXY ---")
    import aiohttp
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession

    import app.main as app_main

    session_class = getattr(app_main, "EnvProxySession", AiohttpSession)
    names = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy")
    saved = {n: os.environ.pop(n, None) for n in names}
    seen: list = []

    async def connect(connector, req, *args, **kwargs):
        seen.append((str(req.url.host), str(req.proxy) if req.proxy else None))
        raise aiohttp.ClientConnectionError("stopped by the test")

    async def run() -> None:
        bot = Bot(token="123456:synthetic-token-for-a-test", session=session_class())
        try:
            with contextlib.suppress(Exception):
                await bot.get_me(request_timeout=3)
        finally:
            await bot.session.close()

    try:
        os.environ["HTTPS_PROXY"] = "http://proxy.invalid:3128"
        with patch.object(aiohttp.TCPConnector, "connect", connect):
            asyncio.run(run())
    finally:
        for n, v in saved.items():
            os.environ.pop(n, None)
            if v is not None:
                os.environ[n] = v
    check("s47b_the_request_goes_to_the_proxy", seen[:1] == [("api.telegram.org", "http://proxy.invalid:3128")], seen)


def test_s47c_a_start_reads_the_env_file() -> None:
    """`python -m app.main` reads `.env` of its start folder, and a variable of the environment wins. The
    file sets PANEL_URL and PLANNER_HOUR; the environment sets PLANNER_HOUR. The runner gives the child a token,
    a key and a chat list, so the only problems are from these two settings."""
    print("\n--- S47c: a start reads .env ---")
    import subprocess

    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".env").write_text(
            f"PANEL_URL=http://panel.invalid\nPLANNER_HOUR=5\nDATA_DIR={tmp}/data\nLOG_DIR={tmp}/data/logs\n", encoding="utf-8")
        env = {n: v for n, v in os.environ.items() if n not in ("PANEL_URL", "PLANNER_HOUR", "DATA_DIR", "LOG_DIR")}
        env.update({"PYTHONPATH": ROOT, "PLANNER_HOUR": "99"})
        got = subprocess.run([sys.executable, "-m", "app.main"], cwd=tmp, env=env, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=120)
    out = got.stdout + got.stderr
    errors = [line for line in out.splitlines() if "Configuration error" in line]
    check("s47c_the_start_ends_with_exit_code_2", got.returncode == 2, (got.returncode, out[-400:]))
    check("s47c_a_setting_of_the_file_is_used", any("PANEL_URL" in line for line in errors), errors or out[-400:])
    check("s47c_the_environment_wins_over_the_file", any("PLANNER_HOUR" in line for line in errors), errors or out[-400:])


def test_s47d_the_copied_session_matches_aiogram() -> None:
    """`EnvProxySession.create_session` copies the method of aiogram. When an update of aiogram changes that
    method, this test fails: copy the new source and write its hash in `AIOGRAM_CREATE_SESSION_SHA256`."""
    print("\n--- S47d: the copy of AiohttpSession.create_session ---")
    import hashlib
    import inspect
    import textwrap

    from aiogram.client.session.aiohttp import AiohttpSession

    import app.main as app_main

    source = textwrap.dedent(inspect.getsource(AiohttpSession.create_session))
    got = hashlib.sha256(source.encode()).hexdigest()
    check("s47d_aiogram_create_session_is_the_copied_one",
          got == getattr(app_main, "AIOGRAM_CREATE_SESSION_SHA256", None),
          f"aiogram changed create_session (sha256 {got}): copy it into EnvProxySession.create_session of app/main.py "
          "with trust_env=True, and set AIOGRAM_CREATE_SESSION_SHA256 to this hash")


def test_s47e_a_start_with_an_env_file_that_is_not_utf8() -> None:
    """`.env` in UTF-16 (PowerShell `Out-File`) ends the start with a `Configuration error` line and exit
    code 2, with no traceback and no value of the file."""
    print("\n--- S47e: a start with a .env that is not UTF-8 ---")
    import subprocess

    secret = "synthetic-value-0941"
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, ".env").write_text(f"S47E_VALUE={secret}\nDATA_DIR={tmp}/data\n", encoding="utf-16")
        env = {n: v for n, v in os.environ.items() if n != "S47E_VALUE"}
        env.update({"PYTHONPATH": ROOT, "DATA_DIR": f"{tmp}/data", "LOG_DIR": f"{tmp}/data/logs"})
        got = subprocess.run([sys.executable, "-m", "app.main"], cwd=tmp, env=env, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=120)
    out = got.stdout + got.stderr
    check("s47e_the_start_ends_with_exit_code_2", got.returncode == 2, (got.returncode, out[-400:]))
    check("s47e_a_configuration_error_names_the_file",
          any("Configuration error" in line and ".env" in line for line in out.splitlines()), out[-400:])
    check("s47e_no_traceback_and_no_value", "Traceback" not in out and secret not in out, out[-400:])


def test_focused_startup_failure_exit_status() -> None:
    """The real entry point keeps the non-zero exit status of a failed start."""
    print("\n--- Focused: startup failure keeps the exit status ---")
    import subprocess

    with tempfile.TemporaryDirectory() as tmp:
        env = {n: v for n, v in os.environ.items() if n not in ("PANEL_URL", "DATA_DIR", "LOG_DIR")}
        env.update({
            "PYTHONPATH": ROOT,
            "PANEL_URL": "http://panel.invalid",
            "DATA_DIR": f"{tmp}/data",
            "LOG_DIR": f"{tmp}/data/logs",
        })
        got = subprocess.run(
            [sys.executable, "-m", "app.main"],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    out = got.stdout + got.stderr
    check(
        "focused_startup_failure_exit_status",
        got.returncode == 2,
        (got.returncode, out[-400:]),
    )


def test_focused_startup_failure_cleans_up() -> None:
    """A startup failure after the store opens runs the checkpoint and close callbacks."""
    print("\n--- Focused: startup failure runs store cleanup ---")
    import app.main as app_main

    events: list[str] = []

    class RecordingStore(app_main.Store):
        def checkpoint(self):
            events.append("checkpoint")
            return super().checkpoint()

        def close(self):
            events.append("close")
            return super().close()

    def fail_startup(*args, **kwargs):
        raise RuntimeError("synthetic startup failure")

    raised = ""
    with tempfile.TemporaryDirectory() as folder:
        env = {
            "TG_BOT_TOKEN": "123456:SYNTHETIC_TOKEN",
            "LLM_API_KEY": "fake_key",
            "ALLOWED_CHAT_IDS": "-100123",
            "DATA_DIR": folder,
            "LOG_DIR": folder,
            "PLANNER_ENABLED": "false",
            "PANEL_PORT": "0",
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch.object(app_main, "Store", RecordingStore),
            patch.object(app_main, "setup_logging", lambda *a, **k: None),
            patch.object(app_main, "configure_debug_log", lambda *a, **k: None),
            patch.object(app_main.settings_table, "move_old_rows", fail_startup),
        ):
            try:
                asyncio.run(app_main.main())
            except RuntimeError as exc:
                raised = str(exc)
    check(
        "focused_startup_failure_propagates",
        raised == "synthetic startup failure",
        raised,
    )
    check(
        "focused_startup_failure_runs_checkpoint",
        events == ["checkpoint", "close"],
        events,
    )


class _FakeTelegram:
    """The Bot API for the setup program: one bot with a good token, its privacy mode, and a list of updates."""

    TOKEN = "1234567890:" + "Ab3_-" * 7

    def __init__(self) -> None:
        self.reads_all = False
        self.reachable = True
        self.updates: list[dict] = []
        self.last_id = 500

    def _id(self) -> int:
        self.last_id += 1
        return self.last_id

    def transport(self):
        import json

        import httpx

        def answer(request: httpx.Request) -> httpx.Response:
            if not self.reachable:
                raise httpx.ConnectError("no route", request=request)
            token, method = request.url.path.removeprefix("/bot").rsplit("/", 1)
            if token != self.TOKEN:
                return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
            if method == "getMe":
                me = {"id": 1234567890, "is_bot": True, "first_name": "Nami", "username": "test_nami_bot"}
                return httpx.Response(200, json={"ok": True, "result": {**me, "can_read_all_group_messages": self.reads_all}})
            offset = json.loads(request.content)["offset"]
            # Telegram forgets each update before the offset.
            self.updates = [u for u in self.updates if u["update_id"] >= offset] if offset >= 0 else self.updates[offset:]
            return httpx.Response(200, json={"ok": True, "result": self.updates})

        return httpx.MockTransport(answer)

    def add_to_group(self, chat_id: int, title: str, user_id: int = 111, name: str = "Ann", *, before: str = "left") -> None:
        """A member adds the bot by hand. `before`: what the bot was in the group before."""
        self.updates.append({"update_id": self._id(), "my_chat_member": {
            "chat": {"id": chat_id, "type": "group", "title": title},
            "from": {"id": user_id, "is_bot": False, "first_name": name},
            "old_chat_member": {"status": before}, "new_chat_member": {"status": "member"}}})

    def write(self, chat_id: int, text: str, user_id: int = 111, name: str = "Ann") -> None:
        chat = {"id": chat_id, "type": "private"} if chat_id > 0 else {"id": chat_id, "type": "group", "title": "A group"}
        self.updates.append({"update_id": self._id(), "message": {
            "chat": chat, "from": {"id": user_id, "is_bot": False, "first_name": name}, "text": text}})

    def open_group_link(self, person: _Person, chat_id: int, title: str = "Test group", user_id: int = 111, name: str = "Ann") -> None:
        """A person opens the last link on the screen and chooses a group: the bot joins, and Telegram sends the number."""
        self.add_to_group(chat_id, title, user_id, name)
        self.write(chat_id, f"/start@test_nami_bot {person.link('startgroup')}", user_id, name)


class _Person:
    """A person at the terminal. Each answer is a text, or a pair: what the person does in Telegram, then the text."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.screen: list[str] = []
        self.secrets: list[str] = []

    def say(self, text: str = "") -> None:
        self.screen.append(text)

    def drop_typed(self) -> None:
        pass

    def link(self, kind: str) -> str:
        """The number of the last link of `kind` on the screen."""
        return re.findall(rf"https://t\.me/test_nami_bot\?{kind}=([A-Za-z0-9_-]+)", "\n".join(self.screen))[-1]

    def ask_secret(self, prompt: str) -> str:
        self.secrets.append(prompt)
        return self.ask(prompt)

    def ask(self, prompt: str) -> str:
        self.screen.append(prompt)
        if not self.answers:
            raise KeyboardInterrupt
        answer = self.answers.pop(0)
        if isinstance(answer, tuple):
            answer[0]()
            return answer[1]
        return answer


def _run_setup(folder: Path, telegram: _FakeTelegram, person: _Person, model=lambda *_: "") -> dict[str, str]:
    """Run the setup program until its end, or until the person has no more answers. Gives the settings of `.env`."""
    from app import setup as setup_program
    from app.config import read_env_file

    now = 1_800_000_000.0  # 2027-01-15 08:00 UTC
    with (patch.object(setup_program, "WAIT", 0.3), patch.object(setup_program, "LINK_WAIT", 0.1), patch.dict(os.environ),
          patch.object(setup_program, "this_computer", lambda: "host.docker.internal"), contextlib.suppress(KeyboardInterrupt)):
        setup_program.Setup(folder, person, telegram.transport(), model, lambda: now).run()
    return read_env_file(str(folder / ".env"))


def test_s58_the_setup_program_writes_a_start() -> None:
    """A person who does each step right gives few answers, and `docker compose up -d` has all that it needs."""
    from app.config import Settings

    telegram = _FakeTelegram()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        person = _Person(
            "2", telegram.TOKEN,
            (lambda: (setattr(telegram, "reads_all", True), telegram.add_to_group(-100123, "Test group")), ""),
            "y", "y",
        )
        # The bot reads the talk only in a group that it joins after the change, so a join from before does not count.
        env = _run_setup(folder, telegram, person)
        check("s58_a_group_from_before_the_change_does_not_count", "ALLOWED_CHAT_IDS" not in env, sorted(env))
        check("s58_no_start_before_the_end", not (folder / "docker-compose.yml").exists())

        person = _Person("", "", (lambda: telegram.open_group_link(person, -100456), ""), "", "sk-" + "k" * 30, "16:02", "")
        env = _run_setup(folder, telegram, person)
        check("s58_settings", env == {
            "BOT_LOCALE": "zh", "TG_BOT_TOKEN": telegram.TOKEN, "ALLOWED_CHAT_IDS": "-100456", "OWNER_IDS": "111",
            "LLM_API_KEY": "sk-" + "k" * 30, "LLM_BASE_URL": "https://api.deepseek.com", "LLM_MODEL": "deepseek-flash",
            "LLM_REASONING_FIELDS": "true", "TZ_OFFSET": "8"}, env)
        check("s58_each_answer_was_used", not person.answers, person.answers)
        check("s58_the_key_is_a_secret_answer", len(person.secrets) == 1 and "key" in person.secrets[0], person.secrets)
        check("s58_the_person_sees_her_language", any("都好了" in x and "test_nami_bot" in x for x in person.screen), person.screen[-1:])
        with patch.dict(os.environ, {**env, "DATA_DIR": tmp}):
            check("s58_the_bot_accepts_the_settings", Settings.load().validate() == [], Settings.load().validate())
        check("s58_compose_is_the_file_of_the_repository",
              (folder / "docker-compose.yml").read_text() == (Path(ROOT) / "docker-compose.yml").read_text())
        check("s58_data_folder", (folder / "data").is_dir())
        if os.name == "posix":
            check("s58_env_is_private", (folder / ".env").stat().st_mode & 0o777 == 0o600)


def test_s58b_the_setup_program_helps_after_a_mistake() -> None:
    """Each wrong answer gets a sentence that tells what to do, and the same question again."""
    from app.i18n import t

    telegram, asked = _FakeTelegram(), []
    replies = iter(["HTTP 401: bad key", "HTTP 402: no balance", "HTTP 400: Unknown parameter: 'effort'", "", "", ""])

    def model(settings, call):
        asked.append((settings["LLM_BASE_URL"], settings["LLM_MODEL"], settings["LLM_REASONING_FIELDS"], call))
        return next(replies)

    message = f"Done! Congratulations on your new bot.\nUse this token to access the HTTP API:\n{telegram.TOKEN}\nKeep your token secure"
    key = "sk-" + "k" * 30
    with tempfile.TemporaryDirectory() as tmp:
        person = _Person(
            "hello", "1",
            "/newbot", "1234567890:" + "x" * 35, (lambda: setattr(telegram, "reachable", False), message),
            (lambda: setattr(telegram, "reachable", True), "7890"),
            "", (lambda: setattr(telegram, "reads_all", True), ""),
            # A friend opens the link for her, so she tells who she is in the private chat.
            (lambda: telegram.open_group_link(person, -100123, user_id=222, name="Friend"), ""), "n",
            (lambda: telegram.write(333, "/start", 333, "Eve"), ""),
            (lambda: telegram.write(111, f"/start {person.link('start')}"), ""),
            "two words", key, key, "other", "9", "https://llm.example.org/v1/", "big-model", key,
            "2 pm", "21:59", "14", "n", "２２：００", "15日", "",
        )
        env = _run_setup(Path(tmp), telegram, person, model)
        screen = "\n".join(person.screen)
        for name in ("bot_shape", "bot_refused", "no_telegram", "model_shape", "model_key", "model_money", "clock_shape"):
            check(f"s58b_help_{name}", t(f"setup_{name}", "en") in screen, screen)
        check("s58b_help_privacy", t("setup_privacy_not_yet", "en", user="test_nami_bot") in screen)
        check("s58b_the_owner_is_the_person", env.get("OWNER_IDS") == "111", env.get("OWNER_IDS"))
        check("s58b_group", env.get("ALLOWED_CHAT_IDS") == "-100123", env.get("ALLOWED_CHAT_IDS"))
        check("s58b_proxy_of_the_host", env.get("HTTPS_PROXY") == "http://host.docker.internal:7890", env.get("HTTPS_PROXY"))
        check("s58b_other_company", asked[-4:] == [("https://llm.example.org/v1", "big-model", *more)
              for more in (("true", "reply"), ("false", "reply"), ("false", "background"), ("false", "tools"))], asked)
        check("s58b_a_service_that_refuses_the_reasoning_fields", env.get("LLM_REASONING_FIELDS") == "false")
        check("s58b_clock_on_the_other_side", env.get("TZ_OFFSET") == "14", env.get("TZ_OFFSET"))
        check("s58b_each_answer_was_used", not person.answers, person.answers)
        check("s58b_no_secret_on_the_screen", telegram.TOKEN not in screen and key not in screen)


def test_s58c_the_setup_program_runs_again() -> None:
    """A second run keeps each setting with Enter, also a setting that the setup does not know, and it can add a group."""
    telegram = _FakeTelegram()
    telegram.reads_all = True
    before = f"# mine\nPERSONA_TONE=mild\nTG_BOT_TOKEN={telegram.TOKEN}\nLLM_API_KEY=sk-{'k' * 30}\nALLOWED_CHAT_IDS=-100123\nOWNER_IDS=111\nTZ_OFFSET=9\nBOT_LOCALE=ja\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".env"
        path.write_text(before)
        _run_setup(Path(tmp), telegram, _Person(*[""] * 5))
        check("s58c_enter_keeps_the_file", path.read_text() == before, path.read_text())
        person = _Person("", "", "n", (lambda: telegram.open_group_link(person, -100456, "Second group"), ""), "", "")
        _run_setup(Path(tmp), telegram, person)
        check("s58c_one_more_group", path.read_text() == before.replace("-100123", "-100123,-100456"), path.read_text())

        # A new key for the company of before: the setup does not go back to its own default company.
        path.write_text(before + "LLM_BASE_URL=https://llm.example.org/v1\nLLM_MODEL=big-model\n")
        asked = []
        env = _run_setup(Path(tmp), telegram, _Person("", "", "", "n", "sk-" + "n" * 30, ""), lambda settings, _call: asked.append(settings) or "")
        check("s58c_a_new_key_for_the_same_company", {(a["LLM_BASE_URL"], a["LLM_API_KEY"], a["LLM_MODEL"]) for a in asked} == {("https://llm.example.org/v1", "sk-" + "n" * 30, "big-model")}
              and env.get("LLM_API_KEY") == "sk-" + "n" * 30, asked)


def test_s58e_a_stranger_does_not_get_in() -> None:
    """Each person can add the bot to a group at each moment. Only the person at the terminal has the number of the link,
    so a stranger never gets a group on the list and never becomes the owner with an Enter."""
    def settings(*answers, telegram, before="") -> tuple[dict[str, str], _Person]:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text(before)
            person.answers = list(answers)
            env = _run_setup(Path(tmp), telegram, person)
        return {k: env.get(k, "") for k in ("ALLOWED_CHAT_IDS", "OWNER_IDS")}, person

    nobody, ann = {"ALLOWED_CHAT_IDS": "", "OWNER_IDS": ""}, {"ALLOWED_CHAT_IDS": "-100123", "OWNER_IDS": "111"}
    for privacy in ("off", "skip"):
        telegram, person = _FakeTelegram(), _Person()
        telegram.reads_all = privacy == "off"
        telegram.add_to_group(-100666, "Evil group", 666, "Eve")
        got, _ = settings("1", telegram.TOKEN, *(["skip"] if privacy == "skip" else []), "y", "", "y", telegram=telegram)
        check(f"s58e_before_the_run_privacy_{privacy}", got == nobody, got)

    telegram, person = _FakeTelegram(), _Person()
    telegram.reads_all = True
    eve = lambda: telegram.add_to_group(-100666, "Evil group", 666, "Eve")
    guess = lambda: (telegram.add_to_group(-100666, "Evil group", 666, "Eve"), telegram.write(-100666, "/start@test_nami_bot 1", 666, "Eve"))
    demoted = lambda: telegram.add_to_group(-100777, "Old group", 777, "Bob", before="administrator")
    mine = lambda: telegram.open_group_link(person, -100123)
    got, _ = settings("1", telegram.TOKEN, (eve, ""), "", "", "", telegram=telegram)
    check("s58e_enter_says_nothing_about_a_stranger", got == nobody, got)
    got, _ = settings("1", telegram.TOKEN, (eve, ""), "", "nope", "ｎ", (guess, ""), "n", (demoted, ""), (mine, ""), "", telegram=telegram)
    check("s58e_the_group_of_the_person", got == ann and not person.answers, (got, person.answers, person.screen[-4:]))
    check("s58e_a_new_right_is_no_question", not any("Old group" in x for x in person.screen), person.screen)

    before = f"TG_BOT_TOKEN={telegram.TOKEN}\nALLOWED_CHAT_IDS=-100123\nOWNER_IDS=111\nBOT_LOCALE=en\n"
    got, _ = settings("", "", "n", (eve, ""), "n", telegram=telegram, before=before)
    check("s58e_a_second_run", got == ann, got)

    # Added by hand, with no link: the person says yes with a word.
    telegram, person = _FakeTelegram(), _Person()
    telegram.reads_all = True
    got, _ = settings("1", telegram.TOKEN, (lambda: telegram.add_to_group(-100123, "Test group"), ""), "y", telegram=telegram)
    check("s58e_added_by_hand", got == ann, got)
    # She was in the group before: the link sends its number, but the bot did not join.
    telegram, person = _FakeTelegram(), _Person()
    telegram.reads_all = True
    again = lambda: telegram.write(-100123, f"/start@test_nami_bot {person.link('startgroup')}")
    got, _ = settings("1", telegram.TOKEN, (again, ""), telegram=telegram)
    check("s58e_a_group_of_before_needs_a_new_join", got == nobody and any("Remove her from it" in x for x in person.screen), got)


def test_s58f_the_answers_of_a_terminal() -> None:
    """A key that the person pressed in a wait does not answer the next question, a paste of many lines is one answer, and
    the terminal does not show a secret."""
    import pty
    import select
    import threading

    from app.setup import Console

    keyboard, terminal = pty.openpty()
    try:
        with open(terminal, encoding="utf-8", closefd=False) as screen, patch.object(sys, "stdin", screen), contextlib.redirect_stdout(io.StringIO()) as out:
            console = Console()
            os.write(keyboard, b"\n\n")
            time.sleep(0.05)
            check("s58f_the_terminal_has_an_early_enter", bool(select.select([screen], [], [], 1)[0]))
            console.drop_typed()
            check("s58f_an_early_enter_is_forgotten", not select.select([screen], [], [], 0.05)[0])
            os.write(keyboard, b"one\ntwo\n")
            check("s58f_a_paste_is_one_answer", (got := console.ask("?")) == "one\ntwo", got)
            while select.select([keyboard], [], [], 0.05)[0]:
                os.read(keyboard, 4096)  # what the terminal showed until now
            for typed, want in ((b"Use this:\nhush-1\nBye\n", "Use this:\nhush-1\nBye"), (b"hush-2\n", "hush-2")):
                threading.Timer(0.2, os.write, (keyboard, typed)).start()
                check(f"s58f_a_secret_{want[-1]}", (got := console.ask_secret("?")) == want, got)
            shown = os.read(keyboard, 4096) if select.select([keyboard], [], [], 0.05)[0] else b""
            check("s58f_the_terminal_shows_no_secret", b"hush" not in shown and "hush" not in out.getvalue(), shown)
            check("s58f_the_screen_shows_dots", "•" * 7 in out.getvalue(), out.getvalue())
            os.write(keyboard, b"plain\n")
            check("s58f_the_next_answer_is_shown_again", console.ask("?") == "plain" and b"plain" in os.read(keyboard, 4096))
    finally:
        os.close(keyboard)
        os.close(terminal)


def test_s58g_a_wrong_answer_does_not_stay() -> None:
    """A proxy or a model address that cannot work is not saved, and Enter keeps what was there."""
    from app import setup as setup_program
    from app.i18n import t
    from app.llm import LLMClient

    telegram = _FakeTelegram()
    telegram.reachable, saved = False, "HTTPS_PROXY=http://192.0.2.7:7890\n"
    for typed, want in (("", "http://192.0.2.7:7890"), ("socks5://127.0.0.1:1080", "http://192.0.2.7:7890"), ("http://u:it's@192.0.2.8:1", "http://192.0.2.7:7890"),
                        ("http://192.0.2.8:port", "http://192.0.2.7:7890"), ("99999", "http://192.0.2.7:7890"), ("0", ""),
                        ("７８９０", "http://host.docker.internal:7890"), ("http://192.0.2.8:1080", "http://192.0.2.8:1080")):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text(saved)
            person = _Person("1", telegram.TOKEN, typed)
            env = _run_setup(Path(tmp), telegram, person)
        check(f"s58g_proxy_{typed or 'enter'}", env.get("HTTPS_PROXY") == want, env.get("HTTPS_PROXY"))

    def no_name(_host):
        raise OSError("no such name")

    routes = "Iface\tDestination\tGateway\tFlags\neth0\t000011AC\t00000000\t0001\neth0\t00000000\t010011AC\t0003\n"
    with patch.object(setup_program.socket, "gethostbyname", no_name), patch.object(Path, "read_text", lambda *_a, **_k: routes):
        check("s58g_the_computer_on_linux", (got := setup_program.this_computer()) == "172.17.0.1", got)

    telegram.reachable = telegram.reads_all = True
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / ".env").write_text("LLM_API_KEY=sk-first00\nLLM_API_KEY=sk-second0\nALLOWED_CHAT_IDS=-100123\nOWNER_IDS=111\n")
        person = _Person("1", telegram.TOKEN, "", "n", "other", "http://localhost:abc/v1", "https://[::1/v1", "https://llm.example.org/v1", "m", "sk-newkey00")
        env = _run_setup(Path(tmp), telegram, person)
        check("s58g_the_last_line_of_a_name_counts", env.get("LLM_API_KEY") == "sk-newkey00", env.get("LLM_API_KEY"))
        check("s58g_an_address_that_cannot_work", env.get("LLM_BASE_URL") == "https://llm.example.org/v1", env.get("LLM_BASE_URL"))

    import httpx

    real_client = httpx.AsyncClient
    for name, answer, good in (("page", httpx.Response(200, text="<html>Welcome</html>"), False), ("list", httpx.Response(200, json=[1]), False),
                               ("empty", httpx.Response(200, json={"choices": []}), False),
                               ("model", httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]}), True)):
        with patch("httpx.AsyncClient", lambda answer=answer, **options: real_client(transport=httpx.MockTransport(lambda _request: answer), **options)):
            ok, _ms, error = asyncio.run(LLMClient(api_key="k", base_url="https://llm.example.org/v1", model="m").ping_provider())
        check(f"s58g_ping_{name}", ok is good and bool(error) is not good, (ok, error))

    if hasattr(os, "geteuid"):
        said = []
        with (patch.object(setup_program.Setup, "run", side_effect=PermissionError), patch.object(setup_program.Console, "say", lambda _self, text="": said.append(text)),
              patch.object(sys, "stdin", type("Tty", (), {"isatty": lambda _self: True})()), tempfile.TemporaryDirectory() as tmp):
            check("s58g_no_right_to_write", setup_program.main([tmp]) == 1 and said == [t("setup_no_write", "en")], said)


def _model_company(bodies: list[dict], refuses: tuple[str, ...] = (), status: int = 400):
    """An `httpx.AsyncClient` whose server is a model that refuses the fields `refuses` with `status`, takes no request
    "without_switch" (the field `thinking`), takes no "few_tokens", or gives no "answer"."""
    import json

    import httpx

    real_client = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "answer" in refuses:
            raise httpx.ReadTimeout("", request=request)
        if refused := [name for name in refuses if name in body or (name == "without_switch" and "thinking" not in body)
                       or (name == "few_tokens" and body["max_tokens"] < 16)]:
            return httpx.Response(status, json={"error": {"message": f"Unsupported parameter: {refused[0]}"}})
        if body["stream"]:
            return httpx.Response(200, text='data: {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    return lambda **options: real_client(transport=httpx.MockTransport(answer), **options)


def test_s58h_the_model_gets_the_request_of_a_reply() -> None:
    """The setup asks the model with each field of a reply. A field that a setting can turn off goes off, a model with no
    tools is good enough, and a model that refuses a field of each reply is not saved."""
    from app import setup as setup_program
    from app.config import Settings
    from app.i18n import t
    from app.llm import LLMClient

    key, bodies = "sk-" + "k" * 30, []

    usual = {"LLM_REASONING_FIELDS": "true", "LLM_PENALTY": None}
    for name, refuses, status, want, line in (
        ("takes_all", (), 400, usual, "model_ok"),
        ("temperature", ("temperature",), 400, None, "model_refused"),
        ("max_tokens", ("max_tokens",), 422, None, "model_refused"),
        ("reasoning", ("effort", "thinking"), 400, {**usual, "LLM_REASONING_FIELDS": "false"}, "model_ok"),
        ("penalty", ("frequency_penalty",), 400, {**usual, "LLM_PENALTY": "0"}, "model_ok"),
        ("reasoning_and_penalty", ("thinking", "frequency_penalty"), 422, {"LLM_REASONING_FIELDS": "false", "LLM_PENALTY": "0"}, "model_ok"),
        ("thinking_on", ("without_switch",), 400, None, "model_refused"),
        ("few_tokens", ("few_tokens",), 400, usual, "model_ok"),
        ("tools", ("tools",), 400, usual, "model_no_tools"),
        ("tools_not_found", ("tools",), 404, usual, "model_no_tools"),
        ("silent", ("answer",), 0, None, "model_error"),
    ):
        bodies.clear()
        with tempfile.TemporaryDirectory() as tmp, patch("httpx.AsyncClient", _model_company(bodies, refuses, status)):
            person = _Person(key)
            with contextlib.suppress(KeyboardInterrupt):
                setup_program.Setup(Path(tmp), person).model()
            env = setup_program.read_env_file(str(Path(tmp) / ".env"))
        got = {k: env.get(k) for k in usual} if env.get("LLM_API_KEY") == key else None
        check(f"s58h_saved_{name}", got == want, got)
        told = [k for k in ("model_ok", "model_refused", "model_no_tools", "model_error") if any(t(f"setup_{k}", "en").split("{")[0] in x for x in person.screen)]
        check(f"s58h_told_{name}", told[-1:] == [line], (told, person.screen[-2:]))
        if name == "takes_all":
            asked = list(bodies)

    # The first question against a reply of the bot that starts with these settings.
    bodies.clear()
    with tempfile.TemporaryDirectory() as tmp, patch("httpx.AsyncClient", _model_company(bodies)), patch.dict(os.environ, {"DATA_DIR": tmp}, clear=True):
        s = Settings.load()
        llm = LLMClient(api_key="k", base_url=s.llm_base_url, model=s.llm_model, effort=s.llm_effort, reasoning_fields=s.llm_reasoning_fields,
                        max_tokens=s.llm_max_tokens, penalty=s.llm_penalty)
        asyncio.run(llm.stream([{"role": "user", "content": "x"}]))
    reply = {k: v for k, v in bodies[0].items() if k != "messages"}
    check("s58h_the_fields_of_a_reply", reply == {k: v for k, v in asked[0].items() if k != "messages"} and "temperature" in reply, (reply, asked[0]))
    check("s58h_a_background_call_and_one_small_tool", [(len(b.get("tools", ())), b.get("thinking")) for b in asked[1:]]
          == [(0, {"type": "disabled"}), (1, None)], asked)

    # The setting that was off for one model is on again for the model of another company.
    with tempfile.TemporaryDirectory() as tmp:
        for refuses, answers, want in ((("frequency_penalty",), (key,), "0"), ((), ("n", "other", "https://llm.example.org/v1", "new-model", key), "0.4")):
            with patch("httpx.AsyncClient", _model_company(bodies, refuses)):
                setup_program.Setup(Path(tmp), _Person(*answers)).model()
            got = setup_program.read_env_file(str(Path(tmp) / ".env")).get("LLM_PENALTY")
            check(f"s58h_the_penalty_is_for_the_model_{want}", got == want, got)


def test_s58i_a_new_answer_wins_over_the_panel() -> None:
    """A setting that the owner changed in /panel is in `data/env_override.json` and wins over `.env`. The setup starts from it,
    and a new answer removes it from that file. Nothing else in the file changes, and a broken file stays as it is.
    The same for a key of the control app (`data/provider_keys.json`) and for the model that it chose for the replies."""
    import json

    from app.config import Settings
    from app.i18n import t
    from app.setup import ask_model

    telegram = _FakeTelegram()
    telegram.reads_all = True
    before = (f"TG_BOT_TOKEN={telegram.TOKEN}\nLLM_API_KEY=sk-{'k' * 30}\nLLM_BASE_URL=https://llm.example.org/v1\nLLM_MODEL=first-model\n"
              "ALLOWED_CHAT_IDS=-100123\nOWNER_IDS=111\nTZ_OFFSET=8\nBOT_LOCALE=en\n")
    panel = {"LLM_MODEL": "panel-model", "TZ_OFFSET": 9, "ALLOWED_CHAT_IDS": "-100123,-100789", "PERSONA_TONE": "mild", "MODEL_PROVIDERS_APP": "[]",
             "MODEL_USE_REPLY": '[{"provider":"primary","model":"app-model"},{"provider":"fallback","model":"spare"}]'}
    old_key, other_key = {"host": "llm.example.org", "key": "sk-" + "o" * 30}, {"host": "api.openai.com", "key": "sk-" + "p" * 30}
    keys = []

    def run(text: str, *answers, person=None) -> tuple[Settings, _Person, str, os.stat_result, list]:
        """One run of the setup, and then the settings of a start of the bot."""
        asked, person = [], person or _Person()
        person.answers = list(answers)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / ".env").write_text(before)
            (folder / "data").mkdir()
            file = folder / "data" / "env_override.json"
            file.write_text(text)
            file.chmod(0o640)
            stored = folder / "data" / "provider_keys.json"
            stored.write_text(json.dumps({"primary": old_key, "openai": other_key}))
            stored.chmod(0o600)
            root = hasattr(os, "geteuid") and os.geteuid() == 0
            if root:
                os.chown(file, 10001, 10001)
                os.chown(stored, 10001, 10001)
            with patch("httpx.AsyncClient", _model_company(asked)):
                env = _run_setup(folder, telegram, person, ask_model)
            keys[:] = [json.loads(stored.read_text()), stored.stat()]
            if root:  # the bot reads only a key file of its own user
                os.chown(stored, 0, 0)
            with patch.dict(os.environ, {**env, "DATA_DIR": str(folder / "data"), "LOG_DIR": ""}, clear=True):
                return Settings.load(), person, file.read_text(), file.stat(), asked

    text, key = json.dumps(panel), "sk-" + "n" * 30
    got, person, after, _info, _asked = run(text, "", "", "", "", "")
    check("s58i_enter_keeps_the_panel", after == text and got.llm_model == "panel-model" and not person.answers, after)
    check("s58i_enter_keeps_the_key_of_the_app", got.llm_api_key == old_key["key"] and set(keys[0]) == {"primary", "openai"}, keys[0])

    got, person, after, info, asked = run(text, "", "", "", "n", "other", "https://llm.example.org/v1", "new-model", key, "")
    check("s58i_the_new_model_is_in_effect", got.llm_model == "new-model" and got.llm_api_key == key and not person.answers, (got.llm_model, person.answers))
    check("s58i_only_that_setting_goes", json.loads(after) == {**{k: v for k, v in panel.items() if k != "LLM_MODEL"}, "MODEL_USE_REPLY":
          '[{"provider":"primary","model":""},{"provider":"fallback","model":"spare"}]'}, after)
    check("s58i_only_that_key_goes", keys[0] == {"openai": other_key}, keys[0])
    if os.name == "posix":
        check("s58i_the_bot_can_still_read_the_file", info.st_mode & 0o777 == 0o640, oct(info.st_mode))
        if os.geteuid() == 0:
            check("s58i_the_owner_of_the_file_stays", (info.st_uid, info.st_gid) == (10001, 10001), (info.st_uid, info.st_gid))
            check("s58i_the_bot_can_still_read_its_keys", (keys[1].st_uid, keys[1].st_mode & 0o777) == (10001, 0o600), keys[1])

    got, _person, after, _info, asked = run(text, "", "", "", "n", key, "")
    check("s58i_a_new_key_is_for_the_model_of_the_panel", {body["model"] for body in asked} == {"panel-model"} and got.llm_model == "panel-model", (asked, got.llm_model))
    check("s58i_a_new_key_keeps_the_model_of_the_app", json.loads(after) == panel and got.llm_api_key == key, after)

    # The panel has one group more than `.env`: a new group joins both.
    person = _Person()
    got, *_ = run(text, "", "", "n", (lambda: telegram.open_group_link(person, -100456), ""), "", "", "", person=person)
    check("s58i_no_group_of_the_panel_is_lost", set(got.allowed_chat_ids) == {-100123, -100789, -100456}, got.allowed_chat_ids)

    for name, broken in (("text", '{"LLM_MODEL": "panel-model",'), ("list", "[1]")):
        got, person, after, _info, _asked = run(broken, "", "", "", "n", key, "")
        check(f"s58i_a_broken_file_stays_{name}", after == broken and got.llm_api_key == key and not person.answers, (after, person.answers))
        check(f"s58i_a_broken_file_has_one_line_{name}", person.screen.count(t("setup_panel_unread", "en", file="env_override.json")) == 1, person.screen)


def test_s58j_named_zone_setup() -> None:
    """The clock question takes a name, rejects a bad name and can switch back to an offset."""
    from datetime import UTC, datetime

    from app.setup import Setup

    failed = []
    for month, day, clock in ((3, 29, "14:00"), (10, 25, "13:00")):
        with tempfile.TemporaryDirectory() as tmp:
            now = datetime(2026, month, day, 12, tzinfo=UTC).timestamp()
            person = _Person("Europe/Missing", "Europe/Berlin", "")
            setup = Setup(Path(tmp), person, now=lambda at=now: at)
            with contextlib.suppress(KeyboardInterrupt):
                setup.clock()
            if setup.env.get("TZ_NAME") != "Europe/Berlin" or not any(clock in x and "Europe/Berlin" in x for x in person.screen):
                failed.append(f"name_{month}")
                continue
            second = Setup(Path(tmp), _Person("n", "15:00", ""), now=lambda at=now: at)
            second.clock()
            if second.env.get("TZ_NAME") or second.env.get("TZ_OFFSET") != "3":
                failed.append(f"clear_{month}")
    check("s58j_named_zone_setup", not failed, failed)


def test_s58d_the_zone_of_a_clock() -> None:
    """For each zone and time, the clock and the day of that zone give the zone back, also with a clock that is 5 minutes wrong."""
    from app.setup import ZONES, env_text, zones_for

    wrong = []
    for zone in ZONES:
        for now in range(1_800_000_000, 1_800_000_000 + 86_400, 4_020):
            there = time.gmtime(now + zone * 3600)
            for off in (-300, 0, 300):
                clock = time.strftime("%H:%M", time.gmtime(now + zone * 3600 + off))
                if zones_for(clock, now).get(there.tm_mday) != zone:
                    wrong.append((zone, now, off, zones_for(clock, now)))
    check("s58d_each_zone", not wrong, wrong[:3])

    from app.config import read_env_file

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".env"
        example = (Path(ROOT) / ".env.example").read_text(encoding="utf-8")
        path.write_text(env_text(example, {"LLM_API_KEY": "a$b#c d", "NEW_ONE": "1"}), encoding="utf-8")
        values = read_env_file(str(path))
        path.write_text(example, encoding="utf-8")
        check("s58d_only_the_given_settings_change",
              values == {**read_env_file(str(path)), "LLM_API_KEY": "a$b#c d", "NEW_ONE": "1"})


def test_s46_no_attribution_to_a_person() -> None:
    """A PR body or a file of the tree that gives a person as the source of a rule fails. The forms are
    built from parts, so that this file does not match them."""
    print("\n--- S46: no attribution to a person ---")
    from ops import check_pr_body as body_check

    owner, said = "own" + "er", "Maint" + "ainer"
    bad = {
        "decision": f"{owner.capitalize()} decision (2026-11-20): she sleeps at night.",
        "decision_lower": f"The tone resets at 04:00 ({owner} decision, #705).",
        "comma": f"No reaction by default ({owner}, 2026-11-08).",
        "issue": f"The CLI calls the model with --real ({owner}, #562).",
        "bare": f"Sleep is her own choice ({owner}).",
        "asked": f"The {owner} asked for the HTML page.",
        "wants": f"the {owner} wants a limit for this word.",
        "said": f"The {owner} said that this is a room.",
        "chose": f"the {owner} chose the Portal app.",
        "maintainer": f"Run the steps in this order. ({said}, 2026-11-19.)",
    }
    for name, text in bad.items():
        check(f"s46_{name}_is_found", body_check.attributions(text) != [], text)
    good = ("Decision (2026-11-20): she sleeps at night.", "No reaction by default (#562).", "OWNER_IDS and owner_ids",
            f"Render the card ({owner} only).", f"The {owner} of ./data is uid 10001.", f"the {owner}'s private chat",
            f"The {owner} asks her to say hello in a group.")
    for text in good:
        check("s46_a_neutral_text_passes", body_check.attributions(text) == [], text)

    complete = ("## Why\nA reply had 3 bubbles (#1).\n\n## What\n- The cut uses the limit.\n\n## Reproduction\n"
                "`python tests/eval/nami_cli.py say x`\nBefore: 3. After: 1.\n\n## Verification\n"
                "`SUMMARY pass=1 fail=0 skip=0`\n\n## Uncertainty\n{}\n\nFixes #1\n")
    check("s46_a_neutral_body_passes", body_check.problems(complete.format("The full suite did not run.")) == [],
          body_check.problems(complete.format("The full suite did not run.")))
    found = body_check.problems(complete.format(bad["comma"]))
    check("s46_a_body_with_an_attribution_fails", len(found) == 1 and "source of a rule" in found[0], found)
    named = body_check.problems(complete.format(f"The check finds `{bad['comma']}`."))
    check("s46_a_form_in_a_code_span_passes", named == [], named)

    skip_dirs = {".git", "node_modules", "__pycache__", "build", ".gradle", "miuix"}
    kinds = (".py", ".md", ".json", ".js", ".mjs", ".kt", ".kts", ".sh", ".yml", ".yaml", ".toml", ".txt", ".html",
             ".css", ".ps1", ".example", ".cfg", ".ini")
    hits, files = [], 0
    for top, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for name in names:
            if not name.endswith(kinds) and name != "Dockerfile":
                continue
            path = os.path.join(top, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            files += 1
            for number, line in enumerate(lines, 1):
                for form in body_check.attributions(line):
                    hits.append(f"{os.path.relpath(path, ROOT)}:{number}: {form}")
    check("s46_the_tree_was_read", files > 100, files)
    check("s46_no_file_of_the_tree_has_an_attribution", hits == [], hits[:20])


def test_s48_cjk_text_in_comments_and_log_text() -> None:
    """A change that adds a comment, a docstring, a log line or a print banner in Chinese fails
    `ops/check_cjk_comments.py`; an English comment that quotes a sample, user-facing text, a locale
    file and a marked line pass (docstrings in Chinese were merged two times)."""
    print("\n--- S48: CJK text in comments and log text ---")
    from ops import check_cjk_comments as cjk

    source = "\n".join((
        "def quiet(slot):",
        '    """槽位是否不可打扰；读不到槽位时按可打扰处理。"""',
        "    # 先读槽位",
        "    log.info(\"发送失败 %s\", slot)",
        "    print(\"=== 开始 ===\")",
        "    # A reply that says \"看完\" ends the batch (the pair 小王 / 小李).",
        '    text = "好的，我知道了"',
        "    # 示例 cjk-ok: pinned sample of #574",
        "    return text",
    ))
    diff = "+++ b/app/x.py\n@@ -0,0 +1,9 @@\n" + "".join(f"+{row}\n" for row in source.splitlines())
    lines = cjk.added_lines(diff)
    check("s48_the_diff_gives_nine_added_lines", lines == {"app/x.py": set(range(1, 10))}, lines)
    found = cjk.check(lines, {"app/x.py": source}.get)
    rows = sorted(int(line.split(":")[1]) for line in found)
    check("s48_docstring_comment_log_and_print_fail", rows == [2, 3, 4, 5], found)
    check("s48_the_message_names_the_fix", all("write it in English" in line for line in found), found)
    shell = "+++ b/deploy.sh\n@@ -0,0 +1,2 @@\n+# 1. 显式测试解释器优先\n+echo ok # done\n"
    check("s48_a_shell_comment_fails", len(cjk.check(cjk.added_lines(shell), {"deploy.sh": "# 1. 显式测试解释器优先\necho ok # done"}.get)) == 1)
    locale = "+++ b/locales/zh.json\n@@ -0,0 +1 @@\n+// 注释\n"
    check("s48_a_locale_file_is_skipped", cjk.check(cjk.added_lines(locale), {"locales/zh.json": "// 注释"}.get) == [])


def test_app_ui_check_finds_each_mistake() -> None:
    """`ops/check_app_ui.py` finds each mistake of its table in a small app and passes the same
    thing made well; a comment and an exempt name pass."""
    print("\n--- The checks of the control app (ops/check_app_ui.py) ---")
    import json

    from ops import check_app_ui as ui

    def files(code: str = "", texts: dict | None = None, page: dict | None = None,
              file: str = "App.kt", python: str = "") -> dict[str, str]:
        catalogs: dict[str, dict[str, str]] = {lang: {} for lang in ui.LANGUAGES}
        for key, value in (texts or {}).items():
            for lang in ui.LANGUAGES:
                catalogs[lang][key] = value.get(lang, "x") if isinstance(value, dict) else value
        out = {ui.KOTLIN + file: code, "app/other.py": python,
               "app/control_api.py": f"PAGE_TEXTS: dict[str, str] = {page or {}!r}\nPAGE_NOTICES = {{'n': 'notice_x'}}\n"}
        out.update({f"locales/{lang}.json": json.dumps(catalogs[lang], ensure_ascii=False) for lang in ui.LANGUAGES})
        return out

    def found(rule: str, sample: dict) -> list[str]:
        tree = files(**sample)
        return [line for line in ui.check(ui.Tree(tree, tree.__getitem__)) if f"[{rule}]" in line]

    def button(name: str, zh: str) -> dict:
        return {"code": f'fun A() {{ TextButton(text = texts["{name}"], onClick = {{}}) }}',
                "page": {name: f"app_{name}"}, "texts": {f"app_{name}": {"zh": zh}}}

    # For each rule: an app with the mistake, and the same thing made well.
    cases = {
        "separator": ({"code": 'fun A() { Text(a + " · " + b) }'},
                      {"code": 'fun A() { Text(a + "\\n····" + "${b.text("x")}") }  // 12:00 · a comment'}),
        "vague-button": (button("ok", "确定"), button("add", "添加")),
        "all-caps": ({"texts": {"app_x": "Press NOW"}},
                     {"texts": {"app_x": "The URL of the API (LOG_FILE)", "set_LOG_LEVEL_about": "ERROR, WARN"}}),
        "x-not-y": ({"texts": {"app_x": "A note, not a reply."}}, {"texts": {"app_x": "She writes a note."}}),
        "emoji": ({"texts": {"app_x": "🔄 Restart her"}}, {"texts": {"app_x": "Restart her"}}),
        "gradient": ({"code": "fun A() { val b = Brush.linearGradient(colors) }"},
                     {"code": "fun A() { val b = Brush.radialGradient(colors) }", "file": "RoomPage.kt"}),
        "border": ({"code": "fun A() { Box(Modifier.border(1.dp, c)) }"}, {"code": "fun A() { Box(Modifier.padding(1.dp)) }"}),
        "badge": ({"code": 'fun A() { Badge("new") }'}, {"code": 'fun A() { Value("new") }'}),
        "monospace": ({"code": "fun A() { Text(t, fontFamily = FontFamily.Monospace) }"}, {"code": "fun A() { Text(t) }"}),
        "weight-by-selection": ({"code": "fun A() { Text(t, fontWeight = if (on) FontWeight.Bold else null) }"},
                                {"code": "fun A() { Text(t, fontWeight = FontWeight.Medium) }"}),
        "sparkle-icon": ({"code": "fun A() { Icon(MiuixIcons.Symbol.MagicClone) }"},
                         {"code": "fun A() { Icon(MiuixIcons.Symbol.Settings) }"}),
        "unread-page-text": (
            {"code": 'fun A() { Text(row.text("title")) }', "page": {"title": "app_title"}},
            {"code": 'fun A() { Text(texts["title"] + texts["felt_" + kind]) }',
             "page": {"title": "app_title", "felt_warm": "app_felt_warm"}}),
        "unread-catalog-key": ({"texts": {"app_gone": "Old"}},
                               {"texts": {"app_feature_x": "X"}, "python": 'key = f"app_feature_{name}"'}),
        "long-label": ({"texts": {"set_X": "The most messages that she sends in one day to a chat"}},
                       {"texts": {"set_X": "Messages in a day", "set_X_about": "A long note. " * 10}}),
        "one-term": ({"texts": {"panel_x": {"zh": "贴纸"}}},
                     {"texts": {"panel_x": {"zh": "表情包", "en": "{spent} proactively"}, "persona_x": {"zh": "贴纸"},
                                "set_DEBUG_TOPICS_about": {"en": "proactive"}}}),
    }
    def kotlin(code: str) -> dict:
        return {"code": "fun A() { " + code + " }"}

    # Other forms of a mistake that a rule also finds.
    more_bad = {
        "separator": [kotlin('Text(a + " | " + b)'), kotlin('Text("$a ・ $b")'), kotlin('val c = """x""""; Text("a · b")'),
                      kotlin('/* a /* b */ " */ val c = \'"\'; Text("${f("x")} · ")'), {"texts": {"notice_x": "a · b"}}],
        "vague-button": [kotlin('Question(asked, "OK") { }'), kotlin('DialogButtons("Back", done = "Yes", onBack = f)')],
        "all-caps": [kotlin("Text(name.uppercase())"), {"texts": {"setgroup_x": "MODELS"}}, {"texts": {"choice_x_y": "ON"}},
                     {"texts": {"stats_kind_x": "REPLY"}}],
        "emoji": [kotlin('Text("\\uD83D\\uDD04")')],
        "weight-by-selection": [kotlin("Text(t, fontWeight = when { on -> a else -> b })")],
        "unread-page-text": [{"code": 'fun A() { when (x) { "title" -> f("($n)") } }', "page": {"title": "app_title"}},
                             {"code": 'fun A() { Text("$a") }', "page": {"title": "app_title"}}],
        "unread-catalog-key": [{"texts": {"app_gone": "Old"}, "python": 'key = f"app_{a}_title"'}],
    }
    # Correct code that looks like a mistake.
    more_good = {
        "separator": [kotlin('s.split("|", ",") + Regex("[,;|]")'), {"texts": {"app_x": {"ja": "ジョン・スミス"}}}],
        "vague-button": [kotlin('TextButton(text = if (state == "done") a else b)'), kotlin('TextButton(text = when (s) { "ok" -> a else -> b })')],
        "all-caps": [kotlin("name.replaceFirstChar { it.uppercase() }")],
        "unread-page-text": [
            {"code": 'fun A() { val key = "felt_$kind"; Text(texts[key]) }', "page": {"felt_warm": "app_felt_warm"}},
            {"code": 'fun A() { Text(texts["felt_$kind-title"]) }', "page": {"felt_warm-title": "app_felt_warm"}},
            {"code": 'fun A() { Text(texts["use_${u}_title"]) }', "page": {"use_reply_title": "app_use"}}],
        "unread-catalog-key": [{"texts": {"app_feature_x": "X"}, "python": 'key = "app_feature_" + name'},
                               {"texts": {"app_use_reply_title": "X"}, "python": 'key = f"app_use_{use}_title"'}],
        "one-term": [{"texts": {"panel_x": {"en": "She spent the evening at home"}}}],
    }
    missed = [(rule, sample) for rule, samples in more_bad.items() for sample in samples if not found(rule, sample)]
    check("app_ui_other_forms_of_a_mistake_are_found", not missed, missed)
    wrong = [hits for rule, samples in more_good.items() for sample in samples if (hits := found(rule, sample))]
    check("app_ui_correct_code_passes", not wrong, wrong)
    check("app_ui_each_rule_has_a_sample", set(cases) == {rule.name for rule in ui.RULES},
          set(cases) ^ {rule.name for rule in ui.RULES})
    for rule, (bad, good) in cases.items():
        hits, passed = found(rule, bad), found(rule, good)
        check(f"app_ui_{rule}_is_found", bool(hits) and not passed, (hits, passed))

    # The program: one line for each finding with its place and its fix, and the exit status.
    # A tree that it cannot read ends with 2 and the name of the file, not with a pass.
    outcomes = []
    good = files(**cases["separator"][1])
    trees = [files(**cases["separator"][0]), good, {**good, "locales/zh.json": "{"},
             {**good, "app/control_api.py": "PAGE_TEXTS = {}\n"}, {**good, "app/control_api.py": "PAGE_TEXTS = f()\n"},
             {**good, "locales/ja.json": b"\xff"}, {}]
    for tree in trees:
        with tempfile.TemporaryDirectory() as root:
            for path, text in tree.items():
                Path(root, path).parent.mkdir(parents=True, exist_ok=True)
                Path(root, path).write_bytes(text if isinstance(text, bytes) else text.encode())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = ui.main(["--root", root])
            outcomes.append((status, out.getvalue()))
    check("app_ui_a_finding_gives_its_line_and_status_1", outcomes[0][0] == 1
          and f"{ui.KOTLIN}App.kt:1: [separator] · -> give each fact" in outcomes[0][1], outcomes[0])
    check("app_ui_no_finding_gives_status_0", outcomes[1][0] == 0 and "no finding" in outcomes[1][1], outcomes[1])
    names = ("locales/zh.json", "app/control_api.py: no table PAGE_NOTICES", "app/control_api.py: PAGE_TEXTS",
             "locales/ja.json", "no file in web-miuix/")
    check("app_ui_an_unreadable_tree_gives_status_2_and_its_file",
          all(status == 2 and name in out for (status, out), name in zip(outcomes[2:], names, strict=True)), outcomes[2:])


from hypothesis import given
from hypothesis import strategies as st

from tests.suites._properties import JSONISH, PROPS, property_result


def test_p13_token_usage_is_validated() -> None:
    """Usage with missing or bad token fields went into the stats as 0 or broke them. The usage
    comes from the provider, so each field can have any JSON value."""
    import sqlite3
    from app.llm import TOKEN_COUNT_MAX, LLMClient

    print("--- P13: normalized usage has counts of 0 or more for any usage JSON ---")
    field = st.sampled_from(["prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens", "cached_tokens"])

    @PROPS
    @given(usage=st.dictionaries(field, JSONISH, max_size=4), details=st.none() | st.dictionaries(st.just("cached_tokens"), JSONISH))
    def prop(usage: dict, details) -> None:
        if details is not None:
            usage = {**usage, "prompt_tokens_details": details}
        norm = LLMClient.normalize_usage(usage)
        for key in ("input_tokens", "cached_tokens", "output_tokens"):
            value = norm[key]
            assert isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= TOKEN_COUNT_MAX, (usage, norm)
            # The SQLite INTEGER of the llm_calls row holds the count (2**63 raised).
            sqlite3.connect(":memory:").execute("SELECT ?", (value,))
        assert isinstance(norm["usage_known"], bool), (usage, norm)

    @PROPS
    @given(prompt=st.integers(0, 10**7), completion=st.integers(0, 10**7))
    def prop_known(prompt: int, completion: int) -> None:
        norm = LLMClient.normalize_usage({"prompt_tokens": prompt, "completion_tokens": completion})
        assert (norm["input_tokens"], norm["output_tokens"], norm["usage_known"]) == (prompt, completion, True), norm

    @PROPS
    @given(zeros=st.integers(0, 5000), zero=st.sampled_from(["0", "０", "٠"]),
           count=st.sampled_from([0, 1, TOKEN_COUNT_MAX, TOKEN_COUNT_MAX + 1]))
    def prop_decimal(zeros: int, zero: str, count: int) -> None:
        padded = zero * zeros + str(count)
        expected = count if count <= TOKEN_COUNT_MAX else 0
        norm = LLMClient.normalize_usage({
            "prompt_tokens": padded, "completion_tokens": "9" * 5000,
            "prompt_tokens_details": {"cached_tokens": padded},
        })
        assert (norm["input_tokens"], norm["output_tokens"], norm["cached_tokens"]) == (expected, 0, expected)
        assert norm["usage_known"] is False

    check("p13_decimal_counts_with_padding", *property_result(prop_decimal))
    check("p13_usage_counts_valid_8", *property_result(prop))
    check("p13_usage_known_counts_kept_8", *property_result(prop_known))


def test_p35_attempts_and_unknown_usage() -> None:
    from hypothesis import example, settings as prop_settings

    from app.db import Clock

    @prop_settings(PROPS, max_examples=40)
    @given(flags=st.lists(st.booleans(), min_size=2, max_size=10), cut=st.integers(0, 10))
    @example(flags=[False, True, True, False, False, True], cut=1)
    def prop(flags: list[bool], cut: int) -> None:
        chat, start = -100123, 1_800_000_000
        with contextlib.closing(Store(":memory:", clock=Clock(start))) as store:
            for i, known in enumerate(flags):
                store.clock.set(start + i)
                store.llm.record_call(kind="chat", model="sample", chat_id=chat - i % 2, input_tokens=i,
                                      output_tokens=1, duration_ms=2, usage_known=known, future_field=i,
                                      request_id=f"q{i // 4}", attempt=i % 4 + 1)
            for cid in (0, chat, chat - 1, chat - 2):
                selected = [i for i in range(cut, len(flags)) if not cid or chat - i % 2 == cid]
                usage = store.llm.usage_since(start + cut, cid)
                assert usage["calls"] == usage["attempts"] == len(selected)
                assert usage["input_tokens"] == sum(selected) and usage["output_tokens"] == len(selected)
                assert usage["unknown_usage"] == sum(not flags[i] for i in selected)
                assert usage["requests"] == len({i // 4 for i in selected})

    check("p35_known_calls_and_attempt_windows", *property_result(prop))


def test_p38_stream_completion_and_deadline() -> None:
    import json

    import httpx
    from hypothesis import example, settings as prop_settings

    from app.llm import LLMClient, direct_reply

    @prop_settings(PROPS, max_examples=32)
    @given(finish=st.booleans(), done=st.booleans(), direct=st.booleans(), next_model=st.booleans(),
           quarter=st.integers(4, 160), parts=st.integers(1, 4))
    @example(finish=True, done=False, direct=True, next_model=True, quarter=5, parts=1)
    @example(finish=False, done=True, direct=False, next_model=True, quarter=8, parts=3)
    @example(finish=False, done=False, direct=True, next_model=False, quarter=9, parts=2)
    def prop(finish: bool, done: bool, direct: bool, next_model: bool, quarter: int, parts: int) -> None:
        requests, records, shown = [], [], []

        def reply(req):
            assert req.url.host == "model.invalid" and json.loads(req.content)["stream"] is True
            requests.append((req.headers.get("x-request-deadline-ms"), req.headers.get("x-priority")))
            events = [{"choices": [{"delta": {"content": "X"}}]} for _ in range(parts)]
            if finish:
                events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
            return httpx.Response(200, content=(data + ("data: [DONE]\n\n" if done else "")).encode(),
                                  headers={"content-type": "text/event-stream"})

        async def receive(text: str) -> bool:
            shown.append(text)
            return True

        async def ask() -> str:
            more = dict(fallback_base_url="https://unused.invalid", fallback_model="other", fallback_api_key="sample")
            client = LLMClient(api_key="sample", base_url="https://model.invalid", model="synthetic",
                               timeout=32, primary_wait=quarter / 4, **(more if next_model else {}))
            client.set_recorder(records.append)
            try:
                with direct_reply() if direct else contextlib.nullcontext():
                    return await client.stream([{"role": "user", "content": "Hi"}], on_text=receive, thinking=False)
            finally:
                await client.aclose()

        factory = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient", side_effect=lambda **kw: factory(**kw, transport=httpx.MockTransport(reply))):
            assert asyncio.run(ask()) == "X" * parts
        headers = (str(min(32000, quarter * 250)), "interactive") if direct and next_model else (None, None)
        assert requests == [headers] and shown == ["X" * i for i in range(1, parts + 1)], (requests, shown)
        assert [r["status"] for r in records] == ["ok" if finish or done else "incomplete"], records

    check("p38_shown_stream_completion_and_deadline", *property_result(prop))


def test_p39_usage_priority_and_model_exceptions() -> None:
    from hypothesis import example

    from app.llm import LLMClient, LLMError

    @PROPS
    @given(detail=st.one_of(st.none(), st.integers(0, 20)), hit=st.one_of(st.none(), st.integers(0, 20)),
           cached=st.integers(0, 20), reported=st.booleans())
    @example(detail=None, hit=0, cached=7, reported=True)
    @example(detail=0, hit=5, cached=7, reported=True)
    def prop(detail, hit, cached, reported) -> None:
        usage = {"prompt_tokens_details": {"cached_tokens": detail}, "prompt_cache_hit_tokens": hit,
                 "cached_tokens": cached}
        if reported:
            usage["prompt_tokens"] = 30
        want = next(n for n in (detail, hit, cached) if n is not None)
        got = LLMClient.normalize_usage(usage)
        assert got["cached_tokens"] == want and got["usage_known"] is reported, got

    def dispatch() -> None:
        try:
            raise LLMError("synthetic")
        except RuntimeError as exc:
            raise AssertionError("A runtime handler intercepted a model error") from exc
        except LLMError:
            pass

    check("p39_usage_precedence", *property_result(prop))
    check("p39_error_dispatch", *property_result(dispatch))


def test_s9_a_short_outage_of_telegram_is_no_error() -> None:
    """The polling fails some times and works again: WARN lines. An outage of 5 minutes: one ERROR line in each 5 minutes. A
    refused token and a second bot: each line stays an ERROR."""
    import logging

    import app.main as app_main

    old_level, old_handlers = logging.getLogger().level, list(logging.root.handlers)
    dispatcher = logging.getLogger("aiogram.dispatcher")
    seen: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.levelname)

    def levels(error: str, times: list[float]) -> list[str]:
        seen.clear()
        for at in times:
            if at < 0:  # the network is back at this time
                record = dispatcher.makeRecord(dispatcher.name, logging.INFO, "", 0, "Connection established (tryings = %d, bot id = %d)", (1, 1), None)
                at = -at
            else:
                record = dispatcher.makeRecord(dispatcher.name, logging.ERROR, "", 0, "Failed to fetch updates - %s: %s", (error, "synthetic"), None)
            record.created = at
            dispatcher.handle(record)
        return list(seen)

    try:
        app_main.setup_logging("info")
        app_main.setup_logging("info")
        logging.root.handlers[:] = [Keep()]
        warn, error = "WARNING", "ERROR"
        for name, kind, times, want in (
            ("some_seconds", "TelegramNetworkError", [1000, 1001, 1003, 1008], [warn] * 4),
            ("two_short_ones", "TelegramServerError", [10_000, 10_005, 10_400, 10_405], [warn] * 4),
            ("no_answer_at_all", "TelegramNetworkError", [20_000 + 90 * n for n in range(9)], [warn] * 4 + [error] + [warn] * 3 + [error]),
            ("one_failure_now_and_then", "TelegramNetworkError", [t for n in range(6) for t in (25_000 + 170 * n, -(25_001 + 170 * n))], [warn, "INFO"] * 6),
            ("a_clock_that_goes_back", "TelegramNetworkError", [28_000, 28_090] + [24_400 + 90 * n for n in range(5)], [warn] * 6 + [error]),
            ("a_refused_token", "TelegramUnauthorizedError", [30_000, 30_005], [error] * 2),
            ("a_second_bot", "TelegramConflictError", [40_000, 40_005], [error] * 2),
        ):
            got = levels(kind, times)
            check(f"s9_outage_{name}", got == want, got, raise_on_fail=False)
        seen.clear()
        dispatcher.error("Another failure of the dispatcher")
        check("s9_another_error_stays", seen == [error], seen, raise_on_fail=False)
    finally:
        logging.root.handlers[:] = old_handlers
        logging.getLogger().setLevel(old_level)


def main() -> int:
    test_p38_stream_completion_and_deadline()
    test_p39_usage_priority_and_model_exceptions()
    test_p35_attempts_and_unknown_usage()
    test_p13_token_usage_is_validated()
    print("=== Domain Test Suite: Operations and Telemetry (test_suite_ops.py) ===")
    test_focused_startup_failure_exit_status()
    test_focused_startup_failure_cleans_up()
    test_s1_health_watch_and_alert_plan()
    test_s2_prometheus_metrics_export()
    test_s3_cost_calculation_and_pricing()
    test_s4_database_asset_telemetry_and_community_report()
    test_s5_runner_timeout_and_policy()
    test_s6_watchdog_decisions()
    test_s8_the_readiness_middleware()
    test_s8_the_shutdown_block_of_main()
    test_s9_command_menus_and_identity()
    test_s9_the_logging_setup()
    test_s9_a_short_outage_of_telegram_is_no_error()
    test_s9_background_tasks_and_get_me_retry()
    test_s11_behavioral_regression_and_preflight_checks()
    test_s12_legacy_calls_cannot_alias_request_ids()
    test_s12_model_retry_cost_and_request_stats()
    test_s13_stream_reasoning_never_leaks()
    test_s13_an_answer_that_ends_in_the_thoughts()
    test_s14_stream_without_completion_marker()
    test_s15_loop_lag_probe_and_store_lock_timing()
    test_s16_budget_gates_panel_readiness_and_dependabot()
    test_s17_chat_tool_calls()
    test_s18_provider_errors_are_readable()
    test_s19_vision_never_uses_the_fallback()
    test_s20_follow_up_loop()
    test_s21_log_levels_and_debug_log()
    test_s21b_debug_log_rotates_by_age()
    test_s21b_retention_uses_the_first_line()
    test_s21c_the_purge_takes_only_numbered_files()
    test_s23_turn_id_and_flight_recorder()
    test_s22_changelog_script_adds_the_pr_lines_since_the_last_tag()
    test_s23_fallback_on_primary_timeout()
    test_s23_time_for_the_next_model()
    test_s23_primary_recovers_after_the_second_model_fails()
    test_s23_text_that_the_chat_shows_is_not_sent_again()
    test_s23_a_cut_stream_that_nobody_sees_gets_another_answer()
    test_s24_a_refused_token_ends_the_start_with_one_line()
    test_s25_the_probe_tests_the_reply_key()
    test_s25_a_model_key_for_each_use()
    test_s25_log_lines_hide_the_model_keys()
    test_s25_a_hidden_environment_key_is_redacted_after_a_removal()
    test_s25_the_recorder_row_has_the_kind()
    test_s913_the_activity_ring()
    test_s26_the_colour_probe_before_a_description()
    test_s27_the_primary_error_contract()
    test_s28_an_image_request_has_its_own_time_limit()
    test_s29_the_reply_model()
    test_s29_the_cache_breakpoint_and_the_settings()
    test_s30_the_world_model()
    test_s30b_the_world_model_as_the_second_model()
    test_s30c_one_table_of_model_orders()
    test_s31_the_cli_gives_the_lines_of_one_turn()
    test_s32_the_pr_body_check()
    test_s33_the_reply_model_for_a_kind_of_her_own_message()
    test_s34_the_reply_model_as_the_second_model()
    test_a_cooldown_needs_only_one_other_model()
    test_s930_debug_log_lines_have_the_date_and_zone()
    test_s930_a_text_value_has_its_own_cap()
    test_s930_the_model_line_names_the_chat_and_the_caller()
    test_s35_the_errors_become_issues()
    test_s35_data_reader_rights()
    test_s37_her_reports_become_issues()
    test_s36_the_reply_style_prompt()
    test_s38_the_deadline_of_a_reply_call()
    test_s38b_the_deadline_follows_llm_primary_wait()
    test_s39_the_route_of_each_call()
    test_s40_background_work_keeps_the_route_of_a_reply()
    test_s40b_each_model_key_has_its_own_cooldown()
    test_s41_the_import_layers()
    test_s42_suite_functions_stay_short()
    test_s42b_each_suite_test_is_called()
    test_s42c_control_lists()
    test_s42c_control_runs()
    test_s42c_control_failures()
    test_s42c_control_stops()
    test_s42c_control_paths()
    test_s42c_control_node()
    test_s42d_real_node_reporter()
    test_s43_one_owner_for_each_setting_row()
    test_s44_missing_usage_is_not_reported_zero()
    test_s44_each_format_has_one_interface()
    test_a_refused_key_is_one_error_a_day()
    test_s44_an_http_error_gives_its_kind()
    test_s44c_the_gemini_format()
    test_s44g_the_thoughts_in_the_text_of_an_answer()
    test_s44h_what_an_answer_tells_about_the_thoughts()
    test_s44i_a_reason_that_only_one_server_knows()
    test_s44d_the_opencode_session_header()
    test_s44e_the_headers_of_a_provider()
    test_s44f_the_primary_can_send_no_reasoning_fields()
    test_s59_each_byte_of_a_request()
    test_s59b_the_fallback_has_no_rule_of_the_primary()
    test_s905_the_messages_format_follows_no_redirect()
    test_s44b_a_plan_gives_the_models_of_a_use()
    test_s45_the_model_settings()
    test_s45_default_orders_and_messages()
    test_s45b_a_model_setting_changes_live()
    test_s46_no_attribution_to_a_person()
    test_s47_deploy_stops_at_exit_code_2()
    test_s47f_deploy_when_a_step_before_the_start_fails()
    test_s47b_telegram_requests_use_the_proxy_of_the_environment()
    test_s47c_a_start_reads_the_env_file()
    test_s47d_the_copied_session_matches_aiogram()
    test_s47e_a_start_with_an_env_file_that_is_not_utf8()
    test_s48_cjk_text_in_comments_and_log_text()
    test_app_ui_check_finds_each_mistake()
    test_s49_watchdog_state_lock_and_delivery()
    test_s49b_watchdog_alerts_across_runs()
    test_s49c_watchdog_restarts_only_when_that_can_help()
    test_s50_watchdog_backup_validation()
    test_s51_watchdog_default_roots()
    test_s53b_the_installer_makes_the_first_backup()
    test_s55_sensevoice_splits_long_audio()
    test_s55_sensevoice_opens_only_sound_files()
    test_s56_runner_windows_profile_uses_sandbox()
    test_s57_deployment_config_keeps_memory_and_dockerfile()
    test_s58_the_setup_program_writes_a_start()
    test_s58b_the_setup_program_helps_after_a_mistake()
    test_s58c_the_setup_program_runs_again()
    test_s58d_the_zone_of_a_clock()
    test_s58j_named_zone_setup()
    test_s58e_a_stranger_does_not_get_in()
    test_s58f_the_answers_of_a_terminal()
    test_s58g_a_wrong_answer_does_not_stay()
    test_s58h_the_model_gets_the_request_of_a_reply()
    test_s58i_a_new_answer_wins_over_the_panel()

    for failure in FAILURES:
        print(f"  [FAIL] {failure}", file=sys.stderr)
    print(f"\nOPS DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--error-job"]:
        with tempfile.TemporaryDirectory(dir=sys.argv[2]) as home:
            _error_job_install(Path(home))
    sys.exit(main())
