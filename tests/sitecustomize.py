"""Python standard startup auto-load module (sitecustomize).

When the tests directory is in PYTHONPATH, executed automatically by Python site.py
to ensure any spawned child process inherits offline security guards without manual installation.
If the guard module is missing or fails to load, enforces fail-closed exit.
"""

from __future__ import annotations

import os
import sys

try:
    try:
        import tests.guard_bootstrap  # noqa: F401
    except ImportError:
        import guard_bootstrap  # noqa: F401
except BaseException as exc:
    sys.stderr.write(f"OFFLINE_GUARD_BOOTSTRAP_FAILURE: sitecustomize failed to load offline guard: {exc}\n")
    sys.stderr.flush()
    os._exit(1)
