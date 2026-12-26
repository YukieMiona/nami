#!/usr/bin/env python3
"""Compare the model requests of her callers before and after a change.

This program calls no model and no network. It runs synthetic cases through the real
code of 5 callers with a fake model, a fixed clock and a seeded `random`. It records
each model request (the full messages, the tool specs and the call settings) and what
the code sent or saved. It prints one SHA-256 for each caller and one in total.

The callers:

- `reply`: a reply through `core._flush` with the `tests/doubles/replykit.py` doubles (18 cases);
- `first_message`: the first message of her own accord (`ProactiveWorker._compose`) in a
  group and in the owner's private chat, with notes, activities and memories;
- `visit`: 2 visits to her world (`WorldWorker.visit`) with a scripted model;
- `hobby`: 4 runs of the hobby job with a fake search and a fake page;
- `diary`: one evening diary (`DiaryEvening.tick`).

A step "with no change of behavior" must give the same hashes on `main` and on the
branch. Run it in the test image, from the folder of the code under test:

    python tests/eval/prompt_compare.py                # the hashes
    python tests/eval/prompt_compare.py --dump out.json  # also the records

`--only reply,visit` runs only some callers (the total is then for those callers).
All IDs, names and texts are synthetic.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as _dt_mod
import hashlib
import json
import logging
import os
import random
import re
import sys
import tempfile
import time as _time_mod
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_LOCALE", "zh")

import app.diary_evening as diary_evening
import app.follow_up as follow_up
import app.her_record as her_record
import app.hobby as hobby
import app.proactive as proactive
import app.world_time as world_time
from app.db import Store
from app.handlers import core
from app.llm_types import LLMError, ToolCall
from app.pacing import Pacing
from app.quotes import Quote
from tests.doubles import replykit as kit

# ---------------------------------------------------------------- fixed clock
_REAL_DT = _dt_mod.datetime
_REAL_DATE = _dt_mod.date
FIXED = _REAL_DT(2026, 11, 12, 6, 20, 30, tzinfo=_dt_mod.UTC).timestamp()  # 14:20:30 at UTC+8
_clock = {"t": FIXED}


def _fake_time() -> float:
    _clock["t"] += 1e-6
    return _clock["t"]


class FrozenDatetime(_REAL_DT):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(_fake_time(), tz)

    @classmethod
    def utcnow(cls):
        return cls.fromtimestamp(_fake_time(), _dt_mod.UTC).replace(tzinfo=None)

    @classmethod
    def today(cls):
        return cls.fromtimestamp(_fake_time())


class FrozenDate(_REAL_DATE):
    @classmethod
    def today(cls):
        return FrozenDatetime.now().date()


def freeze_clock() -> None:
    """Replace `time.time` and the `datetime` and `date` names of the app modules. Import the modules first.

    The `datetime` module itself stays as it is: the `holidays` package builds `date` objects from it."""
    _time_mod.time = _fake_time
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "app" or name.startswith("app.") or name == "tests.doubles.replykit"):
            continue
        if getattr(module, "datetime", None) is _REAL_DT:
            module.datetime = FrozenDatetime
        if getattr(module, "date", None) is _REAL_DATE:
            module.date = FrozenDate


def reset_clock(seed: int) -> None:
    _clock["t"] = FIXED
    random.seed(seed)


# ---------------------------------------------------------------- the fake model
_SKIP_KWARGS = {"deadline", "on_text", "on_delta"}  # clock readings and callbacks, not part of the request


def _plain(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return repr(value)


class RecLLM(kit.FakeLLM):
    """A model double that keeps a deep copy of each request: the messages, the tool specs and the call settings.

    `answers` is a list of texts for `chat`, `stream` and `complete`, used in order (the last one repeats).
    `rounds` is a list of `(text, [ToolCall])` for `chat_with_tools`; after the last one it gives `("bye", [])`.
    """

    def __init__(self, answer: str = "嗯", *, answers: list[str] | None = None, rounds: list[Any] | None = None,
                 fail: bool = False) -> None:
        super().__init__(answer)
        self.calls: list[dict] = []
        self.answers = list(answers or [])
        self.rounds = list(rounds or [])
        self.fail = fail

    def _text(self) -> str:
        if self.answers:
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return self.answer

    def _note(self, via: str, messages: Any, tools: Any = None, **kwargs: Any) -> None:
        settings = {k: _plain(v) for k, v in kwargs.items() if k not in _SKIP_KWARGS}
        self.calls.append({"via": via, "messages": copy.deepcopy(_plain(messages)),
                           "tools": copy.deepcopy(_plain(tools or [])), "settings": settings})
        if isinstance(messages, list):
            self.prompts.append(messages)

    async def chat(self, messages, **kwargs):
        self._note("chat", messages, **kwargs)
        if self.fail:
            raise LLMError("HTTP 503 synthetic")
        return self._text()

    async def stream(self, messages, on_text=None, **kwargs):
        self._note("stream", messages, **kwargs)
        if self.fail:
            raise LLMError("HTTP 503 synthetic")
        return self._text()

    async def chat_with_tools(self, messages, tools, **kwargs):
        self._note("tools", messages, tools, **kwargs)
        self.offered.extend(spec["function"]["name"] for spec in tools)
        if self.fail:
            raise LLMError("HTTP 503 synthetic")
        if self.rounds:
            return self.rounds.pop(0)
        return ("bye", []) if self.answer == "嗯" else (self.answer, [])

    async def complete(self, system, user, **kwargs):
        self._note("complete", [{"role": "system", "content": system}, {"role": "user", "content": user}], **kwargs)
        self.completes.append((system, user))
        if self.fail:
            raise LLMError("HTTP 503 synthetic")
        return self._text()


HALL, OTHER, OWNER = -100801, -100802, 111
_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s)\b")


def _norm_log(line: str) -> str:
    """A log line without its times and without the random turn ID at its end."""
    return _NUM_RE.sub(r"N\2", kit.TURN_TAG.sub("", line))


def base_settings(**over: Any):
    values = {
        "owner_ids": frozenset({OWNER}), "allowed_chat_ids": frozenset({HALL, OTHER, OWNER, 222}),
        "allow_any_chat": False, "segment_delay_min": 0.0, "segment_delay_max": 0.0, "sticker_enabled": False,
        "stream_enabled": False, "reply_delay_enabled": False, "tz_name": "", "tz_offset": 8, "memory_vector_enabled": False,
    }
    values.update(over)
    return kit.settings(**values)


# ---------------------------------------------------------------- caller 1: the reply
def run_flush(settings, chat, turns, *, earlier=(), llm=None, setup=None, prepare=None, bot_id=999) -> dict:
    """One reply through `core._flush`; like `replykit.reply_once`, with a quote and a media kind for a turn.

    `setup(store, now)` runs before the `earlier` rows are added; `prepare(ctx, now)` runs before the flush."""
    store = Store(":memory:")
    llm = llm or RecLLM()
    bot = kit.FakeBot(bot_id=bot_id)
    now = _time_mod.time()
    if setup is not None:
        setup(store, now)
    for row in earlier:
        store.messages._add(chat.id if row.chat_id is None else row.chat_id, row.user_id, row.name, row.text,
                          message_id=row.message_id, ts=now - row.ago)
    ctx = core.AppContext(store=store, llm=llm, memory=AsyncMock(), settings=settings,
                          bot_id=bot_id, bot_username="NamiBot", started_at=now - 100.0)
    pending = []
    for one in turns:
        message = kit.fake_message(one["text"], chat, one["user_id"], one["name"], message_id=one["message_id"],
                                   **dict(one.get("fields", {})))
        pending.append(core.PendingTurn(
            message=message, row_id=one["message_id"], direct=one.get("direct", True), quote=one.get("quote"),
            media_kind=one.get("media_kind", ""), text=one["text"], stored=one.get("stored", one["text"]),
            at=_time_mod.time(),
        ))
    ctx.state(chat.id).pending = pending
    if prepare is not None:
        prepare(ctx, now)
    lines = kit._Lines()
    loggers = [logging.getLogger(name) for name in kit.LOGGERS]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(lines)
        lg.setLevel(logging.INFO)
    try:
        asyncio.run(core._flush(ctx, bot, chat.id))
        rows = [r.get("text") for r in store.messages.recent(chat.id, 50) if int(r.get("user_id") or 0) == bot_id]
    finally:
        for lg, level in zip(loggers, levels, strict=True):
            lg.removeHandler(lines)
            lg.setLevel(level)
        store.close()
    sends = []
    for s in bot.sends:
        target = s.kwargs.get("reply_parameters")
        sends.append({"chat": s.chat_id, "text": s.text,
                      "quote_id": int(getattr(target, "message_id", 0) or 0) if target is not None else 0})
    return {
        "requests": llm.calls, "sends": sends, "stickers": bot.stickers,
        "log": [_norm_log(x) for x in lines.lines], "her_rows": rows,
    }


def turn(text, user_id, name, message_id, **kw) -> dict:
    return {"text": text, "user_id": user_id, "name": name, "message_id": message_id, **kw}


def reply_records() -> dict[str, Any]:
    out: dict[str, Any] = {}
    priv, hall, owner_chat = kit.chat(222, None), kit.chat(HALL, "Game Hall"), kit.chat(OWNER, None)
    earlier_hall = [kit.Row(333, "Ren", "火锅店几点关门 cmp", message_id=810, ago=300),
                    kit.Row(999, "Nami", "十点吧 cmp", message_id=811, ago=290),
                    kit.Row(444, "Kai", "哈哈哈 cmp", message_id=812, ago=200)]

    def case(name: str, seed: int, fn: Any) -> None:
        reset_clock(seed)
        try:
            out[name] = fn()
        except Exception as exc:  # the comparison records it; both sides must agree
            out[name] = {"exception": type(exc).__name__, "text": str(exc)[:200]}

    case("a1_private_direct", 1, lambda: run_flush(
        base_settings(), priv, [turn("你今天干嘛了 cmp", 222, "Mio", 701)],
        earlier=[kit.Row(222, "Mio", "早上好 cmp", message_id=690, ago=900),
                 kit.Row(999, "Nami", "早 cmp", message_id=691, ago=880)], llm=RecLLM("没干嘛 cmp")))
    case("a2_group_mention", 2, lambda: run_flush(
        base_settings(), hall, [turn("@NamiBot 晚上吃什么 cmp", 222, "Mio", 813)],
        earlier=earlier_hall, llm=RecLLM("火锅 cmp")))
    case("a3_group_join_not_asked", 3, lambda: run_flush(
        base_settings(), hall, [turn("今天的比赛看了吗 cmp", 222, "Mio", 814, direct=False)],
        earlier=earlier_hall, llm=RecLLM("看了 cmp")))
    quoted = kit.fake_message("火锅店几点关门 cmp", hall, 333, "Ren", message_id=810)
    case("a4_quoted_message", 4, lambda: run_flush(
        base_settings(), hall,
        [turn("@NamiBot 你说呢 cmp", 222, "Mio", 815, quote=Quote(author="Ren", text="火锅店几点关门 cmp"),
              fields={"reply_to_message": quoted})], earlier=earlier_hall, llm=RecLLM("十点 cmp")))

    def mem_setup(store, now):
        store.profiles.touch(HALL, 222, "Mio", "")
        store.profiles.set_note(HALL, 222, "爱爬山 cmp")
        store.profiles.touch(HALL, 333, "Ren", "")
        store.profiles.set_note(HALL, 333, "爱吃辣 cmp")
        store.memories.add(HALL, "Mio 喜欢爬山和猫 cmp", weight=3, source_user_id=222)
        store.memories.add(HALL, "Ren 养了一只猫 cmp", weight=3, source_user_id=333)
        store.summaries.add(HALL, 1, 30, "2026-11-11", "大家聊了周末的计划 cmp", 5, 200)

    case("a5_memories_and_profile", 5, lambda: run_flush(
        base_settings(), hall, [turn("@NamiBot 猫 爬山 cmp", 222, "Mio", 816)],
        earlier=earlier_hall, setup=mem_setup, llm=RecLLM("猫很可爱 cmp")))

    def state_setup(store, now):
        mem_setup(store, now)
        store.activities.add("news", "看到一条关于新显卡的消息 cmp", felt="有点心动", hours=24, now=now - 3600)
        store.activities.add("rest", "", hours=24, now=now - 1800)
        store.thoughts._add(HALL, "想问 Mio 爬山的事 cmp", motivation=6, source_user_id=222)

    case("a5b_activities_and_notes", 51, lambda: run_flush(
        base_settings(hobby_enabled=True), hall, [turn("@NamiBot 你刚才在干嘛 cmp", 222, "Mio", 821)],
        earlier=earlier_hall, setup=state_setup, llm=RecLLM("看新闻 cmp")))
    case("a6_tools_on_owner_private", 6, lambda: run_flush(
        base_settings(tools_enabled=True, searxng_base_url="http://searxng.invalid"), owner_chat,
        [turn("上次说了什么 cmp", OWNER, "Yu", 702)],
        earlier=[kit.Row(OWNER, "Yu", "昨天的电影 cmp", message_id=692, ago=600)], llm=RecLLM("说了电影 cmp")))
    case("a6b_tools_on_group", 61, lambda: run_flush(
        base_settings(tools_enabled=True, searxng_base_url="http://searxng.invalid"), hall,
        [turn("@NamiBot 查一下 cmp", 222, "Mio", 817)], earlier=earlier_hall, llm=RecLLM("好 cmp")))

    def optout_setup(store, now):
        mem_setup(store, now)
        store.forgetme.set(333, True)

    case("a8_forgetme_member", 8, lambda: run_flush(
        base_settings(), hall, [turn("@NamiBot 猫 cmp", 222, "Mio", 819)],
        earlier=earlier_hall, setup=optout_setup, llm=RecLLM("猫 cmp")))

    def other_setup(store, now):
        store.messages._add(OTHER, 333, "Ren", "另一个群的话 cmp", message_id=860, ts=now - 60)
        store.messages._add(OTHER, 999, "Nami", "我在另一个群说的 cmp", message_id=861, ts=now - 50)

    case("a9_other_chats", 9, lambda: run_flush(
        base_settings(self_across_chats=True), hall, [turn("@NamiBot 在吗 cmp", 222, "Mio", 820)],
        earlier=earlier_hall, setup=other_setup, llm=RecLLM("在 cmp")))
    case("a12_batch_of_three", 12, lambda: run_flush(
        base_settings(), hall,
        [turn("周末去哪里爬山 cmp", 222, "Mio", 40), turn("火锅店几点关门 cmp", 333, "Ren", 41),
         turn("@NamiBot 哈哈 cmp", 444, "Kai", 42)],
        earlier=earlier_hall, llm=RecLLM("[[reply:#40]] 西山|||#41) 十点")))

    # The summary of her world in process memory (the world job keeps it). A group reply has
    # the line of where she is; a reply to the owner in a private chat has also what she wants there.
    def world_setup(store, now):
        her_record.remember(her_record.Summary(
            last_visit=now - 2 * 3600, place="Old oak cmp", goal="a small garden by home cmp",
            wishes=(("see the sapling as a tree cmp", now - 26 * 3600), ("build a bench cmp", now - 3 * 3600))))

    try:
        case("a13_world_where_group", 13, lambda: run_flush(
            base_settings(world_enabled=True), hall, [turn("@NamiBot 你在干嘛 cmp", 222, "Mio", 822)],
            earlier=earlier_hall, setup=world_setup, llm=RecLLM("刚从那边回来 cmp")))
        case("a14_world_wants_owner_private", 14, lambda: run_flush(
            base_settings(world_enabled=True), owner_chat, [turn("接下来想做什么 cmp", OWNER, "Yu", 703)],
            earlier=[kit.Row(OWNER, "Yu", "早 cmp", message_id=693, ago=600)], setup=world_setup,
            llm=RecLLM("想做个长椅 cmp")))
    finally:
        her_record.clear_summary()

    # The state lines that only a reply has, 2 rules, and a history longer than the numbered tail.
    case("a15_owner_closeness", 15, lambda: run_flush(
        base_settings(owner_closeness=True), owner_chat, [turn("我回来了 cmp", OWNER, "Yu", 704)],
        earlier=[kit.Row(OWNER, "Yu", "早 cmp", message_id=694, ago=600)], llm=RecLLM("欢迎回来 cmp")))

    def lively(ctx, now):
        state = ctx.state(HALL)
        state.arousal_tracker.stimulate(0.6, now)
        state._pacing = Pacing(since_reply=40)  # 40 member lines since her last line
        state.last_felt = ("warm", now - 60, 333, "Ren")

    case("a16_group_vibe_feelings_and_tint", 16, lambda: run_flush(
        base_settings(planner_enabled=True, planner_mood=True), hall, [turn("@NamiBot 来聊天 cmp", 222, "Mio", 823)],
        earlier=earlier_hall, setup=state_setup, prepare=lively, llm=RecLLM("来了 cmp")))

    def away_setup(store, now):
        # Row 1: the member, 5 days ago. Row 3: the message that she answers (its row ID is the ID of the turn).
        store.messages._add(HALL, 222, "Mio", "下周见 cmp", message_id=830, ts=now - 5 * 86400)
        store.messages._add(HALL, 333, "Ren", "好 cmp", message_id=831, ts=now - 5 * 86400 + 60)
        store.messages._add(HALL, 222, "Mio", "@NamiBot 我回来了 cmp", message_id=832, ts=now - 5)

    case("a17_member_came_back", 17, lambda: run_flush(
        base_settings(planner_enabled=True), hall, [turn("@NamiBot 我回来了 cmp", 222, "Mio", 3)],
        setup=away_setup, llm=RecLLM("好久不见 cmp")))

    def owner_other_setup(store, now):
        other_setup(store, now)
        store.messages._add(HALL, 333, "Ren", "大厅里的话 cmp", message_id=870, ts=now - 40)
        # The names of her groups (`store.group_titles`): this case gives 2.
        store.group_titles.remember(HALL, "Game Hall")
        store.group_titles.remember(OTHER, "Side Room")

    case("a18_private_with_two_rules", 18, lambda: run_flush(
        base_settings(self_across_chats=True), owner_chat, [turn("群里在聊什么 cmp", OWNER, "Yu", 705)],
        earlier=[kit.Row(OWNER, "Yu", "早 cmp", message_id=695, ago=600)], setup=owner_other_setup,
        llm=RecLLM("在聊火锅 cmp")))
    long_hall = [kit.Row(333 if i % 2 else 444, "Ren" if i % 2 else "Kai", f"第 {i} 句 cmp", message_id=880 + i,
                         ago=900 - 30 * i) for i in range(16)]
    case("a19_history_longer_than_the_tail", 19, lambda: run_flush(
        base_settings(), hall, [turn("@NamiBot 第几句了 cmp", 222, "Mio", 899)],
        earlier=long_hall, llm=RecLLM("[[reply:#885]] 第五句 cmp")))
    return out


# ---------------------------------------------------------------- caller 2: the first message
def first_message_records() -> dict[str, Any]:
    out: dict[str, Any] = {}

    def one(name: str, seed: int, chat_id: int) -> None:
        reset_clock(seed)
        store = Store(":memory:")
        llm = RecLLM("在忙吗 cmp")
        try:
            now = _time_mod.time()
            settings = base_settings(hobby_enabled=True, proactive_owner_dm=True)
            for ago, uid, who, text in ((3000, 222, "Mio", "晚点聊 cmp"), (2900, 999, "Nami", "好 cmp"),
                                        (2800, 333, "Ren", "火锅 cmp")):
                store.messages._add(chat_id, uid, who, text, message_id=int(1000 + ago // 100), ts=now - ago)
            store.memories.add(chat_id, "Mio 喜欢爬山 cmp", weight=3, source_user_id=222)
            store.summaries.add(chat_id, 1, 30, "2026-11-11", "聊了周末的计划 cmp", 5, 200)
            store.activities.add("news", "看到一条关于新显卡的消息 cmp", felt="有点心动", hours=24, now=now - 3600)
            store.activities.add("rest", "", hours=24, now=now - 1800)
            store.thoughts._add(chat_id, "想问爬山的事 cmp", motivation=6, source_user_id=222)
            ctx = SimpleNamespace(bot_name="Nami", state=core.AppContext(
                store=store, llm=llm, memory=AsyncMock(), settings=settings, bot_id=999,
                bot_username="NamiBot", started_at=now - 100.0).state)
            worker = proactive.ProactiveWorker(store=store, llm=llm, settings=settings, ctx=ctx, bot=kit.FakeBot())
            thoughts = worker._thoughts(chat_id, now)
            raw = asyncio.run(worker._compose(chat_id, now, thoughts))
            follower = follow_up.FollowUpWorker(store=store, llm=llm, settings=settings, ctx=ctx, bot=kit.FakeBot(),
                                                  pause=worker.pause)
            follow = asyncio.run(follower._compose(
                chat_id, now, None, prompt=follower._follow_up_prompt(chat_id, 600.0, "en"), kind="follow_up"))
            out[name] = {"requests": llm.calls, "raw": raw, "follow": follow,
                         "thoughts": [t["text"] for t in thoughts]}
        finally:
            store.close()

    one("group", 21, HALL)
    one("owner_private", 22, OWNER)
    return out


# ---------------------------------------------------------------- caller 3: the world visit
def _world_settings(folder: str, **over: Any) -> SimpleNamespace:
    base = {
        "world_enabled": True, "world_dir": os.path.join(folder, "world"), "data_dir": folder,
        "world_gap_minutes": 45, "world_visits_per_day": 12, "world_steps_per_visit": 8, "tz_name": "", "tz_offset": 8.0,
        "planner_hour": 4, "planner_schedule": False, "muted_names": (), "proactive_owner_dm": False,
        "owner_ids": frozenset(), "cost_gate": "off", "cost_budget_daily": 0.0, "cost_prices": {},
        "hobby_enabled": False, "persona_tone": "",
    }
    return SimpleNamespace(**{**base, **over})


def _call(action: str, args: Any, n: int) -> ToolCall:
    return ToolCall(id=f"c{n}", name="world", arguments={"action": action, "args": args})


class _Rng:
    def random(self) -> float:
        return 0.0


def visit_records() -> dict[str, Any]:
    reset_clock(31)
    out: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="pcmp-world-") as folder:
        settings = _world_settings(folder)
        store = Store(":memory:")
        clock = [FIXED]
        llm = RecLLM(rounds=[
            ("", [_call("plant", {"item": "sapling", "dir": "east"}, 0)]),
            ("", [_call("move", {"dir": "north", "steps": 2}, 1), _call("look", {}, 2)]),
            ("", [_call("set_goal", {"goal": "a small garden by home", "wish": "see the sapling as a tree"}, 3)]),
            ("I go home now.", []),
            ("", [_call("look", {}, 4)]),
            ("Done for now.", []),
        ], answers=[json.dumps({"did": "我在家东边种了一棵树苗 cmp", "felt": "很安静", "tell": ""}, ensure_ascii=False)])
        try:
            worker = world_time.WorldWorker(store, llm, settings, rng=_Rng(), clock=lambda: clock[0],
                                            monotonic=lambda: 0.0)
            visits = []
            for _ in range(2):
                visit = asyncio.run(worker.visit(clock[0]))
                visits.append({"steps": [[s.action, _plain(s.args), s.result] for s in visit.steps],
                               "goal": visit.goal, "note": _plain(vars(visit.note)), "end": visit.end})
                clock[0] += 45 * 60
            rows = [{k: v for k, v in r.items() if k in ("kind", "observed", "felt")}
                    for r in store.activities.since(0)]
            out["visits"] = {"requests": [_scrub(c, folder) for c in llm.calls], "visits": visits, "activities": rows}
        finally:
            store.close()
    return out


def _scrub(value: Any, folder: str) -> Any:
    """The record with the temporary folder name replaced, so that the hash does not depend on it."""
    return json.loads(json.dumps(value, ensure_ascii=False).replace(folder, "<tmp>"))


# ---------------------------------------------------------------- caller 4: the hobby run
def hobby_records() -> dict[str, Any]:
    reset_clock(41)
    out: dict[str, Any] = {}
    page = "今天的比赛结果是 3 比 1，球队赢下了第二场。" + "详细的赛后报道。" * 30

    async def fake_search(base_url: str, query: str, *a: Any, **k: Any) -> list[dict]:
        return [{"url": f"https://example.org/a-{len(query)}-{len(base_url)}", "title": "t", "content": query}]

    async def fake_page(url: str, *a: Any, **k: Any) -> str:
        return page

    store = Store(":memory:")
    llm = RecLLM(answers=[json.dumps({"observed": "比赛 3 比 1 结束 cmp", "felt": "挺开心"}, ensure_ascii=False)])
    try:
        settings = base_settings(hobby_enabled=True, searxng_base_url="http://searxng.invalid", hobby_per_day=9,
                                 planner_schedule=False)
        clock = [FIXED]
        worker = hobby.HobbyWorker(store, llm, settings, rng=random.Random(7), clock=lambda: clock[0])
        outcomes = []
        with patch.object(hobby, "search_items", fake_search), patch.object(hobby, "page_text", fake_page), \
                patch.object(hobby, "is_safe_public_url", lambda url: True):
            for _ in range(4):
                clock[0] += 3 * 3600
                worker._next_try = 0.0
                outcomes.append(asyncio.run(worker.tick()))
        rows = [{k: r.get(k) for k in ("kind", "observed", "felt")} for r in store.activities.since(0)]
        out["hobby"] = {"requests": llm.calls, "outcomes": outcomes, "activities": rows}
    finally:
        store.close()
    return out


# ---------------------------------------------------------------- caller 5: the evening diary
def diary_records() -> dict[str, Any]:
    reset_clock(51)
    out: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="pcmp-diary-") as folder:
        store = Store(":memory:")
        answer = json.dumps({"what": "树苗", "moved": 9, "text": "今天看了新闻，还种了一棵树苗 cmp"}, ensure_ascii=False)
        llm = RecLLM(answers=[answer])
        try:
            night = _REAL_DT(2026, 11, 12, 15, 30, 0, tzinfo=_dt_mod.UTC).timestamp()  # 23:30 at UTC+8
            clock = [night]
            settings = base_settings(diary_enabled=True, diary_evening_enabled=True, planner_schedule=False,
                                     diary_dir=os.path.join(folder, "diary"), hobby_enabled=True)
            store.activities.add("news", "看到一条关于新显卡的消息 cmp", felt="有点心动", hours=24, now=night - 7200)
            store.activities.add("rest", "", hours=24, now=night - 3600)
            store.messages._add(HALL, 999, "Nami", "今天好冷 cmp", message_id=5001, ts=night - 5000)
            store.messages._add(HALL, 222, "Mio", "是啊 cmp", message_id=5002, ts=night - 4900)
            diary = diary_evening.DiaryEvening(
                store, llm, SimpleNamespace(settings=settings, bot_name="Nami"), bot_id=999, clock=lambda: clock[0])
            outcome = asyncio.run(diary.tick())
            files = sorted(p.name for p in Path(settings.diary_dir).glob("*")) if os.path.isdir(settings.diary_dir) else []
            text = "".join(p.read_text(encoding="utf-8") for p in sorted(Path(settings.diary_dir).glob("*"))) if files else ""
            out["diary"] = {"requests": llm.calls, "outcome": outcome, "files": files, "text": text}
        finally:
            store.close()
    return out


CALLERS = {
    "reply": reply_records,
    "first_message": first_message_records,
    "visit": visit_records,
    "hobby": hobby_records,
    "diary": diary_records,
}


def digest(record: Any) -> str:
    text = json.dumps(record, sort_keys=True, ensure_ascii=False, default=repr)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="callers to run, separated by commas (default: all)")
    parser.add_argument("--dump", default="", help="write the records to this JSON file")
    args = parser.parse_args()
    names = [n for n in args.only.split(",") if n] or list(CALLERS)
    unknown = [n for n in names if n not in CALLERS]
    if unknown:
        print(f"Unknown callers: {unknown}; choose from {list(CALLERS)}")
        return 2
    freeze_clock()
    records = {name: CALLERS[name]() for name in names}
    hashes = {name: digest(record) for name, record in records.items()}
    for name, value in hashes.items():
        print(f"{name:<14} {value}")
    print(f"{'total':<14} {digest(hashes)}")
    if args.dump:
        Path(args.dump).write_text(json.dumps(records, sort_keys=True, ensure_ascii=False, indent=1, default=repr),
                                   encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
