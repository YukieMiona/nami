"""The setup program: it asks for each thing that a new owner must give, tests each answer at once, and writes the files
that `docker compose up -d` needs.

    docker run -it --rm -u 0 -v "${PWD}:/setup" ghcr.io/yukiemiona/nami python -m app.setup

It asks only for what no program can find: the token of the bot, the key of the model, and the clock time. Telegram
tells it the rest: the ID of the group and of the owner, and if privacy mode is off. Each good answer goes to `.env` at
once, so a second run keeps it: the person presses Enter.

A stranger can add the bot to a group at each moment. So each link of the setup has a number that is new for each use,
and Telegram gives the number back with the ID of who opened the link: only the person at this terminal has it.

`docker-compose.yml` is the last file, a copy of the file of the repository. So `docker compose up -d` after a run that
did not finish starts nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import secrets
import select
import shutil
import socket
import struct
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import model_settings, provider_keys, settings_table
from .config import (
    DEFAULT_LLM_BASE_URL,
    DEFAULT_LLM_MODEL,
    LLM_EFFORT_DEFAULT,
    LLM_MAX_TOKENS_DEFAULT,
    LLM_PENALTY_DEFAULT,
    EnvFileNotRead,
    read_env_file,
)
from .i18n import t
from .llm import LLMClient
from .local_time import named_zone

TELEGRAM = "https://api.telegram.org"
GUIDE = "https://github.com/YukieMiona/nami"
#: The user of the bot in the container (`Dockerfile`): it must own `data/`.
BOT_UID = 10001
STEPS = 6
LANGUAGES = (("en", "English"), ("zh", "简体中文"), ("zh-tw", "繁體中文"), ("ja", "日本語"))
#: One wait for Telegram, in seconds. After it, the person can press Enter to wait again.
WAIT = 180
#: Telegram sends the number of a link just after the bot joins. With none after this time, somebody added the bot by hand.
LINK_WAIT = 4
#: The most dots that the screen shows for a secret.
DOTS = 40
_TOKEN = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
_PLAIN = re.compile(r"[A-Za-z0-9_./:,+=@%*-]*")
_GROUPS = ("group", "supergroup")
_YES = ("y", "yes", "ok", "是", "是的", "对", "對", "好", "はい", "うん")
_NO = ("n", "no", "否", "不", "不是", "不对", "不對", "いいえ", "いえ")
#: The time zones of the world, in hours from UTC: each full and half hour, and the 3 zones at 45 minutes.
ZONES = (*(k / 2 for k in range(-24, 29)), 5.75, 8.75, 12.75)


class Refused(Exception):
    """Telegram gave an error. `code` is its error code."""

    def __init__(self, code: int) -> None:
        super().__init__(f"Telegram error {code}")
        self.code = code


class Unreachable(Exception):
    """No answer from Telegram."""


class Console:
    """The terminal of the person."""

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def ask(self, prompt: str) -> str:
        """One answer. A paste of several lines (for example the full message of @BotFather) is one answer: a
        terminal gives its lines at once."""
        lines = [input(prompt)]
        while os.name == "posix" and select.select([sys.stdin], [], [], 0.05)[0]:
            lines.append(input())
        return "\n".join(lines).strip()

    def ask_secret(self, prompt: str) -> str:
        """One answer that the screen shows as dots: a person who needs help sends a picture of this window."""
        if os.name != "posix":
            return self.ask(prompt)
        import termios

        print(prompt, end="", flush=True)
        terminal, typed = sys.stdin.fileno(), b""
        before, quiet = termios.tcgetattr(terminal), termios.tcgetattr(terminal)
        quiet[3] &= ~(termios.ECHO | termios.ICANON)
        try:
            termios.tcsetattr(terminal, termios.TCSADRAIN, quiet)
            while not typed.endswith(b"\n") or select.select([terminal], [], [], 0.05)[0]:
                keys, shown = os.read(terminal, 4096), min(len(typed), DOTS)
                if not keys or keys == b"\x04":
                    raise EOFError
                typed = typed[:-1] if keys in (b"\x7f", b"\b") else typed + keys
                dots = min(len(typed), DOTS) - shown
                print("•" * dots if dots > 0 else "\b \b" * -dots, end="", flush=True)
        finally:
            termios.tcsetattr(terminal, termios.TCSADRAIN, before)
            print(flush=True)
        return typed.decode("utf-8", "replace").strip()

    def drop_typed(self) -> None:
        """Forget the keys that the person pressed in a wait, so that they do not answer the next question."""
        if os.name == "posix":
            import termios

            termios.tcflush(sys.stdin, termios.TCIFLUSH)


class Telegram:
    """The Bot API methods that the setup needs. No exception text has the token, which is a part of each URL."""

    def __init__(self, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self._url = f"{TELEGRAM}/bot{token}/"
        self._http = httpx.Client(timeout=httpx.Timeout(15.0, read=40.0), transport=transport)
        self._next = 0

    def call(self, method: str, **params: Any) -> Any:
        try:
            answer = self._http.post(self._url + method, json=params).json()
        except (httpx.HTTPError, ValueError):
            raise Unreachable from None
        if not isinstance(answer, dict) or not answer.get("ok"):
            raise Refused(int(answer.get("error_code") or 0) if isinstance(answer, dict) else 0)
        return answer["result"]

    def forget_updates(self) -> None:
        """Drop what happened before now, also for the next run: the second call tells Telegram that the last update is read."""
        for offset in (-1, None):
            for update in self.call("getUpdates", offset=offset or self._next, timeout=0, allowed_updates=["message", "my_chat_member"]):
                self._next = update["update_id"] + 1

    def updates(self, seconds: float) -> Iterator[dict[str, Any]]:
        """The updates of the bot, for `seconds`, each one time, and an empty one when nothing came for some seconds."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            try:
                new = self.call(
                    "getUpdates", offset=self._next, timeout=int(min(LINK_WAIT, max(1, left))), allowed_updates=["message", "my_chat_member"]
                )
            except Unreachable:  # one lost connection in a wait of minutes
                time.sleep(min(2, left))
                continue
            for update in new:
                self._next = update["update_id"] + 1
                yield update
            if not new:
                yield {}


#: The start of the error of a service that refuses a field of a request.
_REFUSED = ("HTTP 400", "HTTP 422")
#: The tool of the question to the model. Nothing runs it.
_TOOL = {"type": "function", "function": {
    "name": "look_up", "description": "Look up one word.",
    "parameters": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
}}


def ask_model(settings: Mapping[str, str], call: str) -> str:
    """Send one short request as the bot with `settings` does. `call`: `reply`, `tools` (a reply that offers tools) or
    `background` (a call with the switch that turns thinking off). Gives "" when the model answered, else the error."""
    def number(name: str, default: float) -> float:
        # As at the start of the bot, a text that is no number counts as not set.
        with contextlib.suppress(ValueError):
            if math.isfinite(value := float(settings.get(name) or default)):
                return value
        return default

    stream = call == "reply" and settings.get("STREAM_ENABLED", "").lower() not in ("0", "false", "no", "off")

    async def ping() -> str:
        client = LLMClient(
            api_key=settings["LLM_API_KEY"], base_url=settings["LLM_BASE_URL"], model=settings["LLM_MODEL"],
            reasoning_fields=settings["LLM_REASONING_FIELDS"] == "true", effort=settings.get("LLM_EFFORT") or LLM_EFFORT_DEFAULT,
            max_tokens=int(number("LLM_MAX_TOKENS", LLM_MAX_TOKENS_DEFAULT)), penalty=number("LLM_PENALTY", LLM_PENALTY_DEFAULT),
        )
        try:
            return await client.ping_reply(stream=stream, thinking=call != "background", tools=[_TOOL] if call == "tools" else None)
        finally:
            await client.aclose()

    return asyncio.run(ping())


def env_text(text: str, values: Mapping[str, str]) -> str:
    """`text` (the content of an env file) with each setting of `values`: in the line of its name, or at the end."""
    lines = text.splitlines()
    for name, value in values.items():
        line = f"{name}={value}" if _PLAIN.fullmatch(value) else f"{name}='{value}'"
        # The last line of a name counts, so each one gets the value.
        places = [k for k, old in enumerate(lines) if re.match(rf"\s*(export\s+)?{name}\s*=", old)]
        for k in places:
            lines[k] = line
        if not places:
            lines.append(line)
    return "\n".join(lines) + "\n"


def zones_for(clock: str, now: float) -> dict[int, float]:
    """The time zones where a clock shows `clock` now, as hours from UTC, by the day of the month there. A clock that is
    some minutes wrong gives the nearest zone. Two zones have the same clock and different days (UTC-10 and UTC+14)."""
    hours, minutes = (int(x) for x in re.fullmatch(r"(\d+)\D+(\d+)", clock).groups())
    away = {}
    for zone in ZONES:
        there = time.gmtime(now + zone * 3600)
        away[zone] = abs((there.tm_hour * 60 + there.tm_min - hours * 60 - minutes + 720) % 1440 - 720)
    nearest = min(away.values())
    return {time.gmtime(now + zone * 3600).tm_mday: zone for zone in ZONES if away[zone] == nearest}


def is_address(text: str, *schemes: str) -> bool:
    """True for a URL with one of `schemes` that a client can open and that a line of `.env` can hold."""
    try:
        url = urlsplit(text)
        good = url.scheme in schemes and bool(url.hostname) and url.port != 0
    except ValueError:
        return False
    return good and bool(re.fullmatch(r"[\x21-\x7e]+", text)) and "'" not in text


def this_computer() -> str:
    """The computer of the person, seen from a container: the name that Docker Desktop gives, else (Linux) the gateway."""
    name = "host.docker.internal"
    try:
        socket.gethostbyname(name)
    except OSError:
        with contextlib.suppress(OSError):
            for row in Path("/proc/net/route").read_text().splitlines()[1:]:
                _card, target, gateway, *_rest = row.split()
                if target == "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(gateway, 16)))
    return name


def joined(update: Mapping[str, Any]) -> dict[str, Any] | None:
    """The change of an update that tells that the bot came into a group. A new right in a group is not one."""
    change = update.get("my_chat_member") or {}
    before, after = ((change.get(k) or {}).get("status") for k in ("old_chat_member", "new_chat_member"))
    new = before in ("left", "kicked") and after in ("member", "administrator")
    return change if new and change["chat"]["type"] in _GROUPS else None


def opened(update: Mapping[str, Any], number: str) -> dict[str, Any] | None:
    """The message of an update that Telegram sends for a person who opens the link with `number`."""
    message = update.get("message") or {}
    return message if re.fullmatch(rf"/start(@\w+)?\s+{number}", message.get("text") or "") else None


@dataclass
class Setup:
    """One run. `folder` is the folder of the person: it gets `.env`, `data/` and `docker-compose.yml`."""

    folder: Path
    console: Any = field(default_factory=Console)
    transport: httpx.BaseTransport | None = None
    check_model: Callable[[Mapping[str, str], str], str] = ask_model
    now: Callable[[], float] = time.time
    locale: str = "en"

    def __post_init__(self) -> None:
        self.env_path = self.folder / ".env"
        self.data = self.folder / "data"
        self.env = read_env_file(str(self.env_path))
        # What the owner changed in /panel wins over `.env`: the setup shows, keeps and tests the settings that she uses.
        self.panel_read = True
        try:
            self.env.update(settings_table.overrides(str(self.data)))
        except (OSError, ValueError, RecursionError):
            self.panel_read = False
        self._step = 0

    # ---- talk --------------------------------------------------------------

    def say(self, key: str, **values: Any) -> None:
        self.console.say(t(f"setup_{key}", self.locale, **values))

    def answer(self, prompt: str, *, secret: bool = False) -> str:
        """One answer, with the wide letters and digits of a Chinese or Japanese keyboard as plain ones."""
        return unicodedata.normalize("NFKC", (self.console.ask_secret if secret else self.console.ask)(prompt))

    def ask(self, key: str, *, secret: bool = False, **values: Any) -> str:
        return self.answer(t(f"setup_{key}", self.locale, **values) + " ", secret=secret)

    def yes(self, key: str, *, enter: bool = True, **values: Any) -> bool:
        """The answer to a question. Enter is yes if `enter`. A text that is not yes and not no gets the question again."""
        while True:
            answer = self.ask(key, **values).lower().rstrip(".。!")
            if answer in _YES or (enter and not answer):
                return True
            if answer in _NO:
                return False

    def step(self, key: str) -> None:
        self._step += 1
        self.console.say()
        self.console.say(f"━━ {self._step}/{STEPS}  {t(f'setup_{key}', self.locale)}")

    def keep(self, name: str) -> bool:
        """True: the setting has a value from an earlier run, and the person keeps it."""
        return bool(self.env.get(name)) and self.yes("keep")

    # ---- files -------------------------------------------------------------

    def save(self, **values: str) -> None:
        """Write the settings to `.env` now (mode 600, the owner of the folder). A new answer also ends the change of
        that setting in /panel, which would win over it."""
        self.env.update(values)
        try:
            old = self.env_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            old = f"# Nami. All settings: {GUIDE}/blob/main/.env.example\n"
        part = self.env_path.with_name(".env.part")
        part.touch(mode=0o600)
        part.write_text(env_text(old, values), encoding="utf-8", newline="\n")
        self._give_to_person(part)
        part.replace(self.env_path)
        if self.panel_read:
            settings_table.drop_overrides(str(self.data), values)

    def _give_to_person(self, path: Path) -> None:
        """The program runs as root in the container. On Linux, the files go to the owner of the folder. Docker Desktop
        maps the owner itself and can refuse the change."""
        if hasattr(os, "chown"):
            owner = self.folder.stat()
            with contextlib.suppress(OSError):
                os.chown(path, owner.st_uid, owner.st_gid)

    # ---- the steps ---------------------------------------------------------

    def run(self) -> None:
        if is_address(proxy := self.env.get("HTTPS_PROXY", ""), "http"):
            os.environ["HTTPS_PROXY"] = proxy
        self.language()
        self.say("welcome")
        if not self.panel_read:
            self.say("panel_unread", file=settings_table.OVERRIDE_FILE)
        telegram, me = self.bot()
        self.privacy(telegram, me)
        group = self.group(telegram, me)
        self.model()
        self.clock()
        self.finish(me, group)

    def language(self) -> None:
        self._step += 1
        self.console.say("\n".join(f"  {k}  {name}" for k, (_code, name) in enumerate(LANGUAGES, 1)))
        known = [code for code, _name in LANGUAGES]
        while True:
            answer = self.answer("1 / 2 / 3 / 4 ? ")
            if not answer and self.env.get("BOT_LOCALE") in known:
                self.locale = self.env["BOT_LOCALE"]
                return
            if answer in ("1", "2", "3", "4"):
                self.locale = known[int(answer) - 1]
                self.save(BOT_LOCALE=self.locale)
                return

    def bot(self) -> tuple[Telegram, dict[str, Any]]:
        self.step("bot_title")
        token = self.env.get("TG_BOT_TOKEN", "")
        if not _TOKEN.fullmatch(token) or not self.keep("TG_BOT_TOKEN"):
            token = ""
            self.say("bot_steps")
        while True:
            if not token:
                match = _TOKEN.search(self.ask("bot_paste", secret=True))
                if not match:
                    self.say("bot_shape")
                    continue
                token = match.group()
            telegram = Telegram(token, self.transport)
            try:
                me = telegram.call("getMe")
            except Refused:
                self.say("bot_refused")
                token = ""
                continue
            except Unreachable:
                self.proxy()
                continue
            self.save(TG_BOT_TOKEN=token)
            self.say("bot_ok", name=me.get("first_name", ""), user=me["username"])
            return telegram, me

    def proxy(self) -> None:
        """Telegram does not answer: ask for the proxy of the person, and use it as the bot does (`HTTPS_PROXY`)."""
        self.say("no_telegram")
        answer = self.ask("proxy_ask")
        if not answer:
            return
        if answer.isdigit() and int(answer):
            host = this_computer()
            if host[0].isdigit():
                self.say("proxy_lan")
            answer = f"http://{host}:{int(answer)}"
        if answer != "0" and not is_address(answer, "http"):
            self.say("proxy_shape")
            return
        os.environ["HTTPS_PROXY"] = answer = "" if answer == "0" else answer
        self.save(HTTPS_PROXY=answer)

    def privacy(self, telegram: Telegram, me: dict[str, Any]) -> None:
        self.step("privacy_title")
        if me.get("can_read_all_group_messages"):
            self.say("privacy_ok")
            return
        self.say("privacy_steps", user=me["username"])
        while True:
            answer = self.ask("privacy_enter")
            if telegram.call("getMe").get("can_read_all_group_messages"):
                break
            if answer.lower() == "skip":
                return
            self.say("privacy_not_yet", user=me["username"])
        self.say("privacy_ok")

    def group(self, telegram: Telegram, me: dict[str, Any]) -> str:
        """The group and the owner. Gives the name of the group ("" when the person keeps the groups of before)."""
        self.step("group_title")
        if self.env.get("OWNER_IDS") and self.env.get("ALLOWED_CHAT_IDS") and self.keep("ALLOWED_CHAT_IDS"):
            return ""
        chat, person, sure = self.new_group(telegram, me)
        self.say("group_ok", group=chat["title"])
        owners = self.owners(telegram, me, person, sure)
        groups = [x for x in self.env.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip() not in ("", "*")]
        self.save(ALLOWED_CHAT_IDS=",".join(dict.fromkeys([*groups, str(chat["id"])])), OWNER_IDS=owners)
        return chat["title"]

    def new_group(self, telegram: Telegram, me: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """The group that the bot joins now, who added it, and True if that person said here that it is them.

        A join from before this moment does not count: the bot reads the talk only in a group that it joins after the
        change of its privacy mode.
        """
        telegram.forget_updates()
        number = _new_number()
        self.say("group_steps", user=me["username"], number=number)
        new: dict[int, tuple[float, dict[str, Any]]] = {}
        while True:
            self.say("waiting")
            for update in telegram.updates(WAIT):
                if join := joined(update):
                    new[join["chat"]["id"]] = (time.monotonic(), join)
                message = opened(update, number)
                if message and message["chat"]["type"] in _GROUPS:
                    if message["chat"]["id"] in new:
                        return message["chat"], message["from"], False
                    self.say("group_again", group=message["chat"]["title"])
                for chat_id, (at, join) in list(new.items()):
                    if time.monotonic() - at < LINK_WAIT:
                        continue
                    del new[chat_id]
                    self.console.drop_typed()
                    if self.yes("group_by_hand", enter=False, group=join["chat"]["title"], name=_name(join["from"])):
                        return join["chat"], join["from"], True
                    self.say("waiting")
            self.ask("nothing_yet")

    def owners(self, telegram: Telegram, me: dict[str, Any], person: dict[str, Any], sure: bool) -> str:
        """The user IDs of the owners: the ones of before, and the person at this terminal. An admin who hides their name
        has the ID of a bot, and then the person opens a link to the private chat with the bot."""
        known = [x.strip() for x in self.env.get("OWNER_IDS", "").split(",") if x.strip()]
        if str(person["id"]) in known:
            return self.env["OWNER_IDS"]
        if not person.get("is_bot"):
            self.console.drop_typed()
            if sure or self.yes("owner_is_you", name=_name(person)):
                return ",".join([*known, str(person["id"])])
        if known:
            return self.env["OWNER_IDS"]
        number = _new_number()
        self.say("owner_steps", user=me["username"], number=number)
        while True:
            self.say("waiting")
            for update in telegram.updates(WAIT):
                message = opened(update, number)
                if message and message["chat"]["type"] == "private":
                    return str(message["from"]["id"])
            self.ask("nothing_yet")

    def model(self) -> None:
        self.step("model_title")
        if self.keep("LLM_API_KEY"):
            return
        base_url = self.env.get("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL
        model = self.env.get("LLM_MODEL") or DEFAULT_LLM_MODEL
        before = base_url, model
        if base_url == DEFAULT_LLM_BASE_URL:
            self.say("model_steps", url=model_settings.PRESETS_BY_ID["deepseek"].keys_url)
        else:
            self.say("model_now", url=base_url, model=model)
        while True:
            key = self.ask("model_paste", secret=True)
            if key.lower() == "other":
                base_url, model = self.other_model()
                continue
            if not re.fullmatch(r"[\x21-\x7e]{8,512}", key) or "'" in key:
                self.say("model_shape")
                continue
            self.say("model_testing")
            answers = {"LLM_API_KEY": key, "LLM_BASE_URL": base_url, "LLM_MODEL": model, "LLM_REASONING_FIELDS": "true"}
            if (base_url, model) != before and self.env.get("LLM_PENALTY") == "0":
                # Off for the model of before (`try_model`).
                answers["LLM_PENALTY"] = str(LLM_PENALTY_DEFAULT)
            error, answers = self.try_model(answers)
            if not error:
                break
            code = re.match(r"HTTP (\d+)", error)
            why = {"400": "model_refused", "422": "model_refused", "401": "model_key", "403": "model_key", "402": "model_money",
                   "404": "model_name"}.get(code.group(1) if code else "")
            self.say(why or "model_error", error=error, url=base_url, model=model)
            if why == "model_name":
                base_url, model = self.other_model()
        self.save(**answers)
        if self.panel_read and (base_url, model) != before:
            settings_table.follow_primary(str(self.data))
        try:
            settings_table.drop_key(str(self.data), model_settings.PRIMARY)
        except (OSError, ValueError, RecursionError):
            self.say("panel_unread", file=provider_keys.FILE)
        self.say("model_ok")
        # A tool round that fails gives a reply with no tools (`tools.ask_with_tools`), so such a model is good enough.
        if self.check_model({**self.env, **answers}, "tools").startswith((*_REFUSED, "HTTP 404")):
            self.say("model_no_tools")

    def try_model(self, answers: dict[str, str]) -> tuple[str, dict[str, str]]:
        """Ask the model as a reply does, and as a background call does. Some services refuse the fields `effort` and
        `thinking`, or the penalty for a word that comes again: a setting turns each one off. Gives the error ("" for an
        answer) and the settings."""
        for more in ({}, {"LLM_REASONING_FIELDS": "false"}, {"LLM_PENALTY": "0"}, {"LLM_REASONING_FIELDS": "false", "LLM_PENALTY": "0"}):
            tried = {**answers, **more}
            now = {**self.env, **tried}
            error = self.check_model(now, "reply") or self.check_model(now, "background")
            if not error.startswith(_REFUSED):
                break
        return error, tried

    def other_model(self) -> tuple[str, str]:
        """The address and the model name of another company. Gives the pair."""
        chat = model_settings.OPENAI_CHAT
        presets = [p for p in model_settings.PRESETS if chat in p.endpoints()]
        self.say("other_steps")
        self.console.say("\n".join(f"  {k}  {p.name}" for k, p in enumerate(presets, 1)))
        while True:
            answer = self.ask("other_address")
            if answer.isdigit() and 1 <= int(answer) <= len(presets):
                base_url = presets[int(answer) - 1].endpoints()[chat]
            else:
                base_url = answer.rstrip("/")
            if is_address(base_url, "http", "https") and (model := self.ask("other_name")):
                return base_url, model

    def clock(self) -> None:
        self.step("clock_title")
        current = self.env.get("TZ_NAME", "")
        if current:
            if named_zone(current) is not None and self.keep("TZ_NAME"):
                return
        elif self.keep("TZ_OFFSET"):
            return
        while True:
            answer = self.ask("clock_ask").strip()
            named = named_zone(answer)
            if named is not None:
                there = datetime.fromtimestamp(self.now(), named).strftime("%H:%M")
                if self.yes("clock_ok", clock=there, zone=answer):
                    self.save(TZ_NAME=answer)
                    return
                continue
            if not re.fullmatch(r"([01]?\d|2[0-3])\D+[0-5]\d", answer):
                self.say("clock_shape")
                continue
            zones = zones_for(answer, self.now())
            while len(zones) > 1:
                day = re.search(r"\d+", self.ask("clock_day", days=" / ".join(str(d) for d in sorted(zones))))
                zones = {d: zone for d, zone in zones.items() if day and d == int(day.group())} or zones
            zone = next(iter(zones.values()))
            there = time.strftime("%H:%M", time.gmtime(self.now() + zone * 3600))
            if self.yes("clock_ok", clock=there, zone=f"UTC{zone:+g}"):
                values = {"TZ_OFFSET": f"{zone:g}"}
                if "TZ_NAME" in self.env:
                    values["TZ_NAME"] = ""
                self.save(**values)
                return

    def finish(self, me: dict[str, Any], group: str) -> None:
        self.data.mkdir(exist_ok=True)
        if hasattr(os, "chown"):
            with contextlib.suppress(OSError):
                os.chown(self.data, BOT_UID, BOT_UID)
        compose = self.folder / "docker-compose.yml"
        if not compose.exists():
            shutil.copyfile(Path(__file__).resolve().parent.parent / "docker-compose.yml", compose)
            self._give_to_person(compose)
        self.say("done", user=me["username"], group=group or t("setup_your_group", self.locale))


def _new_number() -> str:
    """The number of a link. It is short, because a person can have to type it on a phone."""
    return str(secrets.randbelow(900_000) + 100_000)


def _name(user: Mapping[str, Any]) -> str:
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    return f"{name} (@{user['username']})" if user.get("username") else name


def main(argv: list[str]) -> int:
    folder = Path(argv[0] if argv else "/setup")
    if not folder.is_dir() or not sys.stdin.isatty():
        print(f"Run the setup as this page tells it: {GUIDE}", file=sys.stderr)
        return 2
    try:
        setup = Setup(folder)
    except EnvFileNotRead as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        setup.run()
    except (KeyboardInterrupt, EOFError):
        setup.console.say()
        setup.say("stopped")
        return 130
    except Refused as exc:
        setup.say("bot_busy" if exc.code == 409 else "telegram_error", code=exc.code)
        return 1
    except Unreachable:
        setup.say("no_telegram")
        return 1
    except PermissionError:
        setup.say("no_write")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
