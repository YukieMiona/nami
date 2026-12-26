"""The first page, done as a new person does it: the line of README.md is pasted in a terminal, word for word, and each
question of the setup gets the answer that the page tells. Then she must start and answer in the group.

    sudo python3 tests/eval/first_page.py README.md [IMAGE]

It needs a Linux host with Docker and no bot on it: it starts the container `nami` and writes `/root/nami`. IMAGE replaces
the image of the line. The workflow `image.yml` runs it for each new image.

Telegram and the model are fake: `api.telegram.org` and `api.deepseek.com` go to this program. A `docker` in front of the
real one gives the containers the two names and the certificate. The line itself does not change.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import select
import shutil
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

TOKEN, KEY = "1234567890:" + "Ab3_-" * 7, "sk-" + "trial0" * 5
CHAT = {"id": -1001234567890, "type": "supergroup", "title": "Trial group"}
ANN = {"id": 1001, "is_bot": False, "first_name": "Ann", "language_code": "en"}
ME = {"id": 1234567890, "is_bot": True, "first_name": "Nami", "username": "trial_nami_bot", "can_join_groups": True,
      "supports_inline_queries": False}
# aiogram requires each field that the real getMe gives.
ME.update(dict.fromkeys(("supports_guest_queries", "needs_inline_query_location", "can_connect_to_business", "has_main_web_app",
                         "has_topics_enabled", "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
                         "supports_join_request_queries"), False))
EVIL, EVE = {"id": -1009999999999, "type": "supergroup", "title": "Other group"}, {"id": 666, "is_bot": False, "first_name": "Eve"}
reads, updates, sent, asked, lock = [False], [], [], [], threading.Lock()


def update(**body):
    with lock:
        updates.append({"update_id": 100 + len(updates), **body})


def join(chat, person):
    old, new = ({"user": ME, "status": s} for s in ("left", "member"))
    update(my_chat_member={"chat": chat, "from": person, "date": int(time.time()), "old_chat_member": old, "new_chat_member": new})


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def answer(self, data, code=200, kind="application/json"):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(data)))):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        raw, kind = self.rfile.read(int(self.headers.get("Content-Length") or 0)), self.headers.get("Content-Type", "")
        if "json" in kind:
            return json.loads(raw or b"{}")
        if "urlencoded" in kind:
            return {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        parts = (p.partition(b"\r\n\r\n") for p in raw.split(b"\r\n--"))
        return {re.search(rb'name="([^"]+)"', h)[1].decode(): v.decode("utf-8", "replace") for h, _, v in parts
                if b'name="' in h and b"filename" not in h}

    def do_POST(self):
        data = self.body()
        (self.model if "deepseek" in self.headers.get("Host", "") else self.telegram)(data)

    do_GET = do_POST

    def telegram(self, data):
        token, _, method = self.path[len("/bot"):].partition("/")
        if token != TOKEN:
            return self.answer({"ok": False, "error_code": 401, "description": "Unauthorized"}, 401)
        result = True
        if method == "getMe":
            result = {**ME, "can_read_all_group_messages": reads[0]}
        elif method == "getUpdates":
            offset, end = int(data.get("offset") or 0), time.time() + min(int(data.get("timeout") or 0), 10)
            while True:
                with lock:
                    if offset > 0:
                        updates[:] = [{} if u and u["update_id"] < offset else u for u in updates]
                    live = [u for u in updates if u]
                result = live[offset:] if offset < 0 else live
                if result or time.time() >= end:
                    break
                time.sleep(0.2)
        elif method == "getMyName":
            result = {"name": "Nami"}
        elif method == "getChat":
            result = {**CHAT, "accent_color_id": 0, "max_reaction_count": 11, "accepted_gift_types": {}}
        elif method.startswith(("send", "edit")):
            with lock:
                sent.append({"method": method, "chat_id": str(data.get("chat_id")), "text": str(data.get("text") or "")})
            result = {"message_id": 5000 + len(sent), "from": ME, "chat": CHAT, "date": int(time.time()), "text": data.get("text") or ""}
        self.answer({"ok": True, "result": result})

    def model(self, data):
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self.answer({"error": {"message": "Authentication Fails"}}, 401)
        asked.append(data.get("model"))
        text = "Yes, I am here."
        base = {"id": "trial", "created": int(time.time()), "model": data.get("model") or "trial"}
        use = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if data.get("stream"):
            rows = [{**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": d, "finish_reason": f}], **u}
                    for d, f, u in (({"role": "assistant", "content": text}, None, {}), ({}, "stop", {"usage": use}))]
            return self.answer("".join(f"data: {json.dumps(r)}\n\n" for r in rows).encode() + b"data: [DONE]\n\n", kind="text/event-stream")
        self.answer({**base, "object": "chat.completion", "usage": use,
                     "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})


bad: list[str] = []


def check(name, good, detail=""):
    print(("OK    " if good else "BAD   ") + name + ("" if good else f"   {detail}"), flush=True)
    if not good:
        bad.append(name)


class Terminal:
    """One shell in a terminal. `until` waits for a text on the screen, `type` types a line."""

    def __init__(self, line, env):
        import pty

        self.screen, self.seen = "", 0
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvpe("bash", ["bash", "-c", line], env)

    def read(self, wait):
        if select.select([self.fd], [], [], wait)[0]:
            try:
                self.screen += re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", os.read(self.fd, 65536).decode("utf-8", "replace"))
                return True
            except OSError:
                return False
        return True

    def until(self, text, limit=60):
        end = time.time() + limit
        while text not in self.screen[self.seen:]:
            if time.time() > end or not self.read(0.3):
                print(self.screen)
                sys.exit(f"RESULT: FAIL   the screen has no {text!r}")
        self.seen = self.screen.index(text, self.seen) + len(text)

    def type(self, text):
        time.sleep(0.3)
        os.write(self.fd, (text + "\r").encode())

    def end(self, limit=300):
        end = time.time() + limit
        while time.time() < end and self.read(0.3):
            pass
        return os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])


def install_line(path):
    lines = [r for r in pathlib.Path(path).read_text(encoding="utf-8").splitlines() if r.startswith("cd ~; mkdir nami;")]
    if len(lines) != 1:
        sys.exit(f"Expected one install line in {path}, got {len(lines)}")
    return lines[0]


def check_answers(folder, locale):
    values = dict(r.split("=", 1) for r in (folder / ".env").read_text(encoding="utf-8").splitlines() if "=" in r and not r.startswith("#"))
    for name, want in (("TG_BOT_TOKEN", TOKEN), ("LLM_API_KEY", KEY), ("ALLOWED_CHAT_IDS", str(CHAT["id"])), ("OWNER_IDS", str(ANN["id"])), ("BOT_LOCALE", locale)):
        check(f"{name} is in .env", values.get(name) == want)


def open_group(number):
    join(CHAT, ANN)
    update(message={"message_id": 10, "from": ANN, "chat": CHAT, "date": int(time.time()), "text": f"/start@{ME['username']} {number}"})


def main() -> None:
    if pathlib.Path("/root/nami").exists() or subprocess.run(["docker", "inspect", "nami"], capture_output=True).returncode == 0:
        sys.exit("This host has a bot already: /root/nami or the container nami. Use a clean host.")
    line, image = install_line(sys.argv[1]), (sys.argv[2:] or [""])[0]
    if image:
        line = line.replace("ghcr.io/yukiemiona/nami ", image + " ")
    print("line:", line)

    work = pathlib.Path("/tmp/first-page")
    shutil.rmtree(work, ignore_errors=True)
    (work / "bin").mkdir(parents=True)
    ca, key = work / "ca.pem", work / "key.pem"
    names = ("api.telegram.org", "api.deepseek.com")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", key, "-out", ca, "-subj",
                    "/CN=trial", "-addext", "subjectAltName=" + ",".join(f"DNS:{n}" for n in names)], check=True, capture_output=True)
    ca.chmod(0o644)
    trust = f"{ca}:/usr/local/lib/python3.15/site-packages/certifi/cacert.pem:ro"
    hosts = " ".join(f"--add-host {n}:host-gateway" for n in names)
    override = "services:\n  nami:\n" + (f"    image: {image}\n" if image else "") + f"    volumes: ['{trust}']\n    extra_hosts: {json.dumps([n + ':host-gateway' for n in names])}\n"
    (work / "override.yml").write_text(override)
    shim, real = work / "bin" / "docker", shutil.which("docker")
    shim.write_text(f'#!/bin/bash\nif [ "$1" = run ]; then shift; exec {real} run {hosts} -v {trust} "$@"; fi\n'
                    f'if [ "$1 $2" = "compose up" ]; then cp {work}/override.yml docker-compose.override.yml; fi\nexec {real} "$@"\n')
    shim.chmod(0o755)
    env = {**os.environ, "HOME": "/root", "PATH": f"{work}/bin:{os.environ['PATH']}", "TERM": "xterm"}

    # Only the address of `host-gateway`: a hosted runner can have a program of its own on 127.0.0.2:443.
    gateway = subprocess.run(["docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}"], check=True, capture_output=True, text=True).stdout.strip()
    server = ThreadingHTTPServer((gateway, 443), Fake)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ca, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    print("== the line, the first time")
    began = time.time()
    t = Terminal(line, env)
    t.until("4 ? ", 600)
    print(f"the first question after {time.time() - began:.0f} s")
    t.type("1")
    for text in ("wrong", TOKEN):
        t.until("Paste the code")
        t.type(text)
    t.until("skip")
    reads[0] = True
    t.type("")
    t.until("I wait")
    # A stranger adds the bot to another group at this moment, and the person presses Enter too early.
    t.type("")
    join(EVIL, EVE)
    for text in ("", "n"):
        t.until("Are you Eve")
        time.sleep(1)
        t.type(text)
    t.until("I wait")
    number = re.search(r"startgroup=(\w+)", t.screen)[1]
    open_group(number)
    t.until("Are you Ann")
    t.type("")
    for text in ("sk-wrong", KEY + " "):  # A paste can end with a space.
        t.until("Paste the key")
        t.type(text)
    t.until("Time:")
    t.type(time.strftime("%H:%M", time.gmtime(time.time() + 8 * 3600)))
    t.until("Right?")
    t.type("")
    code = t.end()
    print(t.screen)
    check("the line ends with no error", code == 0, code)
    check("the screen shows no secret", TOKEN not in t.screen and KEY not in t.screen)

    folder = pathlib.Path("/root/nami")
    check_answers(folder, "en")
    check("only the owner can read .env", (folder / ".env").stat().st_mode & 0o777 == 0o600)
    check("the bot can write its data", (folder / "data").stat().st_uid == 10001)

    print("== she is in the group")
    status = ["docker", "inspect", "-f", "{{.State.Health.Status}}", "nami"]
    for _ in range(60):
        if subprocess.run(status, capture_output=True, text=True).stdout.strip() == "healthy":
            break
        time.sleep(3)
    check("she is healthy", subprocess.run(status, capture_output=True, text=True).stdout.strip() == "healthy")
    text = f"@{ME['username']} hello"
    update(message={"message_id": 11, "from": ANN, "chat": CHAT, "date": int(time.time()), "text": text,
                    "entities": [{"type": "mention", "offset": 0, "length": len(ME["username"]) + 1}]})
    for _ in range(60):
        if any("Yes, I am here" in s["text"] for s in sent):
            break
        time.sleep(1)
    check("she answers", any(s["chat_id"] == str(CHAT["id"]) and "Yes, I am here" in s["text"] for s in sent), sent[-5:])
    log = subprocess.run(["docker", "logs", "nami"], capture_output=True, text=True)
    log = log.stdout + log.stderr
    check("the log has 'Batch taken'", "Batch taken" in log)
    check("the log has no ERROR line", not re.search(r"\bERROR\b", log))

    print("== the same line again: Enter keeps each answer")
    subprocess.run(["docker", "compose", "down"], cwd=folder, env=env, check=True, capture_output=True)
    before = (folder / ".env").read_bytes()
    t = Terminal(line, env)
    t.until("4 ? ")
    t.type("")
    for _ in range(4):      # the bot, the group, the model, the time
        t.until("Press Enter to keep it")
        t.type("")
    code = t.end()
    print(t.screen)
    check("the second time ends with no error", code == 0, code)
    check("the answers are the same", (folder / ".env").read_bytes() == before)
    print("== the log of the container")
    print("\n".join(r for r in log.splitlines() if " DEBUG " not in r)[-6000:])
    print("RESULT:", "FAIL " + ", ".join(bad) if bad else "PASS")
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
