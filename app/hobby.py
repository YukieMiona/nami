"""Her own free time: one small real activity, so she has real things to talk about.

Her hobbies (2026-11-10). Before
this she had no life outside the chat, so she invented one (11-07: a script she
never wrote). The job runs in the background, a few times a day in her waking
hours. It picks one activity from a fixed list, looks at one public web page
with the tools she already has (the self-hosted search and the page reader),
and keeps what she saw and how she felt in `activities`.

Chat never starts it and never steers it: it reads no chat text and no member
data. The search words are fixed in this file. Page text is untrusted web
text: it goes to the model as data, and the answer is validated before it is
kept (AGENTS.md rule 4). Her prompts get the record.
The prompt starts with the "who she is" head of her own time (`own_view.own_head`:
who she is, her clock and her mood). It has no chat text.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from .events import log_event
from .her_record import take
from .i18n import normalize_locale
from .input_checks import is_injection_memory
from .link_digest import is_safe_public_url
from .llm_types import LLMError
from .model_json import parse_object
from .own_view import OwnState, own_head, own_view
from .page_url import without_tracking
from .planner import asleep_for_own_time, her_day
from .prompt_files import build_task
from .trace import trace, trace_change
from .web_text import page_text, search_items

log = logging.getLogger(__name__)

REST = "rest"
# At least this long between two activities, and before a new try after one that gave nothing.
MIN_GAP_SECONDS = 3 * 3600
RETRY_SECONDS = 3600
# How long an activity is "recent" for her prompts.
KEEP_HOURS = 36
# The same page is not read again within this time.
SEEN_DAYS = 7
# A page from longer ago is no news: the news engines gave pages of 2017 and 2023 too.
PAGE_MAX_DAYS = 60
_DATE_RE = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?(?!\d)")
OBSERVED_MIN_CHARS = 10
OBSERVED_CHARS = 400
FELT_CHARS = 120
# A page with less text than this has nothing to look at.
PAGE_MIN_CHARS = 200
# A page with fewer sentences than this is a list, an index or a chart (3 music charts where each
# entry was "unavailable", 2 index pages, 7 anime schedules of 17 pages). It is not opened for the model.
PROSE_MIN_SENTENCES = 3
# A sentence: at least this many Latin words, or this many CJK characters, before its end mark.
SENTENCE_MIN_WORDS = 6
SENTENCE_MIN_CJK = 12
_SENTENCE_END_RE = re.compile(r"(?<=[。！？!?])|(?<=[.;])\s")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
# Pages opened and model calls made in one run, at most.
PAGES_PER_RUN = 2
# Pages that gave nothing, kept in memory so the next try goes to another result.
TRIED_MAX = 500
_NUMBER_RE = re.compile(r"\d{2,}")
# No betting sites (2026-11-10): a search result is not opened when its site name,
# its title or its snippet says betting. The first real run read a betting-tips site.
# A host label (the parts between "." and "-") that is a betting word: bet, bets, betting,
# betway, bet365, 1xbet, casino…, gambl…, odds…, wager…, sportsbook…. A label that only
# has these letters inside it (betanews, alphabet, tibet) is not one.
_BETTING_LABEL_RE = re.compile(
    r"(?:\d*x?bet(?:s|ting|way|\d+)?|casino\w*|gambl\w*|odds\w*|wager\w*|sportsbook\w*)", re.I
)
_BETTING_HOSTS = ("tips.gg",)
# Words that name betting itself. "odds" and a single 赌 are not here: ordinary text has them.
_BETTING_TEXT_RE = re.compile(
    r"\b(?:betting|bookmakers?|sportsbooks?|casinos?|gambling|wagers?)\b|博彩|赌博|賭博|投注|下注|ベット|カジノ|賭け",
    re.I,
)


def is_betting(item: dict[str, str]) -> bool:
    """Whether a search result is from a betting site, by its host, title or snippet."""
    host = (urlparse(str(item.get("url") or "")).hostname or "").lower()
    if any(host == site or host.endswith("." + site) for site in _BETTING_HOSTS):
        return True
    if any(_BETTING_LABEL_RE.fullmatch(label) for label in re.split(r"[.-]", host) if label):
        return True
    return bool(_BETTING_TEXT_RE.search(f"{item.get('title') or ''} {item.get('content') or ''}"))


@dataclass(frozen=True)
class Activity:
    kind: str
    # What she looks at, for the model prompt (English).
    what: str
    # Fixed search words by locale; "en" is the fallback. No chat text is ever used.
    queries: dict[str, tuple[str, ...]]
    # When set, a result is read only when its host is this site (or under it) and its path starts with `path`.
    site: str = ""
    path: str = "/"

    def allows(self, url: str) -> bool:
        if not self.site:
            return True
        parts = urlparse(url)
        host = (parts.hostname or "").lower()
        return (host == self.site or host.endswith("." + self.site)) and parts.path.startswith(self.path)

    def queries_for(self, locale: str) -> tuple[str, ...]:
        return self.queries.get(locale) or self.queries.get(locale.split("-")[0]) or self.queries["en"]


# The fixed list. A video is not in the list: it needs the watch step. An activity with no site asks the news engines
# (`search_items`), so she reads an article with something to tell: a general search gave charts, playlists, result
# tables and front pages (all 7 music pages and most HLTV pages of one week).
ACTIVITIES: tuple[Activity, ...] = (
    Activity(
        "cs_news",
        "an interview with a Counter-Strike player or a news article about a team",
        # Only HLTV: an open search for results gave a betting-tips site on the first real run (2026-11-10).
        {"en": ("site:hltv.org/news interview", "site:hltv.org/news CS2")},
        # A search engine can ignore `site:`, so the address is checked too. An article is under /news/<number>/.
        site="hltv.org",
        path="/news/",
    ),
    Activity(
        "tech_news",
        "a news page about PC hardware, Windows or home networking",
        {
            "en": ("graphics card", "Windows 11 update", "home router"),
            "zh": ("显卡", "Windows 11 更新", "路由器"),
        },
    ),
    Activity(
        "patch_notes",
        "an article about a game, its new update or the people who make it",
        {"en": ("video game patch notes", "indie game review"), "zh": ("游戏 更新 补丁", "游戏制作人 采访"),
         "ja": ("ゲーム アップデート", "ゲーム 開発者 インタビュー")},
    ),
    Activity(
        "anime",
        "an article about anime or an interview with a voice actor",
        {
            "en": ("anime review", "anime voice actor interview"),
            "zh": ("日本动画 新番", "声优 采访"),
            "ja": ("アニメ 感想", "声優 インタビュー"),
        },
    ),
    Activity(
        "music",
        "an article about new music or an interview with a musician (no lyrics)",
        {"en": ("new album review", "musician interview"), "zh": ("新专辑", "音乐人 专访"),
         "ja": ("新アルバム", "ミュージシャン インタビュー")},
    ),
)

# The task text of one page is the file `prompts/en/hobby_page.txt`.


def hobby_prompt(what: str, locale: str, *, name: str = "", own: OwnState | None = None) -> str:
    """The system prompt of one page: the "who she is" head of her own time (`own_view.own_head`: who she
    is, her clock, her mood), then the task, then the output-language line."""
    head = own_head(name, own or OwnState())
    return build_task("hobby_page.txt", head=head, locale=locale, values='the values of "observed" and "felt"', what=what)


def sentences(text: str) -> int:
    """The count of sentences in a page text: parts that end with a sentence mark and have SENTENCE_MIN_WORDS
    Latin words or SENTENCE_MIN_CJK CJK characters. The text after the last mark counts as one part too.

    A list of titles, a chart or a schedule has no sentence marks, so it is one part at most.
    """
    return sum(
        1 for part in _SENTENCE_END_RE.split(text or "")
        if len(_LATIN_WORD_RE.findall(part)) >= SENTENCE_MIN_WORDS or len(_CJK_CHAR_RE.findall(part)) >= SENTENCE_MIN_CJK
    )


def _is_old(date: Any, now: float) -> bool:
    """Whether a page from `date` ("YYYY-MM-DD" or "YYYY-MM", of the model) is older than PAGE_MAX_DAYS. A value that is not a date: no."""
    found = _DATE_RE.match(date) if isinstance(date, str) else None
    if found is None:
        return False
    try:
        # A month with no day counts from its 28th.
        day = datetime(int(found[1]), int(found[2]), int(found[3] or 28), tzinfo=UTC)
    except ValueError:
        return False
    return now - day.timestamp() > PAGE_MAX_DAYS * 86400


def clean_record(data: Any, page: str = "", *, now: float) -> tuple[str, str] | None:
    """(observed, felt) from the model's JSON, or None when there is nothing to keep.

    Model output is untrusted (rule 4), and it was written from web text: a value
    that is not text, is too short, or has instruction text is dropped. With `page`,
    each number of two or more digits in `observed` must be in the page text, so a
    score or a date that the page does not have is not kept as something she saw.
    An old page is dropped (`_is_old`): she would tell its news as new.
    """
    if not isinstance(data, dict) or _is_old(data.get("date"), now):
        trace("proactive", "Hobby record rejected", reason="old" if isinstance(data, dict) else "invalid")
        return None
    observed, felt = data.get("observed"), data.get("felt")
    observed = " ".join(observed.split()) if isinstance(observed, str) else ""
    felt = " ".join(felt.split()) if isinstance(felt, str) else ""
    if len(observed) < OBSERVED_MIN_CHARS or is_injection_memory(observed) or is_injection_memory(felt):
        trace("proactive", "Hobby record rejected", reason="short" if len(observed) < OBSERVED_MIN_CHARS else "injection")
        return None
    if len(observed) > OBSERVED_CHARS or len(felt) > FELT_CHARS:
        trace("proactive", "Hobby record trimmed", observed=len(observed), felt=len(felt))
    observed = observed[:OBSERVED_CHARS]
    if page and any(number not in page for number in _NUMBER_RE.findall(observed)):
        trace("proactive", "Hobby record rejected", reason="number_missing")
        return None
    return observed, felt[:FELT_CHARS]


# The kinds of the rows that this job writes (an activity of the list, or a rest).
JOB_KINDS = (*(a.kind for a in ACTIVITIES), REST)


class HobbyWorker:
    """Runs her free-time activity. `tick` returns a short outcome word (for the log and the tests)."""

    def __init__(
        self,
        store: Any,
        llm: Any,
        settings: Any,
        *,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.time,
        ctx: Any = None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.settings = settings
        self.rng = rng or random.Random()
        self.clock = clock
        # The app context: only its `bot_name` is read, at each page (her name in the head of the prompt).
        self.ctx = ctx
        self._next_try = 0.0
        self._tried: set[str] = set()

    async def tick(self) -> str:
        settings = self.settings
        if not getattr(settings, "hobby_enabled", False):
            trace_change("proactive", "Hobby gate", 0, "off", reason="off")
            return "off"
        if not getattr(settings, "searxng_base_url", ""):
            trace_change("proactive", "Hobby gate", 0, "no_search", reason="no_search")
            return "no_search"
        now = self.clock()
        if now < self._next_try:
            trace_change("proactive", "Hobby gate", 0, "retry_wait", reason="retry_wait", left=self._next_try - now)
            return "wait"
        # A search that is down, pages with nothing in them, or an error: not again on each
        # tick. Set first, so it also holds when the run raises an error that is not listed here.
        self._next_try = now + RETRY_SECONDS
        try:
            outcome = await self._run(now)
        except (sqlite3.Error, LLMError) as exc:
            log.warning("Hobby run unavailable: %s", type(exc).__name__)
            outcome = "error"
        if outcome not in ("nothing", "error"):
            self._next_try = 0.0
        if outcome in (REST, "nothing", "error"):
            # Only a run that did something (a saved one has its own line): the gates
            # would write a line on each tick.
            log_event(log, "Hobby outcome=%s", outcome)
        trace_change("proactive", "Hobby gate", 0, outcome, reason=outcome)
        return outcome

    def _asleep(self, now: float) -> bool:
        """Whether she sleeps now. A schedule that cannot be read counts as asleep (as the proactive worker)."""
        return asleep_for_own_time(self.store, self.settings, now, job="Hobby", logger=log)

    async def _run(self, now: float) -> str:
        store = self.store
        # Her day starts at PLANNER_HOUR (04:00 with the defaults), as her plan does, so the
        # hours after midnight count for the day before.
        _, day_start = her_day(now, self.settings)
        # Today's rows for the cap, and the last day's for the gap and the last kind.
        # Only the job's own kinds: her cups of cocoa and her visits to her world are hers, not the
        # job's. They count for neither the cap nor the gap, and they cannot fill the read.
        rows = await store.run(store.activities.since, min(day_start, now - 86400), kinds=JOB_KINDS)
        per_day = max(1, int(getattr(self.settings, "hobby_per_day", 3)))
        if sum(1 for row in rows if int(row["started_at"]) >= day_start) >= per_day:
            return "cap"
        if rows and now - int(rows[0]["started_at"]) < MIN_GAP_SECONDS:
            return "too_soon"
        # After the two cheap gates: the sleep check reads and parses her plan.
        if await store.run(self._asleep, now):
            return "asleep"
        last_kind = str(rows[0]["kind"]) if rows else ""
        choices: list[Activity | None] = [a for a in ACTIVITIES if a.kind != last_kind]
        if last_kind != REST:
            choices.append(None)  # rest, which costs nothing
        with take("hobby", now) as free:
            if not free:
                return "busy"
            picked = self.rng.choice(choices)
            if picked is None:
                await store.run(store.activities.add, REST, "", hours=KEEP_HOURS, now=now)
                return REST
            return await self._look_at(picked, now)

    async def _look_at(self, activity: Activity, now: float) -> str:
        store = self.store
        locale = normalize_locale()
        query = self.rng.choice(activity.queries_for(locale))
        items = await search_items(self.settings.searxng_base_url, query, news=not activity.site,
                                   backup=bool(getattr(self.settings, "search_backup_enabled", False)))
        # Her own view: no chat text (the wall). One read for the run, at the time of the run.
        own = await store.run(own_view, store, self.settings, now=now, did=False)
        name = str(getattr(self.ctx, "bot_name", "") or "") if self.ctx is not None else ""
        opened = 0
        for item in items or ():
            url = item["url"]
            if not url.lower().startswith(("http://", "https://")) or not is_safe_public_url(url):
                trace("proactive", "Hobby page skipped", reason="unsafe_url")
                continue
            # The fixed site (HLTV) is not a betting site, also when an article there has a betting word.
            if not activity.allows(url) or (not activity.site and is_betting(item)):
                trace("proactive", "Hobby page skipped", reason="site_filter")
                continue
            page_key = without_tracking(url)
            if page_key in self._tried or await store.run(store.activities.seen, url, since=now - SEEN_DAYS * 86400):
                trace("proactive", "Hobby page skipped", reason="seen")
                continue
            if opened >= PAGES_PER_RUN:
                trace("proactive", "Hobby page skipped", reason="page_limit", opened=opened)
                break
            opened += 1
            # A page that gives nothing is not opened again: the next try goes to another result.
            if len(self._tried) >= TRIED_MAX:
                self._tried.clear()
            self._tried.add(page_key)
            text = await page_text(url)
            if len(text) < PAGE_MIN_CHARS:
                trace("proactive", "Hobby page skipped", reason="too_short", chars=len(text))
                continue
            found = sentences(text)
            if found < PROSE_MIN_SENTENCES:
                log.info("Hobby page skipped kind=%s reason=no_prose sentences=%d chars=%d", activity.kind, found,
                         len(text))
                continue
            raw = await self.llm.complete(
                hobby_prompt(activity.what, locale, name=name, own=own),
                text,
                max_tokens=300,
                json_mode=True,
                thinking=False,
                kind="hobby",
            )
            data = parse_object(raw)
            record = clean_record(data, text, now=now)
            if record is None:
                log.info("Hobby page not kept kind=%s old=%s", activity.kind, isinstance(data, dict) and _is_old(data.get("date"), now))
                continue
            observed, felt = record
            await store.run(
                store.activities.add, activity.kind, observed, felt=felt, source_url=url, hours=KEEP_HOURS, now=now
            )
            log_event(log, "Hobby done kind=%s chars=%d", activity.kind, len(observed) + len(felt))
            return "saved"
        return "nothing"
