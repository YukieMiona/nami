"""Speech-to-Text (STT) and Text-to-Speech (TTS) integration pipeline.

Provides pluggable audio transcription and speech synthesis with automatic fallback:
- STT: Local private faster-whisper endpoint (Priority A) -> Cloud Whisper API (Fallback B);
- TTS: Standard OpenAI-compatible speech synthesis endpoint -> Silent fallback on failure.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import subprocess
from collections.abc import Callable

import aiohttp

from .clip_frames import FFMPEG_SEM, FFMPEG_TIMEOUT, QUIET, WAV_PIPE, media_command
from .config import JA_STYLES, default_stt_model

log = logging.getLogger(__name__)

_SPEECH_NETWORK_ERRORS = (aiohttp.ClientError, TimeoutError, OSError, RuntimeError)

# Common Whisper hallucinations on blank audio or background noise
_WHISPER_HALLUCINATIONS = frozenset(
    {
        "you",
        "thank you",
        "thank you.",
        "thank you very much.",
        "thanks for watching",
        "thanks for watching!",
        "thanks for watching.",
        "please subscribe",
        "please subscribe!",
        "bye",
        "bye-bye",
        "bye bye",
        "[music]",
        "(music)",
        "music",
        "...",
        "字幕由amara.org社区提供",
        "未经允许不得转载",
    }
)

_HALLUCINATION_PATTERN = re.compile(
    r"^(\[[^\]]*\]|\([^\)]*\)|thank you very much|thank you|you|thanks for watching|please subscribe|bye-bye|bye bye|bye|\.+|字幕由\s*amara\.org\s*社区提供|未经允许不得转载)[.!?。！？\s]*$",
    re.IGNORECASE,
)


def _clean_transcription(text: str) -> str:
    """Strip common Whisper hallucination artifacts generated from silent or noisy audio."""
    stripped = text.strip()
    if not stripped:
        return ""
    normalized = re.sub(r"\s+", " ", stripped).lower()
    if normalized in _WHISPER_HALLUCINATIONS or _HALLUCINATION_PATTERN.fullmatch(stripped):
        return ""
    # Strip wrapping brackets if it's purely a music/sound descriptor
    if normalized.startswith(("[", "(")) and normalized.endswith(("]", ")")) and "music" in normalized:
        return ""
    return stripped


async def transcribe_voice(
    audio_bytes: bytes,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    fallback_base_url: str | None = None,
    fallback_api_key: str | None = None,
    fallback_model: str | None = None,
    language: str | None = "zh",
    prompt: str | None = None,
    connect_timeout: float = 3.0,
    timeout: float = 15.0,
    still_allowed: Callable[[], bool] | None = None,
) -> str | None:
    """Transcribe Ogg Opus bytes to text using standard /v1/audio/transcriptions endpoint. The bot encoded them itself
    (`clip_frames.own_sound`, `watch.listen`): no file, name or type of a member goes to a speech service.

    Attempts primary endpoint first (e.g. local private faster-whisper via Tailscale),
    then transparently falls back to secondary cloud endpoint if configured.

    Returns the text. Returns "" when an endpoint answered and found no usable text (no
    speech), and None when no endpoint answered (none is set, or each one failed).
    """
    if not audio_bytes:
        return None

    endpoints = []
    if base_url:
        endpoints.append((base_url.rstrip("/"), api_key, model or default_stt_model(base_url)))
    if fallback_base_url:
        # The fallback is a different provider, so the primary model name must not leak into it.
        target_fallback = (fallback_model or "").strip() or default_stt_model(fallback_base_url)
        endpoints.append((fallback_base_url.rstrip("/"), fallback_api_key, target_fallback))

    if not endpoints:
        log.info("Voice transcription skipped reason=no_endpoint")
        return None

    answered = False
    for target_url, key, target_model in endpoints:
        # A member can use /forgetme during the download or the first request.
        if still_allowed and not still_allowed():
            return None
        if target_url.endswith("/audio/transcriptions"):
            api_url = target_url
        elif target_url.endswith("/v1"):
            api_url = f"{target_url}/audio/transcriptions"
        else:
            api_url = f"{target_url}/v1/audio/transcriptions"

        headers = {}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        form = aiohttp.FormData()
        form.add_field("file", io.BytesIO(audio_bytes), filename="voice.ogg", content_type="audio/ogg")
        form.add_field("model", target_model)
        if language and language.strip().lower() not in ("auto", "none"):
            # This model of OpenAI takes a list of languages, and no field `language`.
            form.add_field("languages[]" if target_model == "gpt-transcribe" else "language", language.strip())
        if prompt and prompt.strip():
            form.add_field("prompt", prompt.strip())

        try:
            # Use strict connect_timeout to rapidly fail over if local Tailscale node is sleeping
            timeout_cfg = aiohttp.ClientTimeout(total=timeout, sock_connect=connect_timeout)
            async with (
                aiohttp.ClientSession(timeout=timeout_cfg) as session,
                session.post(api_url, data=form, headers=headers) as resp,
            ):
                if resp.status == 200:
                    data = await resp.json()
                    raw_text = (data.get("text") or "").strip()
                    cleaned_text = _clean_transcription(raw_text)
                    if cleaned_text:
                        return cleaned_text
                    answered = True
                    log.info("STT endpoint gave no usable text url=%s chars=%d; the next endpoint is tried", api_url, len(raw_text or ""))
                    continue
                err_text = await resp.text()
                log.warning("STT endpoint refused url=%s status=%d body_chars=%d", api_url, resp.status, len(err_text))
        except (*_SPEECH_NETWORK_ERRORS, ValueError, AttributeError) as exc:
            # ValueError and AttributeError: a 200 response with malformed JSON or the wrong
            # shape. Try the next endpoint, as for a transport failure.
            log.warning("STT transcription failed url=%s error=%s", api_url, type(exc).__name__)

    return "" if answered else None


# Tone-adaptive prosody profiles for Little Whale's dynamic persona moods
_PROSODY_PROFILES = {
    "savage": {"rate": "+10%", "pitch": "+5Hz"},
    "normal": {"rate": "+0%", "pitch": "+0Hz"},
    "mild": {"rate": "-5%", "pitch": "+10Hz"},
}


def build_ssml(
    text: str,
    *,
    voice: str = "alloy",
    tone: str = "normal",
    rate: str | None = None,
    pitch: str | None = None,
) -> str:
    """Construct standard W3C SSML markup tailored to Little Whale's dynamic persona tone."""
    profile = _PROSODY_PROFILES.get(tone, _PROSODY_PROFILES["normal"])
    target_rate = rate or profile["rate"]
    target_pitch = pitch or profile["pitch"]

    escaped = html.escape(text.strip())
    # Insert natural micro-pauses after full stops and commas for expressive cadence
    escaped = re.sub(r"([。！？!?.])\s*", r'\1<break time="150ms"/>', escaped)
    escaped = re.sub(r"([，,])\s*", r'\1<break time="80ms"/>', escaped)

    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
        f'<voice name="{voice}">'
        f'<prosody rate="{target_rate}" pitch="{target_pitch}">'
        f"{escaped}"
        f"</prosody></voice></speak>"
    )


_KANA_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")
_HIRAGANA_RE = re.compile(r"[\u3041-\u3096]")
_HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")
# Kana that a Chinese sentence takes as decoration at its end (`太好了ね`, `我在日本です`).
_KANA_TAIL_RE = re.compile(r"(?:です|[だねよなさのかわぞー]){1,5}\W{0,5}$")
# Characters and words that Chinese chat uses all the time and Japanese does not write, apart from `_JA_WORDS_RE`.
_ZH_WORDS_RE = re.compile(
    "[我你妳她它這那哪們哈嗎呢吧啊呀啦嘛喔哦唔係嘅咗佢哋啲冇吃喝很沒麼歡還跟給讓剛說睇了太好去看是]"
    "|今天|明天|昨天|今晚|大家|可以|覺得|真的|真好|不要|不會|不能|不想|東西|時候|早上|晚上|而且|但是|因為|所以|已經|工作|超市|日式|有点"
)
# Japanese words that hold one of them, or a character of JIS level 2. A look around a word leaves out the Chinese phrases
# that have the same characters in a different word (`不好意思`, `好奇怪`, `都怪我`, `是非常`).
_JA_WORDS_RE = re.compile(
    "[完終魅修読満未]了|了承|(?<!不)了解|(?<!不)太(?:[陽鼓郎平刀宰字]|古(?![怪老])|極(?!端))|[丸明皇極]太|"
    "(?<!不)好(?:[物機転]|評(?!論)|調(?!皮)|感(?![謝動人])|奇(?![怪妙])|意(?![思外])|天(?![才真])|青年|敵手|都合|景気)|[格友良愛同嗜絶]好(?!多)|"
    "去年(?!底)|(?<![\\u3400-\\u9fff])過去|[退消撤除逝死]去|看[板護病破守]|(?<!不)是非(?!常)|是正(?=[勧措処]|[^\\u3400-\\u9fff]|$)|"
    "我[々輩]|我慢(?=[強比大]|[^\\u3400-\\u9fff]|$)|我(?:儘|流)(?=[^\\u3400-\\u9fff]|$)|無我|自我(?=[像流]|[^\\u3400-\\u9fff]|$)|(?:(?<![\\u3400-\\u9fff])|大)怪我(?=[人中]|[^\\u3400-\\u9fff]|$)|給[料食与油湯付水仕]|(?:[供支月補配昇任有]|(?<!各)自)給(?![他她它牠我你妳您誰人大])|(?<!到)時給|還[暦元付]|[往帰返送償奪]還|"
    "刹那|旦那|那覇|剛[速力腕健毅]|金剛|[一恐]喝|喝采|東西[線南]|炒飯|拉麺|餃子|饅頭|憂鬱|辛辣|絢爛|爛漫|愛嬌|"
    # Words with a character of JIS level 2 that Chinese uses each day.
    "[完双]璧|几帳面|[瀟お]洒|洒落|[山胡]椒|毛毯|絨[毯緞]|炬燵|賽銭|賽の[河目]|傀儡|傲[慢然]|[古名]刹|咄嗟|咆哮|哺乳|喘息|嗜[好虐]|自嘲|嘲[笑弄]|[豪華]奢|奢侈|"
    "孵化|砂埃|[竹虫]籠|眩惑|寂寥|象嵌|[徘低]徊|恍惚|恫喝|[柘石]榴|榴弾|檸檬|垂涎|焙煎|狡猾|瑕疵|[血喀去]痰|動脈瘤|力瘤|眩暈|睫毛|羊羹|蜘蛛|褪色|躊躇|辟易|僥倖|嗚咽|嗤笑|"
    "嘔吐|彷[彿徨]|憔悴|愕然|驚愕|悲愴|敵愾|戦慄|慄然|慟哭|憐憫|不憫|憧憬|憮然|懺悔|真摯|痙攣|曖昧|朦朧|杞憂|殲滅|濾過|燻製|猥[褻談雑]|卑猥|獰猛|[海川]獺|"
    "瑪瑙|麻痺|[腫潰]瘍|欺瞞|籠[城球]|[御神]籤|[鳥灯]籠|翡翠|薔薇|蜻蛉|蜃気楼|蜥蜴|蝙蝠|蟋蟀|牡蠣|訃報|諧謔|俳諧|誹謗|贅[沢肉]|蹂躙|躑躅|軋轢|邂逅|閻魔|隕石|頸[椎動]|"
    "饂飩|駝鳥|駱駝|髑髏|魑魅|魍魎|鴛鴦|鸚鵡|齟齬|"
    # One of these is a word when no other Han character is next to it (`粽だよ`, and not `標籤`).
    "(?<![\\u3400-\\u9fff])[痣痺皺睨瞼筍簪籠籤粽臍蠍靄頷餡鮑鴉鶉鶯黴鼾齧梟埃瘤痰](?![\\u3400-\\u9fff])"
)
# Characters of JIS level 2 that Japan permits in a given name (table 1 of the name characters). `已` is left out: it is
# a word in Chinese.
_NAME_HAN = frozenset(
    "侑俐凜凛凰勁堯奎崚巖巫彗徠惺昊昴晏晄晟晨暉檜栞梛椰槇橙櫂毬洸洵渾滉漱澪煌熙燎燿珈珀琥瑶皓眸祿稟穰笙絆綺綸羚翔脩苺茉莉菫萠蕾詢諄赳迪逞遙釉頌颯驍麒黎"
)
# Characters of JIS level 2 that Japanese writes in its usual words (`珈琲`, `鮨`) and that Chinese does not use each day:
# none is in level 1 of GB 2312 or of Big5. A character that is there (几, 毯, 賽) counts only in a word of `_JA_WORDS_RE`.
_JA_HAN = _NAME_HAN | frozenset("琲燵饂蕁逡躙丼鋏贔屓罠箒縋蒟蒻謔贄躾轢霙鮨鯱鰈侘儚囃掟揶揄癇癪磔禊鰤")
# A sentence of 1 or 2 characters at the start (`ん？`, `えっ！`). An engine that speaks the first sentence alone makes a
# squeak of it, so it is joined with the next one.
_SHORT_START_RE = re.compile(r"^([^\s。、，,！？!?]{1,2})[。！？!?]+(?=\s*[^\s。！？!?])")
# The longest answer of the engine that is read: 100 s at 48 kHz. 200 characters take about 40 s.
_WAV_MAX_BYTES = 10 * 1024 * 1024


# The engine reads square brackets as a direction. A note in round brackets and an emoji have no sound.
_NOT_SPOKEN_RE = re.compile(r"\[[^\]]*\]|（[^）]*）|\([^)]*\)|[\[\]\U0001f000-\U0001faff\u2600-\u27bf\ufe0f\u200d]")


def spoken_text(raw: str) -> str:
    """What the Japanese voice says of a text of the model or of a member, as one line. A direction for the engine comes only
    from the settings."""
    return " ".join(_NOT_SPOKEN_RE.sub(" ", raw).split())[:1000]


def is_japanese(text: str) -> bool:
    """Whether a voice that speaks only Japanese can read `text`: it has kana and no Chinese in it (`chinese_part`)."""
    return bool(_KANA_RE.search(text)) and not chinese_part(text)


def chinese_part(text: str) -> str:
    """The first part of `text` that a voice that speaks only Japanese cannot read, or "".

    The share of kana does not tell this for a short text: `学生です` and `太好了ね` have the same. So Chinese is told by
    what only Chinese writes:

    - A part between commas or spaces with a Han character that JIS X 0208 does not have (你, 们, 这, 吗).
    - A part with a word of `_ZH_WORDS_RE` or a character of JIS level 2 (the old forms 氣, 戲, 覺), unless it has 1
      hiragana for 3 Han characters (`我慢してね`). `の` and the kana at its end do not count. The characters of a given
      name (`おはよう、澪奈。`) and of `_JA_HAN` are Japanese.

    Chinese that has only words of both languages passes (`偶像の歌よ`).
    """
    for whole in re.split(r"[\s、，。！？!?,…~〜]+", text):
        part = _JA_WORDS_RE.sub("", whole)
        han = _HAN_RE.findall(part)
        try:
            old_form = any(char.encode("shift_jis") >= b"\x98\x9f" and char not in _JA_HAN for char in han)
        except UnicodeEncodeError:
            return whole
        inner = _HIRAGANA_RE.findall(_KANA_TAIL_RE.sub("", part).replace("の", ""))
        if (old_form or _ZH_WORDS_RE.search(part)) and len(inner) * 3 < len(han):
            return whole
    return ""


def ja_style(text: str, default: str) -> tuple[str, str]:
    """The style of her Japanese voice for the text of a `/say`, and the text without the word that selected it.

    A style word counts only in front of Japanese text (`calm こんばんは`) whose first word has a Japanese
    character, so `calm down` stays as it is, also with Japanese after it. With no style word the style is
    `default`. Text that is not Japanese gives ("", text).
    """
    first, rest = (*text.split(None, 1), "", "")[:2]
    word = rest.split(None, 1)[0] if rest else ""
    if is_japanese(rest) and (_KANA_RE.search(word) or _HAN_RE.search(word)):
        for style, words in JA_STYLES.items():
            if first.lower() in words:
                return style, rest
    if is_japanese(text):
        return default if default in JA_STYLES else next(iter(JA_STYLES)), text
    return "", text


def _speech_url(base_url: str) -> str:
    """The endpoint for text to speech from its base URL, its `/v1` URL or its full URL."""
    url = base_url.rstrip("/")
    if url.endswith("/audio/speech"):
        return url
    return f"{url}/audio/speech" if url.endswith("/v1") else f"{url}/v1/audio/speech"


def _wav_to_ogg(wav: bytes) -> bytes | None:
    """OGG with Opus, the format of a Telegram voice note, from a WAV file."""
    cmd = media_command((WAV_PIPE, "pipe:0"), then=("-c:a", "libopus", "-b:a", "48k", "-f", "ogg", "pipe:1"))
    try:
        done = subprocess.run(cmd, input=wav, **QUIET, timeout=FFMPEG_TIMEOUT, check=False)
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("Japanese voice not converted error=%s", type(exc).__name__)
        return None
    if done.returncode != 0 or not done.stdout:
        log.warning("Japanese voice not converted code=%d bytes=%d", done.returncode, len(wav))
        return None
    return done.stdout


# The endpoints that gave WAV after they refused Opus. They get no second request for Opus.
_WAV_ONLY: set[str] = set()


async def synthesize_ja(
    text: str, *, base_url: str, voice: str, timeout: float = 30.0, on_wait: Callable[[int], None] | None = None,
) -> bytes | None:
    """A voice note of Japanese `text` from an engine with `/v1/audio/speech` that answers with Opus or WAV, or None.

    Opus comes first: it has a tenth of the bytes of WAV. On a line of 20 KB/s, the WAV of 7 seconds of speech took 30
    seconds, and the engine had it ready after 4.

    `voice` is the name of a voice in the engine. After a space it can say how to speak: a cue in square brackets
    (`nami-cute [lively, playful]`) goes in front of the text, and other words go in the field `instructions`.
    The engine speaks neither.

    The engine can be on a computer that sleeps, so a connection gets 3 seconds. The request has no `model`:
    such an engine serves one model and refuses another name. An engine that wakes up answers 503 with `Retry-After`:
    `on_wait` gets those seconds.
    """
    name, _, manner = voice.partition(" ")
    cue, instructions = re.fullmatch(r"\s*(\[[^\]]*\])?\s*(.*?)\s*", manner, re.DOTALL).groups("")
    text = _SHORT_START_RE.sub(r"\1、", text)
    body = {"input": cue + text, "voice": name}
    if instructions:
        body["instructions"] = instructions
    url = _speech_url(base_url)
    sound = bytearray()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=3.0)) as session:
            async with session.post(url, json={**body, "response_format": "wav" if url in _WAV_ONLY else "opus"}) as resp:
                status = resp.status
                if status == 200 and not await _read_sound(resp, sound):
                    return None
            if status in (400, 415, 422) and url not in _WAV_ONLY:
                async with session.post(url, json={**body, "response_format": "wav"}) as resp:
                    status = resp.status
                    if status == 200 and not await _read_sound(resp, sound):
                        return None
                if sound.startswith(b"RIFF"):
                    _WAV_ONLY.add(url)
    except _SPEECH_NETWORK_ERRORS as exc:
        log.warning("Japanese voice not reached error=%s", type(exc).__name__)
        return None
    if status != 200:
        after = resp.headers.get("Retry-After", "") if status == 503 else ""
        # At most 4 digits: another value, such as a date, is not a wait.
        wait = int(after) if re.fullmatch(r"[0-9]{1,4}", after) else 0
        log.warning("Japanese voice refused status=%d voice=%s retry_after=%d", status, name, wait)
        if wait and on_wait is not None:
            on_wait(wait)
        return None
    if sound.startswith(b"OggS") and b"OpusHead" in sound[:64]:
        return bytes(sound)
    if not sound.startswith(b"RIFF"):
        log.warning("Japanese voice answer is not Opus or WAV bytes=%d", len(sound))
        return None
    async with FFMPEG_SEM:
        return await asyncio.to_thread(_wav_to_ogg, bytes(sound))


async def _read_sound(resp: aiohttp.ClientResponse, sound: bytearray) -> bool:
    """Read the body of `resp` into `sound`. False: it is too long."""
    async for chunk in resp.content.iter_chunked(65536):
        sound += chunk
        if len(sound) > _WAV_MAX_BYTES:
            log.warning("Japanese voice answer is too long max_bytes=%d", _WAV_MAX_BYTES)
            return False
    return True


VOICE_MAP: dict[str, str] = {
    "alloy": "zh-CN-XiaoxiaoNeural",
    "echo": "zh-CN-YunxiNeural",
    "fable": "zh-CN-YunjianNeural",
    "onyx": "zh-CN-YunyangNeural",
    "nova": "zh-CN-XiaoyiNeural",
    "shimmer": "zh-CN-liaoning-XiaobeiNeural",
    "xiaoxiao": "zh-CN-XiaoxiaoNeural",
    "yunxi": "zh-CN-YunxiNeural",
    "yunjian": "zh-CN-YunjianNeural",
}


async def synthesize_edge_tts(
    text: str,
    *,
    voice: str = "alloy",
    tone: str = "normal",
    rate: str | None = None,
    pitch: str | None = None,
    timeout: float = 30.0,
) -> bytes | None:
    """Synthesize speech using embedded Microsoft Edge-TTS with zero external infrastructure."""
    try:
        import edge_tts
    except ImportError:
        log.warning("Edge-TTS synthesis unavailable reason=edge_tts_not_installed")
        return None

    cleaned = text.strip()
    if not cleaned:
        return None

    target_voice = VOICE_MAP.get(voice.lower(), voice) if voice else "zh-CN-XiaoxiaoNeural"
    profile = _PROSODY_PROFILES.get(tone, _PROSODY_PROFILES["normal"])
    target_rate = rate or profile["rate"]
    target_pitch = pitch or profile["pitch"]
    rate_str = f"{target_rate:+d}%" if isinstance(target_rate, int) else (target_rate or "+0%")
    pitch_str = f"{target_pitch:+d}Hz" if isinstance(target_pitch, int) else (target_pitch or "+0Hz")

    try:
        communicate = edge_tts.Communicate(
            cleaned,
            voice=target_voice,
            rate=rate_str,
            pitch=pitch_str,
        )
        audio = bytearray()
        async with asyncio.timeout(timeout):
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio.extend(chunk["data"])
        return bytes(audio) if audio else None
    except TimeoutError:
        log.warning("Edge-TTS synthesis timed out after=%.1fs", timeout)
        return None
    except (edge_tts.exceptions.EdgeTTSException, aiohttp.ClientError, OSError, RuntimeError, ValueError) as exc:
        log.warning("Edge-TTS synthesis failed error=%s", type(exc).__name__)
        return None


async def synthesize_speech(
    text: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str = "tts-1",
    voice: str = "alloy",
    tone: str = "normal",
    ssml: bool = False,
    rate: str | None = None,
    pitch: str | None = None,
    timeout: float = 30.0,
) -> bytes | None:
    """Synthesize text to speech audio bytes using embedded Edge-TTS or standard /v1/audio/speech endpoint.

    Supports dynamic tone-adaptive SSML prosody markup with automatic plain-text fallback.
    """
    cleaned = text.strip()
    if not cleaned or not base_url:
        return None

    # If base_url is 'edge-tts' / 'embedded' / 'local' / 'internal', use the built-in Edge-TTS engine
    if base_url.strip().lower() in ("edge-tts", "embedded", "local", "internal"):
        return await synthesize_edge_tts(cleaned, voice=voice, tone=tone, rate=rate, pitch=pitch, timeout=timeout)


    api_url = _speech_url(base_url)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    # Determine input payload: SSML markup if enabled, else cleaned plain text
    speech_input = (
        build_ssml(cleaned, voice=voice, tone=tone, rate=rate, pitch=pitch)
        if ssml
        else cleaned
    )

    payload = {
        "model": model,
        "input": speech_input,
        "voice": voice,
        "response_format": "opus",
    }

    try:
        timeout_cfg = aiohttp.ClientTimeout(total=timeout)
        async with (
            aiohttp.ClientSession(timeout=timeout_cfg) as session,
            session.post(api_url, json=payload, headers=headers) as resp,
        ):
            if resp.status == 200:
                return await resp.read()

            # Automatic plain-text fallback if server rejects SSML markup (HTTP 400)
            if ssml and resp.status == 400:
                log.warning("TTS endpoint refused SSML status=400; plain text is tried")
                fallback_payload = dict(payload, input=cleaned)
                async with session.post(api_url, json=fallback_payload, headers=headers) as fb_resp:
                    if fb_resp.status == 200:
                        return await fb_resp.read()
                    err_text = await fb_resp.text()
                    log.warning("TTS endpoint refused plain text url=%s status=%d body_chars=%d", api_url, fb_resp.status, len(err_text))
                    return None

            err_text = await resp.text()
            log.warning("TTS endpoint refused url=%s status=%d body_chars=%d", api_url, resp.status, len(err_text))
    except _SPEECH_NETWORK_ERRORS as exc:
        log.warning("TTS synthesis failed url=%s error=%s: %s", api_url, type(exc).__name__, exc)

    return None
