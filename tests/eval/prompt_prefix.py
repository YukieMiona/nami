#!/usr/bin/env python3
"""Measure the start that the reply requests share, for the prefix cache of the model endpoint.

The endpoint reuses a cached prompt prefix only when the start of a request is the same as the start
of an earlier request. This program calls no model and no network. It runs 4 synthetic replies
through `core._flush` with the doubles of `prompt_compare.py` (a fake model and a fixed clock):

- `group_1`, `group_2`: 2 consecutive turns of one group, 4 minutes apart;
- `private_1`, `private_2`: 2 consecutive turns of one private chat, 4 minutes apart.

For each pair it prints the length in characters of the common start of the 2 reply requests (the
messages in order, each as `role:content`), and the section of the system message where the 2
requests become different. It also prints the characters of each request, and the SHA-256 of each
section of the system message, sorted: an order change gives the same sorted list.

Run it in the test image, from the folder of the code under test:

    python tests/eval/prompt_prefix.py           # the table
    python tests/eval/prompt_prefix.py --json    # the same numbers as JSON
    python tests/eval/prompt_prefix.py --cases   # also the sections of the reply cases of prompt_compare.py

All IDs, names and texts are synthetic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_LOCALE", "zh")

import app.prompt_builder as prompt_builder
from tests.doubles import replykit as kit
from tests.eval import prompt_compare as pc

GROUP, MEMBER = pc.HALL, 222
GAP = 240.0  # seconds between 2 turns of one chat


def _settings():
    # The switches that change the reply prompt in a deploy with tools and one Nami across chats.
    return pc.base_settings(
        tools_enabled=True, searxng_base_url="http://searxng.invalid", self_across_chats=True,
        planner_enabled=True, planner_mood=True, hobby_enabled=True,
    )


def _setup(store, now) -> None:
    for chat_id in (GROUP, MEMBER):
        store.profiles.touch(chat_id, MEMBER, "Mio", "")
        store.profiles.set_note(chat_id, MEMBER, "likes hiking pfx")
        store.memories.add(chat_id, "Mio likes hiking and cats pfx", weight=3, source_user_id=MEMBER)
        store.memories.add(chat_id, "Mio plans a weekend trip pfx", weight=3, source_user_id=MEMBER)
        store.summaries.add(chat_id, 1, 30, "2026-11-11", "talked about weekend plans pfx", 5, 200)
    store.profiles.touch(GROUP, 333, "Ren", "")
    store.profiles.set_note(GROUP, 333, "likes spicy food pfx")
    store.memories.add(GROUP, "Ren has a cat pfx", weight=3, source_user_id=333)
    store.plans.set_taboo(GROUP, "exam results pfx", "Mio asked pfx")
    store.activities.add("news", "read about a new graphics card pfx", felt="curious", hours=24, now=now - 3600)
    store.thoughts._add(GROUP, "ask Mio about the hike pfx", motivation=6, source_user_id=MEMBER)
    store.messages._add(pc.OTHER, 333, "Ren", "a line in the other group pfx", message_id=860, ts=now - 60)
    store.messages._add(pc.OTHER, 999, "Nami", "my line in the other group pfx", message_id=861, ts=now - 50)
    store.group_titles.remember(GROUP, "Game Hall")
    store.group_titles.remember(pc.OTHER, "Side Room")


def _prepare(ctx, now) -> None:
    # Her admin title in the group, as read from Telegram less than one hour ago (no read in the reply).
    state = ctx.state(GROUP)
    state.self_title, state.self_title_at = "pfx admin", now


EARLIER = [kit.Row(333, "Ren", "when does the hotpot place close pfx", message_id=810, ago=300),
           kit.Row(999, "Nami", "at ten pfx", message_id=811, ago=290),
           kit.Row(444, "Kai", "haha pfx", message_id=812, ago=200)]
EARLIER_PRIVATE = [kit.Row(MEMBER, "Mio", "morning pfx", message_id=690, ago=900),
                   kit.Row(999, "Nami", "morning pfx", message_id=691, ago=880)]


def _turn(chat, at: float, text: str, mid: int, earlier: list) -> dict[str, Any]:
    """One reply at the clock time `at`. The record has the first model request and the named sections."""
    pc.reset_clock(7)
    pc._clock["t"] = at
    sections: list[tuple[str, str]] = []
    original = prompt_builder._system_message

    def keep(*args: Any, **kwargs: Any):
        system = original(*args, **kwargs)
        sections[:] = list(system.parts)
        return system

    with patch.object(prompt_builder, "_system_message", keep):
        record = pc.run_flush(_settings(), chat, [pc.turn(text, MEMBER, "Mio", mid)], earlier=earlier,
                              setup=_setup, prepare=_prepare, llm=pc.RecLLM("ok pfx"))
    request = record["requests"][0]
    return {"messages": request["messages"], "tools": request["tools"], "sections": sections}


def _flat(messages: list[dict]) -> str:
    return "\n".join(f"{m.get('role')}:{m.get('content')}" for m in messages)


def _common(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _where(record: dict, at: int) -> str:
    """The name of the section (or `history` / `user`) that has the character number `at` of the request."""
    offset = len("system:")
    for name, text in record["sections"]:
        offset += len(text) + 1  # the line break that `join_system_prompt` puts between 2 sections
        if at < offset:
            return name
    return "history_or_user"


def measure() -> dict[str, Any]:
    pc.freeze_clock()
    group, private = kit.chat(GROUP, "Game Hall"), kit.chat(MEMBER, None)
    t0 = pc.FIXED
    runs = {
        "group_1": _turn(group, t0, "@NamiBot cats and hiking pfx", 813, EARLIER),
        "group_2": _turn(group, t0 + GAP, "@NamiBot where to go this weekend pfx", 815,
                         [*EARLIER, kit.Row(MEMBER, "Mio", "@NamiBot cats and hiking pfx", message_id=813, ago=GAP),
                          kit.Row(999, "Nami", "ok pfx", message_id=814, ago=GAP - 5)]),
        "private_1": _turn(private, t0 + 2 * GAP, "what are you doing pfx", 701, EARLIER_PRIVATE),
        "private_2": _turn(private, t0 + 3 * GAP, "and after that pfx", 703,
                           [*EARLIER_PRIVATE, kit.Row(MEMBER, "Mio", "what are you doing pfx", message_id=701, ago=GAP),
                            kit.Row(999, "Nami", "ok pfx", message_id=702, ago=GAP - 5)]),
    }
    flat = {name: _flat(run["messages"]) for name, run in runs.items()}
    pairs = {}
    for a, b in (("group_1", "group_2"), ("private_1", "private_2"), ("group_2", "private_1")):
        n = _common(flat[a], flat[b])
        one, two = dict(runs[a]["sections"]), dict(runs[b]["sections"])
        changed = [name for name in dict.fromkeys([*one, *two]) if one.get(name) != two.get(name)]
        pairs[f"{a}~{b}"] = {"common": n, "ends_in": _where(runs[b], n), "changed": changed,
                             "tools_same": runs[a]["tools"] == runs[b]["tools"]}
    hashes = sorted(hashlib.sha256(f"{name}\0{text}".encode()).hexdigest()[:16]
                    for run in runs.values() for name, text in run["sections"])
    return {
        "pairs": pairs,
        "chars": {name: len(text) for name, text in flat.items()},
        "total_chars": sum(len(text) for text in flat.values()),
        "order": {name: [n for n, _ in run["sections"]] for name, run in runs.items()},
        "section_hashes": hashes,
        "section_hash_digest": hashlib.sha256("".join(hashes).encode()).hexdigest()[:16],
    }


def compare_cases() -> dict[str, Any]:
    """The sections of each reply system message of the 18 cases of `prompt_compare.py`: their number,
    and one SHA-256 of their sorted hashes. An order change keeps both."""
    pc.freeze_clock()
    seen: list[tuple[str, str]] = []
    original = prompt_builder._system_message

    def keep(*args: Any, **kwargs: Any):
        system = original(*args, **kwargs)
        seen.extend(system.parts)
        return system

    with patch.object(prompt_builder, "_system_message", keep):
        pc.reply_records()
    hashes = sorted(hashlib.sha256(f"{name}\0{text}".encode()).hexdigest() for name, text in seen)
    return {"sections": len(hashes), "sorted_hash_digest": hashlib.sha256("".join(hashes).encode()).hexdigest()[:16]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    parser.add_argument("--cases", action="store_true",
                        help="also the sorted section hashes of the reply cases of prompt_compare.py")
    args = parser.parse_args()
    result = measure()
    if args.json:
        print(json.dumps(result, indent=1))
        return 0
    for pair, value in result["pairs"].items():
        print(f"prefix {pair:<22} common={value['common']:>6} ends_in={value['ends_in']} "
              f"tools_same={value['tools_same']} changed={','.join(value['changed'])}")
    for name, size in result["chars"].items():
        print(f"chars  {name:<22} {size:>6}")
    print(f"chars  {'total':<22} {result['total_chars']:>6}")
    for name, order in result["order"].items():
        print(f"order  {name:<10} {','.join(order)}")
    print(f"sections {len(result['section_hashes'])} sorted-hash digest={result['section_hash_digest']}")
    if args.cases:
        cases = compare_cases()
        print(f"cases    {cases['sections']} sections of prompt_compare.py, sorted-hash digest={cases['sorted_hash_digest']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
