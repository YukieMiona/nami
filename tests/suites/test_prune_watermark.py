"""Regression: the rolling window and the memory watermark must coexist.

Simulates the real loop: every message inserts a row, every 25th inserted row
prunes back to `retention`, and memory extraction fires once
`newest message id - watermark >= extract_every` (the id-based watermark used
by `app.memory`). A row-count watermark would be pinned at `retention` once
pruning starts and stall extraction for good; this suite shows that contrast
and fails if either pruning stops bounding the table or extraction stalls.
"""

from __future__ import annotations

import sys

import _botroot

sys.path.insert(0, str(_botroot.code_root()))

from app.db import Store  # noqa: E402

RETENTION = 400
EXTRACT_EVERY = 60
PRUNE_EVERY = 25
MESSAGES = 3000
CHAT = -100999001
MARK = "memory_watermark"

PASS = 0
FAIL = 0


_CHECK_PASS_MARKER = "  ok  "
_CHECK_FAIL_MARKER = "  FAIL"
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def simulate(watermark_by_id: bool) -> tuple[int, int, int, int]:
    """Return (fires, max_rows_seen, final_gap, last_fire_at)."""
    store = Store(":memory:", retention=RETENTION)
    fires = 0
    max_rows = 0
    last_fire_at = 0
    try:
        for i in range(1, MESSAGES + 1):
            store.messages._add(CHAT, 1, "某人", f"第 {i} 条")
            if store.messages.count(CHAT) % PRUNE_EVERY == 0:
                store.messages.prune(CHAT)
            rows = store.messages.count(CHAT)
            max_rows = max(max_rows, rows)
            position = store.messages.max_id(CHAT) if watermark_by_id else rows
            mark = store.counters.get(CHAT, MARK)
            if position - mark >= EXTRACT_EVERY:
                store.counters.set(CHAT, MARK, position)
                fires += 1
                last_fire_at = i
        position = store.messages.max_id(CHAT) if watermark_by_id else store.messages.count(CHAT)
        gap = position - store.counters.get(CHAT, MARK)
    finally:
        store.close()
    return fires, max_rows, gap, last_fire_at


def main() -> int:
    print("=== Regression Suite: rolling window vs memory watermark ===")

    fires, max_rows, gap, last_fire = simulate(watermark_by_id=True)
    print(f"  id watermark: fires={fires} max_rows={max_rows} final_gap={gap} last_fire_at={last_fire}")
    check("prune keeps the table bounded", max_rows <= RETENTION + PRUNE_EVERY, max_rows)
    check("extraction keeps firing across the whole run", fires >= MESSAGES // EXTRACT_EVERY - 1, fires)
    check("extraction still fires near the end", last_fire > MESSAGES - EXTRACT_EVERY, last_fire)
    check("pending backlog stays below one batch", 0 <= gap < EXTRACT_EVERY, gap)

    stalled_fires, _, _, stalled_last = simulate(watermark_by_id=False)
    print(f"  row-count watermark (rejected design): fires={stalled_fires} last_fire_at={stalled_last}")
    check("row-count watermark stalls (why the id watermark exists)", stalled_last < MESSAGES // 2, stalled_last)

    print(f"\nPRUNE WATERMARK SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
