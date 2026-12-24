"""The base of a table group of the Store, and the /forgetme condition that each group shares.

The Store (app/db/store.py) owns the connection, the lock, the transaction and the clock. A table
group has the SQL of its own tables and runs it on those. `Store` makes one object of each group:
`store.thoughts`, `store.activities`, and the others. This module imports nothing of the app.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, NamedTuple

from .clock import Clock

OPTOUT_KIND = "profile_optout"
# The status of the opt-out record of a member (a `plans` row of the kind OPTOUT_KIND). ACTIVE: the member
# used /forgetme. OFF: the member used /rememberme after it. A member with no row never used /forgetme.
# Each read and each write of the status uses these names: a second spelling in one SQL string
# shows the data of a member who used /forgetme.
OPTOUT_ACTIVE = "active"
OPTOUT_OFF = "off"
# The user IDs of the members who used /forgetme, as a SQL subquery with no parameter.
OPTED_OUT_IDS = f"(SELECT CAST(key AS INTEGER) FROM plans WHERE kind = '{OPTOUT_KIND}' AND status = '{OPTOUT_ACTIVE}')"


def not_opted_out(alias: str = "", column: str = "source_user_id") -> str:
    """SQL condition that hides memories sourced from members who used /forgetme.

    With column="user_id" it hides the messages those members sent.
    """
    return f" AND {alias}{column} NOT IN {OPTED_OUT_IDS}"


class Shared(NamedTuple):
    """What the Store gives to each table group."""

    # The connection of the Store (app/db/profiler.py wraps sqlite3.Connection).
    conn: Any
    # The lock of the Store. It is re-entrant: a group method can call a method of another group.
    lock: AbstractContextManager[Any]
    # `Store._commit`: it commits, or waits for the end of an open `Store.transaction()`.
    commit: Callable[[], None]
    clock: Clock
    # `Store.transaction`: a scope that commits once at its end, for a write of several statements.
    transaction: Callable[[], AbstractContextManager[None]]


class TableGroup:
    """The SQL of one group of tables, on the connection, the lock and the clock of the Store.

    The /forgetme test (`test_s565_each_store_method_hides_an_opted_out_member`) runs each public
    method of each TableGroup that the Store has. A read that can reach a prompt or a user must
    hide the members who used /forgetme (`not_opted_out()`, AGENTS.md rule 1).
    """

    def __init__(self, shared: Shared) -> None:
        self._conn = shared.conn
        self._lock = shared.lock
        self._commit = shared.commit
        self._clock = shared.clock
        self._transaction = shared.transaction
