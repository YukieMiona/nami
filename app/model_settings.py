"""The settings of the model providers and of the models of each use: their text form, and its check.

Two kinds of setting, each a JSON text in the environment or in the override file:

- `MODEL_PROVIDERS` (from the environment only: the override file and the control app cannot set it): a list of model endpoints, `[{"name": "openai", "format": "openai-responses",
  "base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"}]`. `key_env` is the NAME of
  the environment variable that holds the key. The key is in no setting, no log line and no answer of
  the control API.
- `MODEL_PROVIDERS_APP` (from the override file only): the providers that the owner adds in the
  control app, in the same form with no `key_env`. Their keys are in the provider key file. A
  provider of `MODEL_PROVIDERS` wins over one of the control app with the same name, and the control app
  cannot change or remove a provider of the environment.
- A provider of either list can have `headers`, a map of extra request headers: not a header that
  carries the key or the request (`REFUSED_HEADERS`), and a value of visible ASCII characters. `{session}`
  in a value is the ID of the process (`llm_types.session_headers`). Header values are not secret.
- `MODEL_USE_REPLY`, `MODEL_USE_BACKGROUND`, `MODEL_USE_WORLD`, `MODEL_USE_VISION`: the models of one
  use in their order, `[{"provider": "anthropic", "model": "claude-haiku-5-5"}, {"provider": "primary"}]`.
  An empty model name is the model of the provider. With no text, the use keeps the order of the old
  settings (`REPLY_PROVIDER`, `REPLY_MODEL_ORDER`, `WORLD_MODEL_PROVIDER`, `WORLD_MODEL_ORDER`).

Three providers come from the old settings and are not in `MODEL_PROVIDERS` (`BUILT_IN`): `primary`
(`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`), `fallback` (`LLM_FALLBACK_*`) and `anthropic`
(`ANTHROPIC_API_KEY`, `REPLY_MODEL`).

This module has no dependency on the bot: `config.Settings.validate` and `app/providers.py` use it.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

OPENAI_CHAT = "openai-chat"
OPENAI_RESPONSES = "openai-responses"
ANTHROPIC_MESSAGES = "anthropic-messages"
# The native Gemini API: its usage has the cached and the thinking tokens.
GEMINI_GENERATE = "gemini-generate"
FORMATS: tuple[str, ...] = (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES, GEMINI_GENERATE)
# The uses that have an order of models: the groups of `llm.USE_GROUPS`.
USES: tuple[str, ...] = ("reply", "background", "world", "vision")
PRIMARY = "primary"
FALLBACK = "fallback"
ANTHROPIC = "anthropic"
BUILT_IN: tuple[str, ...] = (PRIMARY, FALLBACK, ANTHROPIC)
PROVIDERS_KEY = "MODEL_PROVIDERS"
APP_PROVIDERS_KEY = "MODEL_PROVIDERS_APP"
# The most providers of MODEL_PROVIDERS and MODEL_PROVIDERS_APP together (with the 3 built-in providers,
# the key file has room for each: `provider_keys.MOST`).
PROVIDERS_MAX = 12
ORDER_MAX = 6
MODEL_NAME_MAX = 120
BASE_URL_MAX = 200
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# The name of a key variable ends with _API_KEY, so a provider cannot name another secret of the
# environment (the bot token) as its key.
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,55}_API_KEY$")
# The headers of a provider. A refused name carries the key or the request: a header of a setting
# must not replace the key header of the format or send the key a second time.
REFUSED_HEADERS = frozenset({
    "authorization", "proxy-authorization", "x-api-key", "x-goog-api-key", "host", "content-type",
    "content-length", "cookie", "transfer-encoding",
})
# A name with one of these parts can carry a credential: `api-key`, `cf-aig-authorization`,
# `x-portkey-api-key`. Its value would stay in the override file, show in `GET /api/models` and go to a new
# host after a change of the base URL, while the stored key does not.
REFUSED_HEADER_PARTS = ("key", "token", "secret", "auth", "password", "signature", "cookie")
HEADERS_MAX = 8
HEADER_VALUE_MAX = 200
_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
# Visible ASCII and the space: no CR, LF or other control character (no second header in a value).
_HEADER_VALUE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?")


def use_key(use: str) -> str:
    """The name of the setting with the order of `use`."""
    return f"MODEL_USE_{use.upper()}"


USE_KEYS: dict[str, str] = {use_key(use): use for use in USES}


@dataclass(frozen=True)
class ProviderSpec:
    """One provider of `MODEL_PROVIDERS` or `MODEL_PROVIDERS_APP`. `key_env` is the name of a variable, not
    a key; a provider of the control app has none. `headers`: (lower-case name, value) pairs."""

    name: str
    format: str
    base_url: str = ""
    key_env: str = ""
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Preset:
    """A preset of the control app: it fills the format, the base URL and the headers of a new
    provider. No preset has a key."""

    id: str
    name: str
    format: str
    base_url: str
    headers: tuple[tuple[str, str], ...] = ()
    # The page of the provider where the owner makes a key, and its API documentation ("": not known).
    keys_url: str = ""
    docs_url: str = ""
    # The other formats of the provider and the base URL of each. `format` and `base_url` are the
    # default pair; `endpoints()` puts it first.
    more: tuple[tuple[str, str], ...] = ()

    def endpoints(self) -> dict[str, str]:
        """Each format of the preset and its base URL, the default pair first."""
        return {self.format: self.base_url, **dict(self.more)}


# The presets of the control app, in the order of the page. The owner can change each field after a preset.
# The links are the pages of each provider (checked 2026-12-04); a link that was not confirmed is empty.
# The base URLs of the other formats are those of the API documentation of each provider (checked
# 2026-12-04): OpenAI serves Chat Completions and Responses under one base URL
# (developers.openai.com/api/docs); Gemini has an OpenAI-compatible endpoint
# (ai.google.dev/gemini-api/docs/openai); DeepSeek has an Anthropic-compatible endpoint
# (api-docs.deepseek.com/guides/anthropic_api).
PRESETS: tuple[Preset, ...] = (
    Preset("openai", "OpenAI", OPENAI_RESPONSES, "https://api.openai.com/v1",
           keys_url="https://platform.openai.com/api-keys", docs_url="https://developers.openai.com/api/docs",
           more=((OPENAI_CHAT, "https://api.openai.com/v1"),)),
    Preset("anthropic", "Anthropic", ANTHROPIC_MESSAGES, "https://api.anthropic.com",
           keys_url="https://platform.claude.com/settings/keys", docs_url="https://platform.claude.com/docs"),
    Preset("gemini", "Google Gemini", GEMINI_GENERATE, "https://generativelanguage.googleapis.com/v1beta",
           keys_url="https://aistudio.google.com/apikey", docs_url="https://ai.google.dev/gemini-api/docs",
           more=((OPENAI_CHAT, "https://generativelanguage.googleapis.com/v1beta/openai"),)),
    Preset("opencode-go", "OpenCode Go", OPENAI_CHAT, "https://opencode.ai/inference/go/openai/v1",
           (("x-opencode-session", "{session}"),), docs_url="https://opencode.ai/docs/go",
           more=((ANTHROPIC_MESSAGES, "https://opencode.ai/inference/go/anthropic"),
                 (GEMINI_GENERATE, "https://opencode.ai/inference/go/google/v1beta"))),
    Preset("deepseek", "DeepSeek", OPENAI_CHAT, "https://api.deepseek.com/v1",
           keys_url="https://platform.deepseek.com/api_keys", docs_url="https://api-docs.deepseek.com",
           more=((ANTHROPIC_MESSAGES, "https://api.deepseek.com/anthropic"),)),
    Preset("openrouter", "OpenRouter", OPENAI_CHAT, "https://openrouter.ai/api/v1",
           keys_url="https://openrouter.ai/settings/keys", docs_url="https://openrouter.ai/docs"),
)
PRESETS_BY_ID: dict[str, Preset] = {preset.id: preset for preset in PRESETS}


@dataclass(frozen=True)
class Entry:
    """One model of an order: the name of a provider, a model name ("" for the model of the provider),
    and a reasoning effort ("" sends none: some models of the OpenAI formats refuse the field)."""

    provider: str
    model: str = ""
    effort: str = ""


# The reasoning efforts that an entry can name. A model that does not know one refuses the request, and the
# next model of the order answers.
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


class NotValid(ValueError):
    """The text of a setting is not valid. The message tells why, with no part of a base URL."""


def _rows(text: str, what: str, most: int) -> list[dict]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise NotValid(f"{what} is not JSON") from exc
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise NotValid(f"{what} must be a JSON list of objects")
    if len(data) > most:
        raise NotValid(f"{what} has more than {most} entries")
    return data


def _text(row: dict, field: str) -> str:
    value = row.get(field, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise NotValid(f"the field {field} must be a text")
    return value.strip()


def _base_url(url: str, fmt: str) -> str:
    if not url:
        if fmt == ANTHROPIC_MESSAGES:
            return ""  # the default endpoint of the SDK
        raise NotValid(f"a provider of the format {fmt} needs a base_url")
    bad = (
        len(url) > BASE_URL_MAX or not url.startswith(("https://", "http://")) or not url.isprintable()
        or any(ch in url for ch in " @?#\\\"'<>")
    )
    host = ""
    if not bad:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            _port = parts.port  # raises ValueError for a port that is no number
            host.encode("idna")
        except ValueError:  # UnicodeError (a host that is not IDNA) is a ValueError
            bad = True
    if bad or not host:
        raise NotValid("a base_url must be an http or https address with a host, and no user name, query or space")
    if url.startswith("http://") and not _private_host(host):
        raise NotValid("a base_url with http:// must have a loopback or private address; use https:// for each other host")
    return url.rstrip("/")


def _private_host(host: str) -> bool:
    """True for `localhost` and for an IP address that is loopback or private (an endpoint on this host or
    in its own network). A key must not go to another host in plain text."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def check_name(name: str) -> str:
    """`name` in lower case when it can be the name of a provider of a list. Raises NotValid."""
    name = name.strip().lower()
    if not _NAME.match(name):
        raise NotValid("a provider name has 1 to 32 characters of a-z, 0-9, _ and -, and starts with a letter")
    if name in BUILT_IN:
        raise NotValid(f"the provider name {name} is used by the old settings")
    return name


def parse_headers(raw: Any, name: str) -> tuple[tuple[str, str], ...]:
    """The headers of the provider `name`: a JSON object of names and values (None gives none), as sorted
    (lower-case name, value) pairs. Raises NotValid. The text of an error has no header value."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise NotValid(f"the headers of the provider {name} must be a JSON object of names and values")
    if len(raw) > HEADERS_MAX:
        raise NotValid(f"the provider {name} has more than {HEADERS_MAX} headers")
    found: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _HEADER_NAME.fullmatch(key):
            raise NotValid(f"a header name of the provider {name} has 1 to 64 characters of A-Z, a-z, 0-9 and -")
        low = key.lower()
        if low in REFUSED_HEADERS or any(part in low for part in REFUSED_HEADER_PARTS):
            raise NotValid(
                f"the provider {name} cannot set the header {low}: it carries the key or the request, or its name has"
                " key, token, secret, auth, password, signature or cookie")
        if low in found:
            raise NotValid(f"the provider {name} has the header {low} two times")
        if not isinstance(value, str) or len(value) > HEADER_VALUE_MAX or not _HEADER_VALUE.fullmatch(value):
            raise NotValid(
                f"the value of the header {low} of the provider {name} must have 1 to {HEADER_VALUE_MAX} visible ASCII"
                " characters, with no line break"
            )
        found[low] = value
    return tuple(sorted(found.items()))


def parse_providers(text: str, *, app: bool = False) -> tuple[ProviderSpec, ...]:
    """The providers of the text of `MODEL_PROVIDERS` ("" gives none), or of `MODEL_PROVIDERS_APP` with
    `app`: a provider of the control app has no `key_env` (a setting of the app must not send a key of the
    environment to an address of the app). Raises NotValid."""
    if not (text or "").strip():
        return ()
    what = APP_PROVIDERS_KEY if app else PROVIDERS_KEY
    specs: list[ProviderSpec] = []
    for row in _rows(text, what, PROVIDERS_MAX):
        name = check_name(_text(row, "name"))
        fmt = _text(row, "format").lower()
        key_env = _text(row, "key_env")
        if any(spec.name == name for spec in specs):
            raise NotValid(f"the provider name {name} is used two times")
        if fmt not in FORMATS:
            raise NotValid(f"the format of the provider {name} must be one of: " + ", ".join(FORMATS))
        if app and key_env:
            raise NotValid(f"the provider {name} of the control app has no key_env: its key is in the provider key file")
        if not app and not _KEY_ENV.match(key_env):
            raise NotValid(f"the key_env of the provider {name} must be the name of a variable that ends with _API_KEY")
        headers = parse_headers(row.get("headers"), name)
        specs.append(ProviderSpec(name, fmt, _base_url(_text(row, "base_url"), fmt), key_env, headers))
    return tuple(specs)


def parse_app_providers(text: str) -> tuple[tuple[ProviderSpec, ...], tuple[tuple[str, str], ...]]:
    """The valid providers of the text of `MODEL_PROVIDERS_APP`, and (name, reason) of each provider that is
    not valid ("" for a name that is not valid). Only the control app writes the text, with the check of its
    time; a provider that a later check refuses (a header name in an override file of before) is left
    out alone, so that the bot starts and the other providers keep their keys. `app/providers.py` writes one
    ERROR line for it. A text that is not a JSON list of objects, too many providers and a name used two
    times raise NotValid, as before."""
    if not (text or "").strip():
        return (), ()
    specs: list[ProviderSpec] = []
    refused: list[tuple[str, str]] = []
    for row in _rows(text, APP_PROVIDERS_KEY, PROVIDERS_MAX):
        try:
            spec = parse_providers(json.dumps([row]), app=True)[0]
        except NotValid as exc:
            raw = row.get("name")
            name = raw.strip().lower() if isinstance(raw, str) else ""
            refused.append((name if _NAME.match(name) else "", str(exc)))
            continue
        if any(item.name == spec.name for item in specs):
            raise NotValid(f"the provider name {spec.name} is used two times")
        specs.append(spec)
    return tuple(specs), tuple(refused)


def providers_text(specs: tuple[ProviderSpec, ...] | list[ProviderSpec]) -> str:
    """The text of `MODEL_PROVIDERS` or `MODEL_PROVIDERS_APP` for `specs`; "" for none."""
    if not specs:
        return ""
    rows = [
        {"name": s.name, "format": s.format, "base_url": s.base_url, **({"key_env": s.key_env} if s.key_env else {}),
         **({"headers": dict(s.headers)} if s.headers else {})}
        for s in specs
    ]
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def all_providers(env: tuple[ProviderSpec, ...], app: tuple[ProviderSpec, ...]) -> tuple[ProviderSpec, ...]:
    """The providers of the environment, then each provider of the control app whose name the environment
    does not use, up to `PROVIDERS_MAX` in all. The environment wins: the control app cannot hide or change
    one of its providers."""
    names = {spec.name for spec in env}
    return (env + tuple(spec for spec in app if spec.name not in names))[:PROVIDERS_MAX]


def provider_lists(settings: Any) -> tuple[tuple[ProviderSpec, ...], tuple[ProviderSpec, ...], list[str]]:
    """The providers of the environment and of the control app in `settings`, and the problems of their
    texts. A text that is not valid gives no provider (`Settings.validate` tells it). A provider of the
    control app that is not valid is left out with no problem (`parse_app_providers`, `refused_app_providers`)."""
    found: list[str] = []
    lists: list[tuple[ProviderSpec, ...]] = []
    for key, field, app in ((PROVIDERS_KEY, "model_providers", False), (APP_PROVIDERS_KEY, "model_providers_app", True)):
        try:
            text = getattr(settings, field, "")
            lists.append(parse_app_providers(text)[0] if app else parse_providers(text))
        except NotValid as exc:
            found.append(f"{key}: {exc}")
            lists.append(())
    return lists[0], lists[1], found


def refused_app_providers(settings: Any) -> tuple[tuple[str, str], ...]:
    """(name, reason) of each provider of the control app in `settings` that `parse_app_providers` leaves out."""
    try:
        return parse_app_providers(getattr(settings, "model_providers_app", ""))[1]
    except NotValid:
        return ()  # `provider_lists` tells a text that is not valid


#: The host of the Messages API when a provider of that format has no base URL (the default of the SDK).
ANTHROPIC_HOST = "api.anthropic.com"


def host_of(base_url: str, fmt: str = "") -> str:
    """The lower-case host name of a base URL; for no base URL, the host of the SDK of the Messages format, or ""."""
    if not (base_url or "").strip():
        return ANTHROPIC_HOST if fmt == ANTHROPIC_MESSAGES else ""
    try:
        return (urlsplit(base_url.strip()).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def hosts_of(llm_base_url: str, fallback_base_url: str, specs: tuple[ProviderSpec, ...]) -> dict[str, str]:
    """The host of each provider, by name: the host that a stored key of that provider is bound to. A
    provider with no host (a fallback with no base URL) is not in it."""
    found = {PRIMARY: host_of(llm_base_url), FALLBACK: host_of(fallback_base_url), ANTHROPIC: ANTHROPIC_HOST}
    found.update({spec.name: host_of(spec.base_url, spec.format) for spec in specs})
    return {name: host for name, host in found.items() if host}


def provider_hosts(settings: Any) -> dict[str, str]:
    """`hosts_of` for the providers of `settings`."""
    return hosts_of(str(getattr(settings, "llm_base_url", "")), str(getattr(settings, "llm_fallback_base_url", "")),
                    provider_specs(settings))


def provider_specs(settings: Any) -> tuple[ProviderSpec, ...]:
    """Each provider of `settings` that is not built in (`all_providers`)."""
    env, app, _found = provider_lists(settings)
    return all_providers(env, app)


def parse_order(text: str, use: str = "") -> tuple[Entry, ...]:
    """The models of the text of a `MODEL_USE_*` setting ("" gives none: the old settings give the order).
    Raises NotValid. The rules of the order:

    - `primary` and `fallback` are in it one time at most; `fallback` only after `primary`, as the last entry.
    - An image description (`vision`) does not use `fallback`: that model reads no image.
    - The replies (`reply`) have `primary`: the tool rounds, the JSON calls and the replies out of the scope
      of the reply model (REPLY_MODEL_FOR) need it.
    - One provider and model is in it one time."""
    if not (text or "").strip():
        return ()
    what = use_key(use) if use else "the order"
    entries: list[Entry] = []
    for row in _rows(text, what, ORDER_MAX):
        provider = _text(row, "provider").lower()
        model = _text(row, "model")
        effort = _text(row, "effort").lower()
        if not _NAME.match(provider):
            raise NotValid(f"{what} has an entry with no provider name")
        if len(model) > MODEL_NAME_MAX or not model.isprintable():
            raise NotValid(f"{what} has a model name that is not a text of {MODEL_NAME_MAX} printable characters or less")
        if effort and (effort not in EFFORTS or provider in (PRIMARY, FALLBACK)):
            raise NotValid(f"{what} has an effort that is not one of {', '.join(EFFORTS)}, or an effort at primary or fallback")
        entry = Entry(provider, model, effort)
        same = any((e.provider, e.model) == (provider, model) for e in entries)
        if same or (provider in (PRIMARY, FALLBACK) and any(e.provider == provider for e in entries)):
            raise NotValid(f"{what} has the provider {provider} two times")
        entries.append(entry)
    if not entries:
        raise NotValid(f"{what} is an empty list; remove the setting to get the order of the old settings")
    names = [entry.provider for entry in entries]
    if FALLBACK in names and (names[-1] != FALLBACK or PRIMARY not in names):
        raise NotValid(f"{what} can have fallback only as the last entry, after primary")
    if use == "reply" and PRIMARY not in names:
        raise NotValid(f"{what} must have primary: the tool rounds and the joins of a reply need it")
    if use == "vision" and FALLBACK in names:
        raise NotValid(f"{what} cannot have fallback: the fallback model reads no image")
    return tuple(entries)


def order_text(entries: tuple[Entry, ...] | list[Entry]) -> str:
    """The text of a `MODEL_USE_*` setting for `entries`; "" for none."""
    if not entries:
        return ""
    rows = [{"provider": e.provider, "model": e.model, **({"effort": e.effort} if e.effort else {})} for e in entries]
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def canonical(key: str, raw: Any) -> str | None:
    """`raw` (a JSON text, or a list of objects) as the text of the setting `key`; None when it is not valid."""
    text = raw if isinstance(raw, str) else None
    if isinstance(raw, list):
        try:
            text = json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
    if text is None:
        return None
    try:
        if key in (PROVIDERS_KEY, APP_PROVIDERS_KEY):
            return providers_text(parse_providers(text, app=key == APP_PROVIDERS_KEY))
        if key in USE_KEYS:
            return order_text(parse_order(text, USE_KEYS[key]))
    except NotValid:
        return None
    return None


def problems(settings: Any, env: Mapping[str, str] | None = None) -> list[str]:
    """The problems of the model settings of `settings` (for `Settings.validate`): a text that is not
    valid, an order that names a provider that is not configured, and an order that names a provider whose
    key variable is not set in `env` (the environment of the process): its model cannot be built, and the
    use would go to the primary with no notice to the owner. A key that the owner set in the control app
    (`settings.provider_keys`) counts as set."""
    env = os.environ if env is None else env
    stored = dict(getattr(settings, "provider_keys", ()))
    env_specs, app_specs, found = provider_lists(settings)
    if found:
        return found
    names = set(BUILT_IN)
    # An order can name a provider of the control app that is left out: its entry is not used, with
    # an ERROR line (`providers.plans_for`), and the bot starts.
    names.update(name for name, _reason in refused_app_providers(settings))
    key_envs = {spec.name: spec.key_env for spec in all_providers(env_specs, app_specs)}
    names.update(key_envs)
    has_fallback = bool(
        getattr(settings, "llm_fallback_base_url", "") and getattr(settings, "llm_fallback_model", "")
        and getattr(settings, "llm_fallback_api_key", "")
    )
    for key, use in USE_KEYS.items():
        try:
            entries = parse_order(getattr(settings, key.lower(), ""), use)
        except NotValid as exc:
            found.append(str(exc))
            continue
        for entry in entries:
            if entry.provider not in names:
                found.append(f"{key} names the provider {entry.provider}, which is not in {PROVIDERS_KEY}")
            elif entry.provider == FALLBACK and not has_fallback:
                found.append(f"{key} names fallback, and no fallback is configured (LLM_FALLBACK_*)")
            elif entry.provider == ANTHROPIC and not settings.model_defaults.key:
                found.append(f"{key} names anthropic, which needs ANTHROPIC_API_KEY")
            elif entry.provider in key_envs and not stored.get(entry.provider) and not key_envs[entry.provider]:
                found.append(f"{key} names the provider {entry.provider}, which has no key; set its key in the control app")
            elif entry.provider in key_envs and not stored.get(entry.provider) and not str(env.get(key_envs[entry.provider]) or "").strip():
                found.append(f"{key} names the provider {entry.provider}, and its key variable {key_envs[entry.provider]} is not set")
    return found


@dataclass(frozen=True)
class ModelDefaults:
    """The orders and Messages defaults of one settings snapshot. Only the built-in provider gets the key and workspace."""

    orders: Mapping[str, tuple[Entry, ...]]
    model: str
    key: str = dataclasses.field(repr=False)
    workspace: str
    effort: str
    style: str
    reply_second: bool  # Also used by the bench when it supplies its own model.

    def selected(self, use: str) -> bool:
        return Entry(ANTHROPIC) in self.orders[use]


def defaults(settings: Any) -> ModelDefaults:
    """Translate the old switches into the same entries that MODEL_USE_* supplies."""
    primary = (Entry(PRIMARY),)
    fallback = (Entry(FALLBACK),) if (
        settings.llm_fallback_base_url and settings.llm_fallback_model and settings.llm_fallback_api_key
    ) else ()

    def order(provider: str, position: str) -> tuple[Entry, ...]:
        if provider != ANTHROPIC:
            return primary + fallback
        before = (Entry(ANTHROPIC),)
        return (before + primary if position == "first" else primary + before) + fallback

    return ModelDefaults(
        orders={
            "reply": order(settings.reply_provider, settings.reply_model_order),
            "world": order(settings.world_model_provider, settings.world_model_order),
            "background": primary + fallback, "vision": primary,
        },
        model=settings.reply_model, key=settings.anthropic_api_key, workspace=settings.anthropic_workspace_id,
        effort=settings.reply_effort, style=settings.reply_model_style, reply_second=settings.reply_model_order == "second",
    )
