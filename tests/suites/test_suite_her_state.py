#!/usr/bin/env python3
"""Domain suite: `app/her_state.py`, her state for a prompt.

Each part is read by itself: a part that fails leaves the others. The notes obey the
`/forgetme` filter, the asker and the muted names. All IDs and texts are synthetic.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from datetime import UTC, datetime, timedelta, timezone

from app import her_record, her_state, world_chat
from app import own_view as ov
from app import world as engine
from app.her_record import COCOA_KIND
from app.config import Settings
from app.her_snapshot import HerState
from app.db import Store
from app.llm_types import ToolCall

try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check

PASS = 0
FAIL = 0

CHAT = -100123
ASKER, OTHER = 7001, 7002


def settings(**over):
    values = {"planner_enabled": True, "hobby_enabled": True, "cocoa_enabled": True, "muted_names": ()}
    values.update(over)
    return dataclasses.replace(Settings.load(), **values)


class FlakyStore:
    """A store whose worker raises `sqlite3.Error` for the named functions."""

    def __init__(self, store: Store, broken: set[str]) -> None:
        self._store, self._broken = store, broken

    async def run(self, fn, *args, **kwargs):
        if getattr(fn, "__qualname__", "") in self._broken:
            raise sqlite3.OperationalError("synthetic")
        return await self._store.run(fn, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._store, name)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.getMessage()}")


# The lines of the module are kept, so that a test can read them and they do not go to stderr
# (the runner reads a printed "Error" as a failure).
GRAB = _Lines()
_logger = logging.getLogger("tgbot")
_logger.addHandler(GRAB)
_logger.setLevel(logging.INFO)
_logger.propagate = False


def fill(store: Store) -> None:
    now = time.time()
    store.thoughts._add(CHAT, "ask about the hill walk", motivation=6, source_user_id=ASKER)
    store.thoughts._add(CHAT, "own note about the weather", motivation=5, source_user_id=0)
    store.thoughts._add(CHAT, "note about the other member", motivation=9, source_user_id=OTHER)
    store.activities.add("news", "saw news about a new graphics card", felt="a little excited", hours=24, now=now - 3600)
    store.activities.add(COCOA_KIND, "made a cup of cocoa", hours=24, now=now - 600)


def build(store, s, **kw):
    kw.setdefault("asker", ASKER)
    return asyncio.run(her_state.build(store, s, chat_id=CHAT, bot_name="Nami", **kw))


def test_h1_parts_and_render() -> None:
    print("--- Section H1: the parts ---")
    store = Store(":memory:")
    try:
        fill(store)
        began = time.perf_counter()
        her = build(store, settings())
        took = time.perf_counter() - began
        check("h1_notes_of_asker_and_her_own_only", "hill walk" in her.notes and "weather" in her.notes
              and "other member" not in her.notes, her.notes)
        check("h1_note_ids_match", len(her.note_ids) == 2, her.note_ids)
        check("h1_did_has_the_activity", "graphics card" in her.did, her.did)
        check("h1_cup_line", bool(her.cup), her.cup)
        check("h1_render_joins_the_parts", her.render() == "\n".join(
            p for p in (her.now, her.notes, her.did, her.cup, her.where, her.wants) if p), her.render())
        check("h1_build_time_is_short", took < 5.0, f"{took * 1000:.0f} ms")
        print(f"  build took {took * 1000:.0f} ms (in-memory store)")
        check("h1_empty_state_renders_empty", HerState().render() == "")
    finally:
        store.close()


def test_h2_each_part_fails_alone() -> None:
    print("--- Section H2: a part that fails leaves the others ---")
    store = Store(":memory:")
    try:
        fill(store)
        for broken, empty, kept in (
            ("Thoughts.open", "notes", "did"),
            ("recent_activities", "did", "notes"),
            ("Activities.recent", "cup", "did"),
        ):
            her = build(FlakyStore(store, {broken}), settings())
            check(f"h2_{broken}_empties_{empty}", getattr(her, empty) == "", repr(getattr(her, empty)))
            check(f"h2_{broken}_keeps_{kept}", getattr(her, kept) != "", repr(getattr(her, kept)))
    finally:
        store.close()


def test_h3_privacy_and_muted() -> None:
    print("--- Section H3: /forgetme, muted names, switches ---")
    store = Store(":memory:")
    try:
        fill(store)
        store.forgetme.set(ASKER, True)
        her = build(store, settings())
        check("h3_note_of_opted_out_member_hidden", "hill walk" not in her.notes, her.notes)
        her = build(store, settings(), muted=("graphics",))
        check("h3_muted_name_left_out_of_did", "graphics card" not in her.did, her.did)
        check("h3_planner_off_has_no_notes", build(store, settings(planner_enabled=False)).notes == "")
        check("h3_cocoa_off_has_no_cup", build(store, settings(cocoa_enabled=False)).cup == "")
        check("h3_hobby_off_has_no_did", build(store, settings(hobby_enabled=False, world_enabled=False)).did == "")
        only = build(store, settings(), parts=frozenset({"did"}))
        check("h3_parts_select_what_is_read", only.did != "" and only.notes == "" and only.cup == "", only)
    finally:
        store.close()


def test_h4_planner_gate() -> None:
    print("--- Section H4: the planner gate ---")
    store = Store(":memory:")
    try:
        seen = []
        real = her_state.render_state
        her_state.render_state = lambda *a, **k: seen.append(k["chat_id"]) or "state text"
        try:
            off = settings(planner_enabled=False)
            check("h4_gate_on_skips_planner_when_off", build(store, off, parts=frozenset({"now"})).now == "" and not seen)
            her = build(store, off, parts=frozenset({"now"}), planner_gate=False)
            check("h4_gate_off_reads_planner", her.now == "state text" and seen == [CHAT], (her.now, seen))
        finally:
            her_state.render_state = real
    finally:
        store.close()


def test_h5_one_clock_for_all_parts() -> None:
    print("--- Section H5: now= is the clock of every part ---")
    store = Store(":memory:")
    try:
        fill(store)
        when = datetime.fromtimestamp(time.time() + 3 * 3600, UTC)
        seen: dict[str, float] = {}
        real = (her_state.sleep_state, her_state.activities_block, her_state.cocoa_line)
        her_state.sleep_state = lambda *a, **k: seen.__setitem__("sleep", k["now"].timestamp()) or False
        her_state.activities_block = lambda rows, now: seen.__setitem__("did", now) or "did"
        her_state.cocoa_line = lambda rows, now: seen.__setitem__("cup", now) or "cup"
        try:
            her = build(store, settings(), now=when)
            check("h5_sleep_read_uses_now", seen.get("sleep") == when.timestamp(), seen)
            check("h5_did_age_uses_now", seen.get("did") == when.timestamp(), seen)
            check("h5_cup_age_uses_now", seen.get("cup") == when.timestamp(), seen)
            # Rows that lapse before `now` (hours=24 from 1 h ago is still open; 3 h later it is open): the read
            # also takes `now`, so an activity that ended before it is not shown.
            check("h5_parts_are_read", her.did == "did" and her.cup == "cup", her)
        finally:
            her_state.sleep_state, her_state.activities_block, her_state.cocoa_line = real
        late = datetime.fromtimestamp(time.time() + 30 * 3600, UTC)
        check("h5_expired_rows_are_not_read_at_a_later_now", build(store, settings(), now=late).did == "")
    finally:
        store.close()


def test_h6_unknown_part_and_read_failures() -> None:
    print("--- Section H6: an unknown part, and the log line of a read that cannot finish ---")
    store = Store(":memory:")
    lines = GRAB
    lines.lines.clear()
    try:
        fill(store)
        try:
            build(store, settings(), parts=frozenset({"did", "note"}))
            raised = ""
        except ValueError as exc:
            raised = str(exc)
        check("h6_unknown_part_raises_value_error", "note" in raised, raised)
        build(FlakyStore(store, {"Thoughts.open"}), settings(), parts=frozenset({"notes"}))
        found = [x for x in lines.lines if "Open notes read unavailable" in x]
        check("h6_notes_failure_is_a_warn_with_the_type_only",
              len(found) == 1 and found[0].startswith("WARNING") and "OperationalError" in found[0]
              and "synthetic" not in found[0], found)
        real = her_state.sleep_state

        def broken(*a, **k):
            raise sqlite3.OperationalError("synthetic")

        her_state.sleep_state = broken
        try:
            her = build(store, settings(), parts=frozenset({"asleep"}))
        finally:
            her_state.sleep_state = real
        found = [x for x in lines.lines if "sleep read unavailable" in x]
        check("h6_sleep_failure_is_an_empty_part_and_a_warn", not her.asleep and len(found) == 1
              and "OperationalError" in found[0] and "synthetic" not in found[0], found)
    finally:
        store.close()


def test_h7_failed_reads_are_warnings() -> None:
    print("--- Section H7: a read that fails and is left out logs at WARNING, with the type only ---")
    store = Store(":memory:")
    lines = GRAB
    lines.lines.clear()
    try:
        fill(store)
        # The activities read (`recent_activities` does 2 reads of the store) and the cocoa read.
        her = build(FlakyStore(store, {"recent_activities"}), settings(), parts=frozenset({"did"}))
        found = [x for x in lines.lines if "Activities read unavailable" in x]
        check("h7_activities_failure_is_an_empty_part_and_a_warn", her.did == "" and len(found) == 1
              and found[0].startswith("WARNING") and "OperationalError" in found[0] and "synthetic" not in found[0], found)
        her = build(FlakyStore(store, {"Activities.recent"}), settings(), parts=frozenset({"cup"}))
        found = [x for x in lines.lines if "Cocoa read unavailable" in x]
        check("h7_cocoa_failure_is_an_empty_part_and_a_warn", her.cup == "" and len(found) == 1
              and found[0].startswith("WARNING") and "OperationalError" in found[0] and "synthetic" not in found[0], found)
    finally:
        store.close()


NOW = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
STAMP = NOW.timestamp()
WORLD_PARTS = frozenset({"where", "wants"})


def _summary(**over):
    values = {"last_visit": STAMP - 2 * 3600, "place": "Old oak", "inside": False, "goal": "a small garden by home",
              "wishes": (("see the lake at night", STAMP - 50 * 3600), ("build a bench", STAMP - 3 * 3600),
                         ("plant red flowers", STAMP - 600))}
    values.update(over)
    return her_record.Summary(**values)


def test_h8_where_and_wants() -> None:
    print("--- Section H8: where she is for each chat, what she wants only for the owner's private chat ---")
    store = Store(":memory:")
    on = settings(world_enabled=True)
    try:
        her_record.remember(_summary())
        group = build(store, on, now=NOW, parts=WORLD_PARTS)
        check("h8_group_has_one_where_line", group.where.count("\n") == 0 and 'you stopped at "Old oak"' in group.where
              and "2 hours ago" in group.where and "not in your world" in group.where
              and len(group.where) <= her_record.WHERE_CHARS, group.where)
        check("h8_group_has_no_wants", group.wants == "" and "garden" not in group.render() and "bench" not in group.render(),
              group.render())
        owner = build(store, on, now=NOW, parts=WORLD_PARTS, owner_private=True)
        check("h8_owner_has_the_same_where", owner.where == group.where, owner.where)
        check("h8_owner_has_goal_and_two_newest_wishes", "- your goal: a small garden by home" in owner.wants
              and "- a wish (3 hours ago): build a bench" in owner.wants
              and "- a wish (10 minutes ago): plant red flowers" in owner.wants and "lake" not in owner.wants
              and len(owner.wants) <= her_record.WANTS_CHARS, owner.wants)
        check("h8_wants_are_plans_not_things_done", "you did not do these yet" in owner.wants.splitlines()[0], owner.wants)
        check("h8_render_has_where_then_wants", owner.render() == owner.where + "\n" + owner.wants, owner.render())
        check("h8_part_wants_not_asked_is_empty", build(store, on, now=NOW, parts=frozenset({"where"}), owner_private=True).wants == "")
        off = build(store, settings(world_enabled=False), now=NOW, parts=WORLD_PARTS, owner_private=True)
        check("h8_world_off_is_empty", off.where == "" and off.wants == "", off.render())
        # Where she stopped: home, her room, no named place.
        for name, over, words in (("home", {"place": ""}, "you stopped at home."),
                                  ("room", {"inside": True}, "you stopped inside your home, in your room."),
                                  ("land", {"place": None}, "you stopped out on the land.")):
            her_record.remember(_summary(**over))
            line = build(store, settings(world_enabled=True, room_enabled=True), now=NOW, parts=WORLD_PARTS).where
            check(f"h8_where_{name}", line.endswith(words), line)
        # ROOM_ENABLED is read at the time of the reply, not kept in the summary. The summary has
        # `inside` only; with the room off now, the place on the land is said, and back on, the room.
        her_record.remember(_summary(inside=True))
        room_off = build(store, settings(world_enabled=True, room_enabled=False), now=NOW, parts=WORLD_PARTS).where
        room_on = build(store, settings(world_enabled=True, room_enabled=True), now=NOW, parts=WORLD_PARTS).where
        check("h8_room_read_at_reply_time", 'stopped at "Old oak"' in room_off and "in your room" not in room_off
              and room_on.endswith("you stopped inside your home, in your room.") and len(room_on) <= her_record.WHERE_CHARS,
              f"{room_off!r} {room_on!r}")
        # Asleep, she is in bed in her home, not where her last visit stopped (also for the part `where` alone).
        real_sleep = her_state.sleep_state
        try:
            for name, asleep in (("asleep", True), ("awake", False)):
                her_state.sleep_state = lambda *a, _v=asleep, **k: _v
                for over in ({"inside": True}, {"place": "Old oak"}, {"place": ""}):
                    her_record.remember(_summary(**over))
                    got = build(store, settings(world_enabled=True, room_enabled=True), now=NOW, parts=WORLD_PARTS)
                    if asleep:
                        check(f"h8_where_in_bed_{over}", got.where == "Where you are now: in bed, in your home. You are asleep."
                              and "Old oak" not in got.where and len(got.where) <= her_record.WHERE_CHARS
                              and got.asleep is False, got.where)
                    else:
                        check(f"h8_where_awake_{over}", "in bed" not in got.where and "you stopped" in got.where, got.where)
            # No summary and no visit yet: she is still in bed when she sleeps. A visit that runs says the visit.
            her_state.sleep_state = lambda *a, **k: True
            her_record.clear_summary()
            check("h8_in_bed_without_a_summary", "in bed, in your home" in build(
                store, settings(world_enabled=True), now=NOW, parts=WORLD_PARTS).where)
            her_record.remember(_summary())
            her_record.visit_began(STAMP - 120)
            try:
                busy = build(store, on, now=NOW, parts=WORLD_PARTS).where
            finally:
                her_record.visit_ended()
            check("h8_visit_beats_bed", "in your own world of blocks" in busy and "in bed" not in busy, busy)
        finally:
            her_state.sleep_state = real_sleep
        # No visit yet, and no summary yet: nothing is said.
        her_record.remember(her_record.Summary())
        none = build(store, on, now=NOW, parts=WORLD_PARTS, owner_private=True)
        check("h8_no_visit_yet_is_empty", none.where == "" and none.wants == "", none.render())
        her_record.clear_summary()
        none = build(store, on, now=NOW, parts=WORLD_PARTS, owner_private=True)
        check("h8_no_summary_is_empty", none.where == "" and none.wants == "", none.render())
        # A visit that runs now: she is there, and the line does not say what she does.
        her_record.remember(_summary())
        her_record.visit_began(STAMP - 120)
        try:
            there = build(store, on, now=NOW, parts=WORLD_PARTS)
        finally:
            her_record.visit_ended()
        check("h8_where_during_a_visit", "in your own world of blocks (you came 2 minutes ago)" in there.where
              and "Old oak" not in there.where and there.where.count("\n") == 0
              and len(there.where) <= her_record.WHERE_CHARS, there.where)
        # A muted name: the place name and the lines with the name are left out.
        her_record.remember(_summary(place="Zed's hill", goal="a gift for Zed",
                                          wishes=(("show Zed the oak", STAMP - 60), ("build a bench", STAMP - 60))))
        hid = build(store, settings(world_enabled=True, muted_names=("Zed",)), now=NOW, parts=WORLD_PARTS, owner_private=True,
                    muted=("Zed",))
        check("h8_muted_name_left_out", "Zed" not in hid.render() and "out on the land" in hid.where
              and "build a bench" in hid.wants, hid.render())
        # Texts at the limit of the engine: whole lines go, the oldest wish first; no line is cut in the middle.
        long_goal, long_old, long_new = "g" * 160, "o" * 120, "n" * 120
        her_record.remember(_summary(goal=long_goal, wishes=((long_old, STAMP - 7200), (long_new, STAMP - 60))))
        long = build(store, on, now=NOW, parts=WORLD_PARTS, owner_private=True)
        check("h8_long_wants_fit_by_whole_lines", len(long.wants) <= her_record.WANTS_CHARS and long_goal in long.wants
              and long_old not in long.wants and "o" * 20 not in long.wants, f"{len(long.wants)} chars")
    finally:
        her_record.clear_summary()
        store.close()


def test_h9_a_summary_that_cannot_be_read() -> None:
    print("--- Section H9: a bad value never reaches a summary; a world that cannot be summarized gives 2 empty parts and a WARN line ---")
    # `Summary` checks its values one time, when it is made: `build` shows only values that passed.
    for name, over in (
        ("time_is_text", {"last_visit": "soon s9"}), ("time_is_nan", {"last_visit": float("nan")}),
        ("time_is_bool", {"last_visit": True}), ("goal_is_a_number", {"goal": 5}),
        ("goal_is_too_long", {"goal": "g" * 161}), ("goal_has_2_lines", {"goal": "a\nb"}),
        ("place_is_a_list", {"place": ["x"]}), ("inside_is_text", {"inside": "yes"}),
        ("wishes_is_none", {"wishes": None}), ("wish_is_not_a_pair", {"wishes": ("build a bench",)}),
        ("wish_is_null", {"wishes": ((None, STAMP),)}), ("wish_time_is_inf", {"wishes": (("build a bench", float("inf")),)}),
    ):
        try:
            _summary(**over)
            raised = ""
        except (TypeError, ValueError) as exc:
            raised = type(exc).__name__
        check(f"h9_summary_refuses_{name}", bool(raised), raised)
    store = Store(":memory:")
    lines = _Lines()
    world_log = logging.getLogger("app.world_chat")
    world_log.addHandler(lines)
    was = world_log.propagate
    world_log.propagate = False
    try:
        fill(store)
        her_record.remember(_summary())
        # A world in memory whose place of her body is not 3 numbers: `summarize` cannot make a summary.
        world = engine.new_world(7, STAMP - 7200)
        world.visits, world.goal, world.pos = [STAMP - 7200], "a goal s9", "ab"
        kept = world_chat.keep_summary(world, settings(world_enabled=True))
        # She is awake for this read: with the sleep of the wall clock, `where` is "in bed" in her sleep
        # hours, and this check did not pass at night (found on 2026-11-20 at 01:05, UTC+8). The time
        # stays the wall clock, because the activities and the notes of `fill` are near it.
        real_sleep = her_state.sleep_state
        her_state.sleep_state = lambda *a, **k: False
        try:
            her = build(store, settings(world_enabled=True), now=None, owner_private=True)
        finally:
            her_state.sleep_state = real_sleep
        found = [x for x in lines.lines if "World summary unavailable" in x]
        check("h9_bad_world_gives_no_summary_and_empty_parts", kept is None and her_record.summary() is None
              and her.where == "" and her.wants == "", her.render()[-300:])
        check("h9_bad_world_is_one_warn_with_the_type_only", len(found) == 1 and found[0].startswith("WARNING")
              and "error=ValueError" in found[0] and "s9" not in found[0], found)
        check("h9_bad_world_keeps_the_other_parts", "graphics card" in her.did and "hill walk" in her.notes, her.render()[:300])
    finally:
        world_log.removeHandler(lines)
        world_log.propagate = was
        her_record.clear_summary()
        store.close()


# ---------------------------------------------------------------- her own view

TZ8 = timezone(timedelta(hours=8))
OWN_AT = datetime(2026, 11, 10, 16, 0, tzinfo=TZ8).timestamp()  # a Tuesday, 16:00 on her clock


def _curve(**slots: float) -> str:
    """A mood curve of 48 slots at 0.0, with some slots set (`s32=0.3` is 16:00)."""
    values = [0.0] * 48
    for key, value in slots.items():
        values[int(key[1:])] = value
    return json.dumps(values)


def own_settings(**over):
    values = {"planner_enabled": True, "planner_mood": True, "hobby_enabled": True, "world_enabled": False,
              "tz_offset": 8.0, "planner_hour": 4, "muted_names": ()}
    values.update(over)
    return dataclasses.replace(Settings.load(), **values)


def own_fill(store: Store, at: float = OWN_AT) -> None:
    store.moods.put("2026-11-10", status="ok", curve=_curve(s31=0.0, s32=0.3, s45=0.3, s44=0.3))
    store.activities.add("tech_news", "saw news about a new graphics card own-s4", felt="a little excited",
                       source_url="https://www.example.org/card", hours=24, now=at - 3600)
    store.activities.add("rest", "", hours=24, now=at - 1800)
    store.activities.add("world", "planted a sapling by home own-s4", felt="calm", hours=24, now=at - 1200)
    store.activities.add(COCOA_KIND, "made a cup of cocoa", hours=24, now=at - 600)


class SyncFlaky:
    """A store whose named methods raise `sqlite3.Error` (for the reads of `own_view`, which run on the worker).

    A name with a dot is a method of a table group: "activities.recent".
    """

    def __init__(self, store, broken: set[str]) -> None:
        self._store, self._broken = store, broken

    def __getattr__(self, name):
        if name in self._broken:
            def broken(*a, **k):
                raise sqlite3.OperationalError("synthetic")
            return broken
        inner = {b.split(".", 1)[1] for b in self._broken if b.startswith(name + ".")}
        value = getattr(self._store, name)
        return SyncFlaky(value, inner) if inner else value


def test_h10_own_view_parts() -> None:
    print("--- Section H10: her own view: clock, mood, her last other activities ---")
    store = Store(":memory:")
    try:
        own_fill(store)
        own = ov.own_view(store, own_settings(), now=OWN_AT)
        check("h10_clock_line", own.now == "Now: Tuesday, 2026-11-10, 16:00 on your clock (afternoon).", own.now)
        check("h10_mood_line_from_the_curve", own.mood.startswith("Your mood now: good mood, relaxed, a little better"
                                                                  " than half an hour ago."), own.mood)
        check("h10_did_has_the_kinds_and_ages", own.did == ov.OWN_DID_HEAD
              + "\n- 30 minutes ago: you took a rest.\n- about 1 hour ago: you read tech news.", own.did)
        check("h10_did_has_no_web_text_and_no_site", "graphics card" not in own.did and "example" not in own.did
              and "excited" not in own.did, own.did)
        check("h10_did_has_no_world_visit_and_no_cocoa", "sapling" not in own.did and "cocoa" not in own.did, own.did)
        check("h10_render_joins_the_parts", own.render() == "\n".join((own.now, own.mood, own.did)), own.render())
        head = ov.own_head("Nami", own)
        check("h10_head_is_who_clock_and_mood", head == "\n".join((ov.who("Nami"), own.now, own.mood))
              and head.startswith("You are Nami. You are an AI"), head)
        from app.hobby import JOB_KINDS

        check("h10_each_hobby_kind_has_words", set(JOB_KINDS) <= set(ov.OWN_KIND_WORDS),
              sorted(set(JOB_KINDS) - set(ov.OWN_KIND_WORDS)))
        check("h10_did_flag_off_reads_no_activities", ov.own_view(store, own_settings(), now=OWN_AT,
                                                                       did=False).did == "")
        check("h10_planner_off_has_no_mood", ov.own_view(store, own_settings(planner_enabled=False),
                                                                now=OWN_AT).mood == "")
        check("h10_mood_off_has_no_mood", ov.own_view(store, own_settings(planner_mood=False),
                                                             now=OWN_AT).mood == "")
        check("h10_activities_off_has_no_did", ov.own_view(
            store, own_settings(hobby_enabled=False, world_enabled=False), now=OWN_AT).did == "")
        night = ov.own_view(store, own_settings(), now=datetime(2026, 11, 10, 22, 30, tzinfo=TZ8).timestamp())
        check("h10_late_evening_and_a_flat_mood", "(late evening)" in night.now
              and night.mood.startswith("Your mood now: good mood, relaxed.") , (night.now, night.mood))
        check("h10_empty_own_state_renders_empty", ov.OwnState().render() == "")
    finally:
        store.close()


def test_h11_own_view_bad_values_and_failures() -> None:
    print("--- Section H11: her own view with a bad mood curve, and a read that fails ---")
    store = Store(":memory:")
    GRAB.lines.clear()
    try:
        own_fill(store)
        # Model output is untrusted (rule 4): the mood curve comes from the model.
        for name, curve in (("inf", '[' + ",".join(["1e999"] * 48) + ']'), ("nan", '[' + ",".join(["NaN"] * 48) + ']'),
                            ("null", "null"), ("text", '"high"'), ("short", "[0.5]"), ("strings", json.dumps(["x"] * 48)),
                            ("broken", "[0.1,")):
            store.moods.put("2026-11-10", status="ok", curve=curve)
            own = ov.own_view(store, own_settings(), now=OWN_AT)
            check(f"h11_bad_curve_{name}_gives_no_mood", own.mood == "" and own.now != "" and own.did != "", own.mood)
        # A bad value in the slot before drops only the trend.
        for name, before in (("text", '"x"'), ("inf", "1e999"), ("null", "null")):
            slots = ["0.0"] * 48
            slots[31], slots[32] = before, "0.3"
            store.moods.put("2026-11-10", status="ok", curve="[" + ",".join(slots) + "]")
            own = ov.own_view(store, own_settings(), now=OWN_AT)
            check(f"h11_bad_slot_before_{name}_keeps_the_mood", own.mood == "Your mood now: good mood, relaxed."
                  " Your mood changes your tone, not the facts.", own.mood)
        # At slot 0 (00:00) the slot before is slot 47 of the day before.
        midnight = datetime(2026, 11, 11, 0, 10, tzinfo=TZ8).timestamp()
        store.moods.put("2026-11-11", status="ok", curve=_curve(s0=0.3))
        store.moods.put("2026-11-10", status="ok", curve=_curve(s47=0.0))
        own = ov.own_view(store, own_settings(), now=midnight)
        check("h11_slot_0_trend_from_the_day_before", "a little better than half an hour ago" in own.mood, own.mood)
        store.moods.put("2026-11-10", status="ok", curve='"broken"')
        own = ov.own_view(store, own_settings(), now=midnight)
        check("h11_slot_0_with_no_day_before_has_no_trend", own.mood.startswith("Your mood now: good mood, relaxed.")
              , own.mood)
        own_fill(store)
        own = ov.own_view(SyncFlaky(store, {"activities.recent"}), own_settings(), now=OWN_AT)
        found = [x for x in GRAB.lines if "Own view activities read unavailable" in x]
        check("h11_activities_failure_empties_did_only", own.did == "" and own.mood != "" and own.now != "", own)
        check("h11_activities_failure_is_a_warn_with_the_type", len(found) == 1 and found[0].startswith("WARNING")
              and "OperationalError" in found[0] and "synthetic" not in found[0], found)
        own = ov.own_view(SyncFlaky(store, {"moods.get"}), own_settings(), now=OWN_AT)
        found = [x for x in GRAB.lines if "Own view mood read unavailable" in x]
        check("h11_mood_failure_empties_mood_only", own.mood == "" and own.did != "" and own.now != "", own)
        check("h11_mood_failure_is_a_warn_with_the_type", len(found) == 1 and "OperationalError" in found[0], found)
    finally:
        store.close()


class WallLLM:
    """A model double for the 3 jobs of her own time: it keeps each request; it answers as each job expects."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.systems: list[str] = []
        self.rounds = [("", [ToolCall(id="c0", name="world", arguments={"action": "look", "args": {}})]),
                       ("I go home now.", [])]

    def _keep(self, messages) -> None:
        self.sent.append("\n".join(str(m.get("content") or "") for m in messages))
        self.systems.append(str(messages[0].get("content") or ""))

    async def chat_with_tools(self, messages, tools, **kwargs):
        self._keep(messages)
        return self.rounds.pop(0) if self.rounds else ("bye", [])

    async def chat(self, messages, **kwargs):
        self._keep(messages)
        return json.dumps({"did": "我看了看四周。", "felt": "很安静。", "tell": ""}, ensure_ascii=False)

    async def complete(self, system, user, **kwargs):
        self._keep([{"content": system}, {"content": user}])
        if kwargs.get("kind") == "diary":
            return json.dumps({"what": "", "moved": 9, "text": "今天在自己的世界里看了看。"}, ensure_ascii=False)
        return json.dumps({"observed": "The page says that a patch came out today.", "felt": "nice"})


def test_h12_the_wall() -> None:
    """Her own time gets her own view, and no member's words or name reach its prompts."""
    print("--- Section H12: the wall: a visit, a page and the evening diary read her own view, no member text ---")
    from unittest.mock import patch

    from app import diary_evening, hobby
    from app.world_time import WorldWorker

    markers = ("WALL-CHAT-5521", "WALL-MEM-5522", "WALL-NOTE-5523", "WALL-THOUGHT-5524", "WallAnn", "WALL-OWNER-5525")
    night = datetime(2026, 11, 10, 23, 30, tzinfo=TZ8).timestamp()
    page = "A patch came out today with many fixes. " * 20
    with tempfile.TemporaryDirectory() as folder:
        s = own_settings(world_enabled=True, world_dir=os.path.join(folder, "world"), data_dir=folder,
                         planner_schedule=False, diary_enabled=True, diary_evening_enabled=True,
                         diary_dir=os.path.join(folder, "diary"), searxng_base_url="http://searxng.invalid",
                         owner_ids=frozenset({ASKER}), allowed_chat_ids=frozenset({CHAT, ASKER}),
                         proactive_owner_dm=False, room_enabled=False)
        store = Store(":memory:")
        llm = WallLLM()
        try:
            own_fill(store)
            store.messages._add(CHAT, OTHER, "WallAnn", "WALL-CHAT-5521 how was your week", message_id=1, ts=OWN_AT - 60)
            store.messages._add(ASKER, ASKER, "Owner", "WALL-OWNER-5525 hi", message_id=2, ts=OWN_AT - 30)
            store.memories.add(CHAT, "WALL-MEM-5522 likes tea", weight=3, source_user_id=OTHER)
            store.profiles.touch(CHAT, OTHER, "WallAnn", "")
            store.profiles.set_note(CHAT, OTHER, "WALL-NOTE-5523")
            store.thoughts._add(CHAT, "WALL-THOUGHT-5524 ask about the trip", motivation=3, source_user_id=OTHER,
                              now=OWN_AT - 10)
            visit = asyncio.run(WorldWorker(store, llm, s, ctx=SimpleNamespace(settings=s, bot_name="Nami"),
                                            clock=lambda: OWN_AT, monotonic=lambda: 0.0).visit(OWN_AT))
            visit_texts = list(llm.sent)

            async def fake_search(*a, **k):
                return [{"url": "https://example.net/patch", "title": "patch", "content": "patch"}]

            async def fake_page(*a, **k):
                return page

            worker = hobby.HobbyWorker(store, llm, s, clock=lambda: OWN_AT, ctx=SimpleNamespace(bot_name="Nami"))
            with patch.object(hobby, "search_items", fake_search), patch.object(hobby, "page_text", fake_page), \
                    patch.object(hobby, "is_safe_public_url", lambda url: True):
                outcome = asyncio.run(worker._look_at(hobby.ACTIVITIES[2], OWN_AT))
            hobby_texts = llm.sent[len(visit_texts):]
            diary = diary_evening.DiaryEvening(store, llm, SimpleNamespace(settings=s, bot_name="Nami"), bot_id=999,
                                               clock=lambda: night)
            written = asyncio.run(diary.tick())
            diary_texts = llm.sent[len(visit_texts) + len(hobby_texts):]
            check("h12_each_job_ran", visit.saved and outcome == "saved" and written == "written"
                  and bool(visit_texts and hobby_texts and diary_texts), (visit.saved, outcome, written))
            for job, texts in (("visit", visit_texts), ("hobby", hobby_texts), ("diary", diary_texts)):
                joined = "\n".join(texts)
                check(f"h12_{job}_has_no_member_text_or_name", not any(m in joined for m in markers),
                      [m for m in markers if m in joined])
                check(f"h12_{job}_has_her_clock_and_mood", "on your clock" in joined and "Your mood now:" in joined
                      and "You are Nami." in joined, joined[:300])
            check("h12_visit_has_the_kind_of_her_last_page", "you read tech news" in visit_texts[0]
                  and "Your day outside your world (your own record):" in visit_texts[0], visit_texts[0][-1500:])
            notes = [t for t in visit_texts if "You just left your own world" in t]
            check("h12_note_has_her_own_view_too", len(notes) == 1 and "you read tech news" in notes[0]
                  and "on your clock" in notes[0], notes)
            # Web text never reaches a visit (a prompt with a tool) or its note.
            check("h12_visit_and_note_have_no_web_text", not any("graphics card" in t or "example.org" in t
                                                                 for t in visit_texts), "")
            ends = [system.rstrip().rsplit("\n\n", 1)[-1] for system in llm.systems]
            check("h12_each_system_prompt_ends_with_output_language",
                  len(ends) == len(llm.sent) and all(e.startswith("Output language:") for e in ends), ends)
        finally:
            store.close()


def test_h13_hobby_reads_its_own_view_once() -> None:
    """One read of her own view for a hobby run, also when 2 pages are opened."""
    print("--- Section H13: a hobby run reads her own view one time ---")
    from unittest.mock import patch

    from app import hobby

    store = Store(":memory:")
    calls: list[float] = []
    real = hobby.own_view

    def counted(*a, **k):
        calls.append(k.get("now", 0.0))
        return real(*a, **k)

    class TwoPages:
        def __init__(self) -> None:
            self.answers = [json.dumps({"observed": ""}), json.dumps({"observed": "A patch came out today.", "felt": "ok"})]

        async def complete(self, system, user, **kwargs):
            return self.answers.pop(0)

    async def fake_search(*a, **k):
        return [{"url": f"https://example.net/p{i}", "title": "patch", "content": "patch"} for i in (1, 2)]

    async def fake_page(*a, **k):
        return "A patch came out today with many fixes. " * 20

    try:
        s = own_settings(searxng_base_url="http://searxng.invalid")
        worker = hobby.HobbyWorker(store, TwoPages(), s, clock=lambda: OWN_AT)
        with patch.object(hobby, "search_items", fake_search), patch.object(hobby, "page_text", fake_page), \
                patch.object(hobby, "is_safe_public_url", lambda url: True), patch.object(hobby, "own_view", counted):
            outcome = asyncio.run(worker._look_at(hobby.ACTIVITIES[2], OWN_AT))
        check("h13_two_pages_and_one_own_view_read", outcome == "saved" and calls == [OWN_AT], (outcome, calls))
    finally:
        store.close()


def test_h14_task_text_from_a_prompt_file() -> None:
    """The task text of the hobby page and of the evening diary is an English file in
    `prompts/en/`, joined under her head by `prompt_files.build_task` (synthetic names)."""
    print("--- Section H14: the task text of a job of her own time is a prompt file ---")
    from app import prompt_files
    from app.diary_evening import evening_prompt
    from app.hobby import hobby_prompt

    own = ov.OwnState(now="Now: a synthetic clock line.", mood="Your mood now: calm.")
    head = ov.own_head("Nami", own)
    page = hobby_prompt("the patch notes of a game h14", "zh", name="Nami", own=own)
    check("h14_hobby_head_then_task", page.startswith(head + "\nThis is your own free time."), page[:300])
    check("h14_hobby_task_has_the_subject", "to look at the patch notes of a game h14." in page, page)
    check("h14_hobby_braces_of_the_file", 'write {"observed": ""}.' in page, page)
    check("h14_hobby_ends_with_the_language", page.splitlines()[-2:][0] == "Output language:"
          and page.splitlines()[-1].startswith('Write the values of "observed" and "felt" in '), page[-200:])
    diary = evening_prompt("zh", "Nami", own=own)
    check("h14_diary_head_then_task", (head + "\n\nThis is your own time in the evening.") in diary, diary[:600])
    check("h14_diary_braces_of_the_file", '{"what": "the thing, in a few words, or empty", "moved": a number from 0 to 10,' in diary, diary)
    check("h14_diary_ends_with_the_language", diary.splitlines()[-2:][0] == "Output language:"
          and diary.splitlines()[-1].startswith("Write the text in "), diary[-200:])
    try:
        prompt_files.build_task("no_such_task_h14.txt", head=head, locale="zh", values="the text")
        missing = None
    except OSError as exc:
        missing = str(exc)
    check("h14_missing_task_file_raises", missing == "prompt file no_such_task_h14.txt is missing", missing)


def _loaded_by(module: str) -> set[str]:
    """The modules of the app that a new interpreter loads for `import <module>` (the import graph, measured)."""
    code = "import importlib, sys; importlib.import_module(sys.argv[1]); print(' '.join(sorted(sys.modules)))"
    done = subprocess.run([sys.executable, "-c", code, module], cwd=ROOT, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": ROOT}, check=False)
    if done.returncode != 0:
        return {f"<import of {module} raised: {done.stderr.strip().splitlines()[-1:]}>"}
    return {name for name in done.stdout.split() if name == "app" or name.startswith("app.")}


# The world job and its parts: her state reads her world only through the record (app/her_record.py).
WORLD_JOB = ("app.world_chat", "app.world_time", "app.world_gates", "app.world_note", "app.world_prompt", "app.world_room",
             "app.phone_time", "app.hobby", "app.tools")


def test_h15_her_state_loads_no_world_job() -> None:
    print("--- Section H15: her state reads the record of her own time, not the world job ---")
    loaded = _loaded_by("app.her_state")
    check("h15_her_state_imports", "app.her_state" in loaded and "app.her_record" in loaded, sorted(loaded))
    found = sorted(name for name in loaded if name in WORLD_JOB or name.startswith("<"))
    check("h15_her_state_loads_no_world_job", found == [], found)
    found = sorted(name for name in _loaded_by("app.her_record") if name in WORLD_JOB or name.startswith("<")
                   or name in ("app.her_state", "app.feelings"))
    check("h15_the_record_loads_no_world_job_and_no_reply", found == [], found)


# Her own time reads her own view and writes the record: it loads no reply code and no feelings.
REPLY_SIDE = ("app.her_state", "app.feelings", "app.proactive", "app.handlers")


def test_h16_her_own_time_loads_no_reply_and_no_feelings() -> None:
    print("--- Section H16: her own time reads her clock and mood, not her state for a reply or her feelings ---")
    for job in ("app.world_time", "app.world_chat", "app.phone_time", "app.hobby", "app.diary_evening"):
        loaded = _loaded_by(job)
        found = sorted(name for name in loaded if name.startswith("<") or any(
            name == side or name.startswith(side + ".") for side in REPLY_SIDE))
        check(f"h16_{job}_loads_no_reply_and_no_feelings", job in loaded and found == [], found)
    found = sorted(name for name in _loaded_by("app.own_view") if name in WORLD_JOB or name.startswith("<")
                   or name in REPLY_SIDE)
    check("h16_own_view_loads_no_world_job_and_no_reply", found == [], found)


def test_h17_a_linked_address() -> None:
    """The second address check of `attach_link` refuses a page on its own, and the address that
    she sends has no tracking keys and no fragment. (Synthetic addresses.)"""
    print("\n--- H17: the address of a linked page ---")
    for n, bad in enumerate(("javascript:alert(1)", "http://10.0.0.1/a", "http://localhost/a", "https://user:pw@example.org/a")):
        out, chosen = her_state.attach_link(["看这个 h17"], "看这个[[link:a1]] h17", [("a1", bad)],
                                            bubbles=lambda text: 1, topic="reply", chat_id=-100123)
        check(f"h17_refused_{n}", out == ["看这个 h17"] and chosen == "", f"{out} {chosen}")
    out, chosen = her_state.attach_link(["看这个 h17"], "看这个[[link:a1]] h17", [("a1", "https://example.org/a")],
                                        bubbles=lambda text: 1, topic="reply", chat_id=-100123)
    check("h17_public_page_is_linked", out == ["看这个 h17\nhttps://example.org/a"] and chosen == "a1", f"{out} {chosen}")
    now = time.time()
    row = {"id": 7, "kind": "browse", "observed": "a page h17", "started_at": now - 60,
           "source_url": "https://example.org/p?x=1&utm_source=feed&fbclid=abc"}
    check("h17_tracking_keys_removed", her_state.activity_links([row], now=now) == (("a7", "https://example.org/p?x=1"),),
          str(her_state.activity_links([row], now=now)))
    for kept in ("https://example.org/s?a=1;b=2", "https://example.org/p?a&b=", "https://example.org/p#/route/x",
                 "https://example.org/r?ref=v2", "https://example.org/q?q=a/b?c%20d"):
        check(f"h17_address_keeps_its_bytes_{kept[-4:]}", her_state.without_tracking(kept) == kept,
              her_state.without_tracking(kept))
    check("h17_fragment_is_kept", her_state.without_tracking("https://example.org/p?utm_source=x#/r") ==
          "https://example.org/p#/r", her_state.without_tracking("https://example.org/p?utm_source=x#/r"))
    # The front page of a site shows other things some hours later: she tells what she read there with no link.
    for page, given in (("https://example.org", False), ("https://example.org/", False), ("https://example.org/?lang=en", False),
                        ("https://example.org/?utm_source=feed&hl=de", False), ("https://example.org/?p=12", True),
                        ("https://example.org/?lang=en&id=3", True), ("https://example.org/#/news/3", True), ("https://example.org/en", True)):
        links = her_state.activity_links([{**row, "source_url": page}], now=now)
        check(f"h17_front_page_{page[19:] or 'bare'}", bool(links) == given, str(links))
    # She wrote the address with its tracking keys herself: the page is not added a second time.
    own = "看https://example.org/p?utm_source=x&x=1了 h17"
    out, chosen = her_state.attach_link([own], f"{own}[[link:a7]]", [("a7", "https://example.org/p?x=1")],
                                        bubbles=lambda text: 1, topic="reply", chat_id=-100123)
    check("h17_her_own_address_is_not_added_again", out == [own] and chosen == "a7", f"{out} {chosen}")
    out, _chosen = her_state.attach_link(["看https://example.org/page2 h17"], "看https://example.org/page2 h17[[link:a7]]",
                                         [("a7", "https://example.org/p")], bubbles=lambda text: 1, topic="reply",
                                         chat_id=-100123)
    check("h17_other_address_is_not_the_page", out == ["看https://example.org/page2 h17\nhttps://example.org/p"], str(out))


def main() -> int:
    print("=== Domain Test Suite: her state (test_suite_her_state.py) ===")
    os.environ.setdefault("BOT_LOCALE", "zh")
    test_h1_parts_and_render()
    test_h2_each_part_fails_alone()
    test_h3_privacy_and_muted()
    test_h4_planner_gate()
    test_h5_one_clock_for_all_parts()
    test_h6_unknown_part_and_read_failures()
    test_h7_failed_reads_are_warnings()
    test_h8_where_and_wants()
    test_h9_a_summary_that_cannot_be_read()
    test_h10_own_view_parts()
    test_h11_own_view_bad_values_and_failures()
    test_h12_the_wall()
    test_h13_hobby_reads_its_own_view_once()
    test_h14_task_text_from_a_prompt_file()
    test_h15_her_state_loads_no_world_job()
    test_h16_her_own_time_loads_no_reply_and_no_feelings()
    test_h17_a_linked_address()
    print(f"\nHER STATE SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
