"""Run the shared install line in Windows PowerShell 5.1. Simulate Docker run and up, Telegram and the model."""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import first_page as page

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = "docker-compose.yml"
IMAGE = "ghcr.io/yukiemiona/nami"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def screen():
    """Read the actual console buffer. Never print the buffer: it includes the typed answers."""
    api = ctypes.windll.kernel32
    api.CreateFileW.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(api.CreateFileW("CONOUT$", 0x80000000, 3, None, 3, 0, None))
    try:
        info = (ctypes.c_short * 11)()
        require(api.GetConsoleScreenBufferInfo(handle, info), "console information")
        width, last = info[0], info[3]
        row, count = ctypes.create_unicode_buffer(width), ctypes.c_ulong()
        lines = []
        for y in range(last + 1):
            require(api.ReadConsoleOutputCharacterW(handle, row, width, y << 16, ctypes.byref(count)), "console output")
            lines.append(row[:count.value].rstrip())
        return "".join(lines).replace("\0", "")
    finally:
        api.CloseHandle(handle)


def enter(answers):
    """Queue Unicode key events. Enter ends each line with CRLF in the Windows console."""
    import msvcrt

    require(sys.stdin.isatty() and sys.stdout.isatty(), "setup needs a real console")
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    keys = "".join(answer + "\r" for answer in answers)
    events = b"".join(struct.pack("<HxxiHHHHi", 1, down, 1, 13 if c == "\r" else 0, 0, ord(c), 0)
                      for c in keys for down in (1, 0))
    count = ctypes.c_ulong()
    require(ctypes.windll.kernel32.WriteConsoleInputW(handle, events, len(keys) * 2, ctypes.byref(count))
            and count.value == len(keys) * 2, "console input")


def setup_console():
    """The temporary sitecustomize calls this before Python starts app.setup."""
    import httpx

    from app.i18n import t

    def offline(event, args):
        if event == "socket.connect" and args[1][0] not in ("127.0.0.1", "::1"):
            raise RuntimeError("unexpected network connection")

    sys.addaudithook(offline)
    mode = os.environ["PASTE"]
    target = Path(os.environ["RECORD"])

    class Reply(page.Fake):
        def __init__(self, request):
            self.path, self.headers = request.url.path, request.headers

        def answer(self, data, code=200, kind="application/json"):
            self.response = httpx.Response(code, content=data if isinstance(data, bytes) else json.dumps(data),
                                           headers={"Content-Type": kind})
            return self.response

    def telegram(client, request, **kwargs):
        data = json.loads(request.content)
        if request.url.path.endswith("/getUpdates") and data.get("timeout"):
            if mode == "stop":
                raise KeyboardInterrupt
            page.open_group(re.search(r"startgroup=(\d+)", screen())[1])
        reply = Reply(request)
        reply.telegram(data)
        return reply.response

    async def model(client, request, **kwargs):
        reply = Reply(request)
        reply.model(json.loads(request.content))
        return reply.response

    httpx.Client.send, httpx.AsyncClient.send = telegram, model
    page.reads[0] = True
    answers = ["2", page.TOKEN + " "] if mode != "resume" else ["", ""]
    if mode == "again":
        answers = [""] * 5
    elif mode != "stop":
        clock = time.strftime("%H:%M", time.gmtime(time.time() + 8 * 3600))  # As the page says: what the clock shows.
        answers.extend(["", page.KEY, clock, ""])
    enter(answers)

    @atexit.register
    def result():
        text = screen()
        # Record signals only, never the console contents or the synthetic credentials.
        # The start of each text is enough: the console wraps a long line. The welcome has left the screen buffer by now.
        signals = [t(name, locale="zh").strip()[:8] in text for name in ("setup_stopped", "setup_done")]
        signals.append(len(page.asked))
        target.with_suffix(".screen").write_text(json.dumps(signals))


def docker(args):
    """Record only the environment fields that determine the destination and setup result."""
    home = Path(os.environ["USERPROFILE"])
    record = Path(os.environ["RECORD"])
    here = Path.cwd()
    ready = (here / COMPOSE).is_file() and (here / ".env").is_file()
    with record.open("a", encoding="utf-8") as log:
        log.write(json.dumps([args, str(here), str(home), os.environ["PASTE"], ready]) + "\n")
    if args[:1] == ["compose"]:
        if not ready:
            return 1
        # Parse the generated files with Compose itself. No daemon, pull or container start.
        config = subprocess.run([os.environ["COMPOSE_CLI"], "compose", "config", "--format", "json"], capture_output=True)
        require(config.returncode == 0, "compose config")
        service = json.loads(config.stdout)["services"]["nami"]
        require(service["image"] == IMAGE + ":latest" and service["environment"]["TG_BOT_TOKEN"] == page.TOKEN,
                "Compose did not load the image and bot settings")
        return 0
    require(args[:6] == ["run", "-it", "--rm", "-u", "0", "-v"] and args[7:] == [IMAGE, "python", "-m", "app.setup"],
            f"docker run arguments: {len(args)}")
    source, sep, target = args[6].rpartition(":")
    folder = Path(source)
    # PowerShell can expand a short Windows path from the environment to the long name.
    require(sep and target == "/setup" and folder.is_absolute() and folder.samefile(home / "nami"),
            f"incorrect mount: {args[6]!a}")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [record.parent, Path(__file__).parent, ROOT])))
    process = subprocess.run([sys.executable, "-m", "app.setup", folder], cwd=ROOT, env=env,
                             creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=30)
    record.with_suffix(".exit").write_text(str(process.returncode))
    if process.returncode not in (0, 130):
        print("Setup exit:", process.returncode, flush=True)
        for suffix in (".failure", ".screen"):
            if record.with_suffix(suffix).exists():
                print(suffix, record.with_suffix(suffix).read_text(), flush=True)
    return process.returncode


def paste(line, home, mode, cli):
    work = home.parent
    record = work / "calls.jsonl"
    record.write_bytes(b"")
    for suffix in (".exit", ".screen", ".failure"):
        record.with_suffix(suffix).unlink(missing_ok=True)
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), PATH=str(work) + os.pathsep + os.environ["PATH"],
               FIRST_PY=sys.executable, FIRST_TEST=str(Path(__file__).resolve()), RECORD=str(record), PASTE=mode, COMPOSE_CLI=cli)
    script = work / "paste.ps1"
    script.write_text('''if ($PSVersionTable.PSVersion.ToString(2) -ne '5.1') { throw 'Not Windows PowerShell 5.1' }
if ((Get-Command docker).Source -ne (Join-Path (Split-Path $env:RECORD) docker.cmd)) { throw 'Missing docker.cmd' }
if ((Convert-Path ~) -ne $env:USERPROFILE) { throw 'Unexpected home' }
''' + line + '\nexit $LASTEXITCODE\n', encoding="utf-8-sig", newline="\r\n")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", script],
                            env=env, cwd=work, timeout=60)
    stopped = mode == "stop"
    folder = home / "nami"
    calls = [json.loads(row) for row in record.read_text(encoding="utf-8").splitlines()]
    require(len(calls) == 2 and all(Path(c[1]).samefile(folder) and Path(c[2]).samefile(home) and c[3] == mode for c in calls),
            f"calls, folders or environment: {len(calls)}")
    require(calls[0][0][0] == "run" and calls[1][0] == ["compose", "up", "-d"], "command order")
    require(calls[1][4] == (not stopped) and result.returncode == int(stopped), "Compose readiness and exit")
    require(record.with_suffix(".exit").read_text() == ("130" if stopped else "0"), "setup exit")
    signals = json.loads(record.with_suffix(".screen").read_text())
    require(signals == [stopped, not stopped, 0 if mode in ("stop", "again") else 3], f"console signals: {signals}")
    if stopped:
        require(page.TOKEN.encode() in (folder / ".env").read_bytes() and not (folder / COMPOSE).exists(), "resume state")
    else:
        page.check_answers(folder, "zh")
        require(not page.bad and (folder / "data").is_dir(), "setup answers and data")
    outcome = "stopped, answers saved, no compose file" if stopped else "setup and compose config"
    print(f"OK Windows PowerShell 5.1 {home.name} {mode}: mount, Chinese console, {outcome}", flush=True)


def main():
    cli = shutil.which("docker.exe")
    require(os.name == "nt" and cli, "Run on Windows with the Compose CLI")
    line = page.install_line(ROOT / "README.md")
    require(line == page.install_line(ROOT / "docs/README_CN.md"), "the two install lines differ")
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "docker.cmd").write_text('@"%FIRST_PY%" "%FIRST_TEST%" --docker %*\n@exit /b %errorlevel%\n', encoding="ascii")
        (work / "sitecustomize.py").write_text('''import os, sys, traceback
from pathlib import Path

def report(kind, exc, tb):
    where = [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(tb)]
    Path(os.environ["RECORD"]).with_suffix(".failure").write_text(kind.__name__ + ascii(where))

sys.excepthook = report
try:
    import first_page_windows
    first_page_windows.setup_console()
except BaseException:
    report(*sys.exc_info())
    raise SystemExit(1) from None
''', encoding="ascii")
        for name in ("plain", "two words", "小河", "interrupted"):
            home = work / name
            home.mkdir()
            folder = home / "nami"
            if name == "interrupted":
                paste(line, home, "stop", cli)
                paste(line, home, "resume", cli)
            else:
                paste(line, home, "first", cli)
            require((folder / COMPOSE).read_bytes() == (ROOT / COMPOSE).read_bytes(), "generated compose file")
            files = [folder / ".env", folder / COMPOSE, folder / "data" / "marker"]
            for path in files:
                with path.open("ab") as out:
                    # Setup writes LF in its settings file, also on Windows.
                    out.write(b"# keep me\n" if path.name == ".env" else b"\r\n# keep me\r\n")
            before = [path.read_bytes() for path in files]
            paste(line, home, "again", cli)
            for path, saved in zip(files, before, strict=True):
                require(path.read_bytes() == saved, f"second paste changed {path.name}")
            print(f"OK files unchanged: {home.name}", flush=True)
    print("RESULT: PASS")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--docker"]:
        sys.exit(docker(sys.argv[2:]))
    main()
