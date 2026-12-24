"""Canonical Trusted Sandbox Authority Module.

Provides unified standard-library provenance verification, pure base resolution,
and single-factory exclusive directory allocation with dual-factor path binding.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

MANIFEST_FILENAME = ".tg_bot_sandbox.json"
RUNNER_CONTAINER_NAME = "tg_bot_runner_runs"
PROJECT_TEMP_NAME = "000 temp"
SAFE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


class SandboxError(RuntimeError):
    """Raised when sandbox ownership, containment, or provenance check fails."""


def is_path_in_tree(target: Path, tree_root: Path) -> bool:
    """Robust cross-platform check whether target is inside or equal to tree_root.

    Gracefully handles cross-drive paths on Windows without raising ValueError.
    """
    try:
        target.resolve().relative_to(tree_root.resolve())
        return True
    except (ValueError, RuntimeError):
        return False


def get_canonical_source_root(anchor: Path | str | None = None) -> Path:
    """Derive canonical repository source root anchored on trusted filesystem structures.

    Anchored on helper's own location: Path(__file__).resolve().parent.parent (ops/sandbox_paths.py).
    Verifies physical presence of 'app/persona.py' (or 'app/db/__init__.py') and 'ops/' directory.
    If an anchor/source_root is provided, it must match the derived canonical root.
    """
    helper_file = Path(__file__).resolve()
    cand = helper_file.parent.parent if helper_file.parent.name == "ops" else helper_file.parent

    canonical: Path | None = None
    cur = cand
    while True:
        if ((cur / "app" / "persona.py").is_file() or (cur / "app" / "db" / "__init__.py").is_file()) and (
            cur / "ops"
        ).is_dir():
            canonical = cur.resolve()
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if canonical is None:
        raise SandboxError(
            "cannot derive canonical repository root: missing required app/ops markers"
        )

    if anchor:
        provided = Path(anchor).resolve()
        if provided.is_file():
            provided = provided.parent
        if provided != canonical:
            raise SandboxError(
                f"foreign source repository rejected: provided {provided} "
                f"does not match canonical derived root {canonical}"
            )

    return canonical


def get_project_temp_container(source_root: Path | None = None) -> Path | None:
    """Locate the authorized '000 temp' directory of the project.

    Returns None in bare CI checkouts where '000 temp' does not exist.
    Precise authorized structure:
    1. If repo resides inside a '000 temp' tree (e.g. drafts/probes): nearest ancestor named '000 temp'.
    2. <Project Root>/05 output/<repo> -> <Project Root>/000 temp.
    3. Direct project sibling: repo.parent / '000 temp' (if not at user/drive root).
    """
    s_root = get_canonical_source_root(source_root).resolve()
    # 1. Repo is inside a '000 temp' tree
    for p in (s_root, *s_root.parents):
        if p.name == PROJECT_TEMP_NAME and p.is_dir():
            return p.resolve()
    # 2. <Project>/05 output/<repo>
    if s_root.parent.name == "05 output":
        cand = s_root.parent.parent / PROJECT_TEMP_NAME
        if cand.is_dir():
            return cand.resolve()
    # 3. Direct project sibling (<Project>/<repo> and <Project>/000 temp)
    cand_sibling = s_root.parent / PROJECT_TEMP_NAME
    if (
        cand_sibling.is_dir()
        and cand_sibling != Path(s_root.anchor) / PROJECT_TEMP_NAME
        and s_root.parent.parent != s_root.parent
        and s_root.parent.name not in ("Users", "home")
    ):
        return cand_sibling.resolve()
    return None


def get_system_runner_container(base_dir: Path | str | None = None) -> Path:
    """Return canonical system runner container base directory ('tg_bot_runner_runs').

    PURE function: performs NO filesystem creation (no mkdir).
    """
    base = Path(base_dir or tempfile.gettempdir()).resolve()
    return (base / RUNNER_CONTAINER_NAME).resolve()


def get_default_sandbox_base(source_root: Path | None = None) -> Path:
    """Determine default sandbox base directory:

    - In local development workspace with ancestor '000 temp': uses '000 temp/<MMDD>/01_probes/runner_runs'.
    - In bare CI checkouts: uses system runner container.
    PURE function: performs NO filesystem creation (no mkdir).
    """
    s_root = get_canonical_source_root(source_root).resolve()
    proj_container = get_project_temp_container(s_root)
    if proj_container:
        mmdd = datetime.now().strftime("%m%d")
        return (proj_container / mmdd / "01_probes" / "runner_runs").resolve()

    return get_system_runner_container()


def create_test_sandbox(
    name: str = "test",
    *,
    base_dir: Path | str | None = None,
    source_root: Path | None = None,
    run_id: str | None = None,
) -> Path:
    """Sole authoritative factory for owned test sandboxes.

    Creates exclusive directory (exist_ok=False) and writes bound provenance manifest with mode 'x'.
    Never reuses, adopts, or overwrites an existing directory or marker.
    """
    s_root = get_canonical_source_root(source_root).resolve()

    if base_dir is not None:
        base = Path(base_dir).resolve()
        # Source Exclusion First on base_dir
        if is_path_in_tree(base, s_root):
            raise SandboxError(f"cannot create sandbox inside source repository: {base}")
        # Reject FS root or shallow
        if base == Path(base.anchor) or len(base.parts) < 2:
            raise SandboxError(f"refuse filesystem root or shallow base directory: {base}")

        # Authorize base_dir family:
        # 1. Already verified owned sandbox root or descendant (nested child sandbox)
        is_nested_child = is_owned_sandbox(base, source_root=s_root)

        # 2. Project temp container descendant
        proj_c = get_project_temp_container(s_root)
        is_project_container = proj_c is not None and is_path_in_tree(base, proj_c)

        # 3. Exact system runner container at factory time
        sys_c = get_system_runner_container()
        is_sys_runner = base == sys_c

        if is_nested_child:
            category = "nested_child"
        elif is_project_container:
            category = "project_temp"
        elif is_sys_runner:
            category = "system_runner"
        else:
            raise SandboxError(
                f"unauthorized base_dir: {base} is not an authorized project container, "
                f"exact system runner container, or verified owned sandbox descendant"
            )
    else:
        base = get_default_sandbox_base(s_root)
        # Source Exclusion First on default base (handles ambient TMP pointing inside source)
        if is_path_in_tree(base, s_root):
            raise SandboxError(
                f"cannot create sandbox: default base container points inside source repository: {base}"
            )
        if base == Path(base.anchor) or len(base.parts) < 2:
            raise SandboxError(f"refuse filesystem root or shallow default base directory: {base}")

        proj_c = get_project_temp_container(s_root)
        category = "project_temp" if (proj_c and is_path_in_tree(base, proj_c)) else "system_runner"

    # Allocate exclusive directory name
    safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name).strip("_")
    if not safe_name:
        safe_name = "test"
    if not SAFE_NAME_PATTERN.match(safe_name):
        raise SandboxError(f"invalid sanitized sandbox name: {safe_name!r}")

    sandbox_id = str(uuid.uuid4())
    if run_id:
        ns = uuid.uuid5(uuid.NAMESPACE_DNS, str(run_id))
        folder_name = str(uuid.uuid5(ns, str(safe_name)))
    else:
        folder_name = f"{safe_name}_{uuid.uuid4().hex}"

    sandbox_path = (base / folder_name).resolve()

    # Collision pre-check before any filesystem write
    if sandbox_path.exists():
        raise SandboxError(
            f"exclusive sandbox allocation collision: directory already exists: {sandbox_path}"
        )

    # Ensure parent container directory exists
    base.mkdir(parents=True, exist_ok=True)

    # Sole factory mkdir: new exclusive directory (exist_ok=False)
    try:
        sandbox_path.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise SandboxError(
            f"exclusive sandbox allocation collision: directory already exists: {sandbox_path}"
        ) from exc

    # Write bound manifest with exclusive creation
    manifest_data = {
        "schema_version": 1,
        "canonical_source_root": str(s_root),
        "sandbox_root": str(sandbox_path),
        "container_category": category,
        "container_root": str(base),
        "sandbox_id": sandbox_id,
        "name": safe_name,
        "created_pid": os.getpid(),
        "created_ts": time.time(),
    }

    manifest_file = sandbox_path / MANIFEST_FILENAME
    try:
        with manifest_file.open("x", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2)
    except FileExistsError as exc:
        raise SandboxError(f"exclusive manifest write collision: {manifest_file}") from exc

    # Permissions hardening where supported
    try:
        if sys.platform != "win32":
            os.chmod(manifest_file, 0o600)
            os.chmod(sandbox_path, 0o700)
    except OSError:
        pass

    return sandbox_path


def verify_sandbox_ownership(
    candidate: str | Path,
    *,
    source_root: Path | None = None,
) -> Path:
    """Validate candidate path ownership and provenance:

    1. Resolve physical candidate path.
    2. Reject filesystem roots and shallow paths (parts < 2).
    3. Source Exclusion First (Unconditional): reject if candidate resolves within canonical source.
    4. Reject bare container roots.
    5. Ascend candidate path to locate nearest .tg_bot_sandbox.json manifest.
    6. Validate manifest file properties (regular file, non-symlink, owner UID, non-world-writable).
    7. Validate manifest schema and types (schema_version==1, required keys, UUID, safe name).
    8. Exact Path Binding Check: manifest_file.parent.resolve() == declared_sandbox.
    9. Exact Container Parent Binding Check: declared_sandbox.parent.resolve() == declared_container.
    10. Canonical Repo Identity Binding: declared_source == s_root.
    11. Candidate Containment: candidate resides within declared_sandbox.
    12. Container Family Structural Validation (system_runner, project_temp, nested_child).
    13. Reject bare container root.
    """
    p = Path(candidate).resolve()

    # 2. Reject FS root or shallow path
    if p == Path(p.anchor) or len(p.parts) < 2:
        raise SandboxError(f"refuse filesystem root or shallow path: {p}")

    s_root = get_canonical_source_root(source_root).resolve()

    # 3. SOURCE EXCLUSION FIRST (Unconditional)
    if is_path_in_tree(p, s_root):
        raise SandboxError(f"refuse path within source tree: {p}")

    # 4. Reject bare container roots
    if p.name in (RUNNER_CONTAINER_NAME, PROJECT_TEMP_NAME):
        raise SandboxError(f"refuse bare container root: {p}")

    # 5. Ascend to find manifest
    cur = p
    manifest_path: Path | None = None
    while True:
        cand_mf = cur / MANIFEST_FILENAME
        if cand_mf.is_file():
            manifest_path = cand_mf
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if manifest_path is None:
        raise SandboxError(f"no sandbox manifest found for candidate: {p}")

    # 6. Manifest file properties
    try:
        st = manifest_path.lstat()
    except OSError as exc:
        raise SandboxError(f"cannot stat manifest file: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise SandboxError("refuse symlink sandbox manifest")
    if not stat.S_ISREG(st.st_mode):
        raise SandboxError("refuse non-regular sandbox manifest")

    # Available POSIX UID and permissions check
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise SandboxError(f"manifest owner UID mismatch ({st.st_uid} != {os.getuid()})")
    if sys.platform != "win32" and (st.st_mode & 0o002):
        raise SandboxError("refuse world-writable sandbox manifest")

    # 7. Schema and types validation
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:
        raise SandboxError(f"malformed manifest JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise SandboxError("manifest must be a JSON object")

    if data.get("schema_version") != 1:
        raise SandboxError(f"unsupported manifest schema_version: {data.get('schema_version')}")

    required_str_keys = (
        "canonical_source_root",
        "sandbox_root",
        "container_category",
        "container_root",
        "sandbox_id",
        "name",
    )
    for rk in required_str_keys:
        if rk not in data or not isinstance(data[rk], str):
            raise SandboxError(f"manifest missing or invalid string key: {rk}")

    required_num_keys = ("created_pid", "created_ts")
    for rk in required_num_keys:
        if rk not in data or not isinstance(data[rk], (int, float)) or data[rk] <= 0:
            raise SandboxError(f"manifest missing or invalid numeric key: {rk}")

    # Validate sandbox_id UUID
    try:
        uuid.UUID(str(data["sandbox_id"]))
    except (ValueError, TypeError) as exc:
        raise SandboxError(
            f"invalid sandbox_id UUID format in manifest: {data['sandbox_id']}"
        ) from exc

    # Validate safe name
    name_val = data["name"]
    if not SAFE_NAME_PATTERN.match(name_val):
        raise SandboxError(f"invalid name format in manifest: {name_val!r}")

    declared_sandbox = Path(data["sandbox_root"]).resolve()
    declared_source = Path(data["canonical_source_root"]).resolve()
    declared_container = Path(data["container_root"]).resolve()

    # 8. Exact Path Binding Check (Prevents Copy-Forged Markers)
    manifest_containing_dir = manifest_path.parent.resolve()
    if manifest_containing_dir != declared_sandbox:
        raise SandboxError(
            f"manifest path binding mismatch: located at {manifest_containing_dir} "
            f"but claims {declared_sandbox} (copied or forged marker)"
        )

    # 9. Exact Container Parent Binding Check (sandbox.parent == container_root)
    if declared_sandbox.parent.resolve() != declared_container:
        raise SandboxError(
            f"manifest structural mismatch: declared sandbox parent {declared_sandbox.parent.resolve()} "
            f"does not match container root {declared_container}"
        )

    # 10. Canonical Repo Identity Binding (Prevents Alien Source Markers)
    if declared_source != s_root:
        raise SandboxError(
            f"manifest repository mismatch: bound to {declared_source} "
            f"but current repo is {s_root} (alien repository marker)"
        )

    # 11. Candidate Containment
    if not is_path_in_tree(p, declared_sandbox):
        raise SandboxError(
            f"candidate path {p} is outside declared sandbox root {declared_sandbox}"
        )

    # 12. Container Family and Structural Validation
    if is_path_in_tree(declared_container, s_root):
        raise SandboxError(f"container root is inside source repository: {declared_container}")

    if declared_container == Path(declared_container.anchor) or len(declared_container.parts) < 2:
        raise SandboxError(f"refuse filesystem root container root: {declared_container}")

    # 13. Reject Bare Container Root
    if p == declared_container:
        raise SandboxError(f"refuse bare container root: {p}")

    category = data["container_category"]
    if category == "system_runner":
        if declared_container.name != RUNNER_CONTAINER_NAME:
            raise SandboxError(f"system runner container name mismatch: {declared_container.name}")
    elif category == "project_temp":
        has_temp_ancestor = declared_container.name == PROJECT_TEMP_NAME or any(
            part == PROJECT_TEMP_NAME for part in declared_container.parts
        )
        if not has_temp_ancestor:
            raise SandboxError(
                f"project temp container lacks '000 temp' in path: {declared_container}"
            )
    elif category == "nested_child":
        if not is_owned_sandbox(declared_container, source_root=s_root):
            raise SandboxError(
                f"nested_child container root is not an owned sandbox: {declared_container}"
            )
    else:
        raise SandboxError(f"unknown or unauthorized container category: {category}")

    return declared_sandbox


def is_owned_sandbox(
    candidate: str | Path,
    *,
    source_root: Path | None = None,
) -> bool:
    """Boolean helper querying sandbox ownership validity."""
    try:
        verify_sandbox_ownership(candidate, source_root=source_root)
        return True
    except (SandboxError, Exception):
        return False
