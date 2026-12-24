"""Subprocess offline security guard bootstrap module (Guard Bootstrap).

Automatically imports and installs application-level offline security guards in child processes:
- Blocks outbound TCP/UDP, DNS queries, and unauthorized loopback connections;
- Intercepts direct reads and writes to production bot.db and real .env files;
- Permits Windows stdlib asyncio IPC self-pipe channels;
- Enforces fail-closed termination on bootstrap or installation exceptions.
"""

from __future__ import annotations

import os
import sys

_this_dir = os.path.dirname(os.path.abspath(__file__))
_bot_dir = os.path.dirname(_this_dir)

if _bot_dir not in sys.path:
    sys.path.insert(0, _bot_dir)
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)


def install() -> None:
    try:
        try:
            from tests import offline_guard
        except ImportError:
            import offline_guard
    except BaseException as exc:
        sys.stderr.write(f"OFFLINE_GUARD_BOOTSTRAP_FAILURE: Cannot import offline_guard: {exc}\n")
        sys.stderr.flush()
        os._exit(1)

    try:
        offline_guard.install_guard()
    except BaseException as exc:
        sys.stderr.write(f"OFFLINE_GUARD_INSTALL_FAILURE: Cannot install offline_guard: {exc}\n")
        sys.stderr.flush()
        os._exit(1)


install()
