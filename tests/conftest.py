import os
import sys

import pytest

# Legacy test suites carry sys.exit and top-level side effects, driven via tests/test_suites.py subprocesses
collect_ignore_glob = ["suites/*"]

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

if "BOT_ROOT" not in os.environ:
    os.environ["BOT_ROOT"] = BOT_DIR

# Automatically activate application-level offline security guard (fail-closed)
try:
    from tests import offline_guard
    offline_guard.install_guard()
except BaseException as exc:
    sys.stderr.write(f"OFFLINE_GUARD_INSTALL_FAILURE: {exc}\n")
    sys.stderr.flush()
    raise


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--allow-empty",
        action="store_true",
        default=False,
        help="Allow exit code 0 when filter matches zero tests (default pytest exits with code 5)",
    )
    parser.addoption(
        "--allow-skips",
        action="store_true",
        default=False,
        help="Allow non-critical suites to report real SKIP on missing dependencies (default strict fails on skips)",
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Shared evaluation: if --allow-empty is set and no tests were selected, permit exit code 0
    if session.config.getoption("--allow-empty", False) and exitstatus == 5:
        session.exitstatus = 0


@pytest.fixture
def bot_root() -> str:
    return BOT_DIR
