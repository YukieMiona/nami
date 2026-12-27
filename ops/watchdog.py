"""Host self-healing and watchdog inspection module.

Monitors container health status and heartbeat file timestamps to execute automated
container restarts upon failure, and dispatches throttled alert and recovery notifications
to administrators via Telegram. Simultaneously verifies backup freshness and alerts on stale snapshots.

A restart is only for a container that runs and is past its start, or whose last start failed: docker does not try that
start again. A container that is stopped, paused or already restarted by docker, and a docker that gives no answer, only
cause an alert.

Exit codes:
0 - Healthy (container healthy and backups fresh, or alert within quiet window), or a container that just started
1 - Parameter error or unhandled exception
2 - Container error with alert/restart action executed
3 - Container error with no restart: cooldown, frequency limit, or a restart cannot help
4 - Container healthy but backup is stale and alert was triggered
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

try:  # Non-POSIX platforms (e.g. Windows during local tests) lack fcntl; fallback without lock.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback only
    fcntl = None  # type: ignore[assignment]

HEARTBEAT_STALE_SECONDS = 180.0
# A start has no heartbeat yet. The health check of the image tells "unhealthy" 120 s after the start (Docker 29), so its
# answer cannot end the wait. 180 s is also the limit for the age of a heartbeat, here and in the health check.
BOOT_SECONDS = 180.0
RESTART_COOLDOWN_SECONDS = 600.0
RESTART_MAX_PER_HOUR = 3
ALERT_REPEAT_SECONDS = 3600.0
NEW_OUTAGE_ALERT_SECONDS = 600.0
LOG_MAX_BYTES = 1_000_000
DOCKER_TIMEOUT_SECONDS = 30.0
RESTART_TIMEOUT_SECONDS = 60.0
DEFAULT_CONTAINER = "nami"
DEFAULT_HEARTBEAT = "/opt/nami/data/heartbeat"
DEFAULT_ENV_FILE = "/opt/nami/.env"
DEFAULT_STATE = "/opt/nami/run/watchdog_state.json"
DEFAULT_LOG = "/var/log/nami_watchdog.log"
DEFAULT_LOCK = "/opt/nami/run/watchdog.lock"
BACKUP_DIR = "/opt/nami/backups"
BACKUP_NAME_RE = re.compile(r"^bot-(\d{8})-(\d{4})\.db$")
BACKUP_MAX_AGE_HOURS = 30.0
BACKUP_ALERT_REPEAT_SECONDS = 3600.0
ALERT_RETRY_INTERVAL_SECONDS = 60.0


@dataclass
class WatchState:
    """Persistent watchdog state."""

    restarts: list[float] = field(default_factory=list)
    last_alert_at: float = 0.0
    last_ok: bool = True
    bad_since: float = 0.0
    last_backup_alert_at: float = 0.0
    last_alert_attempt_at: float = 0.0
    last_backup_alert_attempt_at: float = 0.0
    # Keep the end of the outage fixed while the recovery notice awaits delivery.
    recovered_at: float = 0.0
    last_recovery_attempt_at: float = 0.0
    restart_failed: bool = False  # Docker refused the last restart by the watchdog, or gave no answer.

    def downtime(self, now: float) -> float | None:
        return max(0.0, (self.recovered_at or now) - self.bad_since) if self.bad_since else None


@dataclass(frozen=True)
class ContainerState:
    """What docker tells about the container. The defaults are those of a docker that gives no answer."""

    status: str = "unknown"  # running, restarting, paused, exited, created, removing, dead
    health: str = "unknown"  # healthy, unhealthy, starting; none: the container has no health check
    started_at: float | None = None
    restarts: int = 0  # Restarts by the restart policy of docker since the last start by hand.
    # Docker could not start it and does not try again. This is no decision of the operator: a container that ran and was
    # stopped has no error, because each start that works deletes the text (Docker 29).
    start_failed: bool = False

    @property
    def label(self) -> str:
        if self.start_failed:
            return f"{self.status}, the last start failed"
        return self.health if self.status == "running" else self.status

    def why_no_restart(self, *, young: bool) -> str:
        if self.status == "unknown":
            return "no restart: docker gives no state of the container"
        if self.status == "restarting" or (self.status == "running" and young and self.restarts):
            return "no restart: docker already restarts it after each exit, see docker logs"
        if self.status != "running" and not self.start_failed:
            return f"no restart: the container is {self.status}. Start it by hand when you want it to run"
        return ""


@dataclass
class ManifestValidationResult:
    """Backup manifest validation result."""

    present: bool
    valid: bool
    reason: str
    latest_filename: str | None = None
    created_at: float | None = None
    size_bytes: int | None = None
    integrity_ok: bool = True


@dataclass
class BackupCheckDetails:
    """Full backup validation and freshness details."""

    valid: bool
    stale: bool
    reason: str
    latest_file: str | None = None
    age_seconds: float | None = None
    size_bytes: int = 0
    integrity_ok: bool = False
    stage_timings: dict[str, float] = field(default_factory=dict)


@dataclass
class Decision:
    """Watchdog inspection decision result."""

    healthy: bool
    stale: bool
    should_alert: bool
    should_restart: bool
    recovered: bool
    suppressed: bool
    reason: str
    restart_reason: str = ""
    booting: bool = False


def parse_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse .env configuration file and return key-value mapping."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return {}

    env: dict[str, str] = {}
    key_regex = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k = k.strip()
        if not key_regex.match(k):
            continue
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        env[k] = v
    return env


def heartbeat_age(path: str | os.PathLike[str], now: float) -> float | None:
    """Calculate heartbeat file age in seconds; returns None if file is missing or unreadable."""
    try:
        st = os.stat(path)
        return float(now) - float(st.st_mtime)
    except OSError:
        return None


def load_state(path: str | os.PathLike[str]) -> WatchState:
    """Load persistent watchdog state from disk with backward compatibility fallback.

    If the specified file is missing under run/, attempts to read legacy watchdog_state.json
    from parent directory to ensure restart counts and alert throttling seamlessly carry over.
    """
    p = Path(path)
    if not p.is_file():
        if p.parent.name == "run":
            fallback = p.parent.parent / p.name
            if fallback.is_file():
                p = fallback
        if not p.is_file():
            return WatchState()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return WatchState()
        raw_restarts = data.get("restarts", [])
        if isinstance(raw_restarts, list):
            restarts = [float(x) for x in raw_restarts if isinstance(x, (int, float))]
        else:
            restarts = []
        last_alert_at = float(data.get("last_alert_at", 0.0))
        last_ok = bool(data.get("last_ok", True))
        bad_since = float(data.get("bad_since", 0.0))
        try:
            last_backup_alert_at = float(data.get("last_backup_alert_at", 0.0))
        except (TypeError, ValueError):
            last_backup_alert_at = 0.0
        try:
            last_alert_attempt_at = float(data.get("last_alert_attempt_at", 0.0))
        except (TypeError, ValueError):
            last_alert_attempt_at = 0.0
        try:
            last_backup_alert_attempt_at = float(data.get("last_backup_alert_attempt_at", 0.0))
        except (TypeError, ValueError):
            last_backup_alert_attempt_at = 0.0
        return WatchState(
            restarts=restarts,
            last_alert_at=last_alert_at,
            last_ok=last_ok,
            bad_since=bad_since,
            last_backup_alert_at=last_backup_alert_at,
            last_alert_attempt_at=last_alert_attempt_at,
            last_backup_alert_attempt_at=last_backup_alert_attempt_at,
            recovered_at=float(data.get("recovered_at", 0.0)),
            last_recovery_attempt_at=float(data.get("last_recovery_attempt_at", 0.0)),
            restart_failed=bool(data.get("restart_failed", False)),
        )
    except Exception:
        return WatchState()


def save_state(path: str | os.PathLike[str], state: WatchState) -> bool:
    """Atomically save state to disk (writing .tmp before replacing)."""
    tmp_path = None
    try:
        path_str = str(path)
        parent_dir = os.path.dirname(path_str)
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        tmp_path = path_str + ".tmp"
        payload = {
            "restarts": [float(t) for t in state.restarts],
            "last_alert_at": float(state.last_alert_at),
            "last_ok": bool(state.last_ok),
            "recovered_at": state.recovered_at,
            "last_recovery_attempt_at": state.last_recovery_attempt_at,
            "restart_failed": state.restart_failed,
            "bad_since": float(state.bad_since),
            "last_backup_alert_at": float(getattr(state, "last_backup_alert_at", 0.0)),
            "last_alert_attempt_at": float(getattr(state, "last_alert_attempt_at", 0.0)),
            "last_backup_alert_attempt_at": float(
                getattr(state, "last_backup_alert_attempt_at", 0.0)
            ),
        }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path_str)
        # Under POSIX, fsync parent directory to ensure directory entry durability across power outages
        if hasattr(os, "O_RDONLY") and hasattr(os, "fsync"):
            with contextlib.suppress(Exception):
                dfd = os.open(parent_dir or ".", os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        return True
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(Exception):
                os.remove(tmp_path)
        return False


def decide(
    *,
    container: ContainerState,
    hb_age: float | None,
    now: float,
    state: WatchState,
    stale_seconds: float = HEARTBEAT_STALE_SECONDS,
    boot_seconds: float = BOOT_SECONDS,
    cooldown: float = RESTART_COOLDOWN_SECONDS,
    max_per_hour: int = RESTART_MAX_PER_HOUR,
    alert_repeat: float = ALERT_REPEAT_SECONDS,
    alert_retry_interval: float = ALERT_RETRY_INTERVAL_SECONDS,
) -> Decision:
    """Evaluate container health status and determine remediation decision."""
    # Heartbeat freshness: tolerates minor clock skew, positive age must remain below threshold.
    # Heartbeat file is refreshed periodically by the main polling loop as a liveness indicator.
    hb_fresh = (hb_age is not None) and (hb_age < stale_seconds)
    # Container status: both healthy and starting are considered normal.
    # The starting state during container startup is an expected transitional phase.
    # With no health check in the container, the heartbeat alone decides.
    running = container.status == "running"
    healthy = running and container.health in ("healthy", "starting", "none") and hb_fresh
    stale = not hb_fresh

    if healthy:
        # A short outage that no alert was due for needs no recovery notice. An alert that could not be delivered does:
        # the notice is then the only word of the outage. So does an outage before which the last notice did not arrive.
        alerted = max(state.last_alert_at, state.last_alert_attempt_at) >= state.bad_since
        recovered = not state.last_ok and (alerted or state.last_recovery_attempt_at > 0.0)
        if state.recovered_at:
            recovered = now - state.last_recovery_attempt_at >= alert_retry_interval
        return Decision(
            healthy=True,
            stale=False,
            should_alert=False,
            should_restart=False,
            recovered=recovered,
            suppressed=False,
            reason="Heartbeat is fresh and container is healthy",
        )

    # 异常分支
    hb_desc = "Heartbeat file missing" if hb_age is None else f"{hb_age:.1f}s"
    reason = f"Container status={container.label}, heartbeat age={hb_desc}"

    # Each run of a crash loop is young too. So a start by the restart policy does not wait in silence.
    young = container.started_at is not None and 0 <= now - container.started_at < boot_seconds
    if running and young and not container.restarts:
        return Decision(
            healthy=False,
            stale=stale,
            should_alert=False,
            should_restart=False,
            recovered=False,
            suppressed=False,
            reason=f"{reason}, started {now - container.started_at:.0f}s ago",
            booting=True,
        )

    # 告警触发判定：最近存在失败尝试且晚于成功送达时，遵循失败重试退避；送达成功后遵循静默窗口；首次触发时立即告警
    if state.last_alert_attempt_at > state.last_alert_at:
        should_alert = (now - state.last_alert_attempt_at) >= alert_retry_interval
    elif state.last_alert_at > 0.0:
        # A new outage stays new until its first alert, even if it started in the quiet period.
        new_outage = state.last_ok or state.bad_since > state.last_alert_at
        interval = min(NEW_OUTAGE_ALERT_SECONDS, alert_repeat) if new_outage else alert_repeat
        should_alert = (now - state.last_alert_at) >= interval
    else:
        should_alert = True

    hour_restarts = len([t for t in state.restarts if 0 <= now - t < 3600.0])
    restart_reason = container.why_no_restart(young=young)
    if not restart_reason and hour_restarts >= max_per_hour:
        restart_reason = f"no restart: hourly limit reached ({hour_restarts} in the last hour)"
    elif not restart_reason and state.restarts and (now - state.restarts[-1]) < cooldown:
        minutes = (now - state.restarts[-1]) / 60
        last = "failed" if state.restart_failed else "scheduled"
        restart_reason = f"no restart: cooldown (last restart {last} {minutes:.1f} min ago)"

    return Decision(
        healthy=False,
        stale=stale,
        should_alert=should_alert,
        should_restart=not restart_reason,
        recovered=False,
        suppressed=bool(restart_reason),
        reason=f"{reason}, {restart_reason}" if restart_reason else reason,
        restart_reason=restart_reason,
    )


def should_alert_backup(
    state: WatchState,
    now: float,
    *,
    repeat: float = BACKUP_ALERT_REPEAT_SECONDS,
    retry_interval: float = ALERT_RETRY_INTERVAL_SECONDS,
) -> bool:
    """Determine whether to trigger a backup stale alert.

    Throttled by alert repeat window; retries failed deliveries with exponential backoff.
    """
    if state.last_backup_alert_attempt_at > state.last_backup_alert_at:
        return (now - state.last_backup_alert_attempt_at) >= retry_interval
    if state.last_backup_alert_at > 0.0:
        return (now - state.last_backup_alert_at) >= repeat
    return True


def alert_text(
    *,
    container: str,
    health: str,
    hb_age: float | None,
    restarts_last_hour: int,
    will_restart: bool,
    no_restart: bool = False,
    fail_closed: bool = False,
    restart_reason: str = "",
) -> str:
    """Generate degraded container alert text."""
    hb_desc = "heartbeat missing" if hb_age is None else f"{hb_age:.1f}s"
    if fail_closed:
        action_desc = "state persistence failed, fail-closed circuit open (manual intervention required)"
    elif will_restart:
        action_desc = "automatic restart scheduled"
    elif no_restart:
        action_desc = "restart skipped via --no-restart (manual intervention required)"
    else:
        action_desc = restart_reason
    return (
        f"[Watchdog Alert] Container degraded\n"
        f"Container: {container}\n"
        f"Health: {health}\n"
        f"Heartbeat age: {hb_desc}\n"
        f"Restarts in past hour: {restarts_last_hour}\n"
        f"Action plan: {action_desc}"
    )


def recovered_text(
    *,
    container: str,
    down_seconds: float | None = None,
    restarts_last_hour: int = 0,
) -> str:
    """Generate healthy container recovery text."""
    if down_seconds is None:
        down_desc = "unknown"
    elif down_seconds < 90.0:
        down_desc = f"{max(0.0, down_seconds):.1f}s"
    else:
        down_desc = f"{down_seconds / 60.0:.1f} min"
    return (
        f"[Watchdog Notice] Container returned to healthy state\n"
        f"Container: {container}\n"
        f"Downtime: {down_desc}\n"
        f"Restarts in past hour: {restarts_last_hour}"
    )


def check_sqlite_integrity(path: str | os.PathLike[str]) -> bool:
    """Lightweight SQLite integrity check (PRAGMA integrity_check)."""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size == 0:
            return False
        uri = f"file:{p.resolve().as_posix()}?mode=ro"
        con = None
        try:
            con = sqlite3.connect(uri, uri=True)
            cur = con.cursor()
            rows = cur.execute("PRAGMA integrity_check(1);").fetchall()
            cur.close()
            return len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok"
        finally:
            if con is not None:
                with contextlib.suppress(Exception):
                    con.close()
    except Exception:
        return False


def read_and_validate_manifest(
    dest_dir: str | os.PathLike[str],
    now: float,
) -> ManifestValidationResult:
    """Read and validate backup manifest file."""
    dest_path = Path(dest_dir)
    if not dest_path.is_dir():
        return ManifestValidationResult(present=False, valid=True, reason="Backup directory does not exist")

    target_manifest: Path | None = None
    for name in ("backup_manifest.json", "manifest.json"):
        candidate = dest_path / name
        if candidate.is_file():
            target_manifest = candidate
            break

    if target_manifest is None:
        return ManifestValidationResult(present=False, valid=True, reason="Manifest file not provided")

    try:
        data = json.loads(target_manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ManifestValidationResult(
                present=True, valid=False, reason="Manifest content is not a JSON object"
            )

        latest_filename: str | None = None
        created_at: float | None = None
        size_bytes: int | None = None
        integrity_flag: bool = True

        latest_entry = data.get("latest") or data.get("filename")
        if not latest_entry and isinstance(data.get("backups"), list) and data["backups"]:
            latest_entry = data["backups"][-1]

        if isinstance(latest_entry, dict):
            latest_filename = latest_entry.get("filename")
            created_at = latest_entry.get("created_at") or latest_entry.get("timestamp")
            size_bytes = latest_entry.get("size_bytes") or latest_entry.get("size")
            if "integrity_ok" in latest_entry:
                integrity_flag = bool(latest_entry["integrity_ok"])
        elif isinstance(latest_entry, str):
            latest_filename = latest_entry
            created_at = data.get("created_at") or data.get("timestamp")
            size_bytes = data.get("size_bytes") or data.get("size")
            if "integrity_ok" in data:
                integrity_flag = bool(data["integrity_ok"])

        if not latest_filename:
            return ManifestValidationResult(
                present=True, valid=False, reason="Manifest does not specify backup filename"
            )

        if not integrity_flag:
            return ManifestValidationResult(
                present=True,
                valid=False,
                reason="Manifest records integrity check failure",
                latest_filename=latest_filename,
            )

        if created_at is not None:
            created_at_val = float(created_at)
            if created_at_val > now + 60.0:
                return ManifestValidationResult(
                    present=True,
                    valid=False,
                    reason=f"Manifest timestamp ({created_at_val:.1f}) is in the future",
                    latest_filename=latest_filename,
                    created_at=created_at_val,
                )

        if size_bytes is not None and int(size_bytes) <= 0:
            return ManifestValidationResult(
                present=True,
                valid=False,
                reason="Manifest records zero backup size",
                latest_filename=latest_filename,
                size_bytes=int(size_bytes),
            )

        referenced_file = dest_path / latest_filename
        if not referenced_file.is_file():
            return ManifestValidationResult(
                present=True,
                valid=False,
                reason=f"Manifest backup file does not exist: {latest_filename}",
                latest_filename=latest_filename,
            )

        return ManifestValidationResult(
            present=True,
            valid=True,
            reason="Manifest verification passed",
            latest_filename=latest_filename,
            created_at=float(created_at) if created_at is not None else None,
            size_bytes=int(size_bytes) if size_bytes is not None else None,
            integrity_ok=True,
        )
    except Exception as exc:
        return ManifestValidationResult(
            present=True, valid=False, reason=f"Manifest parsing error: {exc}"
        )


def verify_backup_freshness(
    dest_dir: str | os.PathLike[str],
    now: float,
    *,
    max_age_hours: float = BACKUP_MAX_AGE_HOURS,
    min_bytes: int = 0,
    check_integrity: bool = True,
) -> BackupCheckDetails:
    """Read the manifest and database without the watchdog's host privileges."""
    try:
        if __package__:
            from . import backup_user
        else:
            import backup_user
    except ImportError:
        return BackupCheckDetails(valid=False, stale=True, reason="Missing backup_user.py; copy the full ops/ folder.")

    def inspect():
        return asdict(_inspect_backup(dest_dir, now, max_age_hours, min_bytes, check_integrity))

    try:
        return BackupCheckDetails(**backup_user.run(inspect))
    except backup_user.JobError as exc:
        return BackupCheckDetails(valid=False, stale=True, reason=str(exc))


def _inspect_backup(dest_dir, now, max_age_hours, min_bytes, check_integrity) -> BackupCheckDetails:
    dest_path = Path(dest_dir)
    if not dest_path.is_dir():
        return BackupCheckDetails(
            valid=False,
            stale=True,
            reason=f"Backup directory does not exist: {dest_dir}",
            stage_timings={"total_seconds": 0.0},
        )

    t_start = time.perf_counter()

    # Phase 1: Read and validate manifest
    t0 = time.perf_counter()
    manifest_res = read_and_validate_manifest(dest_dir, now)
    manifest_seconds = max(0.0, time.perf_counter() - t0)
    scan_seconds = 0.0
    integrity_seconds = 0.0

    def _details(
        valid: bool,
        stale: bool,
        reason: str,
        *,
        latest_file: str | None = None,
        age_seconds: float | None = None,
        size_bytes: int = 0,
        integrity_ok: bool = False,
    ) -> BackupCheckDetails:
        return BackupCheckDetails(
            valid=valid,
            stale=stale,
            reason=reason,
            latest_file=latest_file,
            age_seconds=age_seconds,
            size_bytes=size_bytes,
            integrity_ok=integrity_ok,
            stage_timings={
                "manifest_seconds": manifest_seconds,
                "scan_seconds": scan_seconds,
                "integrity_check_seconds": integrity_seconds,
                "total_seconds": max(0.0, time.perf_counter() - t_start),
            },
        )

    if manifest_res.present and not manifest_res.valid:
        return _details(
            valid=False,
            stale=True,
            reason=manifest_res.reason,
            latest_file=manifest_res.latest_filename,
        )

    # Phase 2: Locate target latest backup file
    t2 = time.perf_counter()
    target_entry: Path | None = None
    if manifest_res.present and manifest_res.valid and manifest_res.latest_filename:
        target_candidate = dest_path / manifest_res.latest_filename
        if target_candidate.is_file():
            target_entry = target_candidate

    if target_entry is None:
        matching_files: list[Path] = []
        try:
            for entry in os.scandir(dest_path):
                if entry.is_file() and BACKUP_NAME_RE.match(entry.name):
                    matching_files.append(Path(entry.path))
        except OSError:
            pass

        if not matching_files:
            scan_seconds = max(0.0, time.perf_counter() - t2)
            return _details(
                valid=False,
                stale=True,
                reason=f"No matching backup files found in {dest_dir}",
            )

        valid_entries: list[tuple[float, Path]] = []
        for p in matching_files:
            try:
                valid_entries.append((p.stat().st_mtime, p))
            except OSError:
                continue

        if not valid_entries:
            return _details(valid=False, stale=True, reason="Unable to get backup file metadata status")

        valid_entries.sort(key=lambda item: (item[0], item[1].name))
        target_entry = valid_entries[-1][1]

    scan_seconds = max(0.0, time.perf_counter() - t2)

    # Phase 3: Validate file attributes
    try:
        st = target_entry.stat()
        file_size = st.st_size
        file_mtime = st.st_mtime
    except OSError as exc:
        return _details(
            valid=False,
            stale=True,
            reason=f"Failed to get backup file status: {exc}",
            latest_file=target_entry.name,
        )

    # Check empty file
    if file_size <= 0:
        return _details(
            valid=False,
            stale=True,
            reason=f"Backup file is empty ({target_entry.name}, 0 bytes)",
            latest_file=target_entry.name,
            size_bytes=0,
        )

    # Check minimum size threshold
    effective_min = max(
        min_bytes,
        manifest_res.size_bytes
        if (manifest_res.present and manifest_res.size_bytes is not None)
        else 0,
    )
    if effective_min > 0 and file_size < effective_min:
        return _details(
            valid=False,
            stale=True,
            reason=f"Backup size ({file_size} bytes) below threshold ({effective_min} bytes)",
            latest_file=target_entry.name,
            size_bytes=file_size,
        )

    # Check future timestamp (tolerating 60s skew)
    file_dt_ts: float | None = None
    name_match = BACKUP_NAME_RE.match(target_entry.name)
    if name_match:
        try:
            d8, d4 = name_match.group(1), name_match.group(2)
            file_dt_ts = datetime.strptime(f"{d8}{d4}", "%Y%m%d%H%M").timestamp()
        except ValueError:
            file_dt_ts = None

    if file_mtime > (now + 60.0) or (file_dt_ts is not None and file_dt_ts > (now + 60.0)):
        return _details(
            valid=False,
            stale=True,
            reason=f"Backup timestamp is in the future: {target_entry.name}",
            latest_file=target_entry.name,
            size_bytes=file_size,
        )

    # Check stale backup
    age_seconds = float(now) - float(file_mtime)
    if age_seconds > (max_age_hours * 3600.0):
        return _details(
            valid=False,
            stale=True,
            reason=f"Latest backup is stale ({age_seconds / 3600.0:.1f} hours)",
            latest_file=target_entry.name,
            age_seconds=age_seconds,
            size_bytes=file_size,
        )

    # Phase 4: SQLite integrity check
    t4 = time.perf_counter()
    integrity_ok = True
    if check_integrity and file_size > 0:
        integrity_ok = check_sqlite_integrity(target_entry)

    integrity_seconds = max(0.0, time.perf_counter() - t4)

    if not integrity_ok:
        return _details(
            valid=False,
            stale=True,
            reason=f"SQLite integrity check failed (corrupted snapshot): {target_entry.name}",
            latest_file=target_entry.name,
            age_seconds=age_seconds,
            size_bytes=file_size,
            integrity_ok=False,
        )

    # Phase 5: Verification passed
    return _details(
        valid=True,
        stale=False,
        reason=f"Backup file is valid and fresh ({target_entry.name})",
        latest_file=target_entry.name,
        age_seconds=age_seconds,
        size_bytes=file_size,
        integrity_ok=True,
    )


def backup_alert_text(
    dest_dir: str | os.PathLike[str],
    age_seconds: float | None = None,
    reason: str | None = None,
) -> str:
    """Generate backup failure alert text."""
    d = str(dest_dir)
    if reason:
        return f"[Backup Alert] Failure: {reason} (dir: {d}). Please check cron and disk."
    if age_seconds is None:
        return f"[Backup Alert] No bot-YYYYMMDD-HHMM.db backup found in {d}. Please check cron and disk."
    hours = float(age_seconds) / 3600.0
    return f"[Backup Alert] Latest backup stale for {hours:.1f} hours (dir: {d}). Please check cron and disk."


def send_telegram(
    token: str,
    chat_id: str | int,
    text: str,
    *,
    timeout: float = 10.0,
    opener: Any = None,
    max_retries: int = 3,
    retry_delay: float = 0.05,
) -> bool:
    """Send private Telegram message with bounded retries."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    call = opener if opener is not None else urllib.request.urlopen
    attempts = max(1, int(max_retries))
    for attempt in range(attempts):
        try:
            resp = call(req, timeout=timeout)
            if not (hasattr(resp, "status") and resp.status >= 400):
                return True
        except Exception:
            pass
        if attempt < attempts - 1 and retry_delay > 0.0:
            time.sleep(retry_delay)
    return False


def record_alert_fallback(
    path: str | os.PathLike[str],
    text: str,
    *,
    reason: str = "Telegram message delivery failed",
    now: float | None = None,
) -> None:
    """Record failed alert notification to local fallback log."""
    sanitized_text = text.replace(chr(10), " ")
    line = f"[FALLBACK_ALERT] Reason={reason} Content={sanitized_text}"
    log_line(path, line, now=now)


def send_owner_alerts(
    env: dict[str, str],
    text: str,
    *,
    timeout: float = 10.0,
    opener: Any = None,
    max_retries: int = 3,
    retry_delay: float = 0.05,
    fallback_log: str | os.PathLike[str] | None = None,
) -> int:
    """Send alert to all configured OWNER_IDS with fallback logging."""
    token = env.get("TG_BOT_TOKEN", "").strip()
    raw_owners = env.get("OWNER_IDS", "").strip()
    if not token or not raw_owners:
        return 0
    owners = [o.strip() for o in raw_owners.split(",") if o.strip()]
    if not owners:
        return 0
    success_count = 0
    for owner in owners:
        if send_telegram(
            token,
            owner,
            text,
            timeout=timeout,
            opener=opener,
            max_retries=max_retries,
            retry_delay=retry_delay,
        ):
            success_count += 1
    if success_count == 0 and fallback_log is not None:
        record_alert_fallback(fallback_log, text, reason="Delivery failed to all owners")
    return success_count


def log_line(
    path: str | os.PathLike[str],
    text: str,
    *,
    now: float | None = None,
    max_bytes: int = LOG_MAX_BYTES,
) -> None:
    """Append log line with size-based log rotation."""
    with contextlib.suppress(Exception):
        path_str = str(path)
        dir_name = os.path.dirname(path_str)
        if dir_name and not os.path.isdir(dir_name):
            return

        current_time = time.time() if now is None else float(now)
        time_prefix = datetime.fromtimestamp(current_time).strftime("%Y-%m-%d %H:%M:%S")
        line = f"{time_prefix} {text}\n"

        if os.path.exists(path_str):
            with contextlib.suppress(OSError):
                if os.path.getsize(path_str) >= max_bytes:
                    os.replace(path_str, path_str + ".1")

        with open(path_str, "a", encoding="utf-8") as f:
            f.write(line)


def container_state(
    container: str, *, runner: Any = None, timeout: float = DOCKER_TIMEOUT_SECONDS
) -> ContainerState:
    """Read the state, the health and the start time in one docker call, so that they are of the same moment."""
    cmd = ["docker", "container", "inspect", "--format",
           '{"State": {{json .State}}, "RestartCount": {{.RestartCount}}}', container]
    run_func = runner if runner is not None else subprocess.run
    try:
        res = run_func(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        if getattr(res, "returncode", 1) != 0:
            return ContainerState()
        data = json.loads(res.stdout)
        state = data["State"]
        try:
            # Docker writes UTC with nanoseconds, which datetime does not read.
            started_at = calendar.timegm(time.strptime(state["StartedAt"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (KeyError, TypeError, ValueError):
            started_at = None
        status = str(state["Status"])
        # The text of the error can have a path of the host: only the fact goes on.
        return ContainerState(status=status, health=str((state.get("Health") or {}).get("Status") or "none"),
                              started_at=started_at, restarts=int(data["RestartCount"]),
                              start_failed=status in ("exited", "created") and bool(state.get("Error")))
    except Exception:
        # 捕获 subprocess.TimeoutExpired，避免因 Docker 无响应导致看门狗进程阻塞。
        return ContainerState()


def restart_container(
    container: str, *, runner: Any = None, timeout: float = RESTART_TIMEOUT_SECONDS
) -> bool:
    """Restart container via docker restart."""
    cmd = ["docker", "restart", container]
    run_func = runner if runner is not None else subprocess.run
    try:
        res = run_func(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        return getattr(res, "returncode", 1) == 0
    except Exception:
        return False


def acquire_lock(path: str | os.PathLike[str]) -> Any:
    """Acquire single-instance watchdog inspection lock."""
    try:
        parent_dir = os.path.dirname(str(path))
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
    except OSError:
        pass

    if fcntl is None:
        return False
    try:
        # 锁句柄保持打开直至巡检结束，不使用 with 语句自动释放
        handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
    except OSError:
        return False
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        with contextlib.suppress(Exception):
            handle.close()
        return None
    return handle


def release_lock(lock: Any) -> None:
    """Release watchdog inspection lock."""
    if lock:
        with contextlib.suppress(Exception):
            lock.close()


def look(args: argparse.Namespace) -> tuple[WatchState, ContainerState, float | None, float, Decision]:
    """Read the state file, the container and the heartbeat, and decide."""
    state = load_state(args.state)
    container = container_state(args.container)
    # The clock comes after docker, which can take 30 s: a container that started in that time is young, not in the future.
    now = time.time()
    hb_age = heartbeat_age(args.heartbeat, now)
    return state, container, hb_age, now, decide(container=container, hb_age=hb_age, now=now, state=state)


def run(argv: list[str] | None = None) -> int:
    """Main watchdog inspection and self-healing orchestrator."""
    parser = argparse.ArgumentParser(description="Host watchdog self-healing monitor")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run mode without external actions")
    parser.add_argument("--no-restart", action="store_true", help="Alert only without restarting container")
    parser.add_argument("--backup-dir", default=BACKUP_DIR, help="Backup directory path")
    parser.add_argument("--no-backup-check", action="store_true", help="Skip backup freshness check")
    parser.add_argument(
        "--min-backup-bytes",
        type=int,
        default=0,
        help="Minimum valid backup size threshold in bytes",
    )
    parser.add_argument(
        "--no-backup-integrity",
        action="store_true",
        help="Skip SQLite integrity check",
    )
    parser.add_argument("--container", default=DEFAULT_CONTAINER, help="Target container name")
    parser.add_argument("--heartbeat", default=DEFAULT_HEARTBEAT, help="Heartbeat file path")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help=".env configuration file path")
    parser.add_argument("--state", default=DEFAULT_STATE, help="State file path")
    parser.add_argument("--log", default=DEFAULT_LOG, help="Log file path")
    parser.add_argument("--lock", default=DEFAULT_LOCK, help="Lock file path")

    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit:
        return 1

    if args.dry_run:
        state, container, hb_age, now, decision = look(args)

        print(f"[dry-run] Decision: {decision}")
        if not decision.healthy and not decision.booting:
            restarts_1h = len([t for t in state.restarts if 0 <= now - t < 3600.0])
            will_restart = decision.should_restart and not args.no_restart
            txt = alert_text(
                container=args.container,
                health=container.label,
                hb_age=hb_age,
                restarts_last_hour=restarts_1h,
                will_restart=will_restart,
                restart_reason=decision.restart_reason,
                no_restart=args.no_restart,
            )
            print(f"[dry-run] 告警文案:\n{txt}")
        elif decision.recovered:
            restarts_1h = len([t for t in state.restarts if 0 <= now - t < 3600.0])
            txt = recovered_text(
                container=args.container,
                down_seconds=state.downtime(now),
                restarts_last_hour=restarts_1h,
            )
            print(f"[dry-run] 恢复文案:\n{txt}")

        if not args.no_backup_check:
            backup_details = verify_backup_freshness(
                args.backup_dir,
                now,
                min_bytes=args.min_backup_bytes,
                check_integrity=not args.no_backup_integrity,
            )
            if backup_details.stale and should_alert_backup(state, now):
                b_txt = backup_alert_text(
                    args.backup_dir,
                    backup_details.age_seconds,
                    reason=backup_details.reason,
                )
                print(f"[dry-run] 备份告警文案:\n{b_txt}")

        if decision.healthy or decision.booting:
            return 0
        return 3 if decision.suppressed else 2

    # 生产/真实执行分支：单实例锁，避免 cron 与人工巡检并发重复告警/重复重启。
    lock = acquire_lock(args.lock)
    if lock is None:
        log_line(args.log, "Previous check still running (lock held), skipping this round")
        return 0

    try:
        # 排他文件锁内重新读取状态并进行重启决策，保持状态时效与一致
        state, container, hb_age, now, decision = look(args)

        def persist() -> None:
            if not save_state(args.state, state):
                log_line(args.log, "State persistence failed, check disk space", now=now)

        def tell(msg: str) -> None:
            sent = send_owner_alerts(env, msg, fallback_log=args.log)
            state.last_alert_attempt_at = now
            if sent > 0 or not has_recipients:
                state.last_alert_at = now
            persist()
            if sent > 0:
                log_line(args.log, f"发送告警(成功={sent}): {msg.replace(chr(10), ' ')}", now=now)
            elif not has_recipients:
                log_line(args.log, "No alert recipients configured, recorded alert and advanced state", now=now)
            else:
                log_line(args.log, "告警发送失败(送达=0)，已写入本地兜底记录并保留静默窗口未推进", now=now)

        env = parse_env_file(args.env_file)
        has_recipients = bool(env.get("TG_BOT_TOKEN", "").strip() and env.get("OWNER_IDS", "").strip())
        acted = False
        backup_alerted = False
        fail_closed = False

        if decision.booting:
            # An open outage stays open: only a healthy check ends it.
            log_line(args.log, f"Container starts, check waits: {decision.reason}", now=now)
        elif decision.healthy:
            if decision.recovered:
                rec_msg = recovered_text(
                    container=args.container,
                    down_seconds=state.downtime(now),
                    restarts_last_hour=sum(0 <= now - t < 3600.0 for t in state.restarts),
                )
                sent = send_owner_alerts(env, rec_msg, fallback_log=args.log)
                state.last_ok = True
                if sent or not has_recipients:
                    state.bad_since = state.recovered_at = state.last_recovery_attempt_at = 0.0
                else:
                    state.recovered_at = state.recovered_at or now
                    state.last_recovery_attempt_at = now
                persist()
                log_line(args.log, f"Container recovered sent={sent}: {rec_msg.replace(chr(10), ' ')}", now=now)
            elif not state.last_ok:
                state.last_ok = True
                state.bad_since = 0.0
                persist()
        else:
            # A new outage starts its own downtime. The time of a failed recovery notice stays: the next recovery sends one.
            new_failure = state.last_ok or not state.bad_since
            if new_failure:
                state.last_ok = False
                state.bad_since = now
                state.recovered_at = 0.0
                state.restart_failed = False  # A refusal in an outage that ended does not make this one old news.
            restarts_1h = len([t for t in state.restarts if 0 <= now - t < 3600.0])
            will_restart = decision.should_restart and not args.no_restart

            # 状态写入/持久化 Fail-Closed 熔断保护：在执行重启前预先持久化预期状态
            if will_restart:
                candidate_restarts = [t for t in state.restarts if now - t < 86400.0] + [now]
                # Reserve the restart only. If delivery stops here, the next check must still see the pending alerts.
                candidate_state = replace(state, restarts=candidate_restarts)
                if not save_state(args.state, candidate_state):
                    fail_closed = True
                    will_restart = False
                    log_line(
                        args.log,
                        "状态持久化失败，执行 Fail-Closed 熔断，转为仅告警模式",
                        now=now,
                    )
                else:
                    state = candidate_state

            last_told = state.last_alert_at
            if decision.should_alert or fail_closed:
                tell(alert_text(
                    container=args.container,
                    health=container.label,
                    hb_age=hb_age,
                    restarts_last_hour=restarts_1h,
                    will_restart=will_restart,
                    restart_reason=decision.restart_reason,
                    no_restart=args.no_restart,
                    fail_closed=fail_closed,
                ))
                acted = True
            elif new_failure and not will_restart:
                persist()

            if will_restart:
                restarted = restart_container(args.container)
                log_line(
                    args.log, f"Restarted container {args.container}: result={restarted}", now=now
                )
                acted = True
                # A repeat in the quiet period is no news. Else the owner waits for a restart that did not occur.
                news = not restarted and (decision.should_alert or not state.restart_failed)
                state.restart_failed = not restarted
                if news:
                    state.last_alert_at = last_told  # If this message is lost, the next check sends an alert.
                    tell(alert_text(
                        container=args.container,
                        health=container.label,
                        hb_age=hb_age,
                        restarts_last_hour=restarts_1h + 1,
                        will_restart=False,
                        restart_reason="docker restart failed: an error, or no answer in "
                                       f"{RESTART_TIMEOUT_SECONDS:.0f} s. See State.Error in docker container inspect",
                    ))
                else:
                    persist()
            elif args.no_restart and decision.should_restart and not fail_closed:
                log_line(
                    args.log, f"--no-restart active, skipped container {args.container} restart", now=now
                )

        if not args.no_backup_check:
            backup_details = verify_backup_freshness(
                args.backup_dir,
                now,
                min_bytes=args.min_backup_bytes,
                check_integrity=not args.no_backup_integrity,
            )
            log_line(
                args.log,
                f"Backup checked stale={backup_details.stale} timings={backup_details.stage_timings} reason={backup_details.reason}",
                now=now,
            )
            if backup_details.stale and should_alert_backup(state, now):
                b_msg = backup_alert_text(
                    args.backup_dir,
                    backup_details.age_seconds,
                    reason=backup_details.reason,
                )
                sent = send_owner_alerts(env, b_msg, fallback_log=args.log)
                now_b_attempt = now
                state.last_backup_alert_attempt_at = now_b_attempt
                backup_alerted = True
                if sent > 0 or not has_recipients:
                    state.last_backup_alert_at = now_b_attempt
                persist()
                if sent > 0:
                    log_line(args.log, f"发送备份告警(成功={sent}): {b_msg}", now=now)
                elif not has_recipients:
                    log_line(args.log, "No backup alert recipients configured, recorded alert and advanced state", now=now)
                else:
                    log_line(
                        args.log,
                        "备份告警发送失败(送达=0)，已写入本地兜底记录并保留静默窗口",
                        now=now,
                    )

        if decision.healthy or decision.booting:
            if backup_alerted:
                return 4
            return 0
        if decision.suppressed and not fail_closed:
            return 3
        if acted:
            return 2
        return 0
    finally:
        release_lock(lock)
def main(argv: list[str] | None = None) -> int:
    """Top-level entry point capturing unhandled exceptions."""
    try:
        return run(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1
    except Exception as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"watchdog exception: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
