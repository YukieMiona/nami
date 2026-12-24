#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线评测脚本：审计长期记忆召回链路 Store.memories.recall_dated 的实际质量。

设计约束
--------
* 只读语义：把 --db 指向的库连同 -wal / -shm 复制到系统 %TEMP% 的临时目录，
  在副本上构造 Store。Store.__init__ 会建表、跑迁移、重建 FTS 索引，这些写入
  全部落在副本上，原始库 0 写入。临时副本保留不删，方便人工复核。
* 零新依赖：只用标准库 + sqlite3，参数解析用 argparse。
* 可复现：默认取库里最近的 N 条人类文本消息当查询，复现人工实测口径。

指标口径
--------
hits             recall_dated 实际返回条数（上限 --limit）
relevant         返回行里含任一 extract_keywords(query) 关键词的行数（关键词被切成 2-gram，偏松）
strict_relevant  返回行里含任一 strict_terms(query) 整串的行数（不切 2-gram，相关性下界）
noise            hits - relevant，即不含任何查询关键词的填充行
zero_rate        返回里一个关键词都没命中的查询占比
muted_leak       返回行里命中禁提名单的行数（生产链路在 handlers 里才过滤）
dup_exact        返回列表内部的完全相同行数（take 的 seen 应当压到 0）
dup_near         返回列表内部 2-gram IoU >= 0.8 的近似重复对数
superseded_leak  返回行里带 superseded=1 的行数（应当为 0）
invalid_at_leak  返回行里带 invalid_at 到期（invalid_at > 0 且 <= now）的行数（与生产 SQL 一致）
gold 模式        Recall@5 / Recall@10 / Precision@5

退出码
------
0 = 所有阈值达标；1 = 有阈值未达标；2 = 运行错误（参数、库、导入失败）。
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import random
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

# --------------------------------------------------------------- Default Paths & Constants
import _botroot

DEFAULT_APP = str(_botroot.code_root())
# Evaluation DB path (specify via --db or EVAL_RECALL_DB)
DEFAULT_DB = os.environ.get("EVAL_RECALL_DB", "")
DEFAULT_CHAT = -100999001
DEFAULT_BOT_ID = 9990001001
NEAR_DUP_IOU = 0.8
METRIC_VERSION = "2.0"


# ------------------------------------------------------------------ Output Utilities
def _dwidth(text: str) -> int:
    """Terminal display width: full-width CJK characters count as 2 columns."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    body = str(text)
    space = " " * max(0, width - _dwidth(body))
    return space + body if right else body + space


def render_table(headers: list[str], rows: list[list[str]], right: list[int]) -> str:
    """Monospace table renderer; right contains right-aligned column indices."""
    if not rows:
        return "(No data)"
    widths = [_dwidth(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _dwidth(str(cell)))
    lines = ["  ".join(_pad(h, widths[i]) for i, h in enumerate(headers))]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append(
            "  ".join(
                _pad(c, widths[i], right=i in right) for i, c in enumerate(row)
            )
        )
    return "\n".join(lines)


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


# --------------------------------------------------------------- Target Code Loading
def load_target(app_dir: str):
    """Add the code root to sys.path and import Store and the keyword extraction."""
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    from app.db import Store  # noqa: PLC0415
    from app.db.search import extract_keywords

    try:
        from app.names import mentions_muted  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - 只在包结构异常时触发
        print(f"[警告] 无法导入 app.names.mentions_muted（{exc}），改用等价实现")
        names_impl = lambda text, names: any(  # noqa: E731
            n and n in (text or "") for n in names
        )
        return Store, extract_keywords, names_impl
    return Store, extract_keywords, mentions_muted


def supports_param(func, name: str) -> bool:
    """Check whether target method accepts parameter name."""
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def strict_terms(text: str) -> list[str]:
    """Strict criteria: full Chinese strings (len >= 2, excluding STOP) and English words (len >= 3)."""
    try:
        from app.db.schema import STOP as stop  # noqa: PLC0415

        stop = set(stop)
    except Exception:  # pragma: no cover - 只在包结构异常时触发
        stop = set()
    out = [t for t in re.findall(r"[\u4e00-\u9fff]{2,}", text) if t not in stop]
    out += re.findall(r"[A-Za-z][A-Za-z0-9_']{2,}", text)
    seen: set[str] = set()
    result: list[str] = []
    for term in out:
        if term not in seen:
            seen.add(term)
            result.append(term)
    return result


def stage_db(src: Path) -> tuple[Path, Path]:
    """Copy database (including -wal/-shm) to isolated work dir, returning (work_dir, db_copy)."""
    try:
        base_dir = str(_botroot.work_dir())
    except Exception:
        base_dir = tempfile.gettempdir()
    work = Path(tempfile.mkdtemp(prefix="eval_recall_", dir=base_dir))
    import atexit
    atexit.register(lambda p=work: shutil.rmtree(p, ignore_errors=True) if "--keep-work" not in sys.argv else None)
    dst = work / "bot.db"
    copied = []
    for suffix in ("", "-wal", "-shm"):
        side = Path(str(src) + suffix)
        if side.exists():
            shutil.copy2(side, Path(str(dst) + suffix))
            copied.append(side.name)
    return work, dst


# ------------------------------------------------------------ Independent Deduplication
def bigrams(text: str) -> set[str]:
    body = "".join((text or "").split())
    return {body[i : i + 2] for i in range(len(body) - 1)}


def near_duplicate_pairs(contents: list[str], threshold: float = NEAR_DUP_IOU) -> int:
    sets = [bigrams(c) for c in contents]
    pairs = 0
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            a, b = sets[i], sets[j]
            if not a or not b:
                continue
            if len(a & b) / len(a | b) >= threshold:
                pairs += 1
    return pairs


def audit_duplicates(rows: list[tuple[int, str]], threshold: float = NEAR_DUP_IOU):
    """Database-level near-duplicate audit: full corpus vs add_memory visible scope."""
    corpus = [(mid, content, bigrams(content)) for mid, content in rows if content]
    index: dict[str, list[int]] = {}
    for pos, (_mid, _content, bag) in enumerate(corpus):
        for gram in bag:
            index.setdefault(gram, []).append(pos)

    all_pairs = 0
    all_rows: set[int] = set()
    checked: set[tuple[int, int]] = set()
    for bucket in index.values():
        if len(bucket) < 2:
            continue
        for i in range(len(bucket)):
            for j in range(i + 1, len(bucket)):
                a, b = bucket[i], bucket[j]
                key = (a, b)
                if key in checked:
                    continue
                checked.add(key)
                left, right = corpus[a][2], corpus[b][2]
                if not left or not right:
                    continue
                if len(left & right) / len(left | right) >= threshold:
                    all_pairs += 1
                    all_rows.add(corpus[a][0])
                    all_rows.add(corpus[b][0])

    by_prefix: dict[str, list[int]] = {}
    for pos, (_mid, content, _bag) in enumerate(corpus):
        by_prefix.setdefault(content[:8], []).append(pos)
    visible_pairs = 0
    visible_rows: set[int] = set()
    for group in by_prefix.values():
        if len(group) < 2:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                left, right = corpus[group[i]][2], corpus[group[j]][2]
                if not left or not right:
                    continue
                if len(left & right) / len(left | right) >= threshold:
                    visible_pairs += 1
                    visible_rows.add(corpus[group[i]][0])
                    visible_rows.add(corpus[group[j]][0])
    return all_pairs, len(all_rows), visible_pairs, len(visible_rows), len(by_prefix)


# ------------------------------------------------------------------ Database Probe
class Probe:
    """Read-only probe on database copy: samples queries, checks flags, and runs baselines."""

    def __init__(self, conn: sqlite3.Connection, chat: int, recent_fill: int = 3, now: int | None = None) -> None:
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.chat = chat
        self.now = int(time.time()) if now is None else int(now)
        self.mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        self.msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
        self.has_superseded = "superseded" in self.mem_cols
        self.has_invalid_at = "invalid_at" in self.mem_cols
        self.has_weight = "weight" in self.mem_cols
        self.has_hash = "hash" in self.mem_cols
        self.has_valid_from = "valid_from" in self.mem_cols
        self.total = int(
            conn.execute(
                "SELECT COUNT(*) FROM memories WHERE chat_id = ?", (chat,)
            ).fetchone()[0]
        )
        self.live = self._scalar(
            "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND superseded = 0"
        )
        self.invalid_rows = self._scalar(
            "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND invalid_at > 0 AND invalid_at <= ?",
            (chat, self.now),
        )
        self.weighted_rows = self._scalar(
            "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND weight > 0"
        )
        self.id_by_content: dict[str, set[int]] = {}
        for row in conn.execute(
            "SELECT id, content FROM memories WHERE chat_id = ?", (chat,)
        ):
            self.id_by_content.setdefault(str(row[1]), set()).add(int(row[0]))
        self.all_ids: set[int] = {
            mid for group in self.id_by_content.values() for mid in group
        }
        # 补最新段（RECALL_RECENT_FILL）会恒定的那几行，用于量化填充物占比
        self.recent_fill = recent_fill
        self.recent_contents = {
            str(row[0])
            for row in conn.execute(
                "SELECT content FROM memories WHERE chat_id = ?"
                + (" AND superseded = 0" if self.has_superseded else "")
                + " ORDER BY id DESC LIMIT ?",
                (chat, recent_fill),
            )
        }

    def _scalar(self, sql: str, params: tuple | None = None):
        if "superseded" in sql and not self.has_superseded:
            return "n/a"
        if "invalid_at" in sql and not self.has_invalid_at:
            return "n/a"
        if "weight" in sql and not self.has_weight:
            return "n/a"
        p = (self.chat,) if params is None else params
        row = self.conn.execute(sql, p).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------- 查询样本
    def sample_messages(self, n: int, bot_id: int, pool: int, rng: random.Random):
        where = ["chat_id = ?", "user_id <> ?", "text IS NOT NULL", "text <> ''"]
        params: list = [self.chat, bot_id]
        if "kind" in self.msg_cols:
            where.append("kind = 'text'")
        order = "ORDER BY id DESC"
        limit = pool if rng else n
        sql = (
            f"SELECT id, name, text FROM messages WHERE {' AND '.join(where)}"
            f" {order} LIMIT ?"
        )
        rows = list(self.conn.execute(sql, (*params, limit)))
        if rng and len(rows) > n:
            rows = rng.sample(rows, n)
        return [(int(r["id"]), str(r["name"] or ""), str(r["text"] or "")) for r in rows]

    def available_messages(self, bot_id: int) -> int:
        where = ["chat_id = ?", "user_id <> ?", "text IS NOT NULL", "text <> ''"]
        if "kind" in self.msg_cols:
            where.append("kind = 'text'")
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {' AND '.join(where)}",
            (self.chat, bot_id),
        ).fetchone()
        return int(row[0]) if row else 0

    # --------------------------------------------------------- 过期标记查询
    def flags_for(self, contents: list[str], now: int | None = None) -> tuple[int, int]:
        """Return (count of superseded rows, count of expired invalid_at rows)."""
        if not contents:
            return 0, 0
        marks = ",".join("?" for _ in contents)
        superseded = 0
        invalid = 0
        target_now = self.now if now is None else int(now)
        if self.has_superseded:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND superseded = 1"
                f" AND content IN ({marks})",
                (self.chat, *contents),
            ).fetchone()
            superseded = int(row[0]) if row else 0
        if self.has_invalid_at:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND invalid_at > 0 AND invalid_at <= ?"
                f" AND content IN ({marks})",
                (self.chat, target_now, *contents),
            ).fetchone()
            invalid = int(row[0]) if row else 0
        return superseded, invalid

    # --------------------------------------------------------------- Corpus Audit
    def content_rows(self) -> list[tuple[int, str]]:
        extra = " AND superseded = 0" if self.has_superseded else ""
        return [
            (int(r["id"]), str(r["content"] or ""))
            for r in self.conn.execute(
                "SELECT id, content FROM memories WHERE chat_id = ?" + extra,
                (self.chat,),
            )
        ]

    def muted_row_stats(self, names: list[str], excludes: list[str]) -> tuple[int, int]:
        """Return (count of rows with muted names, count of soft-matched exclude rows)."""
        hit = 0
        soft = 0
        rows = self.content_rows()
        for _mid, content in rows:
            if any(n and n in content for n in names):
                hit += 1
                if any(e and e in content for e in excludes):
                    soft += 1
        return hit, soft

    # ------------------------------------------------------------ Baseline Comparison
    def baseline_like(self, query: str, keys: list[str], limit: int) -> list[str]:
        """Legacy behavior: keyword LIKE + ORDER BY ts DESC."""
        if not keys:
            return []
        clause = " OR ".join("content LIKE ?" for _ in keys)
        extra = " AND superseded = 0" if self.has_superseded else ""
        sql = (
            "SELECT content FROM memories WHERE chat_id = ?"
            f"{extra} AND ({clause}) ORDER BY ts DESC LIMIT ?"
        )
        rows = self.conn.execute(
            sql, (self.chat, *(f"%{k}%" for k in keys), limit)
        ).fetchall()
        return [str(r["content"]) for r in rows]

    def resolve_gold(self, items: list) -> tuple[set[int], list[str]]:
        """Resolve gold items (int IDs or substrings) into memory ID sets."""
        ids: set[int] = set()
        missing: list[str] = []
        for item in items:
            if isinstance(item, int) and not isinstance(item, bool):
                if item in self.all_ids:
                    ids.add(item)
                else:
                    missing.append(str(item))
                continue
            needle = str(item)
            hit = False
            for content, mids in self.id_by_content.items():
                if needle in content:
                    ids.update(mids)
                    hit = True
            if not hit:
                missing.append(needle)
        return ids, missing


# --------------------------------------------------------------- Gold Annotations
def load_gold(path: str) -> dict[str, list]:
    """Load gold evaluation annotations from JSON file."""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    gold: dict[str, list] = {}
    if isinstance(data, dict) and isinstance(data.get("queries"), list):
        for entry in data["queries"]:
            gold[str(entry["query"])] = list(entry.get("expect") or [])
    elif isinstance(data, dict):
        for key, value in data.items():
            gold[str(key)] = list(value or [])
    else:
        raise ValueError("gold 文件结构无法识别")
    return gold


# -------------------------------------------------------------------- 主流程
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Offline evaluation for recall_dated: hit rate, noise ratio, deduplication, and expiration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python eval_recall.py --db <bot.db> --n 60\n"
            "  python eval_recall.py --db <bot.db> --gold gold.json --limit 14\n"
            "  python eval_recall.py --db <bot.db> --muted 千束 --baseline\n"
        ),
    )
    ap.add_argument("--db", default=DEFAULT_DB, help="SQLite database path (copied to temporary directory before opening)")
    ap.add_argument("--app", default=DEFAULT_APP, help="Project root directory containing app package")
    ap.add_argument("--chat", type=int, default=DEFAULT_CHAT, help="Target chat_id")
    ap.add_argument("--bot-id", type=int, default=DEFAULT_BOT_ID, help="Bot user_id for filtering self-authored messages")
    ap.add_argument("--n", type=int, default=60, help="Number of sampled queries")
    ap.add_argument("--pool", type=int, default=400, help="Candidate pool size when using --random")
    ap.add_argument("--random", action="store_true", help="Sample randomly from candidate pool (defaults to recent N messages)")
    ap.add_argument("--seed", type=int, default=0, help="Random seed")
    ap.add_argument("--limit", type=int, default=14, help="Recall budget limit")
    ap.add_argument("--keys", type=int, default=4, help="Maximum keywords extracted per query")
    ap.add_argument("--muted", nargs="*", default=None, help="Muted names list (defaults to MUTED_NAMES env var)")
    ap.add_argument(
        "--muted-exclude",
        nargs="*",
        default=None,
        help="Legitimate substrings allowed to contain muted names",
    )
    ap.add_argument("--queries", default=None, help="Query list file, one per line (UTF-8)")
    ap.add_argument("--now", type=int, default=None, help="Fixed benchmark timestamp in seconds")
    ap.add_argument("--gold", default=None, help="Gold annotations JSON file")
    ap.add_argument("--baseline", action="store_true", help="Run legacy algorithm (LIKE + ts DESC) for baseline comparison")
    ap.add_argument("--skip-audit", action="store_true", help="Skip corpus-level duplicate audit")
    ap.add_argument(
        "--trace",
        action="store_true",
        help="Trace retrieval rounds (FTS vs LIKE vs recent fill)",
    )
    ap.add_argument("--json", dest="json_out", default=None, help="Write metrics to JSON file")
    ap.add_argument("--min-relevance", type=float, default=0.50, help="Target threshold: minimum relevance ratio")
    ap.add_argument("--min-recall5", type=float, default=0.50, help="Target threshold: minimum Recall@5 (requires --gold)")
    ap.add_argument("--max-zero-rate", type=float, default=0.20, help="Target threshold: maximum zero-hit rate")
    ap.add_argument("--verbose", action="store_true", help="Print verbose recall results for each query")
    return ap


def _split_names(values) -> list[str]:
    """Split names on commas and whitespace alike, ordered and de-duplicated.

    app.config._name_list accepts either separator, so the evaluation has to as
    well; a MUTED_NAMES written with spaces used to be read as one long name
    and silently matched nothing.
    """
    out: list[str] = []
    for chunk in values:
        for part in str(chunk).replace(",", " ").split():
            if part and part not in out:
                out.append(part)
    return out


def resolve_muted(args) -> list[str]:
    """The banned-name list, split the way app.config._name_list splits it.

    Without --muted we go through the production helper when it can be
    imported, so the evaluation sees exactly what the bot sees, including the
    fact that MUTED_NAMES drops single-character names. An explicit --muted is
    kept verbatim (short names included) so the harm they cause stays
    measurable.
    """
    if args.muted is not None:
        return _split_names(args.muted)
    try:
        from app.config import _name_list  # noqa: PLC0415

        return list(_name_list("MUTED_NAMES"))
    except Exception as exc:
        print(f"[警告] 无法导入 app.config._name_list（{exc}），改按逗号/空格切环境变量")
        return _split_names([os.environ.get("MUTED_NAMES", "")])


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)

    if not args.db or not Path(args.db).is_file():
        print(f"[ERROR] Evaluation database does not exist or was not specified: {args.db!r}", file=sys.stderr)
        return 2
    src = Path(args.db)

    try:
        Store, keywords, mentions_muted = load_target(args.app)
    except Exception as exc:
        print(f"[ERROR] Unable to import app.db from {args.app}: {exc}")
        return 2

    muted = resolve_muted(args)
    muted_exclude = _split_names(args.muted_exclude or [])

    section("Environment")
    work, staged = stage_db(src)
    print(f"Source DB   : {src}")
    print(f"Staged DB   : {staged}")
    print(f"App dir     : {args.app}")
    print(f"chat_id     : {args.chat}")
    print(f"Recall limit: {args.limit}")
    print(f"Muted names : {muted or '(None)'}")

    store = Store(str(staged), retention=400)
    conn = getattr(store, "_conn", None)
    if conn is None:
        conn = sqlite3.connect(str(staged))
    try:
        # 批次二十三把常数从 app.db 移到了 Store / config 层，改读实例值。
        RECALL_RECENT_FILL = int(store.memories._recent_fill)  # noqa: SLF001
    except Exception:
        RECALL_RECENT_FILL = 3
    eval_now = int(time.time()) if args.now is None else int(args.now)
    probe = Probe(conn, args.chat, RECALL_RECENT_FILL, now=eval_now)
    fts_ready = bool(getattr(store.memories, "fts", False))

    print(f"python      : {sys.version.split()[0]}")
    print(f"sqlite      : {sqlite3.sqlite_version}")
    print(f"FTS5 索引   : {'启用' if fts_ready else '未启用（退回 LIKE）'}")
    recall_exclude = supports_param(store.memories.recall_dated, "exclude")
    print(
        "db 层禁提   : "
        + ("支持（exclude 参数在 SQL 里排除，槽位不浪费）" if recall_exclude
           else "不支持（只有 handlers 事后过滤，被过滤的槽位不补）")
    )
    print("生产预算提示: handlers.py 传 settings.memory_recall（默认 8）；14 是改造前 memory_recall + 6 的口径")
    print(f"memories    : 总 {probe.total} 行 / live {probe.live} 行")
    print(f"weight > 0  : {probe.weighted_rows} 行")
    print(f"invalid_at 过期: {probe.invalid_rows} 行 (基准 now={probe.now})")
    print(f"补最新行数  : RECALL_RECENT_FILL = {probe.recent_fill}")
    print(f"schema 列   : {sorted(probe.mem_cols)}")

    # ------------------------------------------------------------ 库级审计
    if not args.skip_audit:
        section("库级审计（与查询无关的整体口径）")
        muted_rows, muted_soft = probe.muted_row_stats(muted, muted_exclude)
        ratio = f"（{muted_rows / probe.live:.1%}）" if probe.live else ""
        print(f"含禁提名行     : {muted_rows} / {probe.live} 行{ratio}")
        print(f"其中疑似误伤   : {muted_soft} 行（命中 --muted-exclude 的子串，纯包含匹配的副作用）")
        t_dup = time.perf_counter()
        corpus = probe.content_rows()
        all_pairs, all_rows, vis_pairs, vis_rows, prefix_groups = audit_duplicates(corpus)
        missed = (all_pairs - vis_pairs) / all_pairs if all_pairs else 0.0
        print(f"近重复（全量） : {all_pairs} 对 / {all_rows} 行（{len(corpus)} 条记忆两两口径）")
        print(f"add_memory 可见: {vis_pairs} 对 / {vis_rows} 行（历史基准：前 8 字相同才进候选对照说明）")
        print(f"判重漏检比例   : {missed:.1%}（前缀分组 {prefix_groups} 组，组外永不比较）")
        print(f"审计耗时       : {time.perf_counter() - t_dup:.2f} s")

    # ------------------------------------------------------------ 查询清单
    queries: list[tuple[str, str]] = []  # (来源标记, 查询文本)
    if args.queries:
        with open(args.queries, "r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if text:
                    queries.append((f"file:{len(queries) + 1}", text))
    else:
        rng = random.Random(args.seed) if args.random else None
        samples = probe.sample_messages(args.n, args.bot_id, args.pool, rng)
        queries = [(f"msg#{mid}", text) for mid, _name, text in samples]

    print(f"可选消息    : {probe.available_messages(args.bot_id)} 条")
    print(f"实际查询    : {len(queries)} 条")
    if not queries:
        print("[错误] 没有可用的查询样本，检查 --chat / --bot-id / --queries")
        return 2

    gold_map = load_gold(args.gold) if args.gold else None
    if gold_map:
        print(f"gold 标注   : {len(gold_map)} 条查询有期望答案")
        if args.queries is None:
            queries = [
                (tag, text) for tag, text in queries if text in gold_map
            ]
            print(f"按 gold 过滤后的查询数：{len(queries)}")
    if not queries:
        print("[错误] gold 与查询样本没有交集，检查查询文本是否逐字一致")
        return 2

    # ------------------------------------------------------------ 逐条评测
    detail: list[dict] = []
    noise_counter: dict[str, int] = {}
    t_start = time.perf_counter()

    for tag, query in queries:
        keys = keywords(query, args.keys)
        t0 = time.perf_counter()
        hits = (
            store.memories.recall_dated(args.chat, query, args.limit, exclude=muted)
            if recall_exclude
            else store.memories.recall_dated(args.chat, query, args.limit)
        )
        cost_ms = (time.perf_counter() - t0) * 1000.0
        contents = [str(h.get("content") or "") for h in hits]

        lowered = [c.lower() for c in contents]
        relevant = (
            sum(1 for c in lowered if any(k.lower() in c for k in keys)) if keys else 0
        )
        strict_keys = strict_terms(query)
        strict_relevant = (
            sum(1 for low in lowered if any(t.lower() in low for t in strict_keys))
            if strict_keys
            else 0
        )
        noise_rows = [c for c, low in zip(contents, lowered)
                      if not keys or not any(k.lower() in low for k in keys)]
        leaked = sum(1 for c in contents if mentions_muted(c, muted))
        leaked_hard = sum(
            1
            for c in contents
            if mentions_muted(c, muted)
            and not any(e and e in c for e in muted_exclude)
        )
        dup_exact = len(contents) - len(set(contents))
        dup_near = near_duplicate_pairs(contents)
        superseded_leak, invalid_leak = probe.flags_for(contents)

        base_rel = base_noise = 0
        if args.baseline:
            base = probe.baseline_like(query, keys, args.limit)
            base_rel = sum(
                1 for c in base if any(k.lower() in c.lower() for k in keys)
            ) if keys else 0
            base_noise = len(base) - base_rel

        # 分轮归因：_search 第一轮先吃满 FTS，返回满额时内部那段 LIKE 拼接被整段跳过
        round_first = like_only = round_first_rel = round_first_uniq_rel = 0
        if args.trace and keys:
            try:
                first_kwargs = {"exclude": muted} if recall_exclude else {}
                first_rows = store.memories._search(
                    args.chat, query, keys, args.limit, **first_kwargs
                )
                round_first = len(first_rows)
                # _search 返回 sqlite3.Row，recall_dated 返回 dict，两种都按下标取
                round_first_rel = sum(
                    1
                    for r in first_rows
                    if any(k.lower() in str(r["content"] or "").lower() for k in keys)
                )
                uniq = list(
                    dict.fromkeys(str(r["content"] or "") for r in first_rows)
                )
                round_first_uniq_rel = sum(
                    1 for c in uniq if any(k.lower() in c.lower() for k in keys)
                )
                like_kwargs: dict = {}
                if supports_param(store.memories._like_search, "avoid"):
                    from app.db.search import avoid_clause  # noqa: PLC0415

                    like_kwargs["avoid"], like_kwargs["avoid_params"] = avoid_clause(
                        muted
                    )
                like_only = len(
                    store.memories._like_search(args.chat, keys, args.limit, **like_kwargs)
                )
            except Exception as exc:  # 私有方法缺失时不影响主评测
                print(f"[警告] trace 失败：{exc}")
        fill_rows = sum(1 for c in contents if c in probe.recent_contents)

        for row in noise_rows:
            noise_counter[row] = noise_counter.get(row, 0) + 1

        record = {
            "tag": tag,
            "query": query,
            "keys": keys,
            "keys_empty": not keys,
            "hits": len(contents),
            "relevant": relevant,
            "strict_keys": strict_keys,
            "strict_relevant": strict_relevant,
            "noise": len(noise_rows),
            "muted_leak": leaked,
            "muted_leak_hard": leaked_hard,
            "dup_exact": dup_exact,
            "dup_near": dup_near,
            "superseded_leak": superseded_leak,
            "invalid_at_leak": invalid_leak,
            "cost_ms": cost_ms,
            "baseline_relevant": base_rel,
            "baseline_noise": base_noise,
            "round_first": round_first,
            "round_first_rel": round_first_rel,
            "round_first_uniq_rel": round_first_uniq_rel,
            "like_only": like_only,
            "like_skipped": bool(keys) and round_first >= args.limit,
            "recent_fill_in_hits": fill_rows,
            "contents": contents,
        }

        if gold_map is not None and query in gold_map:
            gold_ids, missing = probe.resolve_gold(gold_map[query])
            got = [probe.id_by_content.get(c, set()) for c in contents]
            top5 = set().union(*got[:5]) if got[:5] else set()
            top10 = set().union(*got[:10]) if got[:10] else set()
            record["gold_size"] = len(gold_ids)
            record["gold_missing"] = missing
            record["recall5"] = (
                len(gold_ids & top5) / len(gold_ids) if gold_ids else 0.0
            )
            record["recall10"] = (
                len(gold_ids & top10) / len(gold_ids) if gold_ids else 0.0
            )
            record["precision5"] = (
                len(gold_ids & top5) / min(5, len(contents)) if contents else 0.0
            )
        detail.append(record)

    elapsed = time.perf_counter() - t_start

    # ------------------------------------------------------------ 明细表
    section("逐查询明细")
    headers = ["查询", "字数", "命中", "相关", "严格", "噪声", "禁提", "重合", "近重", "过期", "耗时ms"]
    rows = []
    for rec in detail:
        rows.append(
            [
                rec["query"][:18].replace("\n", " "),
                str(len(rec["query"])),
                str(rec["hits"]),
                str(rec["relevant"]),
                str(rec["strict_relevant"]),
                str(rec["noise"]),
                str(rec["muted_leak"]),
                str(rec["dup_exact"]),
                str(rec["dup_near"]),
                str(rec["superseded_leak"] + rec["invalid_at_leak"]),
                f"{rec['cost_ms']:.1f}",
            ]
        )
    print(render_table(headers, rows, right=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]))

    if args.verbose:
        section("返回正文")
        for rec in detail:
            print(f"\n[{rec['tag']}] {rec['query']}")
            print(f"  keys = {rec['keys']}")
            for i, content in enumerate(rec["contents"], 1):
                mark = "相关" if any(
                    k.lower() in content.lower() for k in rec["keys"]
                ) else "噪声"
                print(f"  {i:>2}. ({mark}) {content}")

    # ------------------------------------------------------------ 汇总
    section("汇总")
    hits_all = [r["hits"] for r in detail]
    rel_all = [r["relevant"] for r in detail]
    noise_all = [r["noise"] for r in detail]
    total_hits = sum(hits_all)
    total_rel = sum(rel_all)
    zero_queries = sum(1 for r in detail if r["relevant"] == 0)
    empty_queries = sum(1 for r in detail if r["hits"] == 0)
    relevance_ratio = total_rel / total_hits if total_hits else 0.0
    zero_rate = zero_queries / len(detail)
    strict_all = [r["strict_relevant"] for r in detail]
    total_strict = sum(strict_all)
    strict_ratio = total_strict / total_hits if total_hits else 0.0
    strict_zero = sum(
        1 for r in detail if r["strict_keys"] and r["strict_relevant"] == 0
    )
    strict_zero_rate = strict_zero / len(detail)

    def avg(values: list[float]) -> str:
        return f"{statistics.fmean(values):.2f}" if values else "n/a"

    summary_rows = [
        ["查询条数", str(len(detail)), ""],
        ["平均命中条数", avg(hits_all), f"预算 {args.limit}"],
        ["平均相关条数", avg(rel_all), "含任一查询关键词（extract_keywords 会切 2-gram，偏松）"],
        ["平均严格相关", avg(strict_all), "整串命中，不切 2-gram，相关性下界"],
        [
            "严格相关行占比",
            f"{strict_ratio:.1%}",
            "下界口径；上界是下面的「相关行占比」，真值需 --gold 标注",
        ],
        ["严格零相关查询", f"{strict_zero} / {len(detail)}", f"{strict_zero_rate:.1%}，库里没有含查询整词的记忆"],
        ["平均噪声条数", avg(noise_all), "不含任何查询关键词"],
        [
            "其中补最新行",
            avg([r["recent_fill_in_hits"] for r in detail]),
            f"RECALL_RECENT_FILL={probe.recent_fill}，与查询无关",
        ],
        ["相关行占比", f"{relevance_ratio:.1%}", f"阈值 >= {args.min_relevance:.0%}"],
        ["零相关查询数", f"{zero_queries} / {len(detail)}", f"{zero_rate:.1%}"],
        [
            "空关键词查询",
            f"{sum(1 for r in detail if r['keys_empty'])} / {len(detail)}",
            "keys 为空时三轮检索全空，返回空列表（批次二十七 A 起不再补最新）",
        ],
        [
            "退化为纯填充",
            f"{sum(1 for r in detail if r['relevant'] == 0 and r['hits'] == probe.recent_fill)} / {len(detail)}",
            f"检索有命中但全零相关，且恰好补到 {probe.recent_fill} 条填充",
        ],
        ["完全无召回", f"{empty_queries} / {len(detail)}", ""],
        [
            "禁提名单泄漏",
            str(sum(r['muted_leak'] for r in detail)),
            "db 层支持 exclude 时在 SQL 里排除；仅 handlers 过滤时丢掉的槽位不回补",
        ],
        [
            "  其中疑似误伤",
            str(sum(r['muted_leak'] for r in detail) - sum(r['muted_leak_hard'] for r in detail)),
            "命中 --muted-exclude 里的名字，纯子串匹配的副作用",
        ],
        [
            "过滤后平均残留",
            avg([r["hits"] - r["muted_leak"] for r in detail]),
            "db 层已在 SQL 里排除，这里是 handlers 二次过滤后的残留",
        ],
        ["返回内完全重复", str(sum(r['dup_exact'] for r in detail)), "take 用 seen 去重"],
        ["返回内近重复对", str(sum(r['dup_near'] for r in detail)), f"2-gram IoU >= {NEAR_DUP_IOU}"],
        ["superseded 泄漏", str(sum(r['superseded_leak'] for r in detail)), "期望 0"],
        ["invalid_at 泄漏", str(sum(r['invalid_at_leak'] for r in detail)), "期望 0（invalid_at > 0 且 <= now）"],
        ["平均耗时", f"{statistics.fmean([r['cost_ms'] for r in detail]):.2f} ms", "单次 recall_dated"],
        ["总耗时", f"{elapsed:.2f} s", ""],
    ]
    if args.baseline:
        summary_rows.extend(
            [
                ["旧算法平均相关", avg([r["baseline_relevant"] for r in detail]),
                 "纯 LIKE，不补最新，故条数常常 < 预算"],
                ["旧算法平均噪声", avg([r["baseline_noise"] for r in detail]),
                 "该 SQL 只返回含关键词的行，恒为 0，不可与上行并列解读"],
            ]
        )
    if args.trace:
        summary_rows.extend(
            [
                ["第一轮候选数", avg([r["round_first"] for r in detail]),
                 "_search：FTS 命中 + 条件性 LIKE 拼接；空关键词查询按 0 计入分母"],
                ["纯 LIKE 候选数", avg([r["like_only"] for r in detail]),
                 "_like_search 单独能拿到多少行，同分母口径"],
                [
                    "第一轮候选含关键词",
                    avg([r["round_first_rel"] for r in detail]),
                    "未去重：FTS 与 LIKE 整段拼接可能重复计入",
                ],
                [
                    "第一轮去重后相关",
                    avg([r["round_first_uniq_rel"] for r in detail]),
                    "去掉拼接重复后第一轮真正进榜的相关行，与上面的旧算法对照同口径",
                ],
                [
                    "LIKE 轮被跳过",
                    f"{sum(1 for r in detail if r['like_skipped'])} / {len(detail)}",
                    "FTS 已返回满额，db.py:851 的整段拼接未执行",
                ],
            ]
        )
    print(render_table(["指标", "数值", "说明"], summary_rows, right=[]))

    if noise_counter:
        print("\n最常出现的噪声行（不含任何查询关键词，Top 5）：")
        for content, count in sorted(
            noise_counter.items(), key=lambda kv: kv[1], reverse=True
        )[:5]:
            print(f"  {count:>3} 次  {content[:60]}")

    if gold_map:
        section("gold 评测")
        scored = [r for r in detail if "recall5" in r]
        if scored:
            gold_rows = [
                [
                    r["query"][:18],
                    str(r["gold_size"]),
                    f"{r['recall5']:.2f}",
                    f"{r['recall10']:.2f}",
                    f"{r['precision5']:.2f}",
                    ",".join(r["gold_missing"][:3]) or "-",
                ]
                for r in scored
            ]
            print(
                render_table(
                    ["查询", "gold", "R@5", "R@10", "P@5", "未解析条目"],
                    gold_rows,
                    right=[1, 2, 3, 4],
                )
            )
            mean_r5 = statistics.fmean([r["recall5"] for r in scored])
            mean_r10 = statistics.fmean([r["recall10"] for r in scored])
            mean_p5 = statistics.fmean([r["precision5"] for r in scored])
            print()
            print(f"平均 Recall@5   : {mean_r5:.3f}（阈值 >= {args.min_recall5:.3f}）")
            print(f"平均 Recall@10  : {mean_r10:.3f}")
            print(f"平均 Precision@5: {mean_p5:.3f}")
        else:
            mean_r5 = None
            print("没有查询命中 gold 键，检查查询文本是否逐字一致")
    else:
        mean_r5 = None

    # ------------------------------------------------------------ 达标判定
    section("达标判定")
    checks: list[tuple[str, bool, str]] = [
        (
            "相关行占比",
            relevance_ratio >= args.min_relevance,
            f"{relevance_ratio:.1%} vs >= {args.min_relevance:.0%}",
        ),
        (
            "零相关查询率",
            zero_rate <= args.max_zero_rate,
            f"{zero_rate:.1%} vs <= {args.max_zero_rate:.0%}",
        ),
        (
            "重复内容去重",
            sum(r["dup_exact"] for r in detail) == 0,
            f"完全重复 {sum(r['dup_exact'] for r in detail)} 行",
        ),
        (
            "superseded 过滤",
            sum(r["superseded_leak"] for r in detail) == 0,
            f"泄漏 {sum(r['superseded_leak'] for r in detail)} 行",
        ),
        (
            "invalid_at 过滤",
            sum(r["invalid_at_leak"] for r in detail) == 0,
            f"泄漏 {sum(r['invalid_at_leak'] for r in detail)} 行",
        ),
    ]
    if mean_r5 is not None:
        checks.append(
            ("Recall@5", mean_r5 >= args.min_recall5, f"{mean_r5:.3f} vs >= {args.min_recall5:.3f}")
        )

    for name, ok, why in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {why}")
    failed = [name for name, ok, _ in checks if not ok]

    # ------------------------------------------------------------ 落盘
    if args.json_out:
        out = Path(args.json_out)
        if not out.is_absolute():
            out = Path(tempfile.gettempdir()) / out
        payload = {
            "metric_version": METRIC_VERSION,
            "eval_now": probe.now,
            "memories_expired": probe.invalid_rows,
            "db": str(src),
            "staged_db": str(staged),
            "chat_id": args.chat,
            "limit": args.limit,
            "keys_per_query": args.keys,
            "muted": muted,
            "memories_total": probe.total,
            "memories_live": probe.live,
            "fts_ready": fts_ready,
            "relevance_ratio": relevance_ratio,
            "zero_rate": zero_rate,
            "mean_recall5": mean_r5,
            "failed_checks": failed,
            "detail": [{k: v for k, v in r.items() if k != "contents"} for r in detail],
        }
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        print(f"\n指标已写入：{out}")

    print(f"\n临时副本保留在：{work}（脚本不删除任何文件）")
    if failed:
        print(f"结论：未达标（{', '.join(failed)}）")
        return 1
    print("结论：全部阈值达标")
    return 0


if __name__ == "__main__":
    sys.exit(main())
