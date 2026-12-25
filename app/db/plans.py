"""Her plans and the small records that have a kind and a key: the table `plans`.

A row has a kind, a key, a status and a payload. The planner keeps its day plans here. The Store and
the other table groups keep small records here too: the slang and the taboos of a chat, the /forgetme
records, the context reset of a chat. This group has no dependency on another group.
"""

from __future__ import annotations

import enum
import json

from ..i18n import t as i18n_t
from .tables import TableGroup

# The status of a record kind that has no status (a setting of a chat, a mark, a small list).
NO_STATUS = ""


class PlanStatus(enum.StrEnum):
    """The status of a row that the planner makes: a day plan, a week skeleton (`plans` kinds `day` and
    `week`) or a mood curve (`moods`). PENDING: the model call runs, or it stopped with no result. DONE: the
    model gave the row. FALLBACK: the template gave it after the model failed. DONE and FALLBACK are
    complete (`complete`); a PENDING row is made again at the next planner tick.
    """

    PENDING = "pending"
    DONE = "done"
    FALLBACK = "fallback"

    @classmethod
    def complete(cls, status: object) -> bool:
        """True for DONE and FALLBACK. A status word that is not of this type is not complete."""
        return status in (cls.DONE, cls.FALLBACK)


class Plans(TableGroup):
    """The table `plans`. `Store.plans`."""

    def get(self, kind: str, key: str) -> dict | None:
        """Read schedule planning record of specified kind (kind='week'/'day'), returning None on miss."""
        with self._lock:
            row = self._conn.execute(
                "SELECT kind, key, status, payload, content_hash, source, error,"
                " created_at, updated_at FROM plans WHERE kind = ? AND key = ?",
                (str(kind), str(key)),
            ).fetchone()
        return dict(row) if row else None

    def before(self, kind: str, key: str, limit: int) -> list[dict]:
        """The last `limit` records of a kind whose key comes before `key`, newest key first (the keys are days)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, status, payload, updated_at FROM plans WHERE kind = ? AND key < ?"
                " ORDER BY key DESC LIMIT ?",
                (str(kind), str(key), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def put(
        self,
        kind: str,
        key: str,
        *,
        status: str = NO_STATUS,
        payload: str = "",
        content_hash: str = "",
        source: str = "",
        error: str = "",
        now: float | None = None,
    ) -> None:
        """Write or update a record. An empty `payload`, `content_hash` or `source` keeps the value of the row.

        `status` is written on each call. A kind with a lifecycle gives it (the planner: `PlanStatus`; the
        /forgetme record; the evening diary). A kind with no status leaves it out, and its rows have
        `NO_STATUS` (before, such a row said `pending`, a word of the planner).

        `now` is the time of the record; a caller that got its own `now` gives it, so that
        the record and the caller use one clock.
        """
        now = self._clock.now(now)
        with self._lock:
            self._conn.execute(
                "INSERT INTO plans (kind, key, status, payload, content_hash, source,"
                " error, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(kind, key) DO UPDATE SET"
                " status = excluded.status,"
                " payload = CASE WHEN excluded.payload = '' THEN plans.payload"
                "                ELSE excluded.payload END,"
                " content_hash = CASE WHEN excluded.content_hash = ''"
                "                     THEN plans.content_hash"
                "                     ELSE excluded.content_hash END,"
                " source = CASE WHEN excluded.source = '' THEN plans.source"
                "               ELSE excluded.source END,"
                " error = excluded.error,"
                " updated_at = excluded.updated_at",
                (
                    str(kind),
                    str(key),
                    str(status),
                    str(payload),
                    str(content_hash),
                    str(source),
                    str(error),
                    now,
                    now,
                ),
            )
            self._commit()

    def _raw_slangs(self, chat_id: int) -> dict[str, str]:
        """Read raw unmerged slang lexicon data for the specified group."""
        row = self.get("chat_slang", str(chat_id))
        if not row or not row.get("payload"):
            return {}
        try:
            data = json.loads(row["payload"])
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if k and v}
        except Exception:
            pass
        return {}

    def list_slangs(self, chat_id: int) -> dict[str, str]:
        """Read group slang lexicon mapping (inheriting global slang from chat_id=0)."""
        if chat_id == 0:
            return self._raw_slangs(0)
        global_slangs = self._raw_slangs(0)
        local_slangs = self._raw_slangs(chat_id)
        # Chat-specific entries override global entries by precedence.
        return {**global_slangs, **local_slangs}

    def set_slang(self, chat_id: int, term: str, meaning: str) -> None:
        """Add or update a group slang term definition (strictly scoped to chat_id)."""
        clean_term = term.strip()[:32]
        clean_meaning = meaning.strip()[:200]
        if not clean_term or not clean_meaning:
            return
        with self._lock:
            current = self._raw_slangs(chat_id)
            current[clean_term] = clean_meaning
            self.put(
                "chat_slang",
                str(chat_id),
                status="ok",
                payload=json.dumps(current, ensure_ascii=False),
            )

    def delete_slang(self, chat_id: int, term: str) -> bool:
        """Delete a group slang term, returning True on success."""
        clean_term = term.strip()
        if not clean_term:
            return False
        with self._lock:
            current = self._raw_slangs(chat_id)
            if clean_term not in current:
                return False
            del current[clean_term]
            self.put(
                "chat_slang",
                str(chat_id),
                status="ok",
                payload=json.dumps(current, ensure_ascii=False) if current else "{}",
            )
            return True

    def match_slangs(self, chat_id: int, text: str, *, limit: int = 5) -> list[str]:
        """Scan input text for group slang matches, returning formatted definition lines."""
        if not text:
            return []
        slangs = self.list_slangs(chat_id)
        if not slangs:
            return []
        lower_text = text.lower()
        hits: list[str] = []
        for term, meaning in slangs.items():
            if term.lower() in lower_text:
                hits.append(f"「{term}」：{meaning}")
                if len(hits) >= limit:
                    break
        return hits

    def list_taboos(self, chat_id: int) -> dict[str, str]:
        """Read group sensitive taboo topics list (term -> evasion note / proposed by)."""
        row = self.get("chat_taboo", str(chat_id))
        if not row or not row.get("payload"):
            return {}
        try:
            data = json.loads(row["payload"])
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if k and v}
        except Exception:
            pass
        return {}

    def set_taboo(self, chat_id: int, topic: str, reason: str = "") -> None:
        """Add or update a sensitive taboo topic for the group."""
        clean_topic = topic.strip()[:32]
        clean_reason = (reason.strip() or i18n_t("taboo_default_reason"))[:200]
        if not clean_topic:
            return
        with self._lock:
            current = self.list_taboos(chat_id)
            current[clean_topic] = clean_reason
            self.put(
                "chat_taboo",
                str(chat_id),
                status="ok",
                payload=json.dumps(current, ensure_ascii=False),
            )

    def delete_taboo(self, chat_id: int, topic: str) -> bool:
        """Delete a group sensitive taboo topic, returning True on success."""
        clean_topic = topic.strip()
        if not clean_topic:
            return False
        with self._lock:
            current = self.list_taboos(chat_id)
            if clean_topic not in current:
                return False
            del current[clean_topic]
            self.put(
                "chat_taboo",
                str(chat_id),
                status="ok",
                payload=json.dumps(current, ensure_ascii=False) if current else "{}",
            )
            return True
