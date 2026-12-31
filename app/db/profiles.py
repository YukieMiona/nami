"""The members of a chat: the table `profiles` (name, counts, notes, affinity).

`touch` counts a message and keeps the former names. `federated` reads a note or an affinity from
another chat of the same member. The reads that go to a prompt leave out the notes that have a name of
a /forgetme member. The feeling log of a chat and the affinity reset marks are rows of `plans`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from typing import TYPE_CHECKING

from ..i18n import t as i18n_t
from ..i18n import template_variants
from ..names import names_in_text
from ..trace import trace
from .plans import Plans
from .tables import OPTOUT_ACTIVE, OPTOUT_KIND, Shared, TableGroup, not_opted_out

if TYPE_CHECKING:
    from .forgetme import Forgetme


def _former_names_patterns() -> list[re.Pattern[str]]:
    """Patterns for the alias prefix in every locale, plus the legacy form."""
    patterns = [re.compile(r"^[（(]曾用名[：:]([^）)]+)[）)]\s*(.*)$", re.S)]
    for tpl in template_variants("profile_former_names"):
        if "{names}" not in tpl:
            continue
        head, tail = tpl.split("{names}", 1)
        patterns.append(re.compile("^" + re.escape(head) + r"(.+?)" + re.escape(tail) + r"\s*(.*)$", re.S))
    return patterns


def match_former_names(note: str) -> re.Match[str] | None:
    for pattern in _former_names_patterns():
        m = pattern.match(note)
        if m:
            return m
    return None


def env_uid_aliases() -> dict[int, str]:
    """Parse optional 'uid:nickname' alias mappings from UID_ALIASES environment variable."""
    raw = os.environ.get("UID_ALIASES", "").strip()
    if not raw:
        return {}
    out: dict[int, str] = {}
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            with contextlib.suppress(ValueError):
                if v.strip():
                    out[int(k.strip())] = v.strip()
    return out


class Profiles(TableGroup):
    """The table `profiles`. `Store.profiles`."""

    def __init__(self, shared: Shared, plans: Plans, forgetme: Forgetme) -> None:
        super().__init__(shared)
        self._plans = plans
        self._forgetme = forgetme

    def touch(self, chat_id: int, user_id: int, name: str, username: str) -> int:
        """Bump the message counter, track nickname changes, and return the new total."""
        now = self._clock.now()
        clean_name = (name or "").strip()[:64]
        clean_uname = (username or "").strip()[:64]
        with self._lock:
            existing = self._conn.execute(
                "SELECT name, note FROM profiles WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()
            alias_note = None
            if existing:
                old_name = str(existing["name"] or "").strip()
                cur_note = str(existing["note"] or "").strip()
                # Retain historical aliases in public persona profile when members change display names.
                if (
                    old_name
                    and clean_name
                    and old_name != clean_name
                    and not old_name.startswith("用户")
                ):
                    former_list: list[str] = [old_name]
                    clean_remain_note = cur_note
                    m = match_former_names(cur_note)
                    if m:
                        prev_names = [n.strip() for n in re.split(r"[,，、]+", m.group(1)) if n.strip()]
                        for pn in prev_names:
                            if pn not in former_list and pn != clean_name:
                                former_list.append(pn)
                        clean_remain_note = m.group(2).strip()
                    prefix = i18n_t("profile_former_names", names=i18n_t("stats_list_sep").join(former_list[:3]))
                    alias_note = f"{prefix}{clean_remain_note}"[:200] if clean_remain_note else prefix

            self._conn.execute(
                "INSERT INTO profiles (chat_id, user_id, name, username, msg_count,"
                " first_seen, last_seen) VALUES (?, ?, ?, ?, 1, ?, ?)"
                " ON CONFLICT (chat_id, user_id) DO UPDATE SET"
                "   name = excluded.name,"
                "   username = excluded.username,"
                "   msg_count = profiles.msg_count + 1,"
                "   last_seen = excluded.last_seen",
                (chat_id, user_id, clean_name, clean_uname, now, now),
            )
            # An opted-out member gets no note at all, not even the alias line.
            if alias_note is not None and not self._forgetme.opted_out(user_id):
                self._conn.execute(
                    "UPDATE profiles SET note = ? WHERE chat_id = ? AND user_id = ?",
                    (alias_note, chat_id, user_id),
                )
            self._commit()
            row = self._conn.execute(
                "SELECT msg_count FROM profiles WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()
        return int(row["msg_count"]) if row else 1

    def get(self, chat_id: int, user_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM profiles WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def federated(self, chat_id: int, user_id: int) -> dict | None:
        """Cross-group persona federation (PersonaFlow): retrieve member profile, falling back to best public note
        and affinity from other groups if the current group profile is empty or member just joined.
        Hidden notes (hidden_note) are strictly confined to the local group to preserve privacy boundaries.
        """
        local_prof = self.get(chat_id, user_id)
        with self._lock:
            other_rows = self._conn.execute(
                "SELECT name, username, msg_count, note, affinity, first_seen"
                " FROM profiles WHERE user_id = ? AND chat_id != ?"
                " ORDER BY msg_count DESC",
                (user_id, chat_id),
            ).fetchall()

        if not other_rows:
            return local_prof

        best_other_note = ""
        best_affinity = 50
        earliest_seen = int(local_prof.get("first_seen") or 0) if local_prof else 0
        total_other_msgs = 0

        for r in other_rows:
            r_note = str(r["note"] or "").strip()
            if r_note and not best_other_note:
                best_other_note = r_note
            r_aff = int(r["affinity"]) if r["affinity"] is not None else 50
            if abs(r_aff - 50) > abs(best_affinity - 50):
                best_affinity = r_aff
            r_seen = int(r["first_seen"] or 0)
            if r_seen > 0 and (earliest_seen == 0 or r_seen < earliest_seen):
                earliest_seen = r_seen
            total_other_msgs += int(r["msg_count"] or 0)

        if not local_prof:
            top = other_rows[0]
            return {
                "chat_id": chat_id,
                "user_id": user_id,
                "name": str(top["name"] or ""),
                "username": str(top["username"] or ""),
                "msg_count": 0,
                "global_msg_count": total_other_msgs,
                "first_seen": earliest_seen,
                "last_seen": 0,
                "note": i18n_t("profile_cross_group_note", note=best_other_note) if best_other_note else "",
                "hidden_note": "",
                "affinity": best_affinity,
                "updated_at": 0,
            }

        merged = dict(local_prof)
        merged["global_msg_count"] = int(merged.get("msg_count") or 0) + total_other_msgs
        if not (merged.get("note") or "").strip() and best_other_note:
            merged["note"] = i18n_t("profile_cross_group_note", note=best_other_note)
        local_aff = int(merged.get("affinity") if merged.get("affinity") is not None else 50)
        if local_aff == 50 and best_affinity != 50 and not self._affinity_was_reset(chat_id, user_id):
            merged["affinity"] = best_affinity
        if earliest_seen > 0:
            merged["first_seen"] = earliest_seen
        return merged

    def find(self, chat_id: int, identifier: str | int) -> dict | None:
        """Query member profile in specified group by user ID or Telegram @username."""
        ident_str = str(identifier).strip()
        if not ident_str:
            return None
        with self._lock:
            if ident_str.isdigit() or (ident_str.startswith("-") and ident_str[1:].isdigit()):
                row = self._conn.execute(
                    "SELECT * FROM profiles WHERE chat_id = ? AND user_id = ?",
                    (int(chat_id), int(ident_str)),
                ).fetchone()
                if row:
                    return dict(row)
            clean_name = ident_str.lstrip("@").lower()
            if clean_name:
                row = self._conn.execute(
                    "SELECT * FROM profiles WHERE chat_id = ? AND lower(username) = ? LIMIT 1",
                    (int(chat_id), clean_name),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    _UID_MENTION_RE = re.compile(r"用户(\d{5,16})")

    def resolve_uid_mentions(self, chat_id: int, text: str) -> str:
        """Dynamically resolve 'User<uid>' placeholders in memories or text to real nicknames (profiles table first, then env mapping)."""
        if not text or "用户" not in text:
            return text
        matches = self._UID_MENTION_RE.findall(text)
        if not matches:
            return text
        env_map = env_uid_aliases()
        uids = {int(m) for m in matches}
        resolved: dict[int, str] = {}
        with self._lock:
            for uid in uids:
                row = self._conn.execute(
                    "SELECT name FROM profiles WHERE chat_id = ? AND user_id = ?",
                    (int(chat_id), uid),
                ).fetchone()
                db_name = str(row["name"]).strip() if row and row["name"] else ""
                if not db_name or db_name.startswith("用户"):
                    any_row = self._conn.execute(
                        "SELECT name FROM profiles WHERE user_id = ? AND name != '' AND name NOT LIKE '用户%' LIMIT 1",
                        (uid,),
                    ).fetchone()
                    if any_row and any_row["name"]:
                        db_name = str(any_row["name"]).strip()
                if db_name and not db_name.startswith("用户"):
                    resolved[uid] = db_name
                elif uid in env_map:
                    resolved[uid] = env_map[uid]
        if not resolved:
            return text

        def _repl(m: re.Match[str]) -> str:
            uid = int(m.group(1))
            return resolved.get(uid, m.group(0))

        return self._UID_MENTION_RE.sub(_repl, text)

    def active(self, chat_id: int, limit: int, *, other_chats: bool = True) -> list[dict]:
        """The members who write most, for the roster of the reply prompt. A /forgetme member stays in it.
        With `other_chats` False an empty impression stays empty: nothing comes from another chat."""
        return self._most_active(chat_id, limit, other_chats=other_chats)

    def ranked(self, chat_id: int, limit: int) -> list[dict]:
        """The members who write most, for a list that people read. A /forgetme member is not in it."""
        return self._most_active(chat_id, limit, rule=not_opted_out(column="user_id"))

    def impressions(self, chat_id: int, limit: int) -> list[dict]:
        """Her public impression of each member of this chat, for the owner: the members who write most first. A
        /forgetme member is not in it, and an impression that names one is left out. Neither takes a place of `limit`.
        The hidden note stays out."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, name, username, note FROM profiles"
                f" WHERE chat_id = ? AND note != ''{not_opted_out(column='user_id')} ORDER BY msg_count DESC, user_id",
                (chat_id,),
            ).fetchall()
        forgotten = self._forgetme.names()
        shown = [dict(row) for row in rows if str(row["note"]).strip() and not (forgotten and names_in_text(str(row["note"]), forgotten))]
        return shown[:limit]

    def _most_active(self, chat_id: int, limit: int, *, rule: str = "", other_chats: bool = True) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, name, username, msg_count, note, hidden_note, affinity FROM profiles"
                f" WHERE chat_id = ?{rule} ORDER BY msg_count DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        env_map = env_uid_aliases()
        result = [dict(r) for r in rows]
        for item in result:
            uid = int(item.get("user_id") or 0)
            raw_name = str(item.get("name") or "").strip()
            if (not raw_name or raw_name == f"用户{uid}") and uid in env_map:
                item["name"] = env_map[uid]
            # Cross-group identity federation: backfill profile when user has default affinity in target chat.
            if other_chats and uid and (not (item.get("note") or "").strip() or item.get("affinity") == 50):
                fed = self.federated(chat_id, uid)
                if fed:
                    if not (item.get("note") or "").strip() and fed.get("note"):
                        item["note"] = fed["note"]
                    if item.get("affinity") == 50 and fed.get("affinity") != 50:
                        item["affinity"] = fed["affinity"]
        # The roster goes to the reply prompt: a note about a member that names a /forgetme
        # member is not shown; the member stays in the roster.
        forgotten = self._forgetme.names()
        cleared = 0
        for item in result if forgotten else ():
            for key in ("note", "hidden_note"):
                if names_in_text(str(item.get(key) or ""), forgotten):
                    item[key] = ""
                    cleared += 1
        if cleared:
            trace("prompt", "Texts left out for a /forgetme name", read="active_profiles", chat=chat_id, count=cleared)
        return result

    def active_messages_window(

        self, chat_id: int, since_ts: int = 0, limit: int = 10
    ) -> list[dict]:
        """Aggregate member activity leaderboard (weekly/monthly/all-time) since given timestamp.

        A member who used /forgetme is not in it, and the next member takes the place.
        """
        if since_ts <= 0:
            return self.ranked(chat_id, limit)
        rule = not_opted_out(column="user_id")
        hour_cutoff = (since_ts // 3600) * 3600
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, name, SUM(msg_count) AS msg_count"
                " FROM message_stats_hourly"
                f" WHERE chat_id = ? AND hour_ts >= ?{rule}"
                " GROUP BY user_id"
                " ORDER BY msg_count DESC LIMIT ?",
                (chat_id, hour_cutoff, max(1, min(limit, 50))),
            ).fetchall()
            if not rows:
                rows = self._conn.execute(
                    "SELECT user_id, name, COUNT(*) AS msg_count"
                    " FROM messages"
                    f" WHERE chat_id = ? AND ts >= ?{rule}"
                    " GROUP BY user_id"
                    " ORDER BY msg_count DESC LIMIT ?",
                    (chat_id, since_ts, max(1, min(limit, 50))),
                ).fetchall()
        return [dict(r) for r in rows]

    def user_primary_chat(self, user_id: int) -> tuple[int, int]:
        """Query the group with the highest message count for a given member across all communities (chat_id < 0)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, msg_count FROM profiles"
                " WHERE user_id = ? AND chat_id < 0"
                " ORDER BY msg_count DESC LIMIT 1",
                (int(user_id),),
            ).fetchone()
            p_cid = int(row["chat_id"]) if row else 0
            p_cnt = int(row["msg_count"]) if row else 0

            m_row = self._conn.execute(
                "SELECT chat_id, COUNT(*) AS cnt FROM messages"
                " WHERE user_id = ? AND chat_id < 0"
                " GROUP BY chat_id ORDER BY cnt DESC LIMIT 1",
                (int(user_id),),
            ).fetchone()
            m_cid = int(m_row["chat_id"]) if m_row else 0
            m_cnt = int(m_row["cnt"]) if m_row else 0

            if m_cnt > p_cnt:
                return m_cid, m_cnt
            return p_cid, p_cnt

    def set_note(
        self,
        chat_id: int,
        user_id: int,
        note: str,
        hidden_note: str | None = None,
    ) -> None:
        now = self._clock.now()
        with self._lock:
            if hidden_note is not None:
                self._conn.execute(
                    "UPDATE profiles SET note = ?, hidden_note = ?, updated_at = ?"
                    " WHERE chat_id = ? AND user_id = ?",
                    (note[:400], hidden_note[:400], now, chat_id, user_id),
                )
            else:
                self._conn.execute(
                    "UPDATE profiles SET note = ?, updated_at = ?"
                    " WHERE chat_id = ? AND user_id = ?",
                    (note[:400], now, chat_id, user_id),
                )
            self._commit()

    def bump_affinity(self, chat_id: int, user_id: int, delta: int) -> int:
        """Adjust member affinity score (0~100), returning the updated affinity value."""
        if not user_id:
            return 50
        now = self._clock.now()
        with self._lock:
            row = self._conn.execute(
                "SELECT affinity FROM profiles WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()
            if not row:
                new_val = max(0, min(100, 50 + int(delta)))
                self._conn.execute(
                    "INSERT INTO profiles (chat_id, user_id, affinity, first_seen, last_seen, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (chat_id, user_id, new_val, now, now, now),
                )
            else:
                cur = int(row["affinity"]) if row["affinity"] is not None else 50
                new_val = max(0, min(100, cur + int(delta)))
                self._conn.execute(
                    "UPDATE profiles SET affinity = ?, updated_at = ? WHERE chat_id = ? AND user_id = ?",
                    (new_val, now, chat_id, user_id),
                )
            self._commit()
            return new_val

    # Recent feelings per chat, for the owner's /panel page. A
    # short ring in plans: it is a view for the owner, not memory, so it
    # needs no table and nothing reads it back into prompts.
    _FELT_LOG_KIND = "felt_log"

    FELT_LOG_KEEP = 20

    AFFINITY_NEUTRAL = 50

    def record_felt(
        self, chat_id: int, user_id: int, felt: str, delta: int, affinity: int
    ) -> None:
        """Append one feeling event to the chat's log, keeping the newest few."""
        events = self.recent_felt(chat_id, limit=self.FELT_LOG_KEEP)
        events.insert(0, {
            "user_id": int(user_id), "felt": str(felt), "delta": int(delta),
            "affinity": int(affinity), "ts": self._clock.now(),
        })
        self._plans.put(
            self._FELT_LOG_KIND, str(int(chat_id)), status="active",
            payload=json.dumps(events[: self.FELT_LOG_KEEP]),
        )

    def recent_felt(self, chat_id: int, limit: int = 8) -> list[dict]:
        """Newest-first feeling events for the chat; [] when none or unreadable."""
        row = self._plans.get(self._FELT_LOG_KIND, str(int(chat_id)))
        try:
            events = json.loads((row or {}).get("payload") or "[]")
        except ValueError:
            return []
        if not isinstance(events, list):
            return []
        return [e for e in events if isinstance(e, dict)][: max(0, int(limit))]

    def cool_members(self, chat_id: int, limit: int = 6) -> list[dict]:
        """Members she currently feels cool toward, coolest first.

        Uses the affinity the reply prompt sees: a local 50 goes through
        federated(), so ties and owner resets resolve the same way. Members who used /forgetme are left out
        before the limit, so they can't take up the slots.
        """
        with self._lock:
            local = self._conn.execute(
                "SELECT user_id, name, username, affinity FROM profiles p"
                " WHERE chat_id = ?"
                " AND NOT EXISTS (SELECT 1 FROM plans WHERE kind = ?"
                " AND key = CAST(p.user_id AS TEXT) AND status = ?)",
                (int(chat_id), OPTOUT_KIND, OPTOUT_ACTIVE),
            ).fetchall()
        cool: list[dict] = []
        for r in local:
            row = dict(r)
            aff = int(row["affinity"]) if row["affinity"] is not None else self.AFFINITY_NEUTRAL
            if aff == self.AFFINITY_NEUTRAL:
                # Same selection as the reply prompt, so the two never disagree.
                fed = self.federated(chat_id, int(row["user_id"])) or {}
                aff = int(fed.get("affinity", aff))
            if aff < self.AFFINITY_NEUTRAL:
                row["affinity"] = aff
                cool.append(row)
        cool.sort(key=lambda m: (m["affinity"], m["user_id"]))
        return cool[: max(1, int(limit))]

    _AFFINITY_RESET_KIND = "affinity_reset"

    def reset_affinity(self, chat_id: int, user_id: int) -> int:
        """Put one member back to neutral, as the owner's undo; returns the old value."""
        with self._lock:
            row = self._conn.execute(
                "SELECT affinity FROM profiles WHERE chat_id = ? AND user_id = ?",
                (int(chat_id), int(user_id)),
            ).fetchone()
            if not row:
                return self.AFFINITY_NEUTRAL
            old = int(row["affinity"]) if row["affinity"] is not None else self.AFFINITY_NEUTRAL
            self._conn.execute(
                "UPDATE profiles SET affinity = ?, updated_at = ? WHERE chat_id = ? AND user_id = ?",
                (self.AFFINITY_NEUTRAL, self._clock.now(), int(chat_id), int(user_id)),
            )
            self._commit()
        # Mark the reset so federated() doesn't read this 50 as
        # "never set" and borrow a cooler affinity from another chat.
        self._plans.put(self._AFFINITY_RESET_KIND, f"{int(chat_id)}:{int(user_id)}", status="active")
        return old

    def _affinity_was_reset(self, chat_id: int, user_id: int) -> bool:
        row = self._plans.get(self._AFFINITY_RESET_KIND, f"{int(chat_id)}:{int(user_id)}")
        return bool(row) and row.get("status") == "active"
