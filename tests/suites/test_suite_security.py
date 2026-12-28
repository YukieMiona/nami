#!/usr/bin/env python3
"""Unified domain test suite: Security, Access Control, Sanitization, and PII Guards.

Consolidates legacy test suites:
- Reaction bracket leak defense and bracket regex guards.
- Group access control, chat whitelist, owner authorization.
- Streaming directive leak defenses and text isolation.
- Zero-PII compliance and virtualized identity fixtures.
- Semantic stopword and filler purification.
- Git commit message and hook gates.
- Dangling punctuation removal.
- Directive tag pipe suffix leak defenses.
- Trailing punctuation cleaning.
- HTML and thinking tag sanitization.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from aiogram.types import ReactionTypeCustomEmoji, ReactionTypeEmoji, ReactionTypePaid

from app.access import chat_allowed
from app.i18n import _purify_clauses
from app.persona import format_transcript
from app.reply_parse import _clean_segment, parse_reply, parse_reply_bubbles
from app.textutil import emoji_of

PASS = 0
FAIL = 0


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_s1_access_control_and_permissions() -> None:
    print("--- Section 1: Access control and chat whitelist ---")
    from types import SimpleNamespace
    s_whitelist = SimpleNamespace(
        allowed_chat_ids=frozenset({-100111, -100222}),
        owner_ids=frozenset({12345}),
        allow_any_chat=False,
    )
    s_wildcard = SimpleNamespace(
        allowed_chat_ids=frozenset(),
        owner_ids=frozenset({12345}),
        allow_any_chat=True,
    )
    check("s1_whitelisted_chat_allowed", chat_allowed(s_whitelist, -100111, is_private=False) is True)
    check("s1_non_whitelisted_chat_blocked", chat_allowed(s_whitelist, -100999, is_private=False) is False)
    check("s1_wildcard_group_allowed", chat_allowed(s_wildcard, -100999, is_private=False) is True)
    check("s1_owner_private_allowed", chat_allowed(s_whitelist, 12345, is_private=True) is True)
    check("s1_stranger_private_blocked", chat_allowed(s_whitelist, 99999, is_private=True) is False)

    # Is_group_chat gives the result of the `chat_id < 0` checks that it replaced, also for 0.
    from app.access import is_group_chat, is_private_chat

    check("s1_group_chat_negative", is_group_chat(-100123) is True)
    check("s1_group_chat_positive", is_group_chat(111) is False)
    check("s1_group_chat_zero", is_group_chat(0) is False and is_private_chat(0) is False)

    # Section 1.1: Behavioral AccessGuard middleware execution
    import asyncio

    from app.access import AccessGuard
    called_handler = []
    async def dummy_handler(event: object, data: dict) -> str:
        called_handler.append(True)
        return "handler_ok"

    guard = AccessGuard(SimpleNamespace(settings=s_whitelist))
    mock_event_allowed = SimpleNamespace(chat=SimpleNamespace(id=-100111, type="supergroup"), from_user=SimpleNamespace(id=123))
    mock_event_denied = SimpleNamespace(chat=SimpleNamespace(id=-9999, type="supergroup"), from_user=SimpleNamespace(id=123))

    res_allowed = asyncio.run(guard(dummy_handler, mock_event_allowed, {}))
    check("s1_access_guard_allowed_passes", res_allowed == "handler_ok" and len(called_handler) == 1)

    res_denied = asyncio.run(guard(dummy_handler, mock_event_denied, {}))
    check("s1_access_guard_denied_blocked", res_denied is None and len(called_handler) == 1)

    # Denial-cache boundedness & LRU eviction
    import app.access as access

    try:
        access._last_denied.clear()
        for cid in range(1000):
            access._cooldown_ok(cid, float(cid) * 1000.0)

        check("s1_denial_cache_bounded", len(access._last_denied) <= access.DENY_LOG_MAX)
        check("s1_denial_cache_exact_max", len(access._last_denied) == access.DENY_LOG_MAX)
        check("s1_denial_cache_retains_newest", 999 in access._last_denied)
        check("s1_denial_cache_evicts_oldest", 0 not in access._last_denied)
    finally:
        access._last_denied.clear()

    # AGENTS.md, "Logs": a group title is a name that members chose, so the WARN line has only the ID.
    import logging

    denied_lines: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            denied_lines.append(record.getMessage())

    keep = _Keep(level=logging.INFO)
    access.log.addHandler(keep)
    try:
        access._last_denied.clear()
        titled = SimpleNamespace(chat=SimpleNamespace(id=-100777, type="supergroup", title="Synthetic Title Club"))
        asyncio.run(guard(dummy_handler, titled, {}))
    finally:
        access.log.removeHandler(keep)
        access._last_denied.clear()
    check("s1_denied_group_logged_by_id", any("-100777" in line for line in denied_lines), str(denied_lines))
    check("s1_denied_group_line_has_no_title", not any("Synthetic Title Club" in line for line in denied_lines), str(denied_lines))


def test_s2_bracket_and_directive_leak_defense() -> None:
    print("--- Section 2: Bracket and directive leak defense ---")
    t1 = "自己剥，我手也脏 [🤨]"
    cleaned1 = _clean_segment(t1)
    check("s2_square_bracket_reaction_stripped", "[🤨]" not in cleaned1 and cleaned1 == "自己剥，我手也脏", cleaned1)

    t2 = "今天心情算好，赏你一句 [😇]"
    cleaned2 = _clean_segment(t2)
    check("s2_emoji_bracket_stripped", "[😇]" not in cleaned2 and cleaned2 == "今天心情算好，赏你一句", cleaned2)

    directive_text = "[[回复:160120|大]] 这是一个回复内容"
    quote_ids = [b.quote_id for b in parse_reply_bubbles(directive_text)[0]]
    check("s2_segment_quote_ids_extracted", quote_ids == [160120], quote_ids)

    segs, _ = parse_reply(directive_text)
    combined = " ".join(segs)
    check("s2_directive_purged_from_body", "[[回复" not in combined and "160120" not in combined, combined)


def test_s2_a_directive_in_another_form() -> None:
    """A model also writes `[[link a5]]`, `[link:a5]` or `[[link:a5]` for `[[link:a5]]`. Each does the same as the right form, in the
    reply, in a message that she starts and in the stream. A text in brackets that is no directive stays as it is."""
    print("--- Section 2: a directive in another form ---")
    import asyncio
    import logging
    from types import SimpleNamespace

    from app import reply_parse as rp
    from app.handlers.compose import _guard_answer
    from app.her_state import chosen_link
    from app.proactive import ProactiveWorker

    worker = SimpleNamespace(ctx=SimpleNamespace(bot_name="Nami"), _log=logging.getLogger("synthetic"))

    def read(raw: str) -> dict[str, object]:
        answers = {
            asyncio.run(_guard_answer(raw, direct=True, bot_name="Nami", asleep=False, settings=None, chat_id=-100123, store=None)),
            ProactiveWorker._without_persona_note(worker, -100123, raw),
        }
        check(f"s2_one_answer_{raw}", len(answers) == 1, answers, raise_on_fail=False)
        raw = answers.pop()
        return {
            "text": [(b.text, b.quote_id) for b in parse_reply_bubbles(raw)[0]], "sticker": parse_reply(raw)[1],
            "react": (rp.parse_reaction(raw), rp.parse_reaction_big(raw)), "felt": rp.parse_felt(raw), "quiet": rp.parse_quiet(raw), "thought": rp.said_thought(raw),
            "quote": rp.parse_quote_ref(raw), "link": chosen_link(raw, [("a5", "https://www.example.org/n/1")]),
        }

    plain = read("好呀|||走")
    for word, value in (
        ("sticker", "happy"), ("表情", "开心"), ("react", "👍"), ("react", "❤️|big"), ("回应", "👍|大"), ("felt", "warm"), ("quiet", "30"), ("thought", "7"), ("link", "a5"),
        ("reply", "#158548"), ("回复", "5"),
    ):
        right = read(f"好呀[[{word}:{value}]]|||走")
        check(f"s2_{word}_{value}_does_something", right != plain, right, raise_on_fail=False)
        for other in (f"[[{word} {value}]]", f"[[ {word}: {value} ]]", f"[[{word}：{value}]]", f"[{word}:{value}]", f"[ {word}: {value} ]", f"[[{word}:{value}]", f"[{word}: {value}]]"):
            got = read(f"好呀{other}|||走")
            check(f"s2_{other}_is_the_same", got == right, {k: (v, right[k]) for k, v in got.items() if v != right[k]}, raise_on_fail=False)
            shown = rp.stream_text(f"好呀{other}|||走|||")
            check(f"s2_{other}_is_not_in_the_stream", shown == "好呀", shown, raise_on_fail=False)
    check("s2_quote_is_reply", read("好呀[[quote 5]]") == read("好呀[[reply:5]]"), read("好呀[[quote 5]]"), raise_on_fail=False)
    for emoji in ("☺️", "✌️", "✅", "⭐", "✨", "🆒", "🇯🇵", "👍🏽", "❤️‍🔥", "👩‍❤️‍👨"):
        check(f"s2_the_emoji_{emoji}", read(f"好呀[react:{emoji}]") == read(f"好呀[[react:{emoji}]]"), read(f"好呀[react:{emoji}]"), raise_on_fail=False)
    # Next to another directive, a face or an English word.
    for raw, words in (
        ("好呀[[react:👍]][[quote 5]]", "好呀"), ("好呀[react:👍][quote:5]", "好呀"), ("好呀[[link:a5]][react:👍]", "好呀"), ("(｡>﹏<｡)[react:👍]", "(｡>﹏<｡)"),
        ("OK[react:👍]", "OK"), ("Sure thing[[quote 5]]", "Sure thing"),
    ):
        got = [text for text, _quote in read(raw)["text"]]
        check(f"s2_only_the_words_of_{raw}", got == [words], got, raise_on_fail=False)
    # Only its own brackets go, and code before it is no reason to leave it.
    for raw, want in (("[看这个[react:👍]]", "[看这个[[react:👍]]]"), ("[1] 好呀[react:👍]]", "[1] 好呀[[react:👍]]"), ("用 `ls` 看[react:👍]", "用 `ls` 看[[react:👍]]"),
                      ("[[quote:5] 好呀 [react:👍]]", "[[reply:5]] 好呀 [[react:👍]]"), ("[a [react:👍]] b [react:👍]]", "[a [[react:👍]]] b [[react:👍]]"),
                      ("好耶(`・ω・´)[react:👍](`・ω・´)", "好耶(`・ω・´)[[react:👍]](`・ω・´)"), ("哼(`へ´) [react:👍] 才不是(´∀`)", "哼(`へ´) [[react:👍]] 才不是(´∀`)")):
        check(f"s2_the_brackets_of_{raw}", rp.mend_directives(raw) == want, rp.mend_directives(raw), raise_on_fail=False)
    check("s2_words_in_brackets_after_it", rp.mend_directives("好呀[react:👍](笑)") == "好呀[[react:👍]](笑)", rp.mend_directives("好呀[react:👍](笑)"), raise_on_fail=False)
    for words in (
        "[link:官网](https://www.example.org/a)", "写成 [[Page name]] 就行", "把 [reply] 改掉", "推荐你看[[Reply 1988]]，超好看", "搜 [[sticker shock]] 就有", "[[react native]] 我不熟",
        "data[link:a5] 这样写", "切片 s[quote:5] 这样", "[link: https://www.example.org/a]", "[反应: 放热]", "[quiet: please] is on the door", "[reply:5](https://www.example.org/a)",
        "He [felt hurt] by that", "开头写 [quiet 30] 就行", "见 [quote 1]", "`[react:👍]` 这样写", "[回应：……]让人难受", "[反应：？]", "[反应：★★★]", "她[回应：！！]",
        "写 `return [quiet:30]` 就行", "写 `foo()[quiet:10]`", "```\nx = [link:a5]\n[[quote 5]]\n```", "用 `items[i][reply:1]` 切片",
    ):
        got = rp.mend_directives(words)
        check(f"s2_no_directive_{words}", got == words, got, raise_on_fail=False)


def test_s2_a_directive_in_another_form_in_a_voice_and_in_another_chat() -> None:
    """The caption of a voice message, and a line for another chat, have no such directive either."""
    import asyncio
    from types import SimpleNamespace

    from app.voice import VoiceBox

    box = VoiceBox(SimpleNamespace(muted_names=(), her_name="", bot_name="Nami"), -100123)
    with contextlib.suppress(AttributeError):  # the sound itself needs settings that this test does not give
        asyncio.run(box.speak({"text": "おやすみ", "caption": "晚安[react:👍]"}))
    check("s2_the_caption_has_only_her_words", (box.caption, box._directives) == ("晚安", ["[[react:👍]]"]), (box.caption, box._directives))


def test_s2_a_copied_name_with_the_line_that_it_answers() -> None:
    """A line of the transcript is `name（回复 other：text）：words`. When the model copies it, only the words go out."""
    names = ("Nami", "小明", "Ann Lee")
    for raw in ("Nami（回复 小明：在吗）：好呀", "小明 (回复 Nami: 在): 好呀", "Ann Lee（回复 Nami：行(笑)）：好呀", "#12) [21:03] Nami（回复 小明：在吗）：好呀", "Nami（回复 Ann (HK)：在吗）：好呀", "Nami：（回复 小明：在吗）好呀"):
        got = parse_reply(raw, sticker_enabled=False, names=names)[0]
        check(f"s2_only_her_words_{raw}", got == ["好呀"], got, raise_on_fail=False)
    for words in ("小明（昨天那个）：我没说过", "小明（回复超时）：服务器没响应", "小明（回复 超时了）：服务器没响应", "小明（回复了）：他说行", "他（回复 小明：在吗）：好呀"):
        got = parse_reply(words, sticker_enabled=False, names=names)[0]
        check(f"s2_another_text_{words}", bool(got) and got[0].endswith(words[-3:]) and got[0].startswith(words[0]), got, raise_on_fail=False)


def test_s2_a_copied_reaction_mark_stays_home() -> None:
    """The transcript shows the reactions of a line. If she copies such a mark in an answer, it does not go out."""
    names = [
        emoji_of([one]) for one in (
            ReactionTypeEmoji(emoji="❤"), ReactionTypeEmoji(emoji="🤣"), ReactionTypeCustomEmoji(custom_emoji_id="1"), ReactionTypePaid(),
        )
    ]
    check("s2_each_kind_of_reaction_has_a_name", all(names) and len(set(names)) == len(names), str(names))
    row = {"message_id": 7, "user_id": 1001, "name": "Ann", "text": "早点睡", "ts": 0}

    def line(reactions: list[tuple[str, int]]) -> str:
        return format_transcript([{**row, "reactions": reactions}], bot_name="Nami")[-1]["content"]

    plain, marks, leaks = line([]), 0, []
    for size in range(1, len(names) + 1):
        for some in itertools.combinations(names, size):
            for count in (1, 2, 12):
                mark = line([(name, count) for name in some]).removeprefix(plain)
                marks += all(name in mark for name in some)
                for answer in (f"晚安{mark}", f"{mark.strip()}晚安", f"晚安{mark}明天见"):
                    out = " ".join(parse_reply(answer, sticker_enabled=False)[0])
                    if out.replace(" ", "") not in ("晚安", "晚安明天见"):
                        leaks.append((answer, out))
    check("s2_the_transcript_shows_each_reaction", marks == 45, str(marks))
    check("s2_a_copied_reaction_mark_stays_home", not leaks, f"{len(leaks)} {leaks[:2]}")


def test_s3_html_and_think_tag_sanitization() -> None:
    print("--- Section 3: HTML and think tag sanitization ---")
    think_text = "<think>这是思考过程</think>最终回复答案"
    segs, _ = parse_reply(think_text)
    combined = " ".join(segs)
    check("s3_think_tag_stripped", "<think>" not in combined and "这是思考过程" not in combined, combined)
    check("s3_answer_preserved", "最终回复答案" in combined, combined)
    for name, raw in (("two_closing_tags", "先想一下</think>再想一下</think>最终回复答案"), ("a_note_before_the_closing_tag", "[思考：先想一下</think>最终回复答案")):
        segs, _ = parse_reply(raw)
        check(f"s3_{name}", segs == ["最终回复答案"], segs)

    html_text = "这是 <b>粗体</b> 和 <tg-spoiler>剧透</tg-spoiler> 测试"
    segs_html, _ = parse_reply(html_text)
    combined_html = " ".join(segs_html)
    check("s3_html_tags_removed_or_safe", "<b>" not in combined_html and "<tg-spoiler>" not in combined_html, combined_html)


def test_s4_stopword_and_punctuation_purification() -> None:
    print("--- Section 4: Stopword and punctuation purification ---")
    filler_input = "我觉得不是吧，哈哈哈哈，不知道为什么"
    purified_clauses = _purify_clauses(filler_input)
    check("s4_pure_filler_purified_empty", len(purified_clauses) == 0, purified_clauses)

    substantive_input = "我觉得明天去北京开会，哈哈哈哈，票已经买好了"
    sub_clauses = _purify_clauses(substantive_input)
    check("s4_substantive_clauses_retained", any("北京" in c or "开会" in c for c in sub_clauses), sub_clauses)


def test_s5_the_hook_stops_a_key() -> None:
    """The git hook refuses a commit with a key or with CJK text in a comment, and lets a clean one pass."""
    print("--- Section 5: the pre-commit hook ---")
    import shutil
    import subprocess
    import tempfile

    if os.name != "posix" or not shutil.which("git"):
        print("  s5 unavailable: it needs a POSIX shell and git")
        return
    cjk = "x = 1  # \u4e2d\u6587\n"
    cases = {"clean": ("new.py", "x = 1  # one\n", 0), "key": ("new.py", "KEY = 'sk-" + "a1B2" * 12 + "'\n", 1), "cjk": ("new.py", cjk, 1),
             "cjk_in_a_name_with_a_space": ("my file.py", cjk, 1), "cjk_in_a_name_with_an_accent": ("n\u00e9.py", cjk, 1)}
    for name, (file, text, code) in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            for part in ("ops", ".githooks"):
                shutil.copytree(Path(ROOT) / part, Path(tmp) / part, ignore=shutil.ignore_patterns("__pycache__"))
            (Path(tmp) / file).write_text(text, encoding="utf-8")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
            for command in (["git", "init", "-q"], ["git", "add", file]):
                subprocess.run(command, cwd=tmp, env=env, check=True, capture_output=True)
            got = subprocess.run(["sh", ".githooks/pre-commit"], cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8")
            check(f"s5_hook_{name}", min(got.returncode, 1) == code, (got.stdout + got.stderr)[-300:].replace("FAIL", "F-A-I-L").replace("ERROR", "E-R-R-O-R"))


_DENY_SALT = "synthetic-salt"
_DENY_NAME = "synthetic-person"
_DENY_IP = "192.0.2.7"  # a documentation address
_FAKE_KEY = "sk-" + "a1B2" * 12


def _quiet(text: str) -> str:
    """Output of a refused command, safe to print: the test runner reads these two words as a failure."""
    return text[-600:].replace("FAIL", "F-A-I-L").replace("ERROR", "E-R-R-O-R")


def _push_tests_can_run() -> bool:
    import shutil

    if os.name == "posix" and shutil.which("git"):
        return True
    print("  s5 push unavailable: it needs a POSIX shell and git")
    return False


class _PushRepo:
    """A temporary repository and a local bare remote. `main` is on the remote; then the hooks of this worktree are on."""

    def __init__(self, tmp: str) -> None:
        self.tmp = Path(tmp)
        self.work, self.bare = self.tmp / "work", self.tmp / "remote.git"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "OPEN_SOURCE_"))}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, PYTHON=sys.executable)
        self.work.mkdir()
        self.ok("init", "-q", "--bare", "--object-format=sha256", str(self.bare))
        self.ok("init", "-q", "-b", "main", "--object-format=sha256")
        self.ok("remote", "add", "origin", str(self.bare))
        # In the config, not in GIT_AUTHOR_*: the test runner removes a variable with AUTH in its name from a child.
        self.ok("config", "user.name", "Synthetic")
        self.ok("config", "user.email", "dev@example.org")
        self.commit("base.txt", "base\n")
        self.ok("push", "-q", "origin", "main")
        self.ok("config", "core.hooksPath", str(Path(ROOT) / ".githooks"))

    def run(self, command: list[str], stdin: str | None = None, **env: str) -> tuple[int, str]:
        import subprocess

        got = subprocess.run(command, cwd=self.work, env={**self.env, **env}, input=stdin, capture_output=True,
                             text=True, encoding="utf-8", errors="replace")
        return got.returncode, got.stdout + got.stderr

    def ok(self, *args: str, **env: str) -> str:
        code, out = self.run(["git", *args], **env)
        if code:
            raise AssertionError(f"git {args[0]} gave {code}: {_quiet(out)}")
        return out.strip()

    def script(self, *args: str, stdin: str | None = None, **env: str) -> tuple[int, str]:
        return self.run([sys.executable, str(Path(ROOT) / "ops" / "verify_open_source_clean.py"), *args], stdin, **env)

    def commit(self, file: str, text: str | None, message: str = "change", *options: str) -> str:
        """Commit with no pre-commit hook, as a rebase or a cherry-pick does. `text` None removes the file."""
        if text is None:
            self.ok("rm", "-q", file)
        else:
            (self.work / file).write_text(text, encoding="utf-8")
            self.ok("add", "-f", file)
        self.ok("commit", "-q", "--no-verify", "-m", message, *options)
        return self.ok("rev-parse", "HEAD")

    def deny(self, *values: str) -> Path:
        """Write a deny list file of these values and set `nami.denylist` to it."""
        import hashlib
        import hmac

        digests = ",".join(hmac.new(_DENY_SALT.encode(), v.encode(), hashlib.sha256).hexdigest() for v in values)
        path = self.tmp / "denylist"
        path.write_text(f"# synthetic\nOPEN_SOURCE_HMAC_SALT={_DENY_SALT}\nOPEN_SOURCE_DENYLIST_HASHES={digests}\n", encoding="utf-8")
        self.ok("config", "nami.denylist", str(path))
        return path

    def remote_refs(self) -> str:
        return self.ok("--git-dir", str(self.bare), "for-each-ref")

    def remote_has(self, oid: str) -> bool:
        return self.run(["git", "--git-dir", str(self.bare), "cat-file", "-e", oid])[0] == 0


def test_s5_the_push_hook_refuses_private_data() -> None:
    """A push that carries a key or a private value is refused, also when a later commit removed it again."""
    print("--- Section 5: the pre-push hook refuses ---")
    import tempfile

    if not _push_tests_can_run():
        return

    def removed_later(r: _PushRepo) -> str:
        r.commit("config.py", f"KEY = '{_FAKE_KEY}'\n")
        r.commit("config.py", None)
        return "main"

    def in_a_message(r: _PushRepo) -> str:
        r.commit("a.txt", "a\n", f"add a\n\nthe key was {_FAKE_KEY}")
        return "main"

    def in_the_author(r: _PushRepo) -> str:
        r.commit("a.txt", "a\n", "add a", f"--author=Synthetic <{_DENY_NAME}@example.org>")
        return "main"

    def in_a_tag(r: _PushRepo) -> str:
        r.ok("tag", "-a", "v1", "-m", f"thanks {_DENY_NAME}")  # the commit of the tag is on the remote already
        return "refs/tags/v1"

    def in_a_branch_name(r: _PushRepo) -> str:
        return f"main:refs/heads/{_DENY_NAME}"

    def in_a_file_name(r: _PushRepo) -> str:
        (r.work / _DENY_NAME).mkdir()
        r.commit(f"{_DENY_NAME}/a.txt", "a\n")
        return "main"

    def in_the_name_of_a_database(r: _PushRepo) -> str:
        r.commit(f"{_DENY_NAME}.db", "a\n")
        return "main"

    def in_a_file_and_its_name(r: _PushRepo) -> str:
        r.commit(f"{_DENY_NAME}.md", f"{_DENY_NAME}\n")
        return "main"

    def in_a_picture_and_a_text(r: _PushRepo) -> str:
        (r.work / "a.png").write_text("\u738b\u5c0f\u660e\n", encoding="utf-8")
        r.ok("add", "a.png")
        r.commit("z.txt", "\u738b\u5c0f\u660e\n")
        return "main"

    def env_file_in_a_tagged_tree(r: _PushRepo) -> str:
        (r.work / ".env").write_text("A=1\n", encoding="utf-8")
        r.ok("add", "-f", ".env")
        r.ok("tag", "tree", r.ok("write-tree"))
        r.ok("reset", "-q", "--hard")
        return "refs/tags/tree"

    def name_in_a_tagged_tree(r: _PushRepo) -> str:
        (r.work / f"{_DENY_NAME}.md").write_text("a\n", encoding="utf-8")
        r.ok("add", f"{_DENY_NAME}.md")
        r.ok("tag", "tree", r.ok("write-tree"))
        r.ok("reset", "-q", "--hard")
        return "refs/tags/tree"

    def to_another_place_than_the_fetch(r: _PushRepo) -> str:
        r.ok("init", "-q", "--bare", "--object-format=sha256", str(r.tmp / "private.git"))
        r.commit("a.txt", f"{_FAKE_KEY}\n")
        r.ok("remote", "set-url", "origin", str(r.tmp / "private.git"))
        r.ok("push", "-q", "--no-verify", "origin", "main")
        r.ok("remote", "set-url", "--push", "origin", str(r.bare))
        return "main"

    def an_address(r: _PushRepo) -> str:
        r.commit("hosts.txt", f"\u5730\u5740{_DENY_IP}\u7684\n")
        return "main"

    def env_file(r: _PushRepo) -> str:
        r.commit(".env", "A=1\n")
        r.commit(".env", None)
        return "main"

    def env_file_in_a_first_commit(r: _PushRepo) -> str:
        r.ok("checkout", "-q", "--orphan", "other")
        r.commit(".env", "A=1\n")
        return "other"

    def env_file_in_a_merge(r: _PushRepo) -> str:
        r.ok("checkout", "-q", "-b", "side")
        r.commit("side.txt", "side\n")
        r.ok("checkout", "-q", "main")
        r.ok("merge", "-q", "--no-ff", "--no-commit", "--no-verify", "side")
        r.commit(".env", "A=1\n", "merge")
        r.ok("rm", "-q", "--cached", ".env")
        r.ok("commit", "-q", "--no-verify", "-m", "drop it")
        return "main"

    def behind_a_replace_ref(r: _PushRepo) -> str:
        bad = r.commit("a.txt", f"{_FAKE_KEY}\n")
        r.ok("checkout", "-q", "-b", "clean", "HEAD~1")
        good = r.commit("a.txt", "a\n")
        r.ok("replace", bad, good)  # git shows `good` in place of `bad`, and a push sends `bad`
        return "main"

    cases = (
        ("a_key_that_a_later_commit_removes", removed_later, "leaked_api_key:", ":config.py:1"),
        ("a_key_in_a_message", in_a_message, "leaked_api_key:", ":message:"),
        ("a_name_in_the_author", in_the_author, "leaked_real_name:", ":message:"),
        ("a_name_in_a_tag_message", in_a_tag, "leaked_real_name:", ":message:"),
        ("a_name_in_a_branch_name", in_a_branch_name, "leaked_real_name:", ":ref:1"),
        ("a_name_in_a_file_name", in_a_file_name, "leaked_real_name:", ":file-name:1"),
        ("a_name_in_the_name_of_a_database", in_the_name_of_a_database, "forbidden_artifact:", ":<name withheld>"),
        ("a_name_in_a_file_and_its_name", in_a_file_and_its_name, "leaked_real_name:", ":<name withheld>:1"),
        ("a_name_in_a_picture_and_a_text", in_a_picture_and_a_text, "leaked_real_name:", ":a.png:1"),
        ("an_env_file_in_a_tagged_tree", env_file_in_a_tagged_tree, "forbidden_env_file:", ":.env"),
        ("a_name_in_a_file_name_of_a_tagged_tree", name_in_a_tagged_tree, "leaked_real_name:", ":file-name:1"),
        ("a_key_to_another_place_than_the_fetch", to_another_place_than_the_fetch, "leaked_api_key:", ":a.txt:1"),
        ("an_ip_address", an_address, "leaked_private_ip:", ":hosts.txt:1"),
        ("an_env_file", env_file, "forbidden_env_file:", ":.env"),
        ("an_env_file_in_a_first_commit", env_file_in_a_first_commit, "forbidden_env_file:", ":.env"),
        ("an_env_file_in_a_merge", env_file_in_a_merge, "forbidden_env_file:", ":.env"),
        ("a_key_behind_a_replace_ref", behind_a_replace_ref, "leaked_api_key:", ":a.txt:1"),
    )
    for name, make, kind, where in cases:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _PushRepo(tmp)
            repo.deny(_DENY_NAME, _DENY_IP, "\u738b\u5c0f\u660e")
            ref = make(repo)
            source = ref.split(":")[0]
            listed = repo.ok("--no-replace-objects", "rev-list", "--objects", source, "--not", "--remotes=origin").splitlines()
            new = [oid for oid in (line.split()[0] for line in listed) if not repo.remote_has(oid)]
            before = repo.remote_refs()
            code, out = repo.run(["git", "push", "origin", ref])
            found = any(kind in line and where in line for line in out.splitlines())
            check(f"s5_push_refuses_{name}", code != 0 and found, _quiet(out))
            check(f"s5_push_does_not_print_the_value_of_{name}", not any(v in out for v in (_FAKE_KEY, _DENY_NAME, _DENY_IP)), _quiet(out))
            reached = [oid for oid in new if repo.remote_has(oid)]
            check(f"s5_push_sent_nothing_of_{name}", repo.remote_refs() == before and not reached, reached)


def test_s5_the_push_hook_lets_clean_work_go() -> None:
    """A clean push goes through, the scan reads only what is new, and a branch can always be deleted."""
    print("--- Section 5: the pre-push hook lets a clean push go ---")
    import tempfile

    if not _push_tests_can_run():
        return
    with tempfile.TemporaryDirectory() as tmp:
        repo = _PushRepo(tmp)
        head = repo.commit("a.txt", "a\n", "add a file")
        code, out = repo.run(["git", "push", "origin", "HEAD^{/add a file}:refs/heads/main"])
        check("s5_push_lets_a_clean_commit_go", code == 0 and repo.remote_has(head), _quiet(out))
        check("s5_push_says_that_it_has_no_deny_list", "No deny list (git config nami.denylist)" in out, _quiet(out))

        # A key that is on the remote already is not sent again, so it does not stop the next push.
        repo.commit("old.py", f"KEY = '{_FAKE_KEY}'\n")
        repo.ok("push", "-q", "--no-verify", "origin", "main")
        head = repo.commit("b.txt", "b\n")
        repo.deny(_DENY_NAME)
        code, out = repo.run(["git", "push", "origin", "main"])
        check("s5_push_scans_only_the_new_commits", code == 0 and repo.remote_has(head) and "checked=2 files" in out, _quiet(out))
        check("s5_push_with_a_deny_list_says_nothing_about_it", "No deny list" not in out, _quiet(out))

        repo.ok("push", "-q", "--no-verify", "origin", f"main:refs/heads/{_DENY_NAME}")
        code, out = repo.run(["git", "push", "origin", f":{_DENY_NAME}"])
        check("s5_push_lets_a_deletion_go", code == 0 and _DENY_NAME not in repo.remote_refs(), _quiet(out))

        # The removal of a forbidden file that is on the remote can go out.
        repo.commit(".env", "A=1\n")
        repo.ok("push", "-q", "--no-verify", "origin", "main")
        head = repo.commit(".env", None)
        code, out = repo.run(["git", "push", "origin", "main"])
        check("s5_push_lets_the_removal_of_a_forbidden_file_go", code == 0 and repo.remote_has(head), _quiet(out))

        # The two environment variables win over the file of the setting.
        repo.ok("config", "nami.denylist", str(repo.tmp / "missing"))
        head = repo.commit("c.txt", "c\n")
        code, out = repo.run(["git", "push", "origin", "main"], OPEN_SOURCE_HMAC_SALT=_DENY_SALT, OPEN_SOURCE_DENYLIST_HASHES="0" * 64)
        quoted = {"OPEN_SOURCE_HMAC_SALT": f'"{_DENY_SALT}"', "OPEN_SOURCE_DENYLIST_HASHES": "0" * 64}
        bad, said = repo.script("--commits", "HEAD", **quoted)
        check("s5_commits_refuses_a_quoted_salt", bad == 1 and "Invalid denylist configuration" in said, _quiet(said))
        check("s5_push_takes_the_environment_first", code == 0 and repo.remote_has(head), _quiet(out))


def test_s5_a_push_is_refused_when_the_check_cannot_run() -> None:
    """A deny list that cannot be read, or a git that fails, is a refusal and never a pass."""
    print("--- Section 5: the pre-push hook cannot run ---")
    import tempfile

    if not _push_tests_can_run():
        return
    bad_lists = {
        "a_missing_file": None,
        "a_bad_digest": f"OPEN_SOURCE_HMAC_SALT={_DENY_SALT}\nOPEN_SOURCE_DENYLIST_HASHES=abc\n",
        "one_line_only": f"OPEN_SOURCE_HMAC_SALT={_DENY_SALT}\n",
        "a_quoted_salt": f"OPEN_SOURCE_HMAC_SALT='{_DENY_SALT}'\nOPEN_SOURCE_DENYLIST_HASHES={'0' * 64}\n",
        "another_line": f"OPEN_SOURCE_HMAC_SALT={_DENY_SALT}\nOPEN_SOURCE_DENYLIST_HASHES={'0' * 64}\nSALT=x\n",
    }
    for name, text in bad_lists.items():
        with tempfile.TemporaryDirectory() as tmp:
            repo = _PushRepo(tmp)
            path = repo.tmp / "denylist"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            repo.ok("config", "nami.denylist", str(path))
            head = repo.commit("a.txt", "a\n")
            code, out = repo.run(["git", "push", "origin", "main"])
            check(f"s5_push_refuses_{name}", code != 0 and "Invalid denylist configuration" in out and not repo.remote_has(head), _quiet(out))

    with tempfile.TemporaryDirectory() as tmp:
        repo = _PushRepo(tmp)
        head = repo.commit("a.txt", "a\n")
        broken = repo.work / ".git" / "refs" / "remotes" / "origin" / "broken"
        broken.write_text("1" * 64 + "\n", encoding="utf-8")  # rev-list cannot read it
        code, out = repo.run(["git", "push", "origin", "main"])
        check("s5_push_refuses_when_rev_list_fails", code != 0 and "audit failed: git rev-list" in out and not repo.remote_has(head), _quiet(out))
        broken.unlink()

        line = f"refs/heads/main {head} refs/heads/main {'0' * 64}\n"
        code, out = repo.script("--push", "origin", str(repo.bare), stdin=line)
        check("s5_script_passes_the_same_line", code == 0, _quiet(out))
        code, out = repo.script("--push", "origin", str(repo.bare), stdin="refs/heads/main\n")
        check("s5_script_refuses_another_form_of_input", code == 1 and "another form" in out, _quiet(out))


def test_s5_the_commit_hook_and_the_ci_scan_use_the_same_rules() -> None:
    """pre-commit reads the deny list file too, and `--commits` (the CI) reads each commit of a range."""
    print("--- Section 5: the pre-commit hook and the CI scan ---")
    import tempfile

    if not _push_tests_can_run():
        return
    with tempfile.TemporaryDirectory() as tmp:
        repo = _PushRepo(tmp)
        repo.deny(_DENY_NAME)
        (repo.work / "a.txt").write_text(f"{_DENY_NAME}\n", encoding="utf-8")
        repo.ok("add", "a.txt")
        code, out = repo.run(["git", "commit", "-m", "add"])
        check("s5_commit_reads_the_deny_list_file", code != 0 and "leaked_real_name:a.txt:1" in out, _quiet(out))
        repo.ok("reset", "-q", "--hard")

        (repo.work / f"{_DENY_NAME}.txt").write_text("a\n", encoding="utf-8")
        repo.ok("add", f"{_DENY_NAME}.txt")
        code, out = repo.run(["git", "commit", "-m", "add"])
        check("s5_commit_refuses_a_name_in_a_file_name", code != 0 and "leaked_real_name:staged:file-name:1" in out
              and _DENY_NAME not in out, _quiet(out))
        repo.ok("reset", "-q", "--hard")

        (repo.work / ".env").write_text("A=1\n", encoding="utf-8")
        repo.ok("add", "-f", ".env")
        code, out = repo.run(["git", "commit", "-m", "add"])
        check("s5_commit_refuses_an_env_file", code != 0 and "forbidden_env_file:.env" in out, _quiet(out))
        sys.path.insert(0, str(Path(ROOT) / "ops"))
        try:
            from verify_open_source_clean import audit_repository
        finally:
            sys.path.pop(0)
        found = audit_repository(repo.work, denylist_hmacs=frozenset(), hmac_salt=b"")["violations"]
        check("s5_tree_scan_refuses_an_env_file", found == ["forbidden_env_file:.env"], found)
        repo.ok("reset", "-q", "--hard")

        import hashlib
        import hmac

        # A link to the hook in .git/hooks, in place of core.hooksPath.
        repo.ok("config", "--unset", "core.hooksPath")
        (repo.work / ".git" / "hooks").mkdir(exist_ok=True)
        (repo.work / ".git" / "hooks" / "pre-commit").symlink_to(Path(ROOT) / ".githooks" / "pre-commit")
        (repo.work / "ok.txt").write_text("ok\n", encoding="utf-8")
        repo.ok("add", "ok.txt")
        code, out = repo.run(["git", "commit", "-m", "add"])
        check("s5_commit_hook_works_as_a_link", code == 0 and "PASSED" in out, _quiet(out))

        named = repo.work / f"{_DENY_NAME}.txt"
        named.write_text("a\n", encoding="utf-8")
        digest = hmac.new(_DENY_SALT.encode(), _DENY_NAME.encode(), hashlib.sha256).hexdigest()
        found = audit_repository(repo.work, denylist_hmacs=frozenset({digest}), hmac_salt=_DENY_SALT.encode())["violations"]
        check("s5_tree_scan_refuses_a_name_in_a_file_name", found == ["leaked_real_name:tree:file-name:1"], found)
        named.unlink()

        repo.ok("checkout", "-q", "-b", "work")
        repo.commit("a.txt", "a\n")
        code, out = repo.script("--commits", "main..HEAD")
        check("s5_commits_passes_a_clean_range", code == 0 and "checked=2 files" in out, _quiet(out))
        repo.commit("config.py", f"KEY = '{_FAKE_KEY}'\n")
        repo.commit("config.py", None)
        code, out = repo.script("--commits", "main..HEAD")
        check("s5_commits_finds_a_removed_key", code == 1 and "leaked_api_key:" in out and ":config.py:1" in out, _quiet(out))
        code, out = repo.script("--commits", "no-such-ref..HEAD")
        check("s5_commits_refuses_a_bad_range", code == 1 and "audit failed" in out, _quiet(out))
        code, out = repo.script("--commits", "main..main", "--require-denylist")
        check("s5_commits_requires_the_list_from_the_environment", code == 1 and "requires OPEN_SOURCE_HMAC_SALT" in out, _quiet(out))


def test_s5_the_scan_knows_the_common_key_forms() -> None:
    print("--- Section 5: the common key forms ---")
    sys.path.insert(0, str(Path(ROOT) / "ops"))
    try:
        from verify_open_source_clean import scan_text_content
    finally:
        sys.path.pop(0)

    def kinds(text: str) -> list[str]:
        return [found.split(":")[0] for found in scan_text_content(text, "x", denylist_hmacs=frozenset(), hmac_salt=b"")]

    header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    cases = (
        ("leaked_private_key", header),
        ("leaked_private_key", '{"private_key": "-----BEGIN ' + 'PRIVATE KEY-----\\nMIIsynthetic"}'),
        ("leaked_private_key", "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----"),
        ("leaked_github_token", "token = gh" + "p_" + "a1B2" * 9),
        ("leaked_github_token", "gh" + "s_" + "a1B2" * 9),
        ("leaked_github_token", "github" + "_pat_" + "a1B2_" * 8),
        ("leaked_aws_key_id", "AK" + "IA" + "ABCD1234" * 2),
        ("leaked_google_api_key", "AI" + "za" + "aB-_1" * 7),
        ("leaked_slack_token", "xo" + "xb-1234567890-synthetic"),
        ("leaked_tg_token", "https://api.telegram.org/bot123456789" + ":" + "aB-_1" * 7 + "/getMe"),
        ("leaked_tg_token", "T=123456789" + ":" + "aB1_-" * 7),
        ("leaked_tg_token", "123456789" + ":" + "aB-_1" * 7 + "-old"),
        ("leaked_api_key", "\u5bc6\u94a5" + _FAKE_KEY),
        ("leaked_github_token", "\u5bc6\u94a5gh" + "p_" + "a1B2" * 9 + "\u3002"),
        ("leaked_aws_key_id", "\u5bc6\u94a5AK" + "IA" + "ABCD1234" * 2 + "\u7684"),
        ("leaked_tailscale_key", "ts" + "key-auth-kSynthetic1CNTRL-" + "a1B2" * 6),
    )
    for n, (kind, text) in enumerate(cases):
        check(f"s5_form_{n}_{kind}", kinds(text) == [kind], kinds(text))
    import hashlib
    import hmac

    from verify_open_source_clean import _text_of

    listed = frozenset(hmac.new(b"s", v.encode(), hashlib.sha256).hexdigest() for v in ("jos", "synthetic-person"))
    for name, raw, want in (("an_accented_word", "Jos\u00e9".encode(), 0), ("a_word_next_to_a_dash", b"-jos-", 1), ("a_word_next_to_a_cjk_letter", "\u7ed9jos\u7684".encode(), 1),
                            ("random_bytes", b"\x89PNG\0\xff jos \xff\0", 0), ("a_text_in_a_binary_file", b"\0\xffAuthor: synthetic-person\0", 1)):
        got = scan_text_content(_text_of(raw), "x", listed, b"s")
        check(f"s5_name_in_{name}", len(got) == want, got)
    for n, text in enumerate((f'check("{header}" not in text)', "-----BEGIN " + "PGP SIGNATURE-----", "-----BEGIN " + "PUBLIC KEY-----")):
        check(f"s5_no_key_{n}", kinds(text) == [], kinds(text))


def test_s6_streaming_directive_leak() -> None:
    """The stream never shows a tag, closed or half typed: at each start of the answer, `stream_text` has no
    part of it."""
    print("\n--- Section 6: Streaming directive leak defense ---")
    from app.reply_parse import stream_text
    check("s6_stream_full_directive_stripped", stream_text("[[回应:😂]]|||好") == "", stream_text("[[回应:😂]]|||好"))
    answer = "你好[[回应:😂]]|||好的"
    shown = [stream_text(answer[:n]) for n in range(1, len(answer) + 1)]
    check("s6_stream_partial_directive_held", not any("[" in s or "回应" in s for s in shown), str(shown))
    check("s6_stream_text_before_directive", shown[-1] == "你好", str(shown[-1:]))


def test_s6_stream_holds_a_directive_that_spans_a_separator() -> None:
    """The parse removes a directive as a whole, also when a separator is inside it (a line break in a quote). The
    stream must not cut the answer there: at each start of each answer, `stream_text` gives "" or the start of the
    first bubble that the full answer gets, and the first bubble when it is complete. (Synthetic text.)"""
    print("\n--- Section 6: the stream holds a directive with a separator inside ---")
    from app.reply_parse import drop_reasoning_lines, parse_reply_bubbles, stream_text

    quote = "周末的时候我打算去海边看日出然后吃一顿很丰盛的早餐顺便拍一些照片"
    body = "好的呀，我们一起去海边玩吧，今天的天气真的很不错呢"
    answers = {
        "line_break": f"[[reply:12|{quote}\n第二行引用的内容]]{body}|||明天再见",
        "blank_line": f"[[reply:12|{quote}\n\n第二段引用的内容]]{body}|||明天再见",
        "pipes": f"[[reply:12|{quote}|||第二段引用的内容]]{body}|||明天再见",
        "after_text": f"{body}[[reply:12|{quote}\n第二行引用的内容]]|||明天再见",
        "short_felt": f"{body}[[felt:\nwarm]]|||明天再见",
    }
    options = {"max_segments": 5, "max_sentences": 2, "hour": -1, "names": {"Nami"}}
    for name, full in answers.items():
        bubbles, _ = parse_reply_bubbles(drop_reasoning_lines(full, "Nami"), sticker_enabled=False, **options)
        first = bubbles[0].text if bubbles else ""
        shown = [stream_text(full[:end], bot_name="Nami", **options) for end in range(len(full) + 1)]
        wrong = [text for text in shown if not first.startswith(text)]
        check(f"s6_stream_directive_{name}_shows_only_the_start", bool(first) and not wrong,
              f"{wrong[:1]} first={first!r}")
        check(f"s6_stream_directive_{name}_shows_the_complete_bubble", shown[-1] == first,
              f"last={shown[-1]!r} first={first!r}")


def test_s6_stream_shows_only_the_start_of_the_sent_bubble() -> None:
    """The first bubble of the reply can end before a line of the answer ends, and the limit can leave it out: a
    directive at the start of the next line joins the two lines, and with one bubble for each reply the longer line
    is sent. At each start of the answer the stream gives "" or the start of the first sent bubble."""
    print("\n--- Section 6: the stream shows only the start of the sent bubble ---")
    import re

    from app.reply_parse import drop_reasoning_lines, parse_reply_bubbles, stream_reader

    long_line = (
        "这个问题其实要分开看，先说天气吧，周末两天气象台报的是多云转晴，白天二十度左右，早晚会凉一点，所以出门的话带一件薄外套就够了，"
        "伞倒是不用带，路上的人应该也不会太多，我们可以早点出发，坐第一班车过去，这样到公园门口的时候还能赶上刚开门。"
        "然后是吃的，我打算做几个饭团，再带一壶热茶，你要是想吃别的就提前跟我说一声")
    second = "对了，上次你说想看的那片花田今年开得很早，听说现在过去正好，再晚一个星期可能就谢了，所以别拖到下个月"
    short = "今天天气很好我们一起去公园里面看看那些刚刚开放的樱花然后再去吃点好吃的东西吧"
    cases = {
        "felt_line": (5, 2, f"{long_line}\n[[felt:warm]]{second}|||明天见"),
        "sticker_line": (5, 2, f"{long_line}\n[[sticker:开心]]{second}|||明天见"),
        "reply_line": (5, 2, f"{short}\n[[reply:12]]{second}|||明天见"),
        "one_bubble": (1, 0, f"{short}\n" + re.sub("[，。]", "", f"{long_line}{second}还有上次借给你的那本书记得一起带来我想再翻一遍里面讲花的那几页")),
    }
    for name, (most, sentences, full) in cases.items():
        options = {"max_segments": most, "max_sentences": sentences, "hour": -1, "names": {"Nami"}}
        bubbles, _ = parse_reply_bubbles(drop_reasoning_lines(full, "Nami"), sticker_enabled=False, **options)
        first = bubbles[0].text if bubbles else ""
        read = stream_reader(bot_name="Nami", **options)
        shown = [read(full[:end]) for end in range(len(full) + 1)]
        wrong = [text for text in shown if not first.startswith(text)]
        check(f"s6_stream_{name}_shows_only_the_start", bool(first) and not wrong, f"{wrong[:1]} first={first!r}")
        check(f"s6_stream_{name}_last", shown[-1] == ("" if most == 1 else first), f"last={shown[-1]!r} first={first!r}")


def test_s7_callback_authorization() -> None:
    print("--- Section 7: Callback authorization ---")
    import asyncio
    import dataclasses
    from types import SimpleNamespace

    from app import handlers
    from app.access import AccessGuard
    from app.config import Settings
    from app.db import Store
    from app.chat_settings import effective_locale

    group = -100777
    other = -100888
    owner = 88888888

    # AccessGuard judges callback queries by the clicked message's chat.
    s_whitelist = SimpleNamespace(owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group}), allow_any_chat=False)
    guard = AccessGuard(SimpleNamespace(settings=s_whitelist))
    seen: list[bool] = []

    async def handler(event: object, data: dict) -> str:
        seen.append(True)
        return "ok"

    def cq(chat_id: int) -> SimpleNamespace:
        return SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="supergroup")), from_user=SimpleNamespace(id=1))

    check("s7_guard_callback_allowed_chat", asyncio.run(guard(handler, cq(group), {})) == "ok")
    check("s7_guard_callback_foreign_chat_blocked", asyncio.run(guard(handler, cq(other), {})) is None and len(seen) == 1)
    # The real entry point puts an AccessGuard on the callback queries: a click from a chat outside the
    # allow list reaches no handler.
    from tests.suites._fixtures import run_main_until_polling

    started = run_main_until_polling(allowed_chat_id=group)
    guards = [m for m in started.dispatcher.callback_query.outer_middleware if isinstance(m, AccessGuard)]
    check("s7_guard_registered_for_callbacks", len(guards) == 1, len(guards))
    entry_seen: list[bool] = []

    async def entry_handler(event: object, data: dict) -> str:
        entry_seen.append(True)
        return "ok"

    check("s7_entry_guard_blocks_a_foreign_chat_callback",
          asyncio.run(guards[0](entry_handler, cq(other), {})) is None and entry_seen == [])
    check("s7_entry_guard_passes_the_allowed_chat_callback",
          asyncio.run(guards[0](entry_handler, cq(group), {})) == "ok" and entry_seen == [True])

    class Query:
        def __init__(self, data: str, user_id: int, chat_id: int, status: str = "member") -> None:
            self.data = data
            self.from_user = SimpleNamespace(id=user_id, full_name="T", username="t", language_code="zh")
            self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="supergroup", title="G"), message_id=1)
            self.answers: list[tuple[str, bool]] = []

            async def get_chat_member(cid: int, uid: int) -> SimpleNamespace:
                return SimpleNamespace(status=status)

            self.bot = SimpleNamespace(get_chat_member=get_chat_member)

        async def answer(self, text: str | None = None, **kwargs: object) -> None:
            self.answers.append((text or "", bool(kwargs.get("show_alert"))))

    store = Store(":memory:")
    try:
        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}))
        ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami")

        def lang(cid: int) -> str:
            return effective_locale(store, cid)

        before = lang(group)
        q = Query(f"hub:set_lang:{group}:en", user_id=5, chat_id=group, status="member")
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_member_cannot_change_group_language", lang(group) == before and q.answers and q.answers[-1][1], q.answers)

        q = Query(f"hub:set_lang:{other}:en", user_id=5, chat_id=group, status="administrator")
        before_other = lang(other)
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_cross_chat_set_lang_refused", lang(other) == before_other, q.answers)

        q = Query(f"hub:status:{other}", user_id=5, chat_id=group)
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_cross_chat_read_refused", q.answers and q.answers[-1][1], q.answers)

        q = Query(f"hub:set_lang:{group}:en", user_id=6, chat_id=group, status="administrator")
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_admin_can_change_group_language", lang(group) == "en", lang(group))

        q = Query(f"who:refresh:{other}:5", user_id=5, chat_id=group)
        asyncio.run(handlers.on_whoami_callback(q, ctx))
        check("s7_profile_refresh_cross_chat_refused", q.answers and q.answers[-1][1], q.answers)
    finally:
        store.close()


def test_focused_leaderboard_callback_authorization() -> None:
    """A leaderboard callback from a group outside the allow list is refused."""
    print("\n--- Focused: leaderboard callback authorization ---")
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiogram.enums import ChatType
    from aiogram.types import Chat, Message

    from app.handlers.whoami import leaderboard_callback_allowed

    def query_for(chat_id: int):
        chat = Chat.model_construct(id=chat_id, type=ChatType.SUPERGROUP, title="Synthetic Group")
        msg = Message.model_construct(
            message_id=101,
            date=datetime.fromtimestamp(2_000_000_000, UTC),
            chat=chat,
            text="Synthetic text",
        )
        return SimpleNamespace(
            data=f"rnk:{chat_id}:week",
            from_user=SimpleNamespace(id=67890),
            message=msg,
        )

    settings = SimpleNamespace(
        owner_ids=frozenset({12345}),
        allowed_chat_ids=frozenset({-100123}),
        allow_any_chat=False,
    )
    ctx = SimpleNamespace(settings=settings)

    allowed = leaderboard_callback_allowed(query_for(-100123), ctx, -100123)
    denied = leaderboard_callback_allowed(query_for(-100456), ctx, -100456)
    check("focused_admitted_group_callback_allowed", allowed is True, allowed)
    check(
        "focused_disallowed_group_callback_refused",
        denied is False,
        denied,
    )


def test_focused_leaderboard_group_context() -> None:
    """Leaderboard callbacks require an admitted group context that matches the target."""
    print("\n--- Focused: leaderboard group context ---")
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiogram.enums import ChatType
    from aiogram.types import Chat, Message

    from app.handlers.whoami import leaderboard_callback_allowed

    def query_for(chat_id: int):
        chat = Chat.model_construct(id=chat_id, type=ChatType.SUPERGROUP, title="Synthetic Group")
        msg = Message.model_construct(
            message_id=101,
            date=datetime.fromtimestamp(2_000_000_000, UTC),
            chat=chat,
            text="Synthetic text",
        )
        return SimpleNamespace(
            data=f"rnk:{chat_id}:week",
            from_user=SimpleNamespace(id=67890),
            message=msg,
        )

    settings = SimpleNamespace(
        owner_ids=frozenset({12345}),
        allowed_chat_ids=frozenset({-100123}),
        allow_any_chat=False,
    )
    ctx = SimpleNamespace(settings=settings)

    mismatch = leaderboard_callback_allowed(query_for(-100456), ctx, -100123)
    denied = leaderboard_callback_allowed(query_for(-100456), ctx, -100456)
    check(
        "focused_message_chat_mismatch_refused",
        mismatch is False,
        mismatch,
    )
    check(
        "focused_disallowed_group_context_refused",
        denied is False,
        denied,
        raise_on_fail=False,
    )


def test_focused_settings_fallback() -> None:
    """Stats and health alert paths accept settings that lack optional fields."""
    print("\n--- Focused: stats and health alert settings fallback ---")
    import asyncio
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers import core as handlers_core
    from app.handlers import stats as handlers_stats
    from app.llm_types import LLMError

    store = Store(":memory:")
    health = handlers_core.HEALTH
    saved = (health.failures, health.last_error, health.last_alert_at, health.alerted)
    try:
        fake_settings = SimpleNamespace(
            cost_prices={},
            cost_budget_daily=0.0,
            cost_gate="off",
        )
        ctx = SimpleNamespace(store=store, settings=fake_settings, bot_name="Nami")
        health.failures = 0
        health.last_error = ""
        health.last_alert_at = 0.0
        health.alerted = False

        try:
            text = handlers_stats._stats_overall(ctx, 0, 0.0)
            stats_error = None
        except Exception as exc:
            text = ""
            stats_error = type(exc).__name__
        check(
            "focused_stats_overall_without_optional_settings",
            stats_error is None and isinstance(text, str) and len(text) > 0,
            (stats_error, text[:80]),
            raise_on_fail=False,
        )

        # Each member can read the last error with /stats. The answer of a provider can echo the prompt of another chat.
        for name, error, shown, hidden in (
            ("echo_of_no_choices", LLMError("No choices in LLM response: {'echo': 'synthetic private line'}"), "LLMError: No choices in LLM response", "private line"),
            ("echo_of_bad_json", LLMError("Response is not valid JSON: synthetic private line"), "LLMError: Response is not valid JSON", "private line"),
            ("echo_in_another_error", ValueError("synthetic private line"), "ValueError", "private line"),
            ("reason_of_the_status", LLMError("HTTP 429: quota exceeded"), "HTTP 429: quota exceeded", "private line"),
        ):
            health.note_failure(error, 0.0)
            text = handlers_stats._stats_overall(ctx, 0, 0.0)
            check(f"stats_shows_no_answer_of_a_provider_{name}", shown in text and hidden not in text, text[-200:], raise_on_fail=False)

        sent: list[tuple[int, str]] = []

        class FakeBot:
            async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
                sent.append((chat_id, text))

        health.failures = 3
        health.last_error = "synthetic failure"
        health.last_alert_at = 0.0
        health.alerted = False
        try:
            asyncio.run(handlers_core._health_alert(ctx, FakeBot()))
            alert_error = None
        except Exception as exc:
            alert_error = type(exc).__name__
        check(
            "focused_health_alert_without_optional_settings",
            alert_error is None and sent == [],
            (alert_error, sent),
            raise_on_fail=False,
        )

        health.failures = 0
        health.last_alert_at = 0.0
        health.alerted = False
        try:
            asyncio.run(handlers_core._health_recovered(ctx, FakeBot(), failures=3, minutes=1.0))
            recovered_error = None
        except Exception as exc:
            recovered_error = type(exc).__name__
        check(
            "focused_health_recovered_without_optional_settings",
            recovered_error is None and sent == [],
            (recovered_error, sent),
        )
    finally:
        health.failures, health.last_error, health.last_alert_at, health.alerted = saved
        store.close()


_OLD_GROUP, _NEW_GROUP = -4100123, -1002000000123
_ELSEWHERE, _ELSEWHERE_NEW = -4100999, -1002000000999


def _group_update(chat_id: int, message_id: int, *, edited: bool = False, **fields: object) -> object:
    """An update as Telegram sends it: a message in a group (a basic group or a supergroup, by its ID)."""
    from datetime import UTC, datetime

    from aiogram.types import Chat, Message, Update, User

    kind = "supergroup" if chat_id < -(10**12) else "group" if chat_id < 0 else "private"
    message = Message(
        message_id=message_id, date=fields.pop("date", datetime.now(UTC)), chat=Chat(id=chat_id, type=kind, title="Synthetic"),
        from_user=User(id=111, is_bot=False, first_name="Mio"), **fields,
    )
    return Update(update_id=message_id, **{"edited_message" if edited else "message": message})


def _probe(dispatcher: object) -> list[int]:
    """The chat ID of each message that passes the access control. No handler runs."""
    passed: list[int] = []

    async def probe(_handler: object, event: object, _data: dict) -> None:
        passed.append(event.chat.id)

    dispatcher.message.outer_middleware(probe)
    return passed


def _chat_tables(store: object) -> list[str]:
    names = [row[0] for row in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    return sorted(n for n in names if any(c[1] == "chat_id" for c in store._conn.execute(f"PRAGMA table_info({n})").fetchall()))


def _rows_of(store: object, chat_id: int) -> dict[str, int]:
    """The row count of a chat in each table that has a chat_id (read from the database, so a new table is here too)."""
    return {n: store._conn.execute(f"SELECT COUNT(*) FROM {n} WHERE chat_id = ?", (chat_id,)).fetchone()[0] for n in _chat_tables(store)}


def _fill_chat(store: object, chat_id: int) -> None:
    """One synthetic row of the chat in each table that has a chat_id."""
    for table in _chat_tables(store):
        columns = [c for c in store._conn.execute(f"PRAGMA table_info({table})").fetchall() if c[1] != "id" and c[2] != "BLOB"]
        values = [chat_id if c[1] == "chat_id" else 900 + i if c[2] == "INTEGER" else f"w{i}" for i, c in enumerate(columns)]
        store._conn.execute(
            f"INSERT INTO {table} ({', '.join(c[1] for c in columns)}) VALUES ({', '.join('?' for _ in columns)})", values
        )
    store._conn.commit()


def test_s8_an_allowed_group_becomes_a_supergroup() -> None:
    """Telegram gives a group a new chat ID when it becomes a supergroup, and tells it with one service message in
    each of the two chats. She goes on in the new chat, also after a restart, with what she knows of the group."""
    print("--- Section 8: An allowed group becomes a supergroup ---")
    import tempfile

    from app import chat_settings, diary
    from app.persona import format_transcript, tail_ref_maps
    from tests.suites._fixtures import run_main_until_polling

    told_old = {"chat_id": _OLD_GROUP, "message_id": 5001, "migrate_to_chat_id": _NEW_GROUP}
    told_new = {"chat_id": _NEW_GROUP, "message_id": 1, "migrate_from_chat_id": _OLD_GROUP}
    env = {"PROACTIVE_CHAT_IDS": f"{_OLD_GROUP},{_ELSEWHERE}", "AUTO_UNPIN_CHAT_IDS": str(_OLD_GROUP),
           "OWNER_IDS": "777", "PROACTIVE_ENABLED": "true"}
    for order, (first, second) in {"old_first": (told_old, told_new), "new_first": (told_new, told_old)}.items():
        got: dict = {}

        async def live(dispatcher, bot, ctx, first=first, second=second, got=got) -> None:
            store = ctx.store
            passed = _probe(dispatcher)
            _fill_chat(store, _OLD_GROUP)
            store.messages._add(_OLD_GROUP, 222, "Ren", "a line of Ren", message_id=1)
            store.messages._add(_OLD_GROUP, 111, "Mio", "I agree", message_id=2, reply_to_id=1, reply_to_name="x")
            store.memories.add(_OLD_GROUP, "Mio keeps a quokka plush", weight=3, source_user_id=111)
            store.memories.add(_OLD_GROUP, "她喜欢红茶", weight=3, source_user_id=111)
            store.profiles.touch(_OLD_GROUP, 222, "Ren", "ren_s8")
            store.profiles.set_note(_OLD_GROUP, 222, "likes tea")
            store.profiles.touch(_OLD_GROUP, 333, "Kai", "kai_s8")
            store.profiles.reset_affinity(_OLD_GROUP, 333)
            store.plans.set_slang(_OLD_GROUP, "zzq", "a nap")
            store.stickers.add("f", "u8", "x", "s", chat_id=_OLD_GROUP)
            store.stickers.set_note("u8", "a sleepy cat", user_id=111, chat_id=_OLD_GROUP)
            store.reactions.add(chat_id=_OLD_GROUP, message_id=1, user_id=111, new_emoji="x")
            chat_settings.set_pacing(store, _OLD_GROUP, 0.25)
            chat_settings.set_paused(store, _OLD_GROUP, True)
            diary.write_entry(ctx.settings, "a quiet morning", source=diary.chat_source(ctx.settings, _OLD_GROUP))
            store.forgetme.set(222, True)
            before = _rows_of(store, _OLD_GROUP)
            await dispatcher.feed_update(bot, _group_update(**first))
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
            got["passed"] = list(passed)
            got["moved"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
            got["rows"] = (before, _rows_of(store, _NEW_GROUP), _rows_of(store, _OLD_GROUP))
            await dispatcher.feed_update(bot, _group_update(**second))
            await dispatcher.feed_update(bot, _group_update(**first))
            got["again"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
            got["lists"] = [sorted(getattr(ctx.settings, f"{name}_chat_ids")) for name in ("allowed", "proactive", "auto_unpin")]
            got["worker"] = ctx.proactive.chat_ids()
            got["old_keys"] = [tuple(r) for r in store._conn.execute(
                "SELECT kind, key FROM plans WHERE key LIKE ? AND kind <> 'group_moved'", (f"{_OLD_GROUP}%",)).fetchall()]
            got["pacing"] = chat_settings.pacing_of(store, _NEW_GROUP, 0.5)
            got["paused"] = chat_settings.is_paused(store, _NEW_GROUP)
            got["recall"] = [r["content"] for r in store.memories.recall_dated(_NEW_GROUP, "quokka", 5)]
            got["two_characters"] = [r["content"] for r in store.memories.recall_dated(_NEW_GROUP, "红茶", 5)]
            got["slang"] = store.plans.list_slangs(_NEW_GROUP)
            got["sticker"] = store.stickers.words("u8", chat_id=_NEW_GROUP)
            got["reset"] = store.profiles._affinity_was_reset(_NEW_GROUP, 333)
            got["diary"] = diary.read_entries(ctx.settings, {}, group=True).text
            # The messages of a supergroup start again at ID 1: an old message with the ID 1 is another message.
            got["visible"] = [r["text"] for r in store.messages.visible(_NEW_GROUP, 20, read="s8")]
            got["new_line"] = store.messages.record(_NEW_GROUP, 111, "Mio", "first line", message_id=1, once=True)
            got["edited"] = store.messages.update_by_message_id(_NEW_GROUP, 2, "an edit of another message")
            got["reactions"] = store.reactions.counts_for_messages(_NEW_GROUP, [1, 2])
            got["ids"] = [r["message_id"] for r in store.messages.recent(_NEW_GROUP, 20)]
            rows = store.messages.recent(_NEW_GROUP, 20)
            got["numbers"] = [part.split(")")[0] for entry in format_transcript(rows, "Nami", index_tail=12)
                              for part in entry["content"].split("#")[1:]]
            got["quotes"] = [{n: r["text"] for n, r in rows_of.items()} for rows_of in tail_ref_maps(rows, 12)]
            store.forgetme.set(222, False)
            got["note_back"] = (store.profiles.get(_NEW_GROUP, 222) or {}).get("note")

        async def restarted(dispatcher, bot, ctx, got=got) -> None:
            passed = _probe(dispatcher)
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 9, text="hello again"))
            await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 9, text="nobody can write here"))
            got["after_restart"] = passed
            got["lists_after_restart"] = [sorted(getattr(ctx.settings, f"{n}_chat_ids")) for n in ("allowed", "proactive", "auto_unpin")]

        async def removed(dispatcher, bot, ctx, second=second, got=got) -> None:
            passed = _probe(dispatcher)
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 10, text="still here?"))
            await dispatcher.feed_update(bot, _group_update(**second))
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 11, text="and now?"))
            got["after_removal"] = passed

        with tempfile.TemporaryDirectory() as folder:
            run = run_main_until_polling(_OLD_GROUP, during=live, folder=folder, env=env)
            run_main_until_polling(_OLD_GROUP, during=restarted, folder=folder, env=env)
            run_main_until_polling(_ELSEWHERE, during=removed, folder=folder, env=env)
        name = f"s8_{order}"
        lists = [[_NEW_GROUP], [_NEW_GROUP, _ELSEWHERE], [_NEW_GROUP]]
        soft = {"raise_on_fail": False}
        check(f"{name}_a_line_in_the_new_chat_passes", got["passed"] == [_NEW_GROUP], got["passed"], **soft)
        check(f"{name}_each_row_is_under_the_new_id", got["moved"], got["rows"], **soft)
        check(f"{name}_the_second_message_changes_nothing", got["again"], **soft)
        check(f"{name}_each_list_of_chats_has_the_new_id", got["lists"] == lists, got["lists"], **soft)
        check(f"{name}_her_own_messages_go_to_the_new_chat", got["worker"] == [_NEW_GROUP], got["worker"], **soft)
        check(f"{name}_no_small_record_stays", got["old_keys"] == [], got["old_keys"], **soft)
        check(f"{name}_settings_of_the_chat", got["pacing"] == (0.25, False) and got["paused"], (got["pacing"], got["paused"]), **soft)
        check(f"{name}_memories", "Mio keeps a quokka plush" in got["recall"], got["recall"], **soft)
        check(f"{name}_memories_by_two_characters", "她喜欢红茶" in got["two_characters"], got["two_characters"], **soft)
        check(f"{name}_slang_and_sticker_note", got["slang"] == {"zzq": "a nap"} and got["sticker"] == "a sleepy cat",
              (got["slang"], got["sticker"]), **soft)
        check(f"{name}_affinity_reset", got["reset"], **soft)
        check(f"{name}_diary_entry_of_the_group", "a quiet morning" in got["diary"], got["diary"], **soft)
        check(f"{name}_an_answer_to_a_forgetme_member_stays_hidden",
              "I agree" not in got["visible"] and "w3" in got["visible"], got["visible"], **soft)
        check(f"{name}_a_new_message_id_is_not_an_old_message",
              got["new_line"] > 0 and got["edited"] == 0 and got["reactions"] == {}, (got["new_line"], got["edited"], got["reactions"]), **soft)
        check(f"{name}_no_old_message_id_is_a_target", sorted(set(got["ids"])) == [0, 1], got["ids"], **soft)
        # The number 1 in the prompt is the new message 1 only: a quote of an old line would go to a new message.
        check(f"{name}_an_old_line_has_no_number", got["numbers"] == ["1"] and all(
              set(rows_of.values()) == {"first line"} for rows_of in got["quotes"]), (got["numbers"], got["quotes"]), **soft)
        check(f"{name}_rememberme_brings_the_note_back", got["note_back"] == "likes tea", got["note_back"], **soft)
        check(f"{name}_after_a_restart", got["after_restart"] == [_NEW_GROUP] and got["lists_after_restart"] == lists,
              (got["after_restart"], got["lists_after_restart"]), **soft)
        check(f"{name}_the_owner_removes_the_group_by_its_old_id", got["after_removal"] == [], got["after_removal"], **soft)
        lines = [r.getMessage() for r in run.records if str(_NEW_GROUP) in r.getMessage() and str(_OLD_GROUP) in r.getMessage()]
        check(f"{name}_one_log_line_has_both_ids", len(lines) == 1, lines, **soft)


def test_s8_a_group_change_gives_no_other_access() -> None:
    """Only the service message of Telegram for an allowed group moves a group, and never into the rows of another one."""
    print("--- Section 8: What does not move a group ---")
    from aiogram.types import Chat, Message

    from tests.suites._fixtures import run_main_until_polling

    in_use = -1002000000555
    refused = {
        "a_group_that_is_not_allowed": dict(chat_id=_ELSEWHERE, migrate_to_chat_id=_ELSEWHERE_NEW),
        "a_new_chat_from_a_group_that_is_not_allowed": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=_ELSEWHERE),
        "to_a_private_chat": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=666),
        "from_a_private_chat": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=777),
        "to_the_same_id": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=_OLD_GROUP),
        "to_a_basic_group": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=_ELSEWHERE),
        "a_private_chat_that_names_a_group": dict(chat_id=666, migrate_from_chat_id=_OLD_GROUP),
        "to_a_chat_that_has_rows": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=in_use),
        "an_edit": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=_OLD_GROUP, edited=True),
        "a_quote_of_a_service_message": dict(
            chat_id=_ELSEWHERE_NEW, text="look",
            reply_to_message=Message(message_id=4, date=0, chat=Chat(id=_ELSEWHERE_NEW, type="supergroup"), migrate_from_chat_id=_OLD_GROUP)),
    }
    results: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        for chat in (_OLD_GROUP, _ELSEWHERE, 777):
            _fill_chat(store, chat)
        store.memories.add(in_use, "a fact of another group", weight=3)
        chats = (_OLD_GROUP, _ELSEWHERE, _ELSEWHERE_NEW, in_use, 777, 666)
        before = {chat: _rows_of(store, chat) for chat in chats}
        for number, (name, fields) in enumerate(refused.items(), start=10):
            passed.clear()
            await dispatcher.feed_update(bot, _group_update(message_id=number, **fields))
            for chat in (_ELSEWHERE, _ELSEWHERE_NEW, in_use, 666):
                await dispatcher.feed_update(bot, _group_update(chat, number + 100, text="can I come in"))
            results[name] = ([c for c in passed if c != _OLD_GROUP], {chat: _rows_of(store, chat) for chat in chats} == before)
        # The control: the same group with a real change.
        passed.clear()
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 90, migrate_to_chat_id=_NEW_GROUP))
        # Telegram never moves one group two times, and two groups never become one.
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 91, migrate_to_chat_id=_ELSEWHERE_NEW))
        for chat in (_NEW_GROUP, _ELSEWHERE_NEW):
            await dispatcher.feed_update(bot, _group_update(chat, 92, text="hello"))
        results["control"] = passed

    async def each_group(dispatcher, bot, ctx) -> None:
        # ALLOWED_CHAT_IDS=*: the old chat stays allowed, so the record of the move is what stops a second one.
        store = ctx.store
        _probe(dispatcher)
        _fill_chat(store, _OLD_GROUP)
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 90, migrate_to_chat_id=_NEW_GROUP))
        _fill_chat(store, _OLD_GROUP)
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 91, migrate_to_chat_id=_ELSEWHERE_NEW))
        results["each_group"] = [any(_rows_of(store, chat).values()) for chat in (_NEW_GROUP, _ELSEWHERE_NEW)]

    run_main_until_polling(_OLD_GROUP, during=live, env={"OWNER_IDS": "777"})
    run_main_until_polling(during=each_group, env={"ALLOWED_CHAT_IDS": "*"})
    check("s8_one_group_moves_one_time", results["each_group"] == [True, False], results["each_group"], raise_on_fail=False)
    for name in refused:
        entered, same = results[name]
        check(f"s8_{name}_gives_no_access", entered == [], entered, raise_on_fail=False)
        check(f"s8_{name}_moves_no_row", same, raise_on_fail=False)
    check("s8_the_real_change_works_after_them", results["control"] == [_NEW_GROUP], results["control"])


def _place_update(chat_id: int, number: int, by: int, before: str, after: str, *, kind: str | None = None,
                  actor_bot: bool = False, target: int = 4242, second: int = 0) -> object:
    """An update as Telegram sends it when the user `by` changes her place in a chat (`my_chat_member`)."""
    from datetime import UTC, datetime

    from aiogram import types

    def status(name: str) -> object:
        her = types.User(id=target, is_bot=True, first_name="Nami")
        if name == "restricted":
            rights = {f: False for f, info in types.ChatMemberRestricted.model_fields.items()
                      if info.is_required() and f not in ("user", "is_member", "until_date")}
            return types.ChatMemberRestricted(user=her, is_member=True, until_date=0, **rights)
        if name == "administrator":
            rights = {f: False for f, info in types.ChatMemberAdministrator.model_fields.items() if info.is_required() and f != "user"}
            return types.ChatMemberAdministrator(user=her, **rights)
        return {"left": types.ChatMemberLeft, "member": types.ChatMemberMember}[name](user=her)

    kind = kind or ("supergroup" if chat_id < -(10**12) else "group")
    change = types.ChatMemberUpdated(
        chat=types.Chat(id=chat_id, type=kind, title="Tea club"), from_user=types.User(id=by, is_bot=actor_bot, first_name="Mio"),
        date=datetime.fromtimestamp(1577836800 + second, UTC), old_chat_member=status(before), new_chat_member=status(after),
    )
    return types.Update(update_id=number, my_chat_member=change)


def test_s8_an_owner_adds_her_to_a_group() -> None:
    """An owner who adds her to a group in Telegram gives the permission: she talks there at once and after a restart.
    Any other user gives none, and the permission ends when another user brings her back."""
    print("--- Section 8: An owner adds her to a group ---")
    import tempfile
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    from app.access import her_groups
    from tests.suites._fixtures import run_main_until_polling

    owner, other = 777, 111
    club, silent, others, channel = -1002000000888, -1002000000777, -1002000000666, -1002000000444
    got: dict = {}
    numbers = iter(range(10, 10_000))

    async def lines(dispatcher, bot, passed, *chats) -> list[int]:
        passed.clear()
        for chat in chats:
            await dispatcher.feed_update(bot, _group_update(chat, next(numbers), text="hello"))
        return list(passed)

    async def place(dispatcher, bot, ctx, chat, by, before, after, **kind) -> None:
        await dispatcher.feed_update(bot, _place_update(chat, next(numbers), by, before, after, **kind), ctx=ctx)

    async def first(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        bot.send_message = AsyncMock()
        everywhere = (club, others, channel, _OLD_GROUP)
        got["before"] = await lines(dispatcher, bot, passed, *everywhere)
        await place(dispatcher, bot, ctx, club, owner, "left", "member")
        await place(dispatcher, bot, ctx, others, other, "left", "member")
        await place(dispatcher, bot, ctx, others, owner, "member", "administrator")
        await place(dispatcher, bot, ctx, channel, owner, "left", "administrator", kind="channel")
        await place(dispatcher, bot, ctx, _OLD_GROUP, owner, "left", "member")
        got["after"] = await lines(dispatcher, bot, passed, *everywhere)
        got["told"] = [(c.args[0], "Tea club" in c.args[1]) for c in bot.send_message.await_args_list]
        got["worker"] = ctx.proactive.chat_ids()
        bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=SendMessage(chat_id=owner, text="x"), message="synthetic"))
        await place(dispatcher, bot, ctx, silent, owner, "left", "member")
        got["with_no_private_chat"] = await lines(dispatcher, bot, passed, silent)

    async def second(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["restart"] = await lines(dispatcher, bot, passed, club, silent, others)
        for chat in (club, silent, _OLD_GROUP):
            await place(dispatcher, bot, ctx, chat, other, "member", "left")
        got["worker_when_she_left"] = ctx.proactive.chat_ids()
        await place(dispatcher, bot, ctx, club, other, "left", "member")
        await place(dispatcher, bot, ctx, silent, owner, "left", "member")
        await place(dispatcher, bot, ctx, _OLD_GROUP, other, "left", "member")
        got["back"] = await lines(dispatcher, bot, passed, club, silent, _OLD_GROUP)
        got["worker_after"] = ctx.proactive.chat_ids()

    async def third(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["back_restart"] = await lines(dispatcher, bot, passed, club, silent, _OLD_GROUP)
        await place(dispatcher, bot, ctx, silent, other, "administrator", "member")
        got["another_right"] = await lines(dispatcher, bot, passed, silent)

    async def with_another_owner(dispatcher, bot, ctx) -> None:
        got["with_another_owner"] = await lines(dispatcher, bot, _probe(dispatcher), silent, _OLD_GROUP)

    async def fourth(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["owner_is_back"] = await lines(dispatcher, bot, passed, silent)
        # She was off when a member removed her, and Telegram keeps an update for 24 hours only.
        await place(dispatcher, bot, ctx, silent, other, "left", "member")
        got["back_with_no_word_that_she_left"] = await lines(dispatcher, bot, passed, silent)

    async def each_group(dispatcher, bot, ctx) -> None:
        bot.send_message = AsyncMock()
        await place(dispatcher, bot, ctx, club, owner, "left", "member")
        got["each_group"] = (bot.send_message.await_count, her_groups(ctx.settings))

    async def then_a_list(dispatcher, bot, ctx) -> None:
        got["then_a_list"] = await lines(dispatcher, bot, _probe(dispatcher), club, others)

    env = {"OWNER_IDS": str(owner), "PROACTIVE_ENABLED": "true"}
    with tempfile.TemporaryDirectory() as folder:
        for during in (first, second, third, with_another_owner, fourth):
            settings = {**env, "OWNER_IDS": "888"} if during is with_another_owner else env
            run = run_main_until_polling(_OLD_GROUP, during=during, folder=folder, virtual=True, env=settings)
    with tempfile.TemporaryDirectory() as folder:
        run_main_until_polling(during=each_group, folder=folder, virtual=True, env={**env, "ALLOWED_CHAT_IDS": "*"})
        run_main_until_polling(_OLD_GROUP, during=then_a_list, folder=folder, virtual=True, env=env)
    # Telegram sends only the kinds of updates that the polling asks for.
    missing = (set(run.dispatcher.resolve_used_update_types()) | {"my_chat_member"}) - set(run.asked)
    check("s8_the_polling_asks_for_each_kind_with_a_handler", missing == set(), missing, raise_on_fail=False)
    wanted = {
        "before": [_OLD_GROUP], "after": [club, _OLD_GROUP], "told": [(owner, True)], "worker": sorted([club, _OLD_GROUP]),
        "with_no_private_chat": [silent], "restart": [club, silent], "back": [silent, _OLD_GROUP],
        "worker_when_she_left": [_OLD_GROUP], "worker_after": sorted([silent, _OLD_GROUP]), "back_restart": [silent, _OLD_GROUP],
        "another_right": [silent], "with_another_owner": [_OLD_GROUP], "owner_is_back": [], "back_with_no_word_that_she_left": [],
        "each_group": (0, set()), "then_a_list": [],
    }
    for name, value in wanted.items():
        check(f"s8_owner_adds_her_{name}", got.get(name) == value, got.get(name), raise_on_fail=False)


def test_s8_latest_membership_wins() -> None:
    """Queued changes use Telegram time and update ID, including across a restart and a change of settings."""
    import tempfile
    from unittest.mock import AsyncMock

    from app.messages import ANONYMOUS_BOT_ID
    from tests.suites._fixtures import run_main_until_polling

    results = {}
    env = {"OWNER_IDS": f"777,888,{ANONYMOUS_BOT_ID}"}

    async def start(dispatcher, bot, ctx):
        bot.send_message = AsyncMock()
        for change in (
            _place_update(-3, 10, 777, "left", "member", target=1234),
            _place_update(-4, 11, ANONYMOUS_BOT_ID, "left", "member"),
            _place_update(-5, 12, 888, "left", "member", actor_bot=True),
            _place_update(777, 13, 777, "left", "member", kind="private"),
            _place_update(-6, 15, 111, "member", "left"),
            _place_update(-6, 14, 777, "left", "member"),
            _place_update(-7, 16, 888, "left", "administrator"),
            _place_update(-7, 16, 888, "left", "administrator"),
            _place_update(-8, 20, 777, "left", "member"),
            _place_update(-8, 21, 777, "member", "left"),
            _place_update(-9, 30, 111, "left", "member"),
            _place_update(-9, 1, 777, "left", "member", second=1),
        ):
            await dispatcher.feed_update(bot, change, ctx=ctx)
        results["access"] = sorted(ctx.settings.allowed_chat_ids)
        results["notes"] = [c.args[0] for c in bot.send_message.await_args_list]

    async def after(dispatcher, bot, ctx):
        await dispatcher.feed_update(bot, _place_update(-8, 20, 777, "left", "member"), ctx=ctx)
        results["restart"] = sorted(ctx.settings.allowed_chat_ids)

    with tempfile.TemporaryDirectory() as folder:
        run_main_until_polling(_OLD_GROUP, during=start, folder=folder, virtual=True, env=env)
        run_main_until_polling(-7, folder=folder, virtual=True, env=env)
        run_main_until_polling(_OLD_GROUP, during=after, folder=folder, virtual=True, env=env)
    check("s8_latest_membership_and_explicit_takeover", results == {
        "access": [_OLD_GROUP, -9, -7], "notes": [888, 777, 777], "restart": [_OLD_GROUP, -9],
    }, results, raise_on_fail=False)


def test_s8_a_group_of_an_owner_becomes_a_supergroup() -> None:
    """Keep access through the events of one migration. A separate removal ends it."""
    print("--- Section 8: A group that an owner added her to becomes a supergroup ---")
    import itertools
    import tempfile

    from tests.suites._fixtures import run_main_until_polling

    owner, other = 777, 111
    steps = {
        "told": lambda: _group_update(_ELSEWHERE, 50, date=1577836800, migrate_to_chat_id=_ELSEWHERE_NEW),
        "late_move": lambda: _group_update(_ELSEWHERE, 55, date=1577836861, migrate_to_chat_id=_ELSEWHERE_NEW),
        "late_join": lambda: _place_update(_ELSEWHERE_NEW, 56, other, "left", "member", second=61),
        "left": lambda: _place_update(_ELSEWHERE, 51, other, "member", "left"),
        "came_by_other": lambda: _place_update(_ELSEWHERE_NEW, 52, other, "left", "member"),
        "came_by_owner": lambda: _place_update(_ELSEWHERE_NEW, 53, owner, "left", "member"),
        "new_left": lambda: _place_update(_ELSEWHERE_NEW, 54, owner, "member", "left"),
        "old_replay": lambda: _place_update(_ELSEWHERE, 40, owner, "left", "member"),
    }
    results, expected = {}, {}
    pairs = {"old_replay": ("told", "old_replay"), "late_move": ("left", "late_move"), "late_join": ("told", "late_join")}
    for came, from_env in itertools.product(("came_by_other", "came_by_owner", "new_left", *pairs), (False, True)):
        orders = [pairs[came]] if came in pairs else itertools.permutations(("told", "left", came))
        for order in orders:
            async def live(dispatcher, bot, ctx, order=order, from_env=from_env) -> None:
                passed = _probe(dispatcher)
                if not from_env:
                    await dispatcher.feed_update(bot, _place_update(_ELSEWHERE, 40, owner, "left", "member"), ctx=ctx)
                ctx.store.memories.add(_ELSEWHERE, "a fact of the group", weight=3)
                for step in order:
                    await dispatcher.feed_update(bot, steps[step](), ctx=ctx)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 60, text="hello"))
                if came == "old_replay":
                    await dispatcher.feed_update(bot, _group_update(_ELSEWHERE, 62, text="hello"))
                results[key] = [list(passed), _rows_of(ctx.store, _ELSEWHERE_NEW)["memories"]]
                # Later, she leaves the supergroup and another user brings her back.
                passed.clear()
                for number, (before, after) in enumerate((("member", "left"), ("left", "member")), start=70):
                    await dispatcher.feed_update(bot, _place_update(_ELSEWHERE_NEW, number, other, before, after), ctx=ctx)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 72, text="and now?"))
                results[key].append(list(passed))

            async def restarted(dispatcher, bot, ctx) -> None:
                passed = _probe(dispatcher)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 61, text="hello again"))
                results[key].append(list(passed))

            key = f"{'setting' if from_env else 'owner'}_{'_'.join(order)}"
            allowed = _ELSEWHERE if from_env else _OLD_GROUP
            moved = from_env or came != "late_move"
            active = from_env or came in ("came_by_owner", "came_by_other", "old_replay")
            expected[key] = [[_ELSEWHERE_NEW] if active else [], int(moved), *([[_ELSEWHERE_NEW]] * 2 if from_env else [[], []])]
            with tempfile.TemporaryDirectory() as folder:
                run_main_until_polling(allowed, during=live, folder=folder, virtual=True, env={"OWNER_IDS": str(owner)})
                run_main_until_polling(allowed, during=restarted, folder=folder, virtual=True, env={"OWNER_IDS": str(owner)})
    # The permission of the setting stays when another user brings her back. The one of an owner ends.
    wrong = {k: v for k, v in results.items() if v != expected[k]}
    check("s8_each_order_keeps_the_group", len(results) == 42 and wrong == {}, wrong, raise_on_fail=False)


def test_s8_an_upgrade_never_opens_a_closed_group() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from app.group_moves import move
    from tests.suites._fixtures import run_main_until_polling

    results = {}

    async def live(dispatcher, bot, ctx):
        bot.send_message = AsyncMock()
        for i, (allowed, first, refusal) in enumerate(itertools.product((False, True), repeat=3)):
            old, new = _ELSEWHERE - i, _ELSEWHERE_NEW - i
            async def send(change):
                await dispatcher.feed_update(bot, change, ctx=ctx)
            await send(_place_update(old, 10, 777 if allowed else 111, "left", "member"))
            bot.send_message.reset_mock()
            for action in (("arrival", "move") if first else ("move", "arrival")):
                if action == "arrival":
                    await send(_place_update(new, 12, 777 if not allowed else 111, "left", "member"))
                    await send(_place_update(new, 13, 777, "member", "administrator"))
                elif refusal:
                    move(ctx, old, new)
                else:
                    await send(_group_update(old, 11, date=1577836800, migrate_to_chat_id=new))
            await asyncio.sleep(3)
            results[allowed, first, refusal] = new in ctx.settings.allowed_chat_ids, bot.send_message.await_count
        old, new = -990, _ELSEWHERE_NEW - 20
        await send(_place_update(old, 35, 111, "left", "member"))
        await send(_place_update(new, 36, 777, "left", "member"))
        await asyncio.sleep(3)
        before = new in ctx.settings.allowed_chat_ids
        await send(_group_update(old, 37, date=1577836800, migrate_to_chat_id=new))
        results["late"] = before, new in ctx.settings.allowed_chat_ids

    run_main_until_polling(_OLD_GROUP, during=live, env={"OWNER_IDS": "777"}, virtual=True)
    check("s8_late_upgrade_withdraws_only_the_arrival", results.pop("late") == (True, False), raise_on_fail=False)
    for key, got in results.items():
        check(f"s8_upgrade_{key}", got == (key[0], 0), got, raise_on_fail=False)


def test_s8_grant_lifetime_and_private_note() -> None:
    import asyncio
    import tempfile
    from unittest.mock import AsyncMock, patch

    from aiogram.types import Message
    from app.handlers.hub import on_help
    from app.messages import ANONYMOUS_BOT_ID
    from tests.suites._fixtures import run_main_until_polling

    got = {}
    async def live(dispatcher, bot, ctx):
        bot.send_message = AsyncMock()
        ctx.can_read_all_group_messages = False
        passed = _probe(dispatcher)
        start = asyncio.get_running_loop().time()
        await dispatcher.feed_update(bot, _place_update(_ELSEWHERE_NEW, 1, 777, "left", "member"), ctx=ctx)
        await dispatcher.feed_update(bot, _place_update(-11, 2, 777, "left", "member"), ctx=ctx)
        await dispatcher.feed_update(bot, _place_update(-12, 3, 777, "left", "member"), ctx=ctx)
        await dispatcher.feed_update(bot, _place_update(-13, 4, ANONYMOUS_BOT_ID, "left", "member"), ctx=ctx)
        for chat in (-11, _OLD_GROUP, 777):
            await dispatcher.feed_update(bot, _group_update(chat, 5, text="Hi"))
        got["immediate"] = passed == [-11, _OLD_GROUP, 777] and _ELSEWHERE_NEW not in ctx.settings.allowed_chat_ids
        first = bot.send_message.await_args_list[0]
        preview = first.kwargs.get("link_preview_options")
        got["note"] = ("Tea" not in first.args[1], "privacy" in first.args[1].lower(), bool(preview and preview.is_disabled))
        with patch.object(Message, "reply", new=AsyncMock()) as reply:
            counts = []
            for cmd in ("/start@nami_test_bot sample", "/start", "/help"):
                await on_help(_group_update(-11, 6, text=cmd).message, ctx)
                counts.append(reply.await_count)
        got["commands"] = counts
        await asyncio.sleep(1)
        got["waiting"] = _ELSEWHERE_NEW not in ctx.settings.allowed_chat_ids
        await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 7, text="Hi"))
        got["next_message"] = passed[-1] == _ELSEWHERE_NEW and 2 <= asyncio.get_running_loop().time() - start < 2.5
        await dispatcher.feed_update(bot, _place_update(_NEW_GROUP, 8, 777, "left", "member"), ctx=ctx)

    async def restarted(dispatcher, bot, ctx):
        got["cancelled"] = _NEW_GROUP not in ctx.settings.allowed_chat_ids

    async def wildcard(dispatcher, bot, ctx):
        for change in (_place_update(-11, 9, 777, "member", "administrator"),
                       _place_update(-12, 10, 111, "member", "left"), _place_update(-14, 11, 777, "left", "member")):
            await dispatcher.feed_update(bot, change, ctx=ctx)

    async def after(dispatcher, bot, ctx):
        got["wildcard"] = sorted(ctx.settings.added_groups)

    with tempfile.TemporaryDirectory() as folder:
        env = {"OWNER_IDS": "777", "BOT_LOCALE": "en", "MUTED_NAMES": "Tea"}
        def run(fn, **extra):
            return run_main_until_polling(_OLD_GROUP, during=fn, env={**env, **extra}, folder=folder, virtual=True)
        first = run(live)
        run(restarted)
        middle = run(wildcard, ALLOWED_CHAT_IDS="*")
        run(after)
        got["logs"] = (any("reason=anonymous" in r.getMessage() for r in first.records),
                       any("Group permission ended chat=-12" in r.getMessage() for r in middle.records))
    for name, want in {"immediate": True, "waiting": True, "next_message": True, "cancelled": True, "note": (True, True, True),
                       "commands": [0, 1, 2], "wildcard": [_ELSEWHERE_NEW, -11], "logs": (True, True)}.items():
        check(f"s8_grant_{name}", got[name] == want, got[name], raise_on_fail=False)


def test_s8_upgrade_preserves_the_original_authority() -> None:
    import asyncio
    import tempfile
    from unittest.mock import AsyncMock

    from tests.suites._fixtures import run_main_until_polling

    async def grant(dispatcher, bot, ctx):
        for i in range(3):
            await dispatcher.feed_update(bot, _place_update(-20 - i, i + 1, 777, "left", "member"), ctx=ctx)

    got = []
    async def upgrade(dispatcher, bot, ctx):
        bot.send_message = AsyncMock()
        for i in range(3):
            old, new = -20 - i, _ELSEWHERE_NEW - i
            await dispatcher.feed_update(bot, _place_update(new, i + 11, 888, "left", "member"), ctx=ctx)
            await dispatcher.feed_update(bot, _group_update(old, i + 20, date=1577836800, migrate_to_chat_id=new))
        await asyncio.sleep(3)
        got.append((sorted(ctx.settings.allowed_chat_ids), bot.send_message.await_count))
    async def back(dispatcher, bot, ctx):
        got.append(sorted(ctx.settings.allowed_chat_ids))

    with tempfile.TemporaryDirectory() as folder:
        def run(allowed, owners, fn=None):
            run_main_until_polling(allowed, folder=folder, during=fn, virtual=True, env={"OWNER_IDS": owners})
        run(_OLD_GROUP, "777,888", grant)
        run(-20, "777,888")  # The setting replaces this grant, then the group leaves the setting.
        run(_OLD_GROUP, "777,888", upgrade)
        run(_OLD_GROUP, "888", back)  # The original owner keeps authority through an upgrade by another admin.
    check("s8_upgrade_inherits_only_original_grants", got == [([_ELSEWHERE_NEW - 2, _ELSEWHERE_NEW - 1, _OLD_GROUP], 0),
          [_OLD_GROUP]], got, raise_on_fail=False)


def test_s8_role_before_migration() -> None:
    from unittest.mock import AsyncMock

    from tests.suites._fixtures import run_main_until_polling

    results = {}
    async def live(dispatcher, bot, ctx):
        bot.send_message = AsyncMock()
        passed = _probe(dispatcher)
        roles = (("member", "administrator"), ("restricted", "member"))
        for i, (allowed, order, role) in enumerate(itertools.product((False, True), ("BCD", "BACD", "ABC"), roles)):
            old, new = _ELSEWHERE - i, _ELSEWHERE_NEW - i
            await dispatcher.feed_update(bot, _place_update(old, 10, 777 if allowed else 111, "left", "member"), ctx=ctx)
            bot.send_message.reset_mock()
            steps = {"A": _place_update(old, 11, 111, "member", "left"), "B": _place_update(new, 12, 777, *role),
                     "C": _group_update(old, 13, date=1577836800, migrate_to_chat_id=new),
                     "D": _group_update(new, 14, date=1577836800, migrate_from_chat_id=old)}
            for step in order:
                await dispatcher.feed_update(bot, steps[step], ctx=ctx)
            await dispatcher.feed_update(bot, _group_update(new, 15, text="hello"))
            results[allowed, order, role[0]] = new in passed, bot.send_message.await_count
        ctx.can_read_all_group_messages = False
        for i, status in enumerate(("member", "administrator")):
            await dispatcher.feed_update(bot, _place_update(-90 - i, 20 + i, 777, "left", status), ctx=ctx)
            results[status] = bot.send_message.await_args.args[1].lower()

    run_main_until_polling(_OLD_GROUP, during=live, env={"OWNER_IDS": "777", "BOT_LOCALE": "en"}, virtual=True)
    member, admin = results.pop("member"), results.pop("administrator")
    for key, got in results.items():
        check(f"s8_role_{key}", got == (key[0], 0), got, raise_on_fail=False)
    check("s8_privacy_admin", "privacy" not in admin, admin, raise_on_fail=False)
    check("s8_privacy_member", "privacy" in member and "administrator" in member, member, raise_on_fail=False)


def test_s8_polling_checks_membership_once() -> None:
    import asyncio
    import tempfile
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
    from aiogram.methods import GetChatMember, GetUpdates
    from tests.suites._fixtures import run_main_until_polling

    groups = [-10, -11, -12, -13, -14]
    got = {}
    async def grant(dispatcher, bot, ctx):
        for i, chat in enumerate(groups):
            await dispatcher.feed_update(bot, _place_update(chat, i, 777, "left", "member"), ctx=ctx)

    async def startup(dispatcher, bot, ctx):
        seen = []
        async def membership(chat_id, user_id):
            seen.append(chat_id)
            if chat_id in (-12, -13):
                exc = TelegramForbiddenError if chat_id == -12 else TelegramNetworkError
                raise exc(method=GetChatMember(chat_id=chat_id, user_id=user_id), message="synthetic")
            return SimpleNamespace(status={-10: "left", -11: "kicked", -14: "member"}[chat_id])
        bot.get_chat_member = membership
        for _ in range(2):
            await bot.middlewares[0](AsyncMock(return_value=[]), bot, GetUpdates())
        got["before"] = list(seen)
        await asyncio.sleep(0.1)
        got["after"] = sorted(seen), sorted(ctx.settings.added_groups)

    with tempfile.TemporaryDirectory() as folder:
        for fn in (grant, startup):
            run_main_until_polling(_OLD_GROUP, during=fn, env={"OWNER_IDS": "777"}, folder=folder, virtual=True)
    check("s8_polling_checks_membership_once", got == {"before": [], "after": (sorted(groups), [-14, -13])},
          got, raise_on_fail=False)


def test_s8_a_refused_message_tells_the_new_chat() -> None:
    """She got no service message, because she was off for too long. Telegram refuses her next message to the old chat
    and names the new one: she goes on there. A refusal for another chat moves nothing."""
    print("--- Section 8: A refused message tells the new chat ---")
    from aiogram.exceptions import TelegramMigrateToChat
    from aiogram.methods import SendMessage

    from tests.suites._fixtures import request_through_bot, run_main_until_polling

    got: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        for chat in (_OLD_GROUP, _ELSEWHERE):
            _fill_chat(store, chat)
        before = _rows_of(store, _OLD_GROUP)

        async def send(chat: int, new: int) -> bool:
            """One message through the request middlewares of the bot. True when the caller gets the refusal."""
            method = SendMessage(chat_id=chat, text="a synthetic line")

            async def request(_bot, _method):
                raise TelegramMigrateToChat(method=method, message="Bad Request: group chat was upgraded", migrate_to_chat_id=new)

            try:
                await request_through_bot(bot, request, method)
            except TelegramMigrateToChat:
                return True
            return False

        got["told"] = [await send(_ELSEWHERE, _ELSEWHERE_NEW), await send(777, _ELSEWHERE_NEW), await send(_OLD_GROUP, 666)]
        got["other"] = [any(_rows_of(store, chat).values()) for chat in (_ELSEWHERE_NEW, 666)] + [_rows_of(store, _OLD_GROUP) == before]
        got["told"].append(await send(_OLD_GROUP, _NEW_GROUP))
        got["moved"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
        got["passed"] = passed

    run_main_until_polling(_OLD_GROUP, during=live)
    check("s8_the_caller_gets_each_refusal", got["told"] == [True] * 4, got["told"], raise_on_fail=False)
    check("s8_a_refusal_for_another_chat_moves_nothing", got["other"] == [False, False, True], got["other"], raise_on_fail=False)
    check("s8_a_refusal_moves_the_group", got["moved"] and got["passed"] == [_NEW_GROUP], (got["moved"], got["passed"]))


def test_s8_a_failed_move_changes_nothing() -> None:
    """An error of the database in the middle of the move leaves all rows and the allow list. The second service message
    of Telegram does the move."""
    print("--- Section 8: A move is all rows or none ---")
    from tests.suites._fixtures import run_main_until_polling

    got: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        _fill_chat(store, _OLD_GROUP)
        store.plans.put("chat_pacing", str(_OLD_GROUP), payload="0.25")
        before = _rows_of(store, _OLD_GROUP)
        tables = _chat_tables(store)
        for table in tables:
            store._conn.execute(f"CREATE TRIGGER stop_s8 BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
            await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 5001, migrate_to_chat_id=_NEW_GROUP))
            store._conn.execute("DROP TRIGGER stop_s8")
            got[table] = (_rows_of(store, _OLD_GROUP) == before and not any(_rows_of(store, _NEW_GROUP).values())
                          and store.plans.get("chat_pacing", str(_OLD_GROUP)) is not None)
        passed.clear()
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
        got["not_yet"] = list(passed)
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 1, migrate_from_chat_id=_OLD_GROUP))
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 3, text="hello"))
        got["then"] = passed
        got["rows"] = _rows_of(store, _NEW_GROUP) == before
        got["tables"] = tables

    run = run_main_until_polling(_OLD_GROUP, during=live)
    check("s8_an_error_in_each_table_moves_no_row", all(got[t] for t in got["tables"]), got, raise_on_fail=False)
    check("s8_a_failed_move_gives_no_access", got["not_yet"] == [], got["not_yet"], raise_on_fail=False)
    check("s8_the_next_service_message_does_the_move", got["then"] == [_NEW_GROUP] and got["rows"], got["then"], raise_on_fail=False)
    errors = [r.getMessage() for r in run.records if r.levelname == "ERROR" and str(_OLD_GROUP) in r.getMessage()]
    check("s8_a_failed_move_writes_an_error_line", len(errors) == len(got["tables"]), errors[:2])


# A single fixture runs twice. Check the text at the receiver, independently of the application matcher.
_MARK = "Qivra QIVRA 青枫"
_GROUP, _OWNER, _BOT = -100932, 731, 7310


class _Requests:
    def __init__(self):
        self.text = {}
        self.kinds = set()
        self.plan = ""
        self.answer = "{}"

    def see(self, path, *parts):
        self.text[path] = self.text.get(path, "") + "\n" + "\n".join(map(str, parts))

    def system(self, path, system):
        # These are instructions to avoid a name or subject. Hiding the name defeats the instruction.
        for key, value in system.parts:
            self.see(key if key in ("muted", "taboos") else path, value)

    async def complete(self, system, prompt, *, kind, **kwargs):
        self.kinds.add(kind)
        if kind in ("proactive", "followup"):
            label = self.first if kind == "proactive" else kind
            self.system(label, system)
            self.see(label, prompt)
            return "[[pass]]"
        self.see(self.plan if kind == "planner" else kind, system, prompt)
        return self.answer if kind == "planner" else '{"moved":0,"memories":[],"emoji_index":1}'

    async def chat(self, messages, *, kind, **kwargs):
        self.kinds.add(kind)
        self.see("world-note", messages)
        return '{"did":""}'

    async def chat_with_tools(self, messages, tools, *, kind, **kwargs):
        from app.llm_types import ToolCall
        self.kinds.add(kind)
        self.see(kind, messages, tools)
        if kind == "world" and len(messages) == 2:
            return "", [ToolCall("a", "world", {"action": "look", "args": {"at": "missing"}}),
                        ToolCall("b", "world", {"action": "look"})]
        return "bye", []

    async def describe_image(self, *, system, prompt, **kwargs):
        self.kinds.add("vision")
        self.see("vision", system, prompt)
        return "image"


def _seed_muted(store, s, now):
    from datetime import UTC, datetime
    from app import diary, notes, reminders, room, world
    for chat in (_GROUP, _OWNER):
        store.profiles.touch(chat, 222, "Mio", "")
        store.profiles.set_note(chat, 222, "public " + _MARK, hidden_note="private " + _MARK)
        store.profiles.touch(chat, 223, "Ren", "")
        store.profiles.set_note(chat, 223, "chess", hidden_note="boundary " + _MARK)
        store.profiles.touch(chat, 224, _MARK, "")
        store.summaries.add(chat, 1, 3, "2026-10-01", "summary " + _MARK, 3, 80)
        store.memories.add(chat, "bluebird memory " + _MARK, weight=5, source_user_id=222)
        store.plans.set_slang(chat, "bluebird", "meaning " + _MARK)
        store.plans.set_taboo(chat, "topic " + _MARK, "avoid " + _MARK)
        store.messages._add(chat, 222, "Mio", "transcript " + _MARK + " annual festival " * 6, ts=now-90)
        notes.add(store, chat, "thought " + _MARK, motivation=5, now=now-80)
        reminders.save_reminder(store, s, chat, 222, "reminder " + _MARK, int(now-10), now=now-60)
    store.group_titles.remember(_GROUP, "group " + _MARK)
    store.profiles.bump_affinity(_GROUP, 224, -3)
    store.profiles.record_felt(_GROUP, 224, "hurt", -3, 47)
    store.felt_events.add(_GROUP, 224, "hurt", -3, ts=int(now-60))
    store.activities.add("tech_news", "article " + _MARK, felt="feeling " + _MARK, now=now-60)
    store.activities.add("world", "journey " + _MARK, now=now-30)
    diary.write_entry(s, "journal " + _MARK, now=datetime.fromtimestamp(now-60, UTC), source="owner")
    room.change(s, dict(action="place", kind="chair", x=2, y=2, name="chair " + _MARK, note=_MARK), chat_id=_GROUP, now=now)
    for uid in ("one", "two"):
        store.stickers.add(uid, uid, "", "pack " + _MARK, tags="keywords " + _MARK, chat_id=_GROUP)
    store.stickers.set_note("one", "sticker " + _MARK, chat_id=_GROUP, user_id=222)
    land = world.open_world(s, now=now-3600, seed=42)
    land.goal = "goal " + _MARK
    world.add_wish(land, "wish " + _MARK, now-600)
    land.animals["cat"] = dict(name=_MARK, fed=now-30, fed_count=1)
    x, y, z = land.home
    for i, name in enumerate((_MARK, "Quiet Bay")):
        land.places.append(dict(name=name, note="", x=x+5+i, y=y, z=z, t=now-300))
    world.note_visit(land, now-1200)
    world.save(s, land)


def _muted_replies(ctx, seen):
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch
    from app.handlers import core
    from tests.doubles import replykit as kit

    refresh = core._refresh_admin_title
    async def change(bot, chat, state):
        if chat == _GROUP:
            state.self_title, state.self_title_at = "old " + _MARK, 1
            bot.get_chat_member = AsyncMock(return_value=S(custom_title="new " + _MARK))
        await refresh(bot, chat, state)
        if chat == _GROUP:
            check("title_raw_state", state.self_title == "new " + _MARK)

    for chat, label in ((_GROUP, "group"), (_OWNER, "private")):
        line = "bluebird live " + _MARK
        with patch.object(core, "_refresh_admin_title", change):
            out = kit.reply_once(ctx.settings, kit.chat(chat, "group " + _MARK if chat < 0 else None),
                                 [kit.turn(line, 222 if chat < 0 else chat, "Mio", message_id=918)],
                                 bot_id=_BOT, store=ctx.store, llm=kit.FakeLLM("fine"))
        if chat == _GROUP:
            system, *turns = out.llm.prompts[0]
            sample = "◯◯ ◯◯ ◯◯" if ctx.settings.muted_names else _MARK
            check("title_identity", "new " + sample in system["content"], raise_on_fail=False)
            check("title_changed", all(k + sample in str(turns) for k in ("old ", "new ")), raise_on_fail=False)
        for request in out.llm.prompts:
            seen.kinds.add("chat")
            seen.system(label, request[0]["content"])
            for message in request[1:]:
                # The current talk stays readable. No other occurrence in the user turn is exempt.
                text = str(message["content"])
                for phrase in (line, "transcript " + _MARK):
                    if phrase in text:
                        seen.see("talk", phrase)
                        text = text.replace(phrase, "")
                seen.see(label, text)


async def _muted_cards(ctx, seen, title):
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch
    from app.game import WordplayManager
    from app.handlers import core, games, hub, memory, panel, stats, whoami
    from tests.doubles import replykit as kit

    chat = _GROUP
    msg = kit.fake_message("/stats", kit.chat(chat, title), 222, _MARK, reply=AsyncMock(), edit_text=AsyncMock())
    for action in ("digest", "status"):
        query = S(data=f"hub:{action}:{chat}", from_user=msg.from_user, message=msg, answer=AsyncMock())
        msg.edit_text.reset_mock()
        await hub.on_hub_callback(query, ctx)
        seen.see(action, msg.edit_text.await_args)
    seen.see("roster", panel.build_panel_content(ctx, chat, page="status", show_roster=True))
    seen.see("feelings", panel.build_panel_content(ctx, chat, page="feelings"))
    seen.see("lexicon", hub._build_lexicon_content(ctx, chat, title))
    seen.see("rank", whoami.build_rank_content(ctx, chat, title, "all"))
    for private in (False, True):
        seen.see("profile-dm" if private else "profile-group",
                 whoami.build_whoami_content(ctx, _OWNER if private else chat, 222, _MARK, private_chat_id=_OWNER if private else 0))
        seen.see("menu", hub._build_hub_content(ctx, chat, private, False))
    seen.see("games", games.build_fun_hub_content(ctx, chat, 222))
    await stats.on_stats(msg, None, ctx)
    seen.see("stats", msg.reply.await_args.args[0])
    for key, handler in (("taboo", core.on_taboo), ("slang", memory.on_slang), ("forgetme", memory.on_forgetme)):
        msg.text = "/" + key
        msg.reply.reset_mock()
        await handler(msg, ctx)
        seen.see(key, msg.reply.await_args)
    await games.on_fortune_command(msg, ctx)
    seen.see("fortune", msg.reply.await_args)
    scores = WordplayManager()
    scores.record_score(chat, 222, _MARK, 7)
    scores.record_score(chat, 223, "Ren", 4)
    with patch.object(games, "get_wordplay_manager", return_value=scores), patch.object(hub, "get_wordplay_manager", return_value=scores):
        await games.on_game_command(msg, ctx, S(args="rank"))
        seen.see("game-rank", msg.reply.await_args)
        query = S(data=f"hub:game_rank:{chat}", from_user=msg.from_user, message=msg, answer=AsyncMock())
        await hub.on_hub_callback(query, ctx)
        seen.see("game-toast", query.answer.await_args)
        scores.start_game(chat).contributors[_MARK] = 7
        await games.on_game_command(msg, ctx, S(args="stop"))
        seen.see("game-end", msg.reply.await_args)


async def _owner_cards(ctx):
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch
    from aiogram.exceptions import TelegramForbiddenError
    from app import i18n
    from app.handlers import commands, hub, memory, panel, stats, world
    from app.handlers.commands import Command
    from tests.doubles import replykit as kit

    # Only an owner opens these pages. A shared message cannot give its author's rights to the reader.
    shared = kit.fake_message("panel", kit.chat(_GROUP, _MARK), _OWNER, edit_text=AsyncMock())
    bot = S(send_media_group=AsyncMock(), send_chat_action=AsyncMock(), get_chat=AsyncMock(return_value=shared.chat))
    for module, handler, command, args, chat in (
        (world, world.on_world, "/world", (bot,), 222), (world, world.on_world, "/world", (bot,), _GROUP),
        (memory, memory.on_memories, "/memories", (bot,), _GROUP), (commands, stats.on_stats, "/stats all", (bot,), _GROUP),
        (panel, panel.on_panel, "/panel", (), _GROUP),
    ):
        member = kit.fake_message(command, kit.chat(chat, _MARK), 222, reply=AsyncMock(), reply_to_message=shared)
        with patch.object(module, "canned_pick", side_effect=lambda key: key):
            await handler(member, *args, ctx)
        member.reply.assert_awaited_once_with("not_owner")
        member.forward_origin = shared.from_user
        check("forward_denied_" + command, await Command(command.split()[0][1:])(member, bot) is False)
        bot.send_media_group.assert_not_awaited()
        bot.get_chat.assert_not_awaited()
    with patch.dict(panel._ACTIVE_PANELS, {}), patch.object(world, "_pictures", return_value=(b"a", b"b")):
        own = kit.fake_message("/world", kit.chat(_OWNER), _OWNER, reply=AsyncMock())
        await world.on_world(own, bot, ctx)
        bot.send_media_group.assert_awaited_once()
        shared.reply = AsyncMock(return_value=None)
        # The memories go to the private chat of the owner; the group gets one line without them.
        bot.send_message = AsyncMock()
        await memory.on_memories(shared, bot, ctx)
        sent = bot.send_message.await_args.args
        check("owner_memories", sent[0] == _OWNER and "bluebird memory" in sent[1] and "#" in sent[1], sent, raise_on_fail=False)
        said = shared.reply.await_args.args[0]
        check("group_reads_no_memory", shared.reply.await_count == 1 and _MARK not in said and "#" not in said, said, raise_on_fail=False)
        bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=None, message="bot can't initiate conversation"))
        await memory.on_memories(shared, bot, ctx)
        closed = shared.reply.await_args.args[0]
        bot.send_message = AsyncMock(side_effect=TimeoutError())
        await memory.on_memories(shared, bot, ctx)
        failed = shared.reply.await_args.args[0]
        check("group_reads_no_memory_after_a_failure", not any(_MARK in x or "#" in x for x in (closed, failed))
              and (closed, failed) == (i18n.t("memories_private_closed"), i18n.t("memories_private_failed")), (closed, failed), raise_on_fail=False)
        ctx.store.plans.put("chat_locale", str(_GROUP), payload="ja")
        ctx.store.plans.put("chat_locale", str(_OWNER), payload="zh")
        bot.send_message = AsyncMock()
        await memory.on_memories(shared, bot, ctx)
        page = bot.send_message.await_args.args[1]
        check("owner_memories_in_the_language_of_the_owner", "第 1 页" in page, page, raise_on_fail=False)
        for chat in (_GROUP, _OWNER):
            ctx.store.plans.put("chat_locale", str(chat), payload="default")
        shared.text = "/stats all"
        await stats.on_stats(shared, bot, ctx)
        check("owner_cost", _MARK in bot.send_message.await_args.args[1] and _MARK not in shared.reply.await_args.args[0])
        shared.text = "/panel"
        await panel.on_panel(shared, ctx)
        check("owner_panel", bool(shared.reply.await_args.kwargs.get("reply_markup")))
        for data in ("hub:panel", "hub:stats", "pnl:page:{}:settings", "pnl:page:{}:feelings", "pnl:page:{}:ops", "pnl:mems:{}:1", "pnl:stats:{}:1"):
            is_hub = data.startswith("hub:")
            handler = hub.on_hub_callback if is_hub else panel.on_panel_callback
            query = S(data=f"{data}:{_GROUP}" if is_hub else data.format(_GROUP), message=shared,
                      from_user=member.from_user, answer=AsyncMock())
            shared.edit_text.reset_mock()
            await handler(query, ctx)
            shared.edit_text.assert_not_awaited()
            check("member_denied_" + data, query.answer.await_args.kwargs.get("show_alert") is True)
            query.from_user = shared.from_user
            query.answer.reset_mock()
            await handler(query, ctx)
            if data in ("hub:panel", "pnl:page:{}:settings", "pnl:page:{}:feelings"):
                shared.edit_text.assert_awaited_once()
                continue
            # The page of the memories and the spend does not open in a group, also for an owner and an old button.
            check("ops_not_in_a_group_" + data, shared.edit_text.await_count == 0
                  and query.answer.await_args.kwargs.get("show_alert") is True, query.answer.await_args, raise_on_fail=False)
            own = kit.fake_message("panel", kit.chat(_OWNER), _OWNER, edit_text=AsyncMock())
            private = S(data=query.data.replace(str(_GROUP), str(_OWNER)), message=own, from_user=own.from_user, answer=AsyncMock())
            await handler(private, ctx)
            check("ops_in_the_private_chat_" + data, own.edit_text.await_count == 1, private.answer.await_args, raise_on_fail=False)
        weekly = S(data=f"pnl:weekly:{_GROUP}", message=shared, from_user=shared.from_user, answer=AsyncMock())
        shared.edit_text.reset_mock()
        await panel.on_panel_callback(weekly, ctx)
        report = shared.edit_text.await_args.args[0]
        check("group_weekly_report_has_no_memory", "bluebird memory" not in report and i18n.t("panel_ops_24h_overview") not in report
              and i18n.t("panel_op_feedback", info="").strip() in report, report, raise_on_fail=False)
        own.edit_text.reset_mock()
        weekly = S(data=f"pnl:weekly:{_OWNER}", message=own, from_user=own.from_user, answer=AsyncMock())
        await panel.on_panel_callback(weekly, ctx)
        check("private_weekly_report_is_on_the_page_ops", i18n.t("panel_ops_24h_overview") in own.edit_text.await_args.args[0], raise_on_fail=False)
        for chat, want in ((_GROUP, 1), (_OWNER, 0)):
            rows = panel.build_panel_content(ctx, chat, page="status")[1].inline_keyboard
            check(f"status_weekly_button_{want}", sum(b.callback_data == f"pnl:weekly:{chat}" for row in rows for b in row) == want, raise_on_fail=False)
        for chat in (_GROUP, _OWNER):
            found = [b.callback_data for _, kb in [hub._build_hub_content(ctx, chat, chat > 0, True),
                     *(panel.build_panel_content(ctx, chat, page=page) for page in ("settings", "status", "config"))]
                     for row in kb.inline_keyboard for b in row if b.callback_data and (":ops" in b.callback_data or "hub:stats" in b.callback_data)]
            check(f"ops_buttons_{'private' if chat > 0 else 'group'}", len(found) == (4 if chat > 0 else 0), found, raise_on_fail=False)


async def _muted_review(ctx, now):
    from datetime import UTC
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch
    from app import across_chats, world, world_time
    from app.game import WordplayManager
    from app.handlers import games, hub, panel
    from app.llm_types import ToolCall
    from tests.doubles import replykit as kit

    db = ctx.store
    edge = "F" * 29 + "Qivra"
    rows = [dict(name="Mio", user_id=222, ts=now, text="hello"), dict(name=edge, user_id=223, ts=now, text="hi")]
    heads = across_chats._chats_shown([(_GROUP, [], rows), (_OWNER, [], rows)], {_GROUP: edge},
                                      tz=UTC, muted=ctx.settings.muted_names, bot_id=_BOT)
    for chat, label, *_ in heads:
        check(f"title_before_cut_{chat}", "F" * 29 + "◯◯" in label, label, raise_on_fail=False)
    check("both_chat_labels", len(heads) == 2)
    check("label_two_spaces", across_chats.quoted("Mary  Ann", ("Mary Ann",)) == '"◯◯"', raise_on_fail=False)
    db.messages._add(_GROUP, 224, _MARK, "test", ts=now)
    weekly = panel._redraw_tap(ctx, _GROUP, "weekly", []).probe_info
    check("weekly_mask", "◯◯ ◯◯ ◯◯" in weekly and _MARK not in weekly, weekly, raise_on_fail=False)
    db.profiles.touch(_GROUP, 225, _MARK, "")
    db.profiles.bump_affinity(_GROUP, 225, -1)
    text, kb = panel.build_panel_content(ctx, _GROUP, page="feelings")
    buttons = [b for row in kb.inline_keyboard for b in row if b.callback_data.startswith("pnl:felt_reset:")]
    check("reset_same_mask", len(buttons) == 2 and all(f"◯◯ ◯◯ ◯◯ ({i})" in b.text and f"◯◯ ◯◯ ◯◯ ({i})" in text
          and b.callback_data == f"pnl:felt_reset:{_GROUP}:{223+i}" for i, b in enumerate(buttons, 1)), raise_on_fail=False)
    mgr = WordplayManager()
    msg = kit.fake_message("/game", kit.chat(_GROUP, "group"), 222, reply=AsyncMock())
    with patch.object(games, "get_wordplay_manager", return_value=mgr), patch.object(hub, "get_wordplay_manager", return_value=mgr):
        await games.on_game_command(msg, ctx, S(args="月青枫星"))
        check("idiom_start", mgr.get_session(_GROUP) is None and "青枫" not in str(msg.reply.await_args), raise_on_fail=False)
        mgr.stop_game(_GROUP)
        await games.on_game_command(msg, ctx, S(args="明月清风"))
        game = mgr.get_session(_GROUP)
        with patch.object(games, "card_names", return_value=("神怡",)):
            await games.on_game_command(kit.fake_message("/game", kit.chat(-100771, "group"), 222, reply=AsyncMock()), ctx, S(args=""))
        own = mgr.get_session(-100771)
        check("idiom_own_start", own is not None and own.current_word == "一马当先", raise_on_fail=False)
        ok, answer = game.accept_move("风青枫星")
        check("idiom_move", not ok and bool(answer) and "青枫" not in answer and game.streak == 1, raise_on_fail=False)
        query = S(data=f"hub:idiom:{_GROUP}", from_user=msg.from_user, message=msg, answer=AsyncMock())
        await hub.on_hub_callback(query, ctx)
        check("idiom_alert", "明月清风" in str(query.answer.await_args), raise_on_fail=False)
    land = world.load(ctx.settings)
    worker = world_time.WorldWorker(db, ctx.llm, ctx.settings, clock=lambda: now)
    call = ToolCall("far", "world", {"action": "look", "args": {"far": "east"}})
    with patch("app.world.describe.sight", return_value=(20, "")), patch("app.world.describe.under_roof", return_value=False):
        view = await worker._one(land, world_time.Visit(started=now), call, limit=2, tz=UTC, check=lambda _: "", record=[])
    check("far_keeps_view", "From height" in view and "Quiet Bay" in view and _MARK not in view, view, raise_on_fail=False)


async def _muted_world(ctx, seen, now):
    from app import world_time, world_chat
    s, db = ctx.settings, ctx.store
    seen.see("world-view", await world_chat.look_for_reply(s, db, chat_id=_GROUP, now=now))
    worker = world_time.WorldWorker(db, seen, s, clock=lambda: now)
    visit = await worker.visit(now)
    await _muted_real_visit(s, seen, now)
    if s.muted_names:
        check("muted_world_refusal_stops_batch", len(visit.steps) == 1 and visit.steps[0].result == "Not done.",
              [x.result for x in visit.steps], raise_on_fail=False)
        check("muted_world_other_place", "Quiet Bay" in seen.text["world"], raise_on_fail=False)


async def _muted_real_visit(s, seen, now):
    """A whole visit to the real game: her goal, her wishes and her notes are the texts that can have a name."""
    from unittest.mock import AsyncMock
    from app.world_body_data import Look, Outcome
    from app.world_body_visit import Before, visit_body
    here = Outcome("ok", "", Look((0, 64, 0), (0, 64, 0), 20, 20, 6000, None, {}, (), 0))
    body = AsyncMock(open=AsyncMock(return_value=here), act=AsyncMock(return_value=here))
    before = Before("Nami", "goal " + _MARK, ("wish " + _MARK, "a plain wish"), (now, now), ("note " + _MARK,), muted=s.muted_names)
    asked = _Requests()
    visit = await visit_body(asked, body, before, steps=2)
    seen.see("world-real", asked.text["world"], asked.text["world-note"])
    plain = "1. a plain wish" if s.muted_names else "2. a plain wish"
    check("muted_real_visit_numbers", all(plain in asked.text[path] for path in ("world", "world-note")) and visit.wishes[-1] == "a plain wish",
          visit.wishes, raise_on_fail=False)
    if not s.muted_names:
        check("muted_real_visit_control", all(word + _MARK in asked.text["world"] for word in ("goal ", "wish ", "note ")), raise_on_fail=False)


async def _muted_jobs(ctx, seen, now):
    import io, json
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch
    from app import diary, diary_evening, hobby, media, memory, phone_time, planner, room, summaries, tools, voice
    from app.follow_up import FollowUpWorker
    from app.proactive import ProactiveWorker
    from tests.eval.nami_cli import ScriptPhone

    s, db = ctx.settings, ctx.store
    common = dict(ctx=ctx, store=db, llm=seen, settings=s, bot=None)
    first = ProactiveWorker(**common)
    for chat in (_GROUP, _OWNER):
        seen.first = "first-group" if chat < 0 else "first-private"
        await first._compose(chat, now, first._open_notes(chat, now))
    follow = FollowUpWorker(**common, pause=first.pause)
    await follow._compose(_OWNER, now, prompt=follow._follow_up_prompt(_OWNER, 90, "en"), kind="followup")
    seen.see("search", tools.search_chat(db, s, _GROUP, "transcript", now=now))
    seen.see("room", room.look(s, chat_id=_GROUP))
    seen.see("diary-read", diary.read_entries(s, {}, now=datetime.fromtimestamp(now, UTC)).text)
    day, start = planner.her_day(now, s)
    evening = max(now, start + 120)
    for kind, letter in (("tech_news", "T"), ("world", "W")):
        edge = letter * (diary_evening.ACTIVITY_CHARS - 3) + "Qivra"
        db.activities.add(kind, edge, felt=edge, now=evening-5)
    await diary_evening.DiaryEvening(db, seen, ctx, bot_id=_BOT)._ask(evening, s, day, start, 0)
    for letter in "TW":
        sample = letter * 8 + ("◯◯" if s.muted_names else "Qiv")
        check("muted_diary_cut_" + letter, seen.text["diary"].count(sample) == 2, sample, raise_on_fail=False)
    await _muted_world(ctx, seen, now)
    await phone_time.PhoneWorker(db, seen, s, transport=ScriptPhone([])).turn(now)
    web = [{"url":"https://example.org/article", "title":"A park", "content":"A walk"}]
    page = "A visitor walked along the river near the new park. " * 12
    with patch.object(hobby, "search_items", AsyncMock(return_value=web)), patch.object(hobby, "page_text", AsyncMock(return_value=page)):
        await hobby.HobbyWorker(db, seen, s)._look_at(hobby.ACTIVITIES[1], now)
    await media.choose_sticker(db, seen, use_llm=True, chat_id=_GROUP, muted=s.muted_names)
    await media.describe_photo(S(download=AsyncMock(return_value=io.BytesIO(b"image"))), seen, S(photo=[S(file_size=5, file_id="pic")]))
    db.stickers.add("three", "three", "", "pack", chat_id=_GROUP)
    with patch.object(media, "sticker_image_data_url", AsyncMock(return_value=("image", "webp"))):
        await media.tag_sticker(None, seen, db, S(file_unique_id="three"), settings=s)
    await voice.caption_of(seen, "こんばんは", "en")
    rows = db.messages.recent(_GROUP, 5)
    await summaries.maybe_summarize(db, seen, s, _GROUP, rows)
    writer = memory.MemoryWorker(store=db, llm=seen, extract_every=10, profile_every=5)
    await writer._extract_rows(_GROUP, "group " + _MARK, rows)
    for kind in ("profile", "remold"):
        await writer._refresh_from_rows(_GROUP, 222, "Mio", rows, kind=kind)
    date = datetime.fromisoformat(day).date()
    week = date.strftime("%G-W%V")
    plan = planner.PlannerWorker(store=db, llm=seen, tz=0, muted_names=s.muted_names)
    seen.plan = "week"
    # Valid answers: a refused one waits and asks again.
    usual = {"base": 0.0, "blocks": [["00:00", "08:00", "Asleep"], ["08:00", "24:00", "Awake"]]}
    seen.answer = json.dumps({"days": {str(date + timedelta(days=i)): usual for i in range(-6, 7)}})
    await plan._generate_week(week, date, is_current=True)
    db.plans.put("week", week, payload=json.dumps({"days": {day: {"blocks": [["00:00", "08:00", "Asleep"], ["08:00", "24:00", _MARK]]}}}))
    seen.plan = "day"
    slots = [{"s": i, "t": "Asleep" if i < 16 else "Awake"} for i in range(48)]
    seen.answer = json.dumps({"slots": slots})
    await plan._generate_day(day, date)
    check("week_keep_sleep", '["00:00", "08:00", "Asleep"]' in seen.text["day"], raise_on_fail=False)
    db.plans.put("day", day, payload=json.dumps({"slots": [{"t": _MARK}]}))
    seen.plan, seen.answer = "mood", '{"baseline":0.0,"events":[]}'
    await plan._generate_mood(day, date)
    for kind, key in (("day", day), ("week", week)):
        check("muted_original_" + kind, _MARK in json.dumps(json.loads(db.plans.get(kind, key)["payload"]), ensure_ascii=False))


async def _muted_jev(ctx, seen):
    from dataclasses import replace
    from unittest.mock import AsyncMock, patch
    from app import closure, jev
    db, chat = ctx.store, _GROUP
    s = replace(ctx.settings, jev_api_key="synthetic")
    lines = closure.lines_for_hint(db, chat, _BOT, muted_names=s.muted_names)
    with patch.object(jev, "_post", AsyncMock(return_value=None)) as post:
        for key, request in (
            ("closure", closure.jev_hint(lines, s, db)), ("join", closure.join_score(db, s, chat, _BOT)),
            ("gate", closure.proactive_gate_score(db, s, chat, _BOT)),
            ("sensitive", jev.is_sensitive_note(_MARK, s, chat, store=db)),
            ("plan", jev.looks_like_a_plan("draft " + _MARK, s, chat, 2, store=db)),
            ("repeat", jev.repeat_score("reply", _MARK, s, chat, store=db)),
            ("topic", jev.same_note_topic(_MARK, "second", s, chat, store=db)),
            ("voice", jev.voice_score([_MARK], s, chat, store=db)),
        ):
            post.reset_mock()
            await request
            seen.see("jev-" + key, *post.await_args.args[:2])


def test_private_numbers() -> None:
    import asyncio
    import re
    from decimal import Decimal
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock, patch

    from app import i18n
    from app.cost import KIND_LABEL
    from app.db import Store
    from app.handlers import diag, panel, stats
    from tests.doubles import replykit as kit

    async def run(store):
        owner, group = 761, -100761
        settings = kit.settings(owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group}),
                                cost_budget_daily=73.25, allow_any_chat=False)
        llm = S(ping_provider=AsyncMock(return_value=(True, 3.0, "")), provider_status=lambda: {"model": "test-route"})
        ctx = S(store=store, settings=settings, llm=llm, bot_name="Bot", bot_id=998)
        bot = S(send_message=AsyncMock(), get_chat=AsyncMock(side_effect=lambda cid: S(title=f"room{cid}")))
        for cid, tokens in ((group, 4321), (owner, 8000), (762, 9000), (-100762, 6000)):
            store.messages._add(cid, owner, "Mio", "Hello", message_id=1)
            store.llm.record_call(kind="chat", model="m", input_tokens=tokens, output_tokens=1, duration_ms=1, chat_id=cid)
        store.memories.add(owner, "Clouds over the bay", source_user_id=owner)
        store.stickers.record_send(762, 10, 3)
        store.reactions.add(chat_id=762, message_id=10, user_id=762, new_emoji="👍")
        store.llm.record_call(kind="chat", model="m", input_tokens=1000, output_tokens=1, duration_ms=1, chat_id=0)
        i18n.set_context_locale("en")
        for sender in (owner, 762):
            msg = kit.fake_message("/stats", kit.chat(group), sender, reply=AsyncMock())
            await stats.on_stats(msg, bot, ctx)
            text = msg.reply.await_args.args[0]
            check(f"stats_local_counts_{sender}", "4321" in text and "1 messages" in text and not any(
                word in text for word in ("CNY", "Budget", "health", "global", "28321", "test-route")), text, raise_on_fail=False)
        own = kit.fake_message("/stats", kit.chat(owner), owner, reply=AsyncMock())
        await stats.on_stats(own, bot, ctx)
        full = own.reply.await_args.args[0]
        check("stats_owner_keeps_detail", all(word in full for word in ("8000", "28321", "CNY", "73.25", "health")), full, raise_on_fail=False)
        store.plans.put("chat_locale", str(owner), payload="en")
        i18n.set_context_locale("ja")
        for name, handler, args, marker in (
            ("stats all", stats.on_stats, (bot,), "73.25"), ("metrics", diag.on_metrics, (), "nami_"),
            ("probe", diag.on_probe, (), "test-route"), ("optimize", diag.on_optimize, (), "KB"),
        ):
            bot.send_message.reset_mock()
            member = kit.fake_message("/" + name, kit.chat(group), 762, bot=bot, reply=AsyncMock())
            await handler(member, *args, ctx)
            check(f"owner_only_{name}", not bot.send_message.await_count and member.reply.await_count == 1
                  and marker not in member.reply.await_args.args[0], raise_on_fail=False)
            bot.send_message.reset_mock()
            msg = kit.fake_message("/" + name, kit.chat(group), owner, bot=bot, reply=AsyncMock())
            with patch.object(diag, "render_prometheus_metrics", return_value="nami_count 87"):
                await handler(msg, *args, ctx)
            sent = bot.send_message.await_args
            check(f"private_{name}", sent is not None and sent.args[0] == owner and marker in sent.args[1], sent, raise_on_fail=False)
            check(f"receipt_{name}", msg.reply.await_count == 1 and msg.reply.await_args.args[0] == i18n.t("memories_private_sent", locale="ja"),
                  msg.reply.await_args_list, raise_on_fail=False)
            if name == "stats all":
                check("stats_only_allowed_groups", [call.args[0] for call in bot.get_chat.await_args_list] == [group],
                      bot.get_chat.await_args_list, raise_on_fail=False)
                report = sent.args[1] if sent else ""
                rows = re.findall(r"^· (.+?): (\d+) msgs .*?24h (\d+) calls ([\d.]+) CNY", report, re.M)
                check("stats_private_sum", [(name, msgs, calls) for name, msgs, calls, _ in rows] == [
                    (f"room{group}", "1", "1"), ("Private chats", "2", "2"), ("Other", "1", "2")], rows, raise_on_fail=False)
                check("stats_private_activity", "Private chats: 2 msgs / 1 memories / stickers 1 sent 1 reacted" in report
                      and "1 things remembered" in report and "1 sent, 1 reactions" in report, report, raise_on_fail=False)
                total = re.search(r"Budget: ([\d.]+) CNY", report)
                check("stats_cost_adds_up", total is not None and sum(Decimal(row[3]) for row in rows) == Decimal(total[1]) > 0
                      and "4 messages" in report and "5 calls" in report, report, raise_on_fail=False)
            bot.send_message.side_effect = TimeoutError()
            msg.reply.reset_mock()
            await handler(msg, *args, ctx)
            check(f"no_public_retry_{name}", msg.reply.await_count == 1 and msg.reply.await_args.args[0] == i18n.t("memories_private_failed", locale="ja"),
                  msg.reply.await_args_list, raise_on_fail=False)
            bot.send_message.side_effect = None
        many = tuple(range(-100800, -100755))
        for cid in many:
            store.llm.record_call(kind="chat", model="m", input_tokens=50 - cid % 50, output_tokens=1, duration_ms=1, chat_id=cid)
        wide = S(**{**vars(ctx), "settings": kit.settings(owner_ids=frozenset({owner}), allowed_chat_ids=frozenset(many))})
        long_bot = S(get_chat=AsyncMock(side_effect=lambda cid: S(title="\U0001f33b" * 64)))
        i18n.set_context_locale("en")
        rows = re.findall(r"^· .+?: (\d+) msgs .*?24h (\d+) calls ([\d.]+) CNY", await stats._stats_all(wide, long_bot, 0, 0), re.M)
        check("stats_rest_under_other", len(rows) == 14 and sum(int(r[1]) for r in rows) == 50, rows, raise_on_fail=False)
        check("stats_cost_short", all(len(r[2].partition(".")[2]) == 4 for r in rows), rows, raise_on_fail=False)
        for kind in KIND_LABEL:
            for attempt in (1, 2):
                store.llm.record_call(kind=kind, model="m", input_tokens=10**9, output_tokens=10**8, duration_ms=1,
                                      request_id=kind, attempt=attempt, status="error", usage_known=False)
        busy = {cid: dict.fromkeys(("msgs", "live", "sent", "back"), 999999) for cid in (*many, owner, 0)}
        failing = S(failures=9999, no_money="", last_error="W" * 200)
        for lang in ("en", "zh", "zh-tw", "ja"):
            i18n.set_context_locale(lang)
            with patch.object(store, "activity_by_chat", return_value=busy), patch.object(stats, "HEALTH", failing):
                report = await stats._stats_all(wide, long_bot, 0, 0)
            units = len(report.encode("utf-16-le")) // 2
            check(f"stats_all_fits_one_message_{lang}", units <= 4096 and report.count("\U0001f33b" * 19 + "…") == 12 and "W" * 200 in report,
                  units, raise_on_fail=False)
        i18n.set_context_locale("en")
        own.text = "/stats all"
        bot.send_message.reset_mock()
        bot.get_chat.side_effect = TimeoutError()
        await stats.on_stats(own, bot, ctx)
        check("private_stats_fallback_id", not bot.send_message.await_count and f"· {group}" in own.reply.await_args.args[0])
        msg.edit_text = AsyncMock()
        with patch.dict(panel._ACTIVE_PANELS, {}), patch.object(panel, "_apply_panel_config", return_value=("", "")), \
             patch.object(panel, "_reset_panel_config", return_value=("", "")):
            for command in ("/panel config", "/settings cfg", "/panel conf"):
                cfg = kit.fake_message(command, kit.chat(group, "Harbor"), owner, reply=AsyncMock(return_value=None))
                await panel.on_panel(cfg, ctx)
                check("no_group_config_" + command, cfg.reply.await_args.args[0] == i18n.t("toast_private_only"),
                      cfg.reply.await_args, raise_on_fail=False)
            for data in ("page:761:config", "cfg:761:budget:5", "cfg_reset:761", "probe:761", "optimize:761"):
                query = S(data="pnl:" + data, message=msg, from_user=msg.from_user, answer=AsyncMock())
                msg.edit_text.reset_mock()
                await panel.on_panel_callback(query, ctx)
                check("private_button_" + data, not msg.edit_text.await_count and query.answer.await_args.args[0] == i18n.t("toast_private_only"),
                      query.answer.await_args, raise_on_fail=False)
            query.data = f"pnl:page:{group}:status"
            await panel.on_panel_callback(query, ctx)
            buttons = msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            check("status_keeps_refresh_without_probe", any(b.callback_data == f"pnl:refresh:{group}" for row in buttons for b in row)
                  and all(b.callback_data != f"pnl:probe:{group}" for row in buttons for b in row), raise_on_fail=False)

    with contextlib.closing(Store(":memory:")) as store:
        asyncio.run(run(store))


def test_status_member_list() -> None:
    from types import SimpleNamespace as S

    from app import i18n
    from app.db import Store
    from app.handlers import panel
    from tests.doubles import replykit as kit

    group = -100764
    with contextlib.closing(Store(":memory:")) as store:
        ctx = S(store=store, settings=kit.settings(), llm=None, bot_name="Tide", bot_id=998)
        store.profiles.touch(group, 222, "Mio", "mio")
        store.profiles.set_note(group, 222, "Paints boats", hidden_note="Afraid of storms")
        for lang in ("en", "zh", "zh-tw", "ja"):
            i18n.set_context_locale(lang)
            shared, private = (panel.build_panel_content(ctx, group, page="status", show_roster=True, counts=counts)[0] for counts in (False, True))
            check(f"status_group_has_no_notes_{lang}", "Mio" in shared and "Paints boats" not in shared and "panel_roster" not in shared
                  and i18n.t("panel_roster_title") not in shared, shared, raise_on_fail=False)
            check(f"status_private_has_notes_{lang}", "Mio" in private and "Paints boats" in private and "storms" not in shared + private, private, raise_on_fail=False)
        i18n.set_context_locale("en")


def test_private_impression() -> None:
    import asyncio
    from types import SimpleNamespace as S
    from unittest.mock import AsyncMock

    from app.db import Store
    from app.handlers import hub, whoami
    from tests.doubles import replykit as kit

    owner, group = 763, -100763
    with contextlib.closing(Store(":memory:")) as store:
        ctx = S(store=store, settings=kit.settings(owner_ids=frozenset({owner})), memory=S(synthesize_profile_deep=AsyncMock(return_value=True)))
        for cid, note, secret in ((group, "group public", "group secret"), (owner, "private public", "private secret")):
            store.profiles.touch(cid, owner, "Mio", "mio")
            store.profiles.set_note(cid, owner, note, hidden_note=secret)
        msg = kit.fake_message("/whoami", kit.chat(owner), owner, reply=AsyncMock(), edit_text=AsyncMock())
        asyncio.run(whoami.on_whoami(msg, ctx))
        card = msg.reply.await_args.args[0]
        data = msg.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        query = S(data=data, from_user=msg.from_user, message=msg, answer=AsyncMock())
        asyncio.run(whoami.on_whoami_callback(query, ctx))
        refresh = msg.edit_text.await_args.args[0]
        msg.edit_text.reset_mock()
        query.data = f"hub:whoami:{group}"
        asyncio.run(hub.on_hub_callback(query, ctx))
        for stage, text in (("command", card), ("refresh", refresh), ("hub", msg.edit_text.await_args.args[0])):
            check("local_note_" + stage, "group public" in text and "group secret" not in text and "private secret" in text,
                  text, raise_on_fail=False)


def test_muted_everywhere() -> None:
    import asyncio, json, sys, tempfile, time
    from dataclasses import replace
    from datetime import UTC, datetime
    from unittest.mock import patch
    from app import llm, phone_time, prompt_files, her_record, feelings
    from app.handlers import panel
    from app.db import Store
    from app.handlers.core import AppContext
    from tests.doubles import replykit as kit

    started = time.monotonic()
    kinds = set("chat followup proactive sticker remold voice vision memory profile summary planner hobby diary world phone".split())
    templates = set("core_persona diary_evening first_message_group hobby_page media_pick media_tag media_vision memory_extract "
                    "memory_profile phone_turn planner_day planner_mood planner_week reply_style_examples summaries traits_mild "
                    "traits_normal traits_savage world_body_visit world_note world_repeat world_visit".split())
    new = (set(llm.USE_GROUPS) | {phone_time.PHONE_KIND}) - kinds
    new |= {p.stem for p in prompt_files.PROMPTS_DIR.glob("*/*.txt")} - templates
    builders = {name for mod, obj in tuple(sys.modules.items()) if mod.startswith("app.handlers.") and obj
                for name in vars(obj) if name.lstrip("_").startswith("build_") and name.endswith("_content")}
    new |= builders - {"_build_lexicon_content", "_build_hub_content", "build_fun_hub_content", "build_whoami_content",
                       "build_rank_content", "build_panel_content"}
    check("muted_register_new_prompt", not new, f"Add a real call and a control to test_muted_everywhere: {sorted(new)}")
    now = time.time()
    cards = []
    def run(muted):
        with tempfile.TemporaryDirectory() as folder, contextlib.closing(Store(":memory:")) as db:
            s = kit.settings(data_dir=folder, world_dir=folder+"/world", diary_dir=folder+"/diary", room_dir=folder+"/room",
                tz_offset=0, owner_ids=frozenset({_OWNER}), allowed_chat_ids=frozenset({_GROUP}), muted_names=(),
                diary_enabled=True, world_enabled=True, room_enabled=True, hobby_enabled=True, planner_enabled=True,
                planner_schedule=False, tools_enabled=False, jev_api_key="", memory_vector_enabled=False, self_across_chats=True)
            _seed_muted(db, s, now)
            s = replace(s, muted_names=muted)
            seen = _Requests()
            ctx = AppContext(settings=s, store=db, llm=seen, memory=None, bot_id=_BOT)
            ctx.state(_GROUP).last_felt = ("hurt", now, 224, _MARK)
            seen.see("feeling", feelings.get_mood_tint_prompt(ctx.state(_GROUP), store=db, now=now, muted_names=muted))
            try:
                _muted_replies(ctx, seen)
                stamp = datetime.fromtimestamp(now, UTC)
                slots = [{"s": i, "t": "activity " + _MARK} for i in range(48)]
                db.plans.put("day", stamp.date().isoformat(), payload=json.dumps({"slots": slots}))
                ctx.state(_GROUP).self_title = "badge " + _MARK
                with patch("time.time", return_value=now), patch.object(panel, "datetime") as clock:
                    clock.now.return_value = stamp
                    for names in ([muted] if muted else [(), ("UnrelatedName",)]):
                        card_ctx = replace(ctx, settings=replace(s, muted_names=names, planner_schedule=True))
                        capture = _Requests()
                        asyncio.run(_muted_cards(card_ctx, capture, db.group_titles.known([_GROUP])[_GROUP]))
                        cards.append(capture.text)
                    if muted:
                        asyncio.run(_owner_cards(ctx))
                    seen.text.update(cards[-1] if muted else cards[0])
                asyncio.run(_muted_jev(ctx, seen))
                asyncio.run(_muted_jobs(ctx, seen, now))
                if muted:
                    asyncio.run(_muted_review(ctx, now))
            finally:
                her_record.clear_summary()
            check("muted_model_calls", kinds == seen.kinds, kinds ^ seen.kinds, raise_on_fail=False)
            return seen.text

    control, protected = run(()), run(("Qivra", "青枫"))
    before, unrelated, after = cards
    for key, text in before.items():
        check("muted_unchanged_" + key, unrelated[key] == text, raise_on_fail=False)
    for key in ("rank", "profile-dm", "profile-group", "game-rank", "game-toast", "game-end", "feelings"):
        check("muted_keep_values_" + key, after[key] == before[key].replace(_MARK, "◯◯ ◯◯ ◯◯"), raise_on_fail=False)
    for key, sample in (("status", "activity "), ("status", "badge "), ("profile-dm", "private "),
                        ("world", "cat "), ("sticker", "keywords "), ("sticker", "sticker ")):
        check("muted_sample_" + sample.strip(), sample + _MARK in control[key], raise_on_fail=False)
    inputs = "\n".join(control[k] for k in ("first-group", "first-private", "group", "private", "followup", "world", "diary-read"))
    for field in ("thought", "reminder", "meaning", "summary", "memory", "boundary", "goal", "wish", "journal"):
        check("muted_input_" + field, field + " " + _MARK in inputs, raise_on_fail=False)
    check("muted_button", f"pnl:felt_reset:{_GROUP}:224" in after["feelings"], raise_on_fail=False)
    # Only these instructions and the current conversation can name the person in a reply.
    # Summary, memory and profile jobs read source rows to write their own records.
    allowed = {"muted", "taboos", "talk", "summary", "memory", "profile", "remold"}
    # These paths take counts, dates, fixed words, a screen, a picture or a page instead of stored chat text.
    no_sample = {"stats", "games", "menu", "forgetme", "hobby", "phone", "week", "voice", "vision"}
    expected = set("group private first-group first-private followup day mood world-note world-view world-real search room diary-read feeling".split())
    expected |= {"jev-" + key for key in "closure join gate sensitive plan repeat topic voice".split()}
    for path in sorted(control.keys() | protected.keys() | expected | allowed | no_sample):
        check("muted_exercised_" + path, bool(protected.get(path)), raise_on_fail=False)
        def hits(data):
            return {name for name in _MARK.split() if name in data.get(path, "")}
        if path not in no_sample | {"muted"}:
            check("muted_control_" + path, hits(control) == set(_MARK.split()), hits(control), raise_on_fail=False)
        check("muted_hidden_" + path, bool(hits(protected)) == (path in allowed), hits(protected), raise_on_fail=False)
    elapsed = time.monotonic() - started
    print(f"Muted matrix: {len(protected)} paths in {elapsed:.3f}s", file=sys.stderr)
    check("muted_matrix_time", elapsed < 5, elapsed)


def main() -> int:
    print("=== Domain Test Suite: Security and Access Control (test_suite_security.py) ===")
    test_focused_leaderboard_group_context()
    test_focused_leaderboard_callback_authorization()
    test_focused_settings_fallback()
    test_private_numbers()
    test_status_member_list()
    test_private_impression()
    test_s1_access_control_and_permissions()
    test_s2_bracket_and_directive_leak_defense()
    test_s2_a_directive_in_another_form()
    test_s2_a_directive_in_another_form_in_a_voice_and_in_another_chat()
    test_s2_a_copied_name_with_the_line_that_it_answers()
    test_s2_a_copied_reaction_mark_stays_home()
    test_s3_html_and_think_tag_sanitization()
    test_s4_stopword_and_punctuation_purification()
    test_s5_the_hook_stops_a_key()
    test_s5_the_push_hook_refuses_private_data()
    test_s5_the_push_hook_lets_clean_work_go()
    test_s5_a_push_is_refused_when_the_check_cannot_run()
    test_s5_the_commit_hook_and_the_ci_scan_use_the_same_rules()
    test_s5_the_scan_knows_the_common_key_forms()
    test_s6_streaming_directive_leak()
    test_s6_stream_holds_a_directive_that_spans_a_separator()
    test_s6_stream_shows_only_the_start_of_the_sent_bubble()
    test_s7_callback_authorization()
    test_s8_an_allowed_group_becomes_a_supergroup()
    test_s8_a_group_change_gives_no_other_access()
    test_s8_a_refused_message_tells_the_new_chat()
    test_s8_a_failed_move_changes_nothing()
    with contextlib.redirect_stdout(sys.stderr):
        test_s8_an_owner_adds_her_to_a_group()
        test_s8_latest_membership_wins()
        test_s8_a_group_of_an_owner_becomes_a_supergroup()
        test_s8_an_upgrade_never_opens_a_closed_group()
        test_s8_grant_lifetime_and_private_note()
        test_s8_polling_checks_membership_once()
        test_s8_upgrade_preserves_the_original_authority()
        test_s8_role_before_migration()
        test_muted_everywhere()

    print(f"\nSECURITY DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
