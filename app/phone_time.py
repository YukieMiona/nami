"""Her own time on her own phone (the Portal app through ADB).

The phone is hers: it is reset and holds no data of other people. This module gives her one
turn on it, as `app/world_time.py` gives her one visit to her world.

- The phone is reached through a `PhoneTransport`. `AdbTransport` runs `adb -s <serial> shell ...` with
  `asyncio.create_subprocess_exec` (an argv list, never a shell string), with a time limit for each call
  and a size limit on its output. The screen comes from the Portal app (`content query` of its `state`
  URI: the accessibility tree and the app in front). Text goes in through the Portal keyboard
  (`content insert`, base64 of UTF-8). Taps, swipes and keys go through `input`.
- `adb shell` joins its arguments into one command line for the shell of the phone. So each argument
  that the code gives is made of safe characters only (numbers, words of an allow list, base64), and
  `AdbTransport` refuses any other argument (`UnsafeArgument`).
- The Portal answer is untrusted input (AGENTS.md rule 4): bad JSON, a status that is not `success`, a
  missing or wrong field, an output over STATE_BYTES, a tree deeper than MAX_DEPTH or larger than
  MAX_NODES, and bounds that do not parse are each handled. A bad answer is `PhoneUnreadable`.
- A turn is one model conversation with six tools (look, tap, type, swipe, key, done), one action in each
  reply, at most PHONE_STEPS actions, in at most TURN_SECONDS. The model output is untrusted (rule 4):
  each argument is checked, and a bad one gets a refusal and changes nothing.
- Safety (nothing that can damage the phone or make a boot loop that SSH cannot
  repair). Her actions never reach a shell: the code makes each command. The guards:
  1. Before a tap: an element whose text is the label of a blocked app (BLOCKED_LABELS, as on the home
     screen) or the name of a blocked page of Settings (BLOCKED_PAGES) is not tapped.
  2. After each action, and at the start of the turn: the screen is read again. When a blocked package
     (PHONE_BLOCKED_PACKAGES) or a blocked page of Settings (by its activity name or by the title in its
     toolbar) is in front, the code sends BACK and then HOME, writes a WARN line with the package name
     only, and she gets a refusal. A screen that cannot be read after an action ends the turn after a
     HOME key: the code cannot know what is in front.
  3. A swipe down that starts in the top SHADE_PART of the screen is refused: it opens the notification
     shade, whose tiles turn Wi-Fi off and airplane mode on.
  Losing the network is a case that SSH alone cannot repair (the phone leaves the tailnet). So the
  default list also blocks all of Settings (Wi-Fi, mobile network, airplane mode, and the app-info pages
  that force-stop, clear, disable or uninstall Tailscale or the Portal app) and `com.android.systemui`
  (the notification shade and quick settings). The page lists of Settings stay: they give the reason word,
  and they block those pages when PHONE_BLOCKED_PACKAGES does not have Settings.
- Logs: INFO and WARN lines have counts, step numbers, action kinds, reason words and package names, and
  never screen text. The DEBUG topic `phone` has the screen and her arguments through `trace.text()`.
  Each turn runs in `trace.turn("phone")`.
- Not in this step: the trigger from her own time (no job starts a turn yet), and a store row for her
  note. Her note is checked and given back in `PhoneTurn.note` only.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .cost import background_limit
from .events import log_event
from .her_record import take
from .i18n import normalize_locale
from .input_checks import is_injection_memory
from .llm import tool_messages
from .llm_types import LLMError
from .own_view import OwnState, own_view, who
from .planner import asleep_for_own_time, her_day
from .prompt_files import build_task
from .trace import in_turn, trace
from .trace import text as trace_text

log = logging.getLogger(__name__)

PORTAL_PACKAGE = "com.mobilerun.portal"
STATE_URI = "content://com.mobilerun.portal/state"
KEYBOARD_URI = "content://com.mobilerun.portal/keyboard/input"
# The packages that she must not have in front (PHONE_BLOCKED_PACKAGES with no value): the common root
# managers, the VPN of the tailnet, the Portal app (its own settings), the package installers and the system
# updater. A package of one phone only (for example a proxy app) goes in PHONE_BLOCKED_PACKAGES of the deploy,
# with the full list: the setting replaces this default.
DEFAULT_BLOCKED_PACKAGES: tuple[str, ...] = (
    "me.bmax.apatch",
    "com.topjohnwu.magisk",
    "me.weishu.kernelsu",
    "com.tailscale.ipn",
    PORTAL_PACKAGE,
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
    "com.android.updater",
    # Losing the network cannot be repaired over SSH: all of Settings, and the shade and quick settings.
    "com.android.settings",
    "com.android.systemui",
)
# The labels of the blocked apps, as a launcher shows them (en and zh). A tap on an element with one of
# these texts is refused before the tap. A package with no label here is still caught after the tap.
BLOCKED_LABELS: tuple[str, ...] = (
    "apatch", "magisk", "kernelsu", "tailscale", "mobilerun", "droidrun", "portal", "package installer", "软件包安装程序",
    "软件包安装器", "應用程式安裝程式", "system update", "system updates", "系统更新", "系統更新", "updater",
)
# Labels that block only as the whole text of an element: the Settings icon. A text that only has the word
# ("Notification settings" in an app) is not refused.
EXACT_LABELS: tuple[str, ...] = ("settings", "设置", "設定")
# The pages of Settings that she must not reach (reset, developer options, accounts, accessibility): the
# words of their names in en, zh and zh-tw, and the parts of their activity names.
BLOCKED_PAGES: dict[str, tuple[str, ...]] = {
    "reset": ("factory reset", "factory data reset", "erase all data", "reset options", "恢复出厂", "恢復原廠",
              "清除所有数据", "清除所有資料", "重置选项", "重設選項"),
    "developer": ("developer options", "开发者选项", "开发人员选项", "開發人員選項", "開發者選項"),
    "accounts": ("accounts", "账户", "帐户", "账号", "帳戶", "帳號"),
    "accessibility": ("accessibility", "无障碍", "無障礙", "辅助功能", "協助工具"),
}
BLOCKED_ACTIVITIES: dict[str, tuple[str, ...]] = {
    "reset": ("masterclear", "factoryreset", "resetdashboard", "resetsettings"),
    "developer": ("developmentsettings", "developeroptions"),
    "accounts": ("account",),
    "accessibility": ("accessibility",),
}
# The packages whose pages are checked by activity name and by toolbar title.
SETTINGS_PACKAGES = frozenset({"com.android.settings"})
# The keys that she can send, with their Android key codes.
KEYS: dict[str, str] = {
    "HOME": "KEYCODE_HOME",
    "BACK": "KEYCODE_BACK",
    "APP_SWITCH": "KEYCODE_APP_SWITCH",
    "ENTER": "KEYCODE_ENTER",
    "DEL": "KEYCODE_DEL",
    "WAKEUP": "KEYCODE_WAKEUP",
}
DIRECTIONS = ("up", "down", "left", "right")
TOOLS = ("look", "tap", "type", "swipe", "key", "done")

# The Portal answer: at most this many bytes (2 KB on the home screen), this depth of the
# tree and this many nodes. Text of one element: at most TEXT_CHARS in the list that she reads.
STATE_BYTES = 512 * 1024
MAX_DEPTH = 40
MAX_NODES = 800
TEXT_CHARS = 80
# The list that she reads: at most LOOK_ELEMENTS elements and LOOK_CHARS characters.
LOOK_ELEMENTS = 60
LOOK_CHARS = 4000
TYPE_CHARS = 200
NOTE_CHARS = 200
# One adb call (a Portal `state` takes 1.5 s).
CALL_SECONDS = 20.0
# After an action, the screen gets this time to change before it is read.
SETTLE_SECONDS = 1.0
SWIPE_MS = 300
# The top part of the screen where a swipe down opens the notification shade.
SHADE_PART = 0.15
# A screen with no bounds of its own (the size of the phone is not needed: the root bounds give it).
DEFAULT_SCREEN = (1080, 2400)
COORD_LIMIT = 100_000
# The whole turn. A model round can take 20 s, and each step reads the screen (1.5 s).
TURN_SECONDS = 300.0
ROUND_TOKENS = 400
CLIENT_SLACK = 5.0
# One action in each reply: the numbers of the elements change after each action.
CALLS_PER_REPLY = 1
STUCK_REFUSALS = 3
NOT_DONE = "Not done"
STUCK_LINE = "You tried this three times and it was not done; the turn ends here."
OVER_CALLS = f"{NOT_DONE}: this was not run, because one reply holds one action: the screen changes after each one."
BLOCKED_RESULT = (f"{NOT_DONE}: that app or page is not for you (it keeps the phone running and connected). "
                  "The phone went back to the home screen.")
PHONE_KIND = "phone"
_SAFE_ARG = re.compile(r"[A-Za-z0-9_:/.=+,-]+")
_SERIAL = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_PACKAGE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+")
_BOUNDS = re.compile(r"\s*(-?\d{1,7})\s*,\s*(-?\d{1,7})\s*,\s*(-?\d{1,7})\s*,\s*(-?\d{1,7})\s*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Class names (the last part) that are likely tap targets.
_TAP_CLASSES = ("Button", "ImageButton", "CheckBox", "Switch", "RadioButton", "ToggleButton", "CompoundButton",
                "EditText", "BubbleTextView", "Tab", "TabView", "Spinner", "SeekBar")


class PhoneError(Exception):
    """The phone did not do a command. The message is a short reason word, never screen text."""


class PhoneUnreadable(PhoneError):
    """The Portal answer is not a screen that the code can read."""


class UnsafeArgument(PhoneError):
    """An argument for `adb shell` with a character that the shell of the phone can read as syntax."""


@dataclass(frozen=True)
class Element:
    index: int
    text: str
    class_name: str
    resource_id: str
    bounds: tuple[int, int, int, int] | None
    # Inside a toolbar or an action bar: the text is the title of the page.
    in_bar: bool = False

    @property
    def short_class(self) -> str:
        return self.class_name.rsplit(".", 1)[-1]

    @property
    def tappable(self) -> bool:
        return self.bounds is not None and self.short_class.endswith(_TAP_CLASSES)

    def centre(self) -> tuple[int, int] | None:
        if self.bounds is None:
            return None
        left, top, right, bottom = self.bounds
        return (left + right) // 2, (top + bottom) // 2


@dataclass(frozen=True)
class PhoneState:
    package: str = ""
    activity: str = ""
    keyboard: bool = False
    editable: bool = False
    elements: tuple[Element, ...] = ()
    # The size of the screen (from the root bounds) for a swipe.
    screen: tuple[int, int] = DEFAULT_SCREEN
    # True when MAX_DEPTH or MAX_NODES cut the tree.
    cut: bool = False

    def element(self, index: int) -> Element | None:
        return next((e for e in self.elements if e.index == index), None)


def _text(value: Any, limit: int = TEXT_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_CONTROL.sub(" ", value).split())[:limit]


def parse_bounds(value: Any) -> tuple[int, int, int, int] | None:
    """"l, t, r, b" as four whole numbers, or None for a value that does not parse or has no area."""
    if not isinstance(value, str):
        return None
    found = _BOUNDS.fullmatch(value)
    if not found:
        return None
    left, top, right, bottom = (int(n) for n in found.groups())
    if not (0 <= left < right <= COORD_LIMIT and 0 <= top < bottom <= COORD_LIMIT):
        return None
    return left, top, right, bottom


def _index(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1_000_000 else None


def _walk(tree: Any) -> tuple[list[Element], bool, tuple[int, int]]:
    """The elements of the tree (depth first, no recursion), whether the limits cut it, and the screen size."""
    elements: list[Element] = []
    cut = False
    screen = DEFAULT_SCREEN
    found_screen = False
    nodes = 0
    stack: list[tuple[Any, int, bool]] = [(node, 0, False) for node in reversed(tree if isinstance(tree, list) else [tree])]
    while stack:
        node, depth, in_bar = stack.pop()
        if not isinstance(node, dict):
            continue
        nodes += 1
        if nodes > MAX_NODES:
            cut = True
            break
        class_name = _text(node.get("className"), 120)
        resource_id = _text(node.get("resourceId"), 120)
        bar = in_bar or any(word in f"{class_name} {resource_id}".casefold() for word in ("toolbar", "action_bar", "actionbar"))
        bounds = parse_bounds(node.get("bounds"))
        if bounds is not None and not found_screen:
            screen, found_screen = (bounds[2], bounds[3]), True
        index = _index(node.get("index"))
        if index is not None:
            elements.append(Element(index, _text(node.get("text")), class_name, resource_id, bounds, bar))
        children = node.get("children")
        if isinstance(children, list) and children:
            if depth + 1 > MAX_DEPTH:
                cut = True
                continue
            stack.extend((child, depth + 1, bar) for child in reversed(children))
    return elements, cut, screen


def parse_state(raw: bytes | str) -> PhoneState:
    """The screen from the output of `content query --uri .../state` (`Row: 0 result={json}`).

    Raises PhoneUnreadable with a reason word for each answer that is not a good screen."""
    if len(raw) > STATE_BYTES:
        raise PhoneUnreadable("too_big")
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    head, mark, body = text.partition("result=")
    if not mark or "Row:" not in head:
        raise PhoneUnreadable("no_row")
    try:
        outer = json.loads(body.strip())
        if not isinstance(outer, dict) or outer.get("status") != "success":
            raise PhoneUnreadable("status")
        result = outer.get("result")
        if isinstance(result, str):
            result = json.loads(result)
    except (ValueError, RecursionError):
        raise PhoneUnreadable("bad_json") from None
    if not isinstance(result, dict):
        raise PhoneUnreadable("no_result")
    phone = result.get("phone_state")
    tree = result.get("a11y_tree")
    if not isinstance(phone, dict) or not isinstance(tree, (dict, list)):
        raise PhoneUnreadable("no_tree")
    package = _text(phone.get("packageName"), 200)
    # The block list needs the app in front: a screen with no package name is not a screen that is checked.
    if not _PACKAGE.fullmatch(package):
        raise PhoneUnreadable("bad_package")
    elements, cut, screen = _walk(tree)
    return PhoneState(
        package=package,
        activity=_text(phone.get("activityName"), 300),
        keyboard=phone.get("keyboardVisible") is True,
        editable=phone.get("isEditable") is True,
        elements=tuple(elements),
        screen=screen,
        cut=cut,
    )


def blocked_word(text: str) -> str:
    """The kind of blocked app or page that the text of an element names ("" for none): `app`, or a key
    of BLOCKED_PAGES."""
    low = " ".join(text.casefold().split())
    if not low:
        return ""
    if low in EXACT_LABELS or any(low == label or (len(label) >= 5 and label in low)
                                  or (not label.isascii() and label in low) for label in BLOCKED_LABELS):
        return "app"
    for kind, words in BLOCKED_PAGES.items():
        if any(word in low for word in words):
            return kind
    return ""


def blocked_screen(state: PhoneState, packages: frozenset[str]) -> str:
    """"" when the screen is allowed, else why not: `app` (a blocked package in front) or `page:<kind>` (a
    blocked page of Settings, by its activity name or by the title in its toolbar)."""
    page = _blocked_page(state)
    if page:
        return page
    return "app" if state.package in packages else ""


def _blocked_page(state: PhoneState) -> str:
    """`page:<kind>` for a blocked page of Settings, else ""."""
    if state.package not in SETTINGS_PACKAGES:
        return ""
    activity = state.activity.casefold()
    for kind, parts in BLOCKED_ACTIVITIES.items():
        if any(part in activity for part in parts):
            return f"page:{kind}"
    for element in state.elements:
        if element.in_bar and element.text:
            kind = blocked_word(element.text)
            if kind and kind != "app":
                return f"page:{kind}"
    return ""


def blocked_packages(value: Any) -> frozenset[str]:
    """The block list from PHONE_BLOCKED_PACKAGES: the default list when it has no good name."""
    names = value.split(",") if isinstance(value, str) else value if isinstance(value, (list, tuple, set, frozenset)) else ()
    found = frozenset(str(n).strip() for n in names if isinstance(n, str) and _PACKAGE.fullmatch(str(n).strip()))
    return found or frozenset(DEFAULT_BLOCKED_PACKAGES)


class PhoneTransport(Protocol):
    """The commands that a turn gives to the phone. Each raises PhoneError when the phone does not do it."""

    async def state(self) -> PhoneState: ...

    async def tap(self, x: int, y: int) -> None: ...

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None: ...

    async def key(self, name: str) -> None: ...

    async def type_text(self, text: str) -> None: ...


def _coord(value: int) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= COORD_LIMIT:
        raise UnsafeArgument("coordinate")
    return str(value)


def key_args(name: str) -> list[str]:
    code = KEYS.get(name)
    if code is None:
        raise UnsafeArgument("key")
    return ["input", "keyevent", code]


def tap_args(x: int, y: int) -> list[str]:
    return ["input", "tap", _coord(x), _coord(y)]


def swipe_args(x1: int, y1: int, x2: int, y2: int, ms: int) -> list[str]:
    return ["input", "swipe", _coord(x1), _coord(y1), _coord(x2), _coord(y2), _coord(ms)]


def type_args(text: str) -> list[str]:
    """`content insert` of the Portal keyboard with the text as base64 of UTF-8 (no shell escaping)."""
    if not isinstance(text, str) or not text:
        raise UnsafeArgument("text")
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return ["content", "insert", "--uri", KEYBOARD_URI, "--bind", f"base64_text:s:{encoded}"]


def state_args() -> list[str]:
    return ["content", "query", "--uri", STATE_URI]


class AdbTransport:
    """The phone through `adb -s <serial> shell`. Each call is an argv list with a time limit and a size
    limit on its output. `adb` is the path of the program."""

    def __init__(self, serial: str, *, adb: str = "adb", timeout: float = CALL_SECONDS,
                 limit: int = STATE_BYTES) -> None:
        if not isinstance(serial, str) or not _SERIAL.fullmatch(serial):
            raise UnsafeArgument("serial")
        self.serial = serial
        self.adb = adb
        self.timeout = timeout
        self.limit = limit
        # A network serial (host:port, the tunnel of the deploy) needs `adb connect` before the first call,
        # and again after a call fails (the tunnel or the adb server can restart). A USB serial does not.
        self.network = ":" in serial
        self._connected = False

    def argv(self, args: list[str]) -> list[str]:
        """The full argv of one call. `adb shell` joins `args` into one command line on the phone, so each
        one must be made of safe characters."""
        for arg in args:
            if not isinstance(arg, str) or not _SAFE_ARG.fullmatch(arg):
                raise UnsafeArgument("argument")
        return [self.adb, "-s", self.serial, "shell", *args]

    async def run(self, args: list[str]) -> bytes:
        argv = self.argv(args)
        if self.network and not self._connected:
            # `adb connect` prints "failed to connect" with exit code 0, so the next call tells if it worked.
            await self._call([self.adb, "connect", self.serial])
            self._connected = True
        try:
            return await self._call(argv)
        except PhoneError:
            self._connected = False
            raise

    async def _call(self, argv: list[str]) -> bytes:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise PhoneError(f"start_{type(exc).__name__}") from None
        try:
            out = await asyncio.wait_for(self._read(proc), timeout=self.timeout)
        except TimeoutError:
            await self._stop(proc)
            raise PhoneError("timeout") from None
        except PhoneError:
            await self._stop(proc)
            raise
        if proc.returncode != 0:
            raise PhoneError(f"exit_{proc.returncode}")
        return out

    async def _read(self, proc: Any) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > self.limit:
                raise PhoneError("too_big")
            chunks.append(chunk)
        await proc.wait()
        return b"".join(chunks)

    @staticmethod
    async def _stop(proc: Any) -> None:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    async def state(self) -> PhoneState:
        return parse_state(await self.run(state_args()))

    async def tap(self, x: int, y: int) -> None:
        await self.run(tap_args(x, y))

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None:
        await self.run(swipe_args(x1, y1, x2, y2, ms))

    async def key(self, name: str) -> None:
        await self.run(key_args(name))

    async def type_text(self, text: str) -> None:
        await self.run(type_args(text))


def render_look(state: PhoneState) -> str:
    """The screen as she reads it: the app in front, the keyboard, and the elements by their Portal index."""
    lines = [
        f"App in front: {state.package or '(unknown)'}",
        "Keyboard: " + ("open" if state.keyboard else "closed")
        + ("; the field with the focus takes text" if state.editable else "; no field that takes text has the focus"),
    ]
    shown = 0
    hidden = 0
    for element in state.elements:
        if not element.text and not element.tappable:
            continue
        if shown >= LOOK_ELEMENTS:
            hidden += 1
            continue
        part = f"[{element.index}] {element.short_class or 'View'}"
        if element.text:
            part += f' "{element.text}"'
        if element.tappable:
            part += " (tap)"
        lines.append(part)
        shown += 1
    if not shown:
        lines.append("(no element with text or a tap target)")
    if hidden:
        lines.append(f"({hidden} more elements are not shown)")
    if state.cut:
        lines.append("(the screen is large: a part of it is not in this list)")
    text = "\n".join(lines)
    return text if len(text) <= LOOK_CHARS else text[:LOOK_CHARS].rsplit("\n", 1)[0] + "\n(the list is cut here)"


def phone_tools() -> list[dict[str, Any]]:
    """The tools of a turn (model-only, English, rule 6)."""

    def tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        }}

    return [
        tool("look", "Read the screen again. The result is the list of elements.", {}, []),
        tool("tap", "Tap one element of the list, by its number. The result shows the screen after the tap.",
             {"index": {"type": "integer", "description": "The number of the element, as in the list."}}, ["index"]),
        tool("type", f"Type text into the field that has the focus (tap the field first). At most {TYPE_CHARS} "
             "characters. Use the key ENTER to send or to search.",
             {"text": {"type": "string"}}, ["text"]),
        tool("swipe", "Move a finger across the screen: up shows what is below, down shows what is above, left and "
             "right go to the next page.", {"direction": {"type": "string", "enum": list(DIRECTIONS)}}, ["direction"]),
        tool("key", "Press a key: HOME, BACK, APP_SWITCH (the recent apps), ENTER, DEL (delete one character) or "
             "WAKEUP.", {"name": {"type": "string", "enum": list(KEYS)}}, ["name"]),
        tool("done", f"Put the phone down and end this turn, with a short note of what you did (one line, at most "
             f"{NOTE_CHARS} characters).", {"note": {"type": "string"}}, ["note"]),
    ]


def phone_prompt(*, name: str, steps: int, look: str, locale: str, own: OwnState | None = None) -> str:
    """The system prompt of a turn (model-only, English, rule 6)."""
    text = own.render() if own is not None else ""
    return build_task(
        "phone_turn.txt", head="", gap="", locale=locale, values="the note of the done tool", who=who(name),
        steps=steps, keys=", ".join(KEYS), look=look, own=f"Your day (your own record):\n{text}\n\n" if text else "",
    )


def clean_note(value: Any) -> tuple[str, str]:
    """Her note from `done` (model output, rule 4): the note and "", or "" and why it is not kept."""
    if value is None or value == "":
        return "", ""
    if not isinstance(value, str):
        return "", "type"
    note = " ".join(_CONTROL.sub(" ", value).split())
    if len(note) > NOTE_CHARS:
        return "", "too_long"
    if is_injection_memory(note):
        return "", "directive"
    return note, ""


@dataclass
class Step:
    action: str
    args: Any
    result: str
    refused: bool = False
    # The reason word of a refusal (for the log line), or "".
    reason: str = ""
    package: str = ""


@dataclass
class PhoneTurn:
    """What one turn did, for the log line, the tests and `nami_cli.py phone`."""

    started: float
    steps: list[Step] = field(default_factory=list)
    refused: int = 0
    # How many times a blocked app or page was in front and the code sent BACK and HOME.
    blocked: int = 0
    # stopped (she answered with no call), done, steps, time, stuck, error (the model), phone (a command
    # failed), unreadable (the screen could not be read), off (no transport), busy (she did another
    # thing of her own, and the turn did not start).
    end: str = "stopped"
    error: str = ""
    note: str = ""
    note_reason: str = ""
    prompt: str = ""
    tried: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0


class PhoneWorker:
    """Her turns on her phone. `transport` gives the phone (None: an AdbTransport for PHONE_ADB_SERIAL).

    `ctx` is the app context: its `settings` and `bot_name` are read at each turn. `sleep` waits for the
    screen after an action (a test gives one that does not wait).
    """

    def __init__(
        self,
        store: Any,
        llm: Any,
        settings: Any = None,
        *,
        ctx: Any = None,
        transport: PhoneTransport | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.store = store
        self.llm = llm
        self._settings = settings
        self.ctx = ctx
        self.transport = transport
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep

    @property
    def settings(self) -> Any:
        found = getattr(self.ctx, "settings", None) if self.ctx is not None else None
        return found if found is not None else self._settings

    def _name(self) -> str:
        return str(getattr(self.ctx, "bot_name", "") or "") if self.ctx is not None else ""

    def _blocked(self) -> frozenset[str]:
        return blocked_packages(getattr(self.settings, "phone_blocked_packages", ()))

    def _transport(self) -> PhoneTransport | None:
        if self.transport is not None:
            return self.transport
        serial = str(getattr(self.settings, "phone_adb_serial", "") or "")
        if not serial:
            return None
        try:
            self.transport = AdbTransport(serial)
        except UnsafeArgument:
            log.warning("Phone serial refused reason=characters; the phone is off")
            return None
        return self.transport

    def _over_budget(self, now: float) -> bool:
        """With COST_GATE=on, a day over COST_BUDGET_DAILY less COST_REPLY_RESERVE has no turn: the reserve
        stays for replies."""
        settings = self.settings
        if getattr(settings, "cost_gate", "off") != "on" or float(getattr(settings, "cost_budget_daily", 0) or 0) <= 0:
            return False
        try:
            spent = self.store.llm.spend_since(int(her_day(now, settings)[1]), overrides=getattr(settings, "cost_prices", None))
        except (sqlite3.Error, OSError) as exc:
            log.warning("Phone cost read unavailable error=%s; over budget is assumed", type(exc).__name__)
            return True
        return spent >= background_limit(settings.cost_budget_daily, float(getattr(settings, "cost_reply_reserve", 0.0)))

    async def _on_store(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        runner = getattr(self.store, "run", None)
        return fn(*args, **kwargs) if runner is None else await runner(fn, *args, **kwargs)

    async def why_not(self, now: float) -> str:
        """"" when a turn can start now, else why not: off, no_serial, asleep, budget. The trigger (how
        often, and when in her day) is not in this step."""
        settings = self.settings
        if not getattr(settings, "phone_enabled", False):
            return "off"
        if self.transport is None and not str(getattr(settings, "phone_adb_serial", "") or ""):
            return "no_serial"
        if await self._on_store(asleep_for_own_time, self.store, settings, now, job="Phone", logger=log):
            return "asleep"
        if await self._on_store(self._over_budget, now):
            return "budget"
        return ""

    @in_turn("phone")
    async def turn(self, now: float) -> PhoneTurn:
        """One turn at `now`: read the screen, the actions, the note. Gates are in `why_not`."""
        started = self.monotonic()
        turn = PhoneTurn(started=now)
        try:
            with take("phone", now) as free:
                if free:
                    await self._turn(turn, now, started)
                else:
                    turn.end = "busy"
        finally:
            turn.seconds = self.monotonic() - started
            self._log(turn)
        return turn

    async def _turn(self, turn: PhoneTurn, now: float, started: float) -> None:
        transport = self._transport()
        if transport is None:
            turn.end = "off"
            return
        state = await self._read(transport, turn)
        if state is None:
            return
        kind = blocked_screen(state, self._blocked())
        if kind:
            # The turn starts on a blocked app or page (left from maintenance): it goes home first.
            state = await self._go_home(transport, turn, state, kind, step=0)
            if state is None:
                return
        try:
            own = await self._on_store(own_view, self.store, self.settings, now=now)
        except RuntimeError as exc:  # a store that is closing; `own_view` catches the errors of its reads
            log.warning("Own view unavailable error=%s; the phone turn has no own view", type(exc).__name__)
            own = OwnState()
        limit = int(getattr(self.settings, "phone_steps", 12))
        turn.prompt = phone_prompt(name=self._name(), steps=limit, look=render_look(state), locale=normalize_locale(),
                                   own=own)
        await self._actions(transport, turn, state, limit=limit, started=started)

    async def _read(self, transport: PhoneTransport, turn: PhoneTurn) -> PhoneState | None:
        try:
            state = await transport.state()
        except PhoneError as exc:
            turn.end = "unreadable" if isinstance(exc, PhoneUnreadable) else "phone"
            turn.error = f"{type(exc).__name__}:{exc}"
            log.warning("Phone screen unavailable error=%s reason=%s steps=%d", type(exc).__name__, exc, len(turn.steps))
            return None
        trace("phone", "screen", package=state.package, activity=state.activity, elements=len(state.elements),
              cut=state.cut, editable=state.editable, look=trace_text(render_look(state)))
        return state

    async def _go_home(self, transport: PhoneTransport, turn: PhoneTurn, state: PhoneState, kind: str,
                       *, step: int) -> PhoneState | None:
        """BACK then HOME, and the screen after them. None when the phone did not do it or the screen after
        it is still blocked: then the turn ends."""
        turn.blocked += 1
        log.warning("Phone blocked screen in front package=%s kind=%s step=%d; BACK and HOME sent",
                    state.package or "unknown", kind, step)
        try:
            await transport.key("BACK")
            await transport.key("HOME")
        except PhoneError as exc:
            turn.end, turn.error = "phone", f"{type(exc).__name__}:{exc}"
            log.warning("Phone keys not sent after a blocked screen error=%s reason=%s", type(exc).__name__, exc)
            return None
        await self.sleep(SETTLE_SECONDS)
        after = await self._read(transport, turn)
        if after is not None and blocked_screen(after, self._blocked()):
            turn.end = "blocked"
            log.warning("Phone blocked screen still in front package=%s; the turn ends", after.package or "unknown")
            return None
        return after

    async def _actions(self, transport: PhoneTransport, turn: PhoneTurn, state: PhoneState, *, limit: int,
                       started: float) -> None:
        convo: list[dict[str, Any]] = [
            {"role": "system", "content": turn.prompt},
            {"role": "user", "content": "(You have your phone in your hand now.)"},
        ]
        tools = phone_tools()
        while len(turn.steps) < limit:
            left = TURN_SECONDS - (self.monotonic() - started)
            if left <= 0:
                turn.end = "time"
                return
            try:
                content, calls = await asyncio.wait_for(
                    self.llm.chat_with_tools(
                        convo, tools, max_tokens=ROUND_TOKENS, temperature=1.0, thinking=False, kind=PHONE_KIND,
                        deadline=time.monotonic() + left + CLIENT_SLACK,
                    ),
                    timeout=left,
                )
            except TimeoutError:
                turn.end = "time"
                return
            except LLMError as exc:
                if TURN_SECONDS - (self.monotonic() - started) <= CLIENT_SLACK:
                    turn.end = "time"
                else:
                    turn.end, turn.error = "error", type(exc).__name__
                return
            if not calls:
                turn.end = "stopped"
                return
            calls = [
                call if call.id else type(call)(id=f"call_{len(turn.steps)}_{n}", name=call.name, arguments=call.arguments)
                for n, call in enumerate(calls)
            ]
            results: list[str] = []
            for n, call in enumerate(calls):
                if n >= CALLS_PER_REPLY:
                    results.append(OVER_CALLS)
                    continue
                result, state = await self._one(transport, turn, state, call, limit=limit)
                results.append(result)
            if len(calls) > CALLS_PER_REPLY:
                log.info("Phone actions skipped count=%d steps=%d", len(calls) - CALLS_PER_REPLY, len(turn.steps))
            if turn.end in ("done", "stuck", "phone", "unreadable", "blocked") or state is None:
                return
            convo += tool_messages(calls, results, content if isinstance(content, str) else "")
        turn.end = "steps"

    async def _one(self, transport: PhoneTransport, turn: PhoneTurn, state: PhoneState, call: Any, *,
                   limit: int) -> tuple[str, PhoneState | None]:
        """One tool call: a refusal, or one action and the screen after it. Never raises on model output."""
        name = call.name.strip().casefold() if isinstance(call.name, str) else ""
        args = call.arguments if isinstance(call.arguments, dict) else {}
        action = name if name in TOOLS else "unknown"
        if len(turn.steps) >= limit:
            return f"{NOT_DONE}: this turn has no more actions.", state
        refusal, reason, command = self._check(action, args, state, turn)
        after: PhoneState | None = state
        if refusal:
            result = refusal
        elif action == "done":
            result = "You put the phone down."
            turn.end = "done"
        else:
            try:
                if command is not None:
                    await command(transport)
                    await self.sleep(SETTLE_SECONDS)
            except PhoneError as exc:
                turn.end, turn.error = "phone", f"{type(exc).__name__}:{exc}"
                log.warning("Phone action not done error=%s reason=%s action=%s step=%d", type(exc).__name__, exc,
                            action, len(turn.steps) + 1)
                result, reason = f"{NOT_DONE}: the phone did not answer.", "phone"
                after = None
            else:
                after = await self._read(transport, turn)
                if after is None:
                    # The code cannot know what is in front: HOME is the safe screen, and the turn ends.
                    try:
                        await transport.key("HOME")
                    except PhoneError as exc:
                        log.warning("Phone HOME not sent after an unreadable screen error=%s", type(exc).__name__)
                    result, reason = f"{NOT_DONE}: the screen could not be read after this; the turn ends.", "unreadable"
                else:
                    kind = blocked_screen(after, self._blocked())
                    if kind:
                        result, reason = BLOCKED_RESULT, f"blocked_{kind.replace(':', '_')}"
                        after = await self._go_home(transport, turn, after, kind, step=len(turn.steps) + 1)
                    else:
                        result = ("Done. " if action != "look" else "") + "The screen now:\n" + render_look(after)
        refused = result.startswith(NOT_DONE)
        turn.refused += refused
        if refused and reason not in ("phone", "unreadable"):
            tried = f"{action} {_args_key(args)}"
            turn.tried[tried] = turn.tried.get(tried, 0) + 1
            if turn.tried[tried] >= STUCK_REFUSALS and turn.end not in ("blocked", "phone", "unreadable"):
                turn.end = "stuck"
                result = f"{result} {STUCK_LINE}"
        package = (after or state).package
        turn.steps.append(Step(action, args, result, refused, reason, package))
        log.info("Phone action step=%d action=%s refused=%s reason=%s package=%s", len(turn.steps), action, refused,
                 reason or "none", package or "unknown")
        trace("phone", "action", step=len(turn.steps), action=action, refused=refused, reason=reason,
              args=trace_text(args), result=trace_text(result))
        return result, after

    def _check(self, action: str, args: dict[str, Any], state: PhoneState,
               turn: PhoneTurn) -> tuple[str, str, Callable[[PhoneTransport], Awaitable[None]] | None]:
        """(refusal, reason word, command). A refusal is "" when the action can run; `command` is None for
        an action that sends nothing to the phone (look, done)."""
        if action == "unknown":
            return f"{NOT_DONE}: the tools are {', '.join(TOOLS)}.", "unknown_tool", None
        if action == "look":
            return "", "", None
        if action == "done":
            turn.note, turn.note_reason = clean_note(args.get("note"))
            return "", "", None
        if action == "tap":
            index = args.get("index")
            if isinstance(index, bool) or not isinstance(index, int):
                return f'{NOT_DONE}: `index` is the number of an element, for example {{"index": 3}}.', "bad_index", None
            element = state.element(index)
            if element is None:
                return f"{NOT_DONE}: the screen has no element {index}. Read the list again with look.", "no_element", None
            kind = blocked_word(element.text)
            # The label of a blocked app is refused on each screen; the name of a blocked page in Settings
            # only (an app can have its own "Accounts"). Each other way to a blocked page is caught after it.
            if kind == "app" or (kind and state.package in SETTINGS_PACKAGES):
                return (f"{NOT_DONE}: element {index} opens an app or a page that is not for you (it keeps the phone "
                        "running and connected)."), "blocked_label", None
            centre = element.centre()
            if centre is None:
                return f"{NOT_DONE}: element {index} has no place on the screen.", "no_bounds", None
            x, y = centre
            return "", "", lambda t: t.tap(x, y)
        if action == "type":
            text = args.get("text")
            if not isinstance(text, str) or not text.strip():
                return f'{NOT_DONE}: `text` is the text to type, for example {{"text": "hello"}}.', "bad_text", None
            if len(text) > TYPE_CHARS:
                return f"{NOT_DONE}: at most {TYPE_CHARS} characters at one time.", "too_long", None
            if _CONTROL.search(text):
                return f"{NOT_DONE}: the text has a line break or a control character; use the key ENTER.", "control", None
            if not state.editable:
                return f"{NOT_DONE}: no field that takes text has the focus. Tap a field first.", "not_editable", None
            return "", "", lambda t: t.type_text(text)
        if action == "swipe":
            direction = args.get("direction")
            direction = direction.strip().casefold() if isinstance(direction, str) else ""
            if direction not in DIRECTIONS:
                return f"{NOT_DONE}: `direction` is one of {', '.join(DIRECTIONS)}.", "bad_direction", None
            x1, y1, x2, y2 = swipe_points(direction, state.screen)
            if not swipe_allowed(y1, y2, state.screen):
                return (f"{NOT_DONE}: a swipe down from the top edge opens the notification shade, which is not "
                        "for you."), "shade", None
            return "", "", lambda t: t.swipe(x1, y1, x2, y2, SWIPE_MS)
        # key
        key = args.get("name")
        key = key.strip().upper() if isinstance(key, str) else ""
        if key not in KEYS:
            return f"{NOT_DONE}: `name` is one of {', '.join(KEYS)}.", "bad_key", None
        return "", "", lambda t: t.key(key)

    def _log(self, turn: PhoneTurn) -> None:
        note_word = "kept" if turn.note else (f"dropped:{turn.note_reason}" if turn.note_reason else "none")
        if turn.end == "error":
            log.warning("Phone turn ended by a model error error=%s steps=%d", turn.error, len(turn.steps))
        elif turn.end == "time":
            log.warning("Phone turn cut by its time limit after=%ds steps=%d", int(turn.seconds), len(turn.steps))
        trace("phone", "note", note=trace_text(turn.note), reason=turn.note_reason)
        log_event(
            log, "Phone turn steps=%d refused=%d blocked=%d end=%s note=%s took=%ds",
            len(turn.steps), turn.refused, turn.blocked, turn.end, note_word, int(turn.seconds),
        )


def swipe_allowed(y1: int, y2: int, screen: tuple[int, int]) -> bool:
    """False for a swipe down that starts in the top SHADE_PART of the screen (it opens the notification shade).
    `swipe_points` starts each swipe at 20 % of the height or lower; this check holds if that changes."""
    return not (y2 > y1 and y1 < screen[1] * SHADE_PART)


def swipe_points(direction: str, screen: tuple[int, int]) -> tuple[int, int, int, int]:
    """The start and the end of a swipe in the middle of the screen. `up` moves the finger up."""
    width, height = screen
    cx, cy = width // 2, height // 2
    dx, dy = width * 3 // 10, height * 3 // 10
    return {
        "up": (cx, cy + dy, cx, cy - dy),
        "down": (cx, cy - dy, cx, cy + dy),
        "left": (cx + dx, cy, cx - dx, cy),
        "right": (cx - dx, cy, cx + dx, cy),
    }[direction]


def _args_key(args: Any) -> str:
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(args)
