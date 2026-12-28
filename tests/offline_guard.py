"""Offline Security Guard (Offline Guard).

Application-level offline security guard based on Python audit hooks (sys.addaudithook)
and standard library interception, preventing accidental external network requests,
host credential reads, or source tree contamination during local test execution.

Core mechanisms:
1. Network blocking: intercepts outbound TCP/UDP, DNS queries, and unauthorized loopback traffic;
2. Windows stdlib asyncio IPC: permits self-pipe wake-up socketpairs within the same process;
3. AF_UNIX local IPC: permits UNIX domain sockets only within isolated temporary directories;
4. Credential & database defense: blocks reads/writes to real .env and production bot.db/sqlite files;
5. Subprocess inheritance: GuardedPopen injects offline environment and bootstrap hooks into child processes,
   enforcing fail-closed blocking on flags that attempt to bypass audit hooks (-S, -I, -E, -BS, etc.);
6. Dynamic dependency inheritance: preserves legitimate third-party dependencies across child processes.
"""

from __future__ import annotations

import asyncio.proactor_events
import asyncio.selector_events
import inspect
import os
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import sysconfig
import threading
import urllib.parse
from pathlib import Path
from typing import Any

# Extract code objects for Windows stdlib asyncio event loop self-pipe
IPC_CODES = set()
for _mod in (asyncio.proactor_events, asyncio.selector_events):
    for _, _cls in inspect.getmembers(_mod, inspect.isclass):
        if hasattr(_cls, "_make_self_pipe"):
            IPC_CODES.add(_cls._make_self_pipe.__code__)

_guard_state = threading.local()
_guard_installed = False

_orig_socket = socket.socket
_orig_connect = socket.socket.connect
_orig_bind = socket.socket.bind
_orig_accept = socket.socket.accept
_orig_listen = socket.socket.listen
_orig_popen = subprocess.Popen

DB_BLOCKED_NAMES = ("bot.db", "bot.sqlite", "bot.sqlite3")


def _deny(label: str) -> None:
    sys.stderr.write(f"OFFLINE_GUARD_BLOCK: {label}\n")
    raise PermissionError(f"OFFLINE_GUARD_BLOCK: {label}")


def get_source_root(env: dict[str, str] | None = None) -> Path:
    """Get project code root directory (BOT_ROOT)."""
    bot_root = (env.get("BOT_ROOT") if env else None) or os.environ.get("BOT_ROOT")
    if bot_root:
        return Path(bot_root).resolve()
    return Path(__file__).resolve().parent.parent


def is_path_in_tree(target: Path, tree_root: Path) -> bool:
    """Determine whether target path is within tree_root directory tree."""
    try:
        target.resolve().relative_to(tree_root.resolve())
        return True
    except (ValueError, RuntimeError):
        return False


try:
    from ops import sandbox_paths  # type: ignore
except ImportError:
    try:
        import sandbox_paths
    except ImportError:
        sandbox_paths = None


def get_allowed_temp_roots() -> list[Path]:
    """Get list of all permitted temporary directory roots."""
    return []


def is_in_temp_roots(target: Path) -> bool:
    """Check whether target is in permitted sandbox root and outside code root."""
    target_res = target.resolve()
    source_root = get_source_root()

    # 1. Source exclusion priority (mandatory fail-closed)
    if is_path_in_tree(target_res, source_root):
        return False

    # 2. Delegate sandbox ownership validation to sandbox_paths
    # Unregistered sandbox paths fail-closed
    return bool(sandbox_paths is not None and sandbox_paths.is_owned_sandbox(target_res, source_root=source_root))

def parse_db_or_file_target(val: Any) -> Path | None:
    """Resolve file path or SQLite URI, normalizing symlinks and relative paths."""
    if not isinstance(val, (str, bytes, os.PathLike)):
        return None
    s = os.fsdecode(val) if isinstance(val, (bytes, os.PathLike)) else str(val)
    if s == ":memory:":
        return None

    # Parse SQLite URI (file:path?mode=...)
    if s.startswith("file:"):
        stripped = s[5:]
        if stripped.startswith("///"):
            stripped = stripped[2:]
        elif stripped.startswith("//localhost/"):
            stripped = stripped[11:]
        elif stripped.startswith("//"):
            stripped = stripped[1:]
        if "?" in stripped:
            stripped = stripped.split("?", 1)[0]
        decoded = urllib.parse.unquote(stripped)
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        s = decoded

    try:
        p = Path(s)
        if not p.is_absolute():
            p = (get_source_root() / p)
        return p.resolve()
    except Exception:
        return None


def _is_blocked_db_name(name_lower: str) -> bool:
    """Check whether filename matches production database names or sidecars."""
    for b in DB_BLOCKED_NAMES:
        if name_lower == b or name_lower.startswith(f"{b}-") or name_lower.startswith(f"{b}."):
            return True
    return False


def local_socketpair(family=None, type=socket.SOCK_STREAM, proto=0):
    """Permit stdlib asyncio self-pipe socketpair emulation."""
    caller_frame = sys._getframe(1)
    if caller_frame.f_code not in IPC_CODES:
        _deny("socketpair unauthorized outside stdlib asyncio self-pipe")
    if family not in (None, socket.AF_INET) or type != socket.SOCK_STREAM or proto not in (0, socket.IPPROTO_TCP):
        _deny("unsupported socketpair parameters")

    listener = _orig_socket(socket.AF_INET, socket.SOCK_STREAM)
    client = server = None
    _guard_state.pair = {"listener": listener}
    try:
        _orig_bind(listener, ("127.0.0.1", 0))
        _orig_listen(listener, 1)
        addr = listener.getsockname()
        client = _orig_socket(socket.AF_INET, socket.SOCK_STREAM)
        _guard_state.pair.update(client=client, address=addr)
        _orig_connect(client, addr)
        server, _ = _orig_accept(listener)
        return server, client
    except BaseException:
        if client is not None:
            client.close()
        if server is not None:
            server.close()
        raise
    finally:
        _guard_state.pair = None
        listener.close()


def audit_hook(name: str, args: tuple[Any, ...]) -> None:
    """System-level audit hook callback."""
    if getattr(_guard_state, "in_hook", False):
        return
    _guard_state.in_hook = True
    try:
        _audit_hook_core(name, args)
    finally:
        _guard_state.in_hook = False


def _audit_hook_core(name: str, args: tuple[Any, ...]) -> None:
    if name.startswith("socket.") and name != "socket.__new__":
        pair = getattr(_guard_state, "pair", None)
        # Permit internal local_socketpair listening and self-connect
        if name == "socket.bind" and pair and args[0] is pair.get("listener") and args[1] == ("127.0.0.1", 0):
            return
        if name == "socket.connect" and pair and args[0] is pair.get("client") and args[1] == pair.get("address"):
            return
        if name == "socket.listen" and pair and args[0] is pair.get("listener"):
            return

        # AF_UNIX IPC check: permit only paths within isolated temporary root
        if name in ("socket.bind", "socket.connect"):
            sock = args[0]
            if hasattr(socket, "AF_UNIX") and getattr(sock, "family", None) == socket.AF_UNIX:
                addr = args[1]
                if isinstance(addr, (str, bytes, os.PathLike)):
                    p = Path(os.fsdecode(addr)).resolve()
                    if is_in_temp_roots(p):
                        return
                    _deny(f"AF_UNIX path outside allowed temp root: {p}")

        _deny(f"network {name}")

    elif name == "open":
        p = parse_db_or_file_target(args[0])
        if p is not None:
            if is_in_temp_roots(p):
                return
            name_lower = p.name.lower()
            if (name_lower == ".env" or name_lower.startswith(".env.")) and name_lower != ".env.example":
                _deny(".env credential file access")
            if _is_blocked_db_name(name_lower) and is_path_in_tree(p, get_source_root()):
                _deny("production database direct access")

    elif name == "sqlite3.connect":
        p = parse_db_or_file_target(args[0])
        if p is not None:
            if is_in_temp_roots(p):
                return
            name_lower = p.name.lower()
            if _is_blocked_db_name(name_lower) and is_path_in_tree(p, get_source_root()):
                _deny("production database sqlite connect")


def collect_dependency_paths(
    repo_root: Path | str | None = None,
    extra_paths: list[str] | None = None,
) -> list[str]:
    """Collect legitimate dependency and bootstrap paths from current process."""
    stdlib_roots = [Path(sysconfig.get_path(k)).resolve() for k in ("stdlib", "platstdlib")]
    interpreter_roots = {Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve(), Path(sys.executable).resolve().parent}
    socket_extension = getattr(sys.modules.get("_socket"), "__file__", None)
    if socket_extension:
        stdlib_roots.append(Path(socket_extension).resolve().parent)
    py_paths: list[str] = []
    seen: set[str] = set()

    def _add(p_str: str | Path | None, *, required: bool = False) -> None:
        if not p_str:
            return
        try:
            resolved = Path(p_str).resolve()
            is_stdlib = resolved in interpreter_roots
            for stdlib_root in stdlib_roots:
                if resolved.is_relative_to(stdlib_root):
                    parts = resolved.relative_to(stdlib_root).parts
                    is_stdlib |= not parts or parts[0] in sys.stdlib_module_names
            if is_stdlib and not required:
                return
            p_res = str(resolved)
            if p_res not in seen and os.path.isdir(p_res):
                seen.add(p_res)
                py_paths.append(p_res)
        except Exception:
            pass

    # 1. Bootstrap and repository root directories
    r_root = Path(repo_root).resolve() if repo_root else get_source_root()
    _add(r_root / "tests", required=True)
    _add(r_root, required=True)

    # 2. Extra explicit dependency paths
    if extra_paths:
        for ep in extra_paths:
            _add(ep)

    # 3. Retain real dependency directories, filter host stdlib
    for p in sys.path:
        if not p:
            continue
        try:
            p_res = Path(p).resolve()
            if p_res.name.lower() in ("tests", "suites"):
                continue
            if repo_root and p_res != r_root and (p_res / "tests").is_dir():
                continue
        except Exception:
            pass
        _add(p)

    # 4. Dynamically preserve package directories of loaded third-party modules
    internal_mods = frozenset({
        "tests", "guard_bootstrap", "offline_guard", "sitecustomize",
        "conftest", "manifest", "runner_policy", "run_all", "test_suites"
    })
    module_roots: set[str] = set()
    for name, mod in list(sys.modules.items()):
        root_name = name.split(".")[0]
        if name.startswith("_") or root_name in internal_mods | sys.stdlib_module_names | module_roots:
            continue
        module_roots.add(root_name)
        root_module = sys.modules.get(root_name, mod)
        try:
            package_paths = getattr(root_module, "__path__", None)
            if package_paths is not None:
                for package_path in package_paths:
                    _add(Path(package_path).parent)
            else:
                module_file = getattr(root_module, "__file__", None)
                if module_file and isinstance(module_file, str):
                    _add(Path(module_file).parent)
        except Exception:
            pass

    return py_paths


def check_python_cmd_flags(cmd_args: Any, executable: Any = None) -> None:
    """解析 CPython 命令行选项，对试图规避离线守卫的危险参数执行 fail-closed 阻断。
    
    严格遵循 CPython 选项边界：
    - 组合参数（如 -BS, -ES, -IB）与独立参数（-S, -I, -E）一律阻断；
    - -s 仅禁用 USER site-packages，PYTHONPATH/sitecustomize 仍然有效，允许安全保留；
    - 遇到 --、-、-c、-m 或脚本文件名时立即终止解释器选项扫描，停止向后扫描参数与代码；
    - -W 与 -X 参数属于附带值，不作为单字符选项拆解；
    - 原生二进制命令（git / sh）不包含 Python 审计机制，如实放行并不作假安全声明。
    """
    if isinstance(cmd_args, (list, tuple)):
        tokens = [str(x) for x in cmd_args]
    elif isinstance(cmd_args, str):
        try:
            tokens = shlex.split(cmd_args, posix=False)
        except Exception:
            tokens = cmd_args.split()
    else:
        tokens = []

    if not tokens:
        return

    exe = str(executable) if executable else tokens[0]
    exe_name = Path(exe).name.lower()
    is_python = "python" in exe_name or exe_name.startswith("py") or exe_name == Path(sys.executable).name.lower()
    if not is_python:
        return

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--" or tok == "-":
            break
        if not tok.startswith("-"):
            break
        if tok == "-c" or tok.startswith("-c"):
            break
        if tok == "-m" or tok.startswith("-m"):
            break
        if tok in ("-W", "-X"):
            idx += 2
            continue
        if tok.startswith("-W") or tok.startswith("-X"):
            idx += 1
            continue
        if tok.startswith("--check-hash-based-pycs"):
            idx += 2 if tok == "--check-hash-based-pycs" else 1
            continue
        if tok.startswith("--"):
            idx += 1
            continue

        # Short option combinations (e.g. -BS, -ES, -IB, -S, -I, -E)
        flags = tok[1:]
        for ch in flags:
            if ch in ("S", "I", "E"):
                _deny(f"Python flag {tok!r} (containing {ch!r}) bypassing offline_guard is prohibited (fail-closed)")
        idx += 1


def check_decoder_limit(cmd_args: Any, stderr: Any = None) -> None:
    """Refuse a run of ffmpeg or ffprobe from `app/` with no memory limit for the process (where the computer has the programs for
    it), or with an input that has no frame limit, no list of formats or no list of protocols. `clip_frames.media_command` gives
    all of them: a file decides how much memory they take, and with no list it chooses what reads it.
    A file also decides how much error text there is, so a run keeps none (`clip_frames.QUIET`), or only its end
    (`clip_frames.run_for_errors`). With no `stderr`, or with `stderr=STDOUT`, the text goes to a place with no limit."""
    words = [str(word) for word in cmd_args] if isinstance(cmd_args, (list, tuple)) else []
    names = [Path(word).stem.lower() for word in words]
    start = next((at for at, name in enumerate(names) if name in ("ffmpeg", "ffprobe") and (not at or words[at - 1] == "--")), None)
    app, frame = str(get_source_root() / "app") + os.sep, sys._getframe(1)
    while frame is not None and not frame.f_code.co_filename.startswith(app):
        frame = frame.f_back
    if start is None or frame is None:
        return
    limits = {"choom", "prlimit"}
    unlimited = not limits <= set(names[:start]) and all(map(shutil.which, limits))
    listed = {words.count(option) for option in ("-max_pixels", "-format_whitelist", "-protocol_whitelist")}
    if unlimited or listed != {words.count("-i")} or "-i" not in words:
        _deny(f"{names[start]} from {frame.f_code.co_filename} has no memory limit, no -max_pixels or no list of formats; use clip_frames.media_command")
    if stderr != subprocess.DEVNULL and (stderr, frame.f_code.co_name) != (subprocess.PIPE, "run_for_errors"):
        _deny(f"{names[start]} from {frame.f_code.co_filename} keeps its error text in the memory of the bot; use clip_frames.QUIET")


def inject_mock_credentials(env: dict[str, str]) -> None:
    """Inject synthetic test credentials and mock endpoints."""
    env["TG_BOT_TOKEN"] = "123456:MOCK_TOKEN_FOR_TESTS"
    env["LLM_API_KEY"] = "sk-mock-key-for-unit-tests"
    env["LLM_FALLBACK_API_KEY"] = "sk-mock-fallback-key-for-unit-tests"
    env["ALLOWED_CHAT_IDS"] = "-100999001"
    env["OWNER_IDS"] = "999999001"
    env["LLM_BASE_URL"] = "http://mock-llm.local/v1"
    env["LLM_FALLBACK_BASE_URL"] = "http://mock-llm.local/v1"
    env["LLM_FALLBACK_MODEL"] = "mock-fallback-model"


class GuardedPopen(_orig_popen):
    """Popen wrapper ensuring child processes inherit offline security guards."""
    def __init__(self, *args, **kw):
        # 1. Check Python options, blocking flags that bypass hooks (-S, -I, -E, etc.)
        cmd_args = kw.get("args") if "args" in kw else (args[0] if args else [])
        check_python_cmd_flags(cmd_args, kw.get("executable"))
        check_decoder_limit(cmd_args, kw.get("stderr"))

        # 2. Environment sanitization and guard bootstrap propagation
        env = dict(kw.get("env") if kw.get("env") is not None else os.environ)
        source_root = get_source_root(env)

        # Sanitize all credentials, tokens, and network proxies
        for k in list(env.keys()):
            uk = k.upper()
            if uk in {
                "LLM_FALLBACK_API_KEY",
                "SOCKS_PROXY",
                "OWNER_IDS",
                "TG_BOT_TOKEN",
                "BOT_TOKEN",
                "TELEGRAM_BOT_TOKEN",
                "TELEGRAM_TOKEN",
                "LLM_API_KEY",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "GEMINI_API_KEY",
                "DEEPSEEK_API_KEY",
                "DATABASE_URL",
                "PRIVATE_KEY",
            } or any(pat in uk for pat in (
                "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PROXY", "AUTH",
                "CREDENTIAL", "KEY", "FALLBACK", "OWNER_ID", "ADMIN_ID"
            )):
                env.pop(k, None)

        # Inject synthetic mock credentials
        inject_mock_credentials(env)

        # Base operating system variables (Windows/Linux)
        for os_var in (
            "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
            "PATHEXT", "TEMP", "TMP", "USERPROFILE", "APPDATA",
            "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "OS"
        ):
            if os_var in os.environ and os_var not in env:
                env[os_var] = os.environ[os_var]

        # Dynamically collect and construct PYTHONPATH
        existing_pp = env.get("PYTHONPATH", "")
        extra_pp = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else None
        dep_paths = collect_dependency_paths(source_root, extra_paths=extra_pp)

        env["PYTHONPATH"] = os.pathsep.join(dep_paths)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        kw["env"] = env
        super().__init__(*args, **kw)


def install_guard() -> None:
    """Activate offline security guard in current Python process."""
    global _guard_installed
    if _guard_installed:
        return
    _guard_installed = True

    socket.gethostname = lambda: "tg-bot-test-offline"
    socket.socketpair = local_socketpair
    sys.addaudithook(audit_hook)
    subprocess.Popen = GuardedPopen


if __name__ == "__main__":
    install_guard()
    if len(sys.argv) > 1:
        target_script = sys.argv[1]
        sys.argv = sys.argv[1:]
        runpy.run_path(target_script, run_name="__main__")
