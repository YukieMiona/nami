"""The members who used /forgetme: the opt-out record, their names, and the filters of the prompt reads.

The opt-out record is a row of the table `plans` (`OPTOUT_KIND`). `not_opted_out()` in
app/db/tables.py is the SQL condition that each prompt read uses. This group adds the name filter:
a text by another member that has a name of a /forgetme member also stays out of a prompt.
`set` and `purge_stash` are the /forgetme and /rememberme writes. They delete the rows of the member in
the other groups through `delete_of_members`, a function that the Store gives.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

from ..names import name_forms, names_in_text, whole_name
from ..trace import trace
from .plans import Plans
from .profiles import env_uid_aliases, match_former_names
from .tables import OPTOUT_ACTIVE, OPTOUT_KIND, OPTOUT_OFF, Shared, TableGroup


class Forgetme(TableGroup):
    """The /forgetme records in `plans`, and the names of those members. `Store.forgetme`."""

    def __init__(
        self, shared: Shared, plans: Plans, delete_of_members: Callable[[str, tuple[Any, ...]], int],
        hide_of_member: Callable[[int], int],
    ) -> None:
        super().__init__(shared)
        self._plans = plans
        # `Store._delete_of_members`: it deletes the memories, the feeling events and the notes of the
        # members whose user ID matches. The caller holds `Store.transaction()`.
        self._delete_of_members = delete_of_members
        # `Store._hide_of_member`: it takes the texts of a member out of the rows of other members, at the /forgetme.
        self._hide_of_member = hide_of_member
        # (opt-out records, time read, names, all names) of names().
        self._forgotten_cache: tuple[tuple, float, frozenset[str], frozenset[str]] | None = None
        # How many times a member used /forgetme or /rememberme since the start. A caller that waits between its choice
        # of texts and their send compares it: another value means that the choice is old.
        self.changes = 0

    def opted_out(self, user_id: int) -> bool:
        """Whether this user asked the bot to stop keeping notes about them.

        The flag is global, not per chat: profile notes are federated across
        chats, so a per-chat flag would let another chat copy the note back.
        """
        row = self._plans.get(OPTOUT_KIND, str(int(user_id)))
        return bool(row) and row.get("status") == OPTOUT_ACTIVE

    # How long names() keeps its result before it reads the names again.
    FORGOTTEN_NAMES_SECONDS = 300.0

    def _member_names(self, uids: Sequence[int], *, others: bool = False) -> set[str]:
        """The names of these members that the store has now. The caller holds the lock.

        The display names and usernames in `profiles`, the former names in the profile notes,
        the display names on their messages, the alias from UID_ALIASES, and `用户<uid>`.
        With `others`: the same names (without `用户<uid>`) of each member who is not in `uids`.
        """
        if not uids and not others:
            return set()
        marks = ",".join("?" * len(uids))
        where = (f"user_id NOT IN ({marks})" if uids else "1") if others else f"user_id IN ({marks})"
        names: set[str] = set()
        for row in self._conn.execute(
            f"SELECT name, username, note FROM profiles WHERE {where}", tuple(uids)
        ).fetchall():
            names |= {str(row["name"] or ""), str(row["username"] or "").strip().lstrip("@")}
            former = match_former_names(str(row["note"] or "").strip())
            if former:
                names |= {n.strip() for n in re.split(r"[,，、]+", former.group(1))}
        for row in self._conn.execute(
            f"SELECT DISTINCT name FROM messages WHERE {where}", tuple(uids)
        ).fetchall():
            names.add(str(row["name"] or ""))
        aliases = env_uid_aliases()
        if others:
            mine = set(uids)
            names |= {alias for uid, alias in aliases.items() if uid not in mine}
            return {" ".join(n.split()) for n in names} - {""}
        names |= {aliases.get(uid, "") for uid in uids}
        names |= {f"用户{uid}" for uid in uids}
        return {" ".join(n.split()) for n in names} - {""}

    def names(self, *, shared: bool = False) -> frozenset[str]:
        """Each name that the bot knows for the members who used /forgetme, for the name filter.

        The names that the opt-out record kept at the time of /forgetme, and the names of
        `_member_names` now. A name that is also a name (or a part of a Latin name) of a member
        who did not use /forgetme is not in the result: when another member is "Mio", "Mio Tanaka"
        gives "Tanaka", and "Mio Tanaka" as a whole name only (names.whole_name). A maintenance
        read for a filter: it must never go to a prompt or to a user. The result is kept for
        FORGOTTEN_NAMES_SECONDS, or until an opt-out changes or such a member writes with a new name.

        With `shared`: each name, also the names that an active member has, without parts or marks.
        For a filter that only hides a text (her diary), not for a match that erases data.
        """
        with self._lock:
            plans = self._conn.execute(
                "SELECT key, payload, updated_at FROM plans WHERE kind = ? AND status = ?",
                (OPTOUT_KIND, OPTOUT_ACTIVE),
            ).fetchall()
            if not plans:
                return frozenset()
            sig = tuple(sorted((str(r["key"]), int(r["updated_at"] or 0)) for r in plans))
            cached = self._forgotten_cache
            if cached and cached[0] == sig and time.monotonic() - cached[1] < self.FORGOTTEN_NAMES_SECONDS:
                return cached[3] if shared else cached[2]
            names: set[str] = set()
            uids: list[int] = []
            for row in plans:
                with contextlib.suppress(ValueError):
                    uids.append(int(row["key"]))
                try:
                    kept = json.loads(row["payload"] or "[]")
                except ValueError:
                    kept = []
                if isinstance(kept, list):
                    names |= {" ".join(str(n).split()) for n in kept if isinstance(n, str)}
            names |= self._member_names(uids)
            # A name (or a part of a Latin name) that is also a name of a member who did not use
            # /forgetme is ambiguous: a text with it can be about that member, so it is not used.
            # A Latin name with an ambiguous part gives only its other parts.
            taken = {form for other in self._member_names(uids, others=True) for form in name_forms(other)}
            clear: set[str] = set()
            for name in names:
                forms = name_forms(name)
                if not any(form in taken for form in forms):
                    clear.add(name)
                elif forms and forms[0] not in taken:
                    # The whole name is not shared: it is kept, but only as the whole name.
                    clear.add(whole_name(name))
                    clear |= {part for part in forms[1:] if part not in taken}
            result = frozenset(clear - {""})
            full = frozenset(names - {""})
            self._forgotten_cache = (sig, time.monotonic(), result, full)
            return full if shared else result

    def name_written(self, user_id: int, name: str) -> None:
        """A chat line with this sender name was stored. A new name of a member who used /forgetme ends the kept result
        of `names`, so each filter knows it at once."""
        kept = self._forgotten_cache
        if kept and " ".join(name.split()) not in kept[3] and self.opted_out(user_id):
            self._forgotten_cache = None

    def names_member(self, text: str, *, read: str = "", chat_id: int = 0) -> bool:
        """True when `text` has a name of a member who used /forgetme (names.names_in_text).

        With `read` (the name of the caller's read), a match writes a debug line.
        """
        found = bool(text) and names_in_text(text, self.names())
        if found and read:
            trace("prompt", "Texts left out for a /forgetme name", read=read, chat=chat_id, count=1)
        return found

    def drop_rows(self, rows: list, field: str, *, read: str, chat_id: int = 0) -> list:
        """The rows whose `field` has no name of a /forgetme member, with a debug line for a drop."""
        names = self.names()
        if not names:
            return rows
        kept = [row for row in rows if not names_in_text(str(row[field] or ""), names)]
        if len(kept) != len(rows):
            trace("prompt", "Texts left out for a /forgetme name", read=read, chat=chat_id, count=len(rows) - len(kept))
        return kept

    def drop_lines(self, rows: list[dict], *, read: str, chat_id: int = 0) -> list[dict]:
        """The chat lines without the lines of, about or to a /forgetme member.

        The one rule of each prompt path that reads chat lines. A line is dropped when its sender
        (`user_id`) is such a member, when its `text` has a name of such a member (the matcher of
        drop_rows), or when it answers a message of such a member. The sender of the
        answered message is `reply_to_user_id` (each read with `_LINE_COLUMNS` has it); only when that
        sender is not known (0 or no such key) does `reply_to_name` decide, with the same name matcher.
        A row without `text` raises KeyError: a privacy filter must not pass a row that it cannot read.
        One debug line gives the count of dropped lines.
        """
        # No return for an empty name set: a member whose names are all shared still has replies to drop.
        names = self.names()
        hidden: dict[int, bool] = {}

        def opted_out(user_id: int) -> bool:
            if user_id and user_id not in hidden:
                hidden[user_id] = self.opted_out(user_id)
            return bool(user_id) and hidden[user_id]

        def answers_forgotten(row: dict) -> bool:
            sender = int(row.get("reply_to_user_id") or 0)
            if sender:
                return opted_out(sender)
            return names_in_text(str(row.get("reply_to_name") or ""), names)

        kept = [
            row
            for row in rows
            if not opted_out(int(row.get("user_id") or 0))
            and not names_in_text(str(row["text"] or ""), names)
            and not answers_forgotten(row)
        ]
        if len(kept) != len(rows):
            trace("prompt", "Texts left out for a /forgetme name", read=read, chat=chat_id, count=len(rows) - len(kept))
        return kept

    # How many times first_without reads 4 times more rows before it stops.
    FORGOTTEN_READ_ROUNDS = 3

    def first_without(
        self, fetch: Callable[[int], list], limit: int, field: str, *, read: str, chat_id: int = 0
    ) -> list:
        """The first `limit` rows of `fetch(n)` (the first n rows, in order) that pass drop_rows.

        A dropped row does not take a slot: when rows are dropped, the read is done again with 4 times
        more rows, at most FORGOTTEN_READ_ROUNDS times (64 times `limit` rows with the default).
        One debug line gives the rows that the last round dropped.
        """
        names = self.names()
        n = max(1, int(limit))
        rows = fetch(n)
        if not names:
            return rows[:limit]
        for round_no in range(self.FORGOTTEN_READ_ROUNDS + 1):
            kept = [row for row in rows if not names_in_text(str(row[field] or ""), names)]
            if len(kept) >= limit or len(rows) < n or round_no == self.FORGOTTEN_READ_ROUNDS:
                break
            n *= 4
            rows = fetch(n)
        if len(kept) != len(rows):
            trace("prompt", "Texts left out for a /forgetme name", read=read, chat=chat_id, count=len(rows) - len(kept))
        return kept[:limit]

    _OPTOUT_STASH_KIND = "profile_optout_stash"

    # How long /rememberme can still bring back the notes /forgetme removed.
    OPTOUT_UNDO_SECONDS = 600

    def set(self, user_id: int, opted_out: bool, *, now: float | None = None) -> int:
        """Set or clear the opt-out.

        Opting out removes the user's notes in every chat at once and returns
        how many profile rows were cleared. The removed notes are kept aside
        for OPTOUT_UNDO_SECONDS so an immediate /rememberme can put them back;
        after that purge_stash() deletes them for good.

        Opting back in restores the set-aside notes if still within the
        window and returns how many rows were restored.
        """
        uid = int(user_id)
        ts = self._clock.now(now)
        count = 0
        with self._transaction():
            prior = self._plans.get(OPTOUT_KIND, str(uid))
            if (
                not opted_out
                and prior
                and prior.get("status") == OPTOUT_ACTIVE
                and ts - int(prior.get("updated_at") or 0) > self.OPTOUT_UNDO_SECONDS
            ):
                # The undo window has passed but the purge has not run yet:
                # finish the deletion now, or flipping the plan to 'off' would
                # bring these memories back for good.
                self._delete_of_members("= ?", (uid,))
            # The record keeps the names of the member at the time of /forgetme (before the
            # notes with the former names are cleared), so that texts by other members that
            # name the member stay out of prompts. /rememberme clears the names.
            kept_names: list[str] = []
            if opted_out:
                with self._lock:
                    known = self._member_names([uid])
                self._hide_of_member(uid)
                if prior and prior.get("status") == OPTOUT_ACTIVE:
                    # A second /forgetme: the notes are already clear, so the names kept before stay.
                    with contextlib.suppress(ValueError, TypeError):
                        known |= {str(n) for n in json.loads(prior.get("payload") or "[]") if isinstance(n, str)}
                kept_names = sorted(known)
            self._plans.put(
                OPTOUT_KIND,
                str(uid),
                status=OPTOUT_ACTIVE if opted_out else OPTOUT_OFF,
                payload=json.dumps(kept_names, ensure_ascii=False) if opted_out else "",
                source="user",
                now=ts,
            )
            self._forgotten_cache = None
            with self._lock:
                if not opted_out:
                    self._conn.execute(
                        "UPDATE plans SET payload = '' WHERE kind = ? AND key = ?", (OPTOUT_KIND, str(uid))
                    )
                if opted_out:
                    rows = self._conn.execute(
                        "SELECT chat_id, note, hidden_note FROM profiles"
                        " WHERE user_id = ? AND (note != '' OR hidden_note != '')",
                        (uid,),
                    ).fetchall()
                    stash = [[int(r[0]), r[1] or "", r[2] or ""] for r in rows]
                    self._conn.execute(
                        "DELETE FROM plans WHERE kind = ? AND key = ?",
                        (self._OPTOUT_STASH_KIND, str(uid)),
                    )
                    if stash:
                        self._conn.execute(
                            "INSERT INTO plans (kind, key, status, payload, created_at, updated_at)"
                            " VALUES (?, ?, 'active', ?, ?, ?)",
                            (self._OPTOUT_STASH_KIND, str(uid), json.dumps(stash, ensure_ascii=False), ts, ts),
                        )
                    cur = self._conn.execute(
                        "UPDATE profiles SET note = '', hidden_note = '', updated_at = ?"
                        " WHERE user_id = ? AND (note != '' OR hidden_note != '')",
                        (ts, uid),
                    )
                    count = int(cur.rowcount or 0)
                else:
                    row = self._conn.execute(
                        "SELECT payload, created_at FROM plans WHERE kind = ? AND key = ?",
                        (self._OPTOUT_STASH_KIND, str(uid)),
                    ).fetchone()
                    self._conn.execute(
                        "DELETE FROM plans WHERE kind = ? AND key = ?",
                        (self._OPTOUT_STASH_KIND, str(uid)),
                    )
                    if row and ts - int(row[1] or 0) <= self.OPTOUT_UNDO_SECONDS:
                        try:
                            stash = json.loads(row[0] or "[]")
                        except ValueError:
                            stash = []
                        for chat_id, note, hidden_note in stash:
                            cur = self._conn.execute(
                                "UPDATE profiles SET note = ?, hidden_note = ?, updated_at = ?"
                                " WHERE chat_id = ? AND user_id = ? AND note = '' AND hidden_note = ''",
                                (note, hidden_note, ts, int(chat_id), uid),
                            )
                            count += int(cur.rowcount or 0)
            # A waiting vector writer must see this change as soon as it gets the store lock.
            self.changes += 1
        return count

    def move_stash(self, old: int, new: int) -> None:
        """Give the set-aside notes of the group `old` its new ID (`Store.move_group`, which holds the transaction)."""
        for key, payload in self._conn.execute(
            "SELECT key, payload FROM plans WHERE kind = ?", (self._OPTOUT_STASH_KIND,)
        ).fetchall():
            try:
                stash = json.loads(payload or "[]")
            except ValueError:
                continue  # /rememberme cannot read it either (`set`)
            moved = [[new if int(chat_id) == old else chat_id, *notes] for chat_id, *notes in stash]
            if moved != stash:
                self._conn.execute(
                    "UPDATE plans SET payload = ? WHERE kind = ? AND key = ?",
                    (json.dumps(moved, ensure_ascii=False), self._OPTOUT_STASH_KIND, key),
                )

    def purge_stash(self, *, now: float | None = None) -> int:
        """Finish /forgetme once the undo window has passed.

        Deletes the set-aside notes, and the memories sourced from members
        whose opt-out is older than the window. Until then those memories are
        only hidden from recall, so /rememberme brings them back. Returns how
        many stash rows and memories were deleted.
        """
        cutoff = self._clock.now(now) - self.OPTOUT_UNDO_SECONDS
        with self._transaction():
            cur = self._conn.execute(
                "DELETE FROM plans WHERE kind = ? AND created_at < ?",
                (self._OPTOUT_STASH_KIND, cutoff),
            )
            stashes = int(cur.rowcount or 0)
            ended = (
                "IN (SELECT CAST(key AS INTEGER) FROM plans WHERE kind = ? AND status = ? AND updated_at < ?)",
                (OPTOUT_KIND, OPTOUT_ACTIVE, cutoff),
            )
            deleted = self._delete_of_members(*ended)
        return stashes + deleted
