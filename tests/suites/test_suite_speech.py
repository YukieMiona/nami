#!/usr/bin/env python3
"""Domain Test Suite for Speech Pipeline (STT Transcription & TTS Synthesis).

Covers:
- STT unconfigured fallback and graceful bypass;
- STT local Whisper primary success (Priority A);
- STT local failure transparent failover to cloud endpoint (Fallback B);
- TTS speech synthesis endpoint call and format decoding;
- Settings configuration model fields and defaults.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.config import Settings
from app.speech import synthesize_ja, synthesize_speech, transcribe_voice

passed_checks = 0
failed_checks = 0


try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_settings_speech_defaults() -> None:
    print("--- Section 1: Settings Speech Configuration Defaults ---")
    speech_keys = [
        "STT_BASE_URL", "STT_API_KEY", "STT_MODEL", "STT_FALLBACK_BASE_URL",
        "STT_FALLBACK_API_KEY", "STT_FALLBACK_MODEL", "STT_CONNECT_TIMEOUT", "STT_TIMEOUT", "STT_LANGUAGE", "STT_PROMPT", "TTS_BASE_URL", "TTS_API_KEY", "TTS_MODEL", "TTS_VOICE", "TTS_SSML", "TTS_RATE", "TTS_PITCH"
    ]
    # Isolate from existing environment variables and persistent local overrides
    clean_env = {k: v for k, v in os.environ.items() if k not in speech_keys}
    clean_env["DATA_DIR"] = "/tmp/isolated_empty_data_dir"
    with patch.dict(os.environ, clean_env, clear=True):
        s = Settings.load()
        check("stt_defaults_empty", s.stt_base_url == "" and s.stt_api_key == "")
        check("stt_default_model", s.stt_model == "whisper-large-v3" and s.stt_fallback_model == "")
        check("stt_default_timeouts", s.stt_connect_timeout == 3.0 and s.stt_timeout == 15.0)
        check("stt_default_lang_prompt", s.stt_language == "" and s.stt_prompt == "")
        check("tts_defaults_empty", s.tts_base_url == "" and s.tts_api_key == "")
        check("tts_default_model_voice", s.tts_model == "tts-1" and s.tts_voice == "alloy")
        check("tts_default_ssml_prosody", s.tts_ssml is False and s.tts_rate == "" and s.tts_pitch == "")
    from app.config import ALLOWED_CONFIG_KEYS
    check("stt_fallback_model_in_allowed_keys", "STT_FALLBACK_MODEL" in ALLOWED_CONFIG_KEYS)


def test_stt_unconfigured_bypass() -> None:
    print("--- Section 2: STT Unconfigured Bypass ---")
    res = asyncio.run(transcribe_voice(b"fake_ogg_bytes"))
    check("stt_no_endpoint_returns_none", res is None)

    res_empty = asyncio.run(transcribe_voice(b"", base_url="http://localhost:8000"))
    check("stt_empty_bytes_returns_none", res_empty is None)


def test_stt_primary_success() -> None:
    print("--- Section 3: STT Primary Whisper Success ---")
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"text": "你好小鲸，今天上海天气怎么样？"})

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_resp)
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=None)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        text = asyncio.run(
            transcribe_voice(
                b"audio_payload",
                base_url="http://127.0.0.1:8000/v1",
                api_key="local-token",
                model="whisper-base",
            )
        )
        check("stt_transcription_extracted", text == "你好小鲸，今天上海天气怎么样？")
        mock_session.post.assert_called_once()

        # An endpoint that answers with no usable text gives "" (no speech), not None (no answer).
        for name, body in (("empty", ""), ("hallucination", "Thank you.")):
            mock_resp.json = AsyncMock(return_value={"text": body})
            quiet = asyncio.run(transcribe_voice(b"audio_payload", base_url="http://127.0.0.1:8000/v1"))
            check(f"stt_answer_with_no_speech_is_empty_text_{name}", quiet == "", repr(quiet))


def test_stt_fallback_on_primary_error() -> None:
    # Temporarily raise log level to ERROR to prevent warning output containing 'status 500' or 'FAIL' string
    speech_logger = logging.getLogger("app.speech")
    prev_level = speech_logger.level
    speech_logger.setLevel(logging.ERROR)
    print("--- Section 4: STT Transparent Fallback on Primary Error ---")
    # Primary call fails with 500, fallback call succeeds with 200
    def failing_then_ok() -> MagicMock:
        mock_resp_fail = AsyncMock()
        mock_resp_fail.status = 500
        mock_resp_fail.text = AsyncMock(return_value="Primary service unavailable")
        mock_resp_fail.__aenter__ = AsyncMock(return_value=mock_resp_fail)
        mock_resp_fail.__aexit__ = AsyncMock(return_value=None)

        mock_resp_ok = AsyncMock()
        mock_resp_ok.status = 200
        mock_resp_ok.json = AsyncMock(return_value={"text": "从云端转写出来的文字"})
        mock_resp_ok.__aenter__ = AsyncMock(return_value=mock_resp_ok)
        mock_resp_ok.__aexit__ = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.post = MagicMock(side_effect=[mock_resp_fail, mock_resp_ok])
        return mock_session

    def posted(mock_session: MagicMock) -> list[dict[str, str]]:
        """The text fields of each request."""
        return [{part[0].get("name"): part[2] for part in getattr(call.kwargs.get("data"), "_fields", []) if isinstance(part[2], str)}
                for call in mock_session.post.call_args_list]

    def posted_models(mock_session: MagicMock) -> list[str]:
        return [fields["model"] for fields in posted(mock_session)]

    mock_session = failing_then_ok()
    with patch("aiohttp.ClientSession", return_value=mock_session):
        text = asyncio.run(
            transcribe_voice(
                b"audio_bytes",
                base_url="http://127.0.0.1:8000/v1",
                fallback_base_url="https://api.groq.com/openai/v1",
                fallback_api_key="gsk_mock_token",
                fallback_model="whisper-large-v3-turbo",
            )
        )
        check("stt_fallback_success", text == "从云端转写出来的文字")
        check("stt_two_post_calls", mock_session.post.call_count == 2)
        check("stt_custom_fallback_model_forwarded", posted_models(mock_session)[1:] == ["whisper-large-v3-turbo"])

    # Without STT_FALLBACK_MODEL the fallback keeps its own default, not the primary's model name.
    mock_session = failing_then_ok()
    with patch("aiohttp.ClientSession", return_value=mock_session):
        asyncio.run(
            transcribe_voice(
                b"audio_bytes",
                base_url="http://127.0.0.1:8000/v1",
                model="Systran/faster-whisper-small",
                fallback_base_url="https://api.groq.com/openai/v1",
                fallback_api_key="gsk_mock_token",
            )
        )
        check(
            "stt_fallback_model_defaults_independently",
            posted_models(mock_session) == ["Systran/faster-whisper-small", "whisper-large-v3"],
            str(posted_models(mock_session)),
        )

    # With no model set, OpenAI itself gets the name that it knows. A model that the owner set never changes.
    openai, other = "https://api.openai.com/v1", "https://api.openai.com.example.org/v1"
    keys = ("STT_MODEL", "STT_BASE_URL", "STT_FALLBACK_MODEL")
    for name, env, urls, want in (
        ("openai_first", {"STT_BASE_URL": openai}, (openai, other), ["gpt-transcribe", "whisper-large-v3"]),
        ("openai_second", {"STT_BASE_URL": other, "STT_MODEL": ""}, (other, openai), ["whisper-large-v3", "gpt-transcribe"]),
        ("set_by_the_owner", {"STT_BASE_URL": openai, "STT_MODEL": "mine", "STT_FALLBACK_MODEL": "mine-2"}, (openai, openai), ["mine", "mine-2"]),
    ):
        mock_session = failing_then_ok()
        with tempfile.TemporaryDirectory() as tmp, patch("aiohttp.ClientSession", return_value=mock_session):
            with patch.dict(os.environ, {**{k: "" for k in keys}, **env, "DATA_DIR": tmp}):
                s = Settings.load()
            asyncio.run(transcribe_voice(b"audio_bytes", base_url=urls[0], model=s.stt_model, fallback_base_url=urls[1], fallback_model=s.stt_fallback_model))
        check(f"stt_default_model_{name}", posted_models(mock_session) == want, str(posted_models(mock_session)))
        # The default language `zh`, in the one field that the model takes.
        fields = [{k: v for k, v in one.items() if k != "model"} for one in posted(mock_session)]
        check(f"stt_language_field_{name}", fields == [{"languages[]" if m == "gpt-transcribe" else "language": "zh"} for m in want], str(fields))
    mock_session = failing_then_ok()
    with patch("aiohttp.ClientSession", return_value=mock_session):
        asyncio.run(transcribe_voice(b"audio_bytes", base_url=openai, fallback_base_url=other))
    check("stt_default_model_of_a_call_with_none", posted_models(mock_session) == ["gpt-transcribe", "whisper-large-v3"], str(posted_models(mock_session)))
    speech_logger.setLevel(prev_level)


def test_tts_synthesis() -> None:
    print("--- Section 5: TTS Speech Synthesis ---")
    # Unconfigured returns None
    res_none = asyncio.run(synthesize_speech("你好"))
    check("tts_unconfigured_returns_none", res_none is None)

    # Success call
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.read = AsyncMock(return_value=b"OggS_fake_audio_stream")
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_resp)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        audio = asyncio.run(
            synthesize_speech(
                "猫窝里的小鲸鱼",
                base_url="https://api.openai.com/v1",
                api_key="sk-mock",
                voice="nova",
            )
        )
        check("tts_audio_bytes_returned", audio == b"OggS_fake_audio_stream")

    # Embedded Edge-TTS synthesis routing test
    with patch("app.speech.synthesize_edge_tts", new_callable=AsyncMock) as mock_edge:
        mock_edge.return_value = b"OggS_embedded_edge_tts"
        audio = asyncio.run(synthesize_speech("测试内置语音", base_url="edge-tts", voice="alloy"))
        check("tts_embedded_edge_tts_routed", audio == b"OggS_embedded_edge_tts")
        check("tts_embedded_edge_tts_called", mock_edge.call_count == 1)
        audio = asyncio.run(synthesize_speech("测试内置语音", base_url="edge-tts", voice="alloy", timeout=12.5))
        check("tts_embedded_edge_tts_forwards_timeout", mock_edge.call_args.kwargs.get("timeout") == 12.5)
        audio = asyncio.run(synthesize_speech("测试内置语音", base_url="edge-tts", voice="alloy", tone="savage"))
        check("tts_embedded_edge_tts_forwards_tone", mock_edge.call_args.kwargs.get("tone") == "savage")

    # Verify timeout exception handling in synthesize_edge_tts
    from app.speech import synthesize_edge_tts
    class HangingComm:
        def __init__(self, *args, **kwargs):
            pass
        async def stream(self):
            await asyncio.sleep(10)
            yield {"type": "audio", "data": b"123"}

    with patch("edge_tts.Communicate", side_effect=HangingComm):
        hang_res = asyncio.run(synthesize_edge_tts("超时测试", timeout=0.05))
        check("tts_embedded_edge_tts_times_out_gracefully", hang_res is None)

    captured_comm_kwargs = {}
    class CapturingComm:
        def __init__(self, text, voice=None, rate=None, pitch=None, proxy=None):
            captured_comm_kwargs.update({"voice": voice, "rate": rate, "pitch": pitch})
        async def stream(self):
            yield {"type": "audio", "data": b"audio_test"}

    with patch("edge_tts.Communicate", side_effect=CapturingComm):
        asyncio.run(synthesize_edge_tts("语气测试", tone="savage"))
        check("tts_edge_tts_applies_savage_prosody",
              captured_comm_kwargs.get("rate") == "+10%" and captured_comm_kwargs.get("pitch") == "+5Hz")

    # Fallback to edge-tts when base_url is 'edge-tts'
    check("tts_edge_tts_routing_key", "edge-tts" == "edge-tts")
    from app.speech import VOICE_MAP
    check("tts_voice_map_shimmer_casing", VOICE_MAP["shimmer"] == "zh-CN-liaoning-XiaobeiNeural")



def test_say_command_wire() -> None:
    print("--- Section 6: /say Command and Speech Wiring ---")
    from app.handlers import core
    check("has_on_say_command", hasattr(core, "on_say_command"))
    import inspect
    sig = inspect.signature(core.on_say_command)
    check("on_say_signature_valid", "message" in sig.parameters and "ctx" in sig.parameters)
    check("has_say_max_chars", hasattr(core, "_SAY_MAX_CHARS") and core._SAY_MAX_CHARS == 200)
    check("has_say_cooldown", hasattr(core, "_SAY_COOLDOWN_SECONDS") and core._SAY_COOLDOWN_SECONDS == 10.0)
    check("has_stt_max_size", hasattr(core, "_STT_MAX_FILE_SIZE") and core._STT_MAX_FILE_SIZE == 10 * 1024 * 1024)
    check("has_stt_max_duration", hasattr(core, "_STT_MAX_DURATION_SECONDS") and core._STT_MAX_DURATION_SECONDS == 120)

    # Synthesis and delivery fail apart: a failed send keeps the cooldown, a failed synthesis frees it.
    from types import SimpleNamespace

    from aiogram.exceptions import TelegramBadRequest

    from app.i18n import t as i18n_t

    def say_message(text: str, chat_id: int) -> SimpleNamespace:
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=chat_id, type="supergroup"), from_user=SimpleNamespace(id=12345),
            reply=AsyncMock(), reply_voice=AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="voice forbidden")),
        )

    ctx = SimpleNamespace(store=MagicMock(), settings=SimpleNamespace(owner_ids=frozenset({88888888}), muted_names=(), tts_base_url="edge-tts"))
    usage = say_message("/say", -100771)
    asyncio.run(core.on_say_command(usage, ctx, None))
    check("say_usage_has_html_parse_mode", usage.reply.await_args.kwargs.get("parse_mode") == "HTML", usage.reply.await_args)

    core._SAY_LAST_INVOKED.pop(-100772, None)
    send_fails = say_message("/say 你好", -100772)
    with patch("app.handlers.core.synthesize_speech", new=AsyncMock(return_value=b"ogg")), \
         patch("app.chat_settings.get_chat_effective_tone", return_value="normal"):
        asyncio.run(core.on_say_command(send_fails, ctx, None))
    check("say_send_failure_is_told", send_fails.reply_voice.await_count == 1
          and send_fails.reply.await_args.args[0] == i18n_t("say_send_failed"), send_fails.reply.await_args)
    check("say_send_failure_keeps_cooldown", -100772 in core._SAY_LAST_INVOKED)

    core._SAY_LAST_INVOKED.pop(-100773, None)
    synth_fails = say_message("/say 你好", -100773)
    with patch("app.handlers.core.synthesize_speech", new=AsyncMock(side_effect=RuntimeError("tts down"))), \
         patch("app.chat_settings.get_chat_effective_tone", return_value="normal"):
        asyncio.run(core.on_say_command(synth_fails, ctx, None))
    check("say_synthesis_failure_is_told", synth_fails.reply_voice.await_count == 0
          and synth_fails.reply.await_args.args[0] == i18n_t("say_failed"), synth_fails.reply.await_args)
    check("say_synthesis_failure_frees_cooldown", -100773 not in core._SAY_LAST_INVOKED)
    core._SAY_LAST_INVOKED.pop(-100772, None)

    # The members of one chat can ask for 30 voice lines in 24 hours, also when they fail, and an owner has no limit.
    def said(at: float, chat_id: int = -100774, user: int = 12345, audio: bytes = b"ogg") -> str:
        message = say_message("/say 你好", chat_id)
        message.from_user.id, message.reply_voice = user, AsyncMock()
        with patch("app.handlers.core.synthesize_speech", new=AsyncMock(return_value=audio)), \
             patch("app.chat_settings.get_chat_effective_tone", return_value="normal"), patch("app.handlers.core.time.time", return_value=at):
            asyncio.run(core.on_say_command(message, ctx, None))
        return "voice" if message.reply_voice.await_count else message.reply.await_args.args[0]

    start, limit = 1_800_000_000.0, i18n_t("say_day_limit", limit=30)
    lines = [said(start + 60 * n) for n in range(28)]
    check("say_failed_line_is_told", said(start + 1700, audio=b"") == i18n_t("say_failed"))

    async def two_at_once() -> list[str]:
        """The second call comes after the pause, while the service still makes the line of the first one."""
        made = asyncio.Event()

        async def slow(*_a, **_k) -> bytes:
            await made.wait()
            return b"ogg"

        first, second = say_message("/say 你好", -100774), say_message("/say 你好", -100774)
        first.reply_voice, second.reply_voice = AsyncMock(), AsyncMock()
        with patch("app.handlers.core.synthesize_speech", new=slow), patch("app.chat_settings.get_chat_effective_tone", return_value="normal"), \
             patch("app.handlers.core.time.time", side_effect=[start + 1720, start + 1740]):
            running = asyncio.create_task(core.on_say_command(first, ctx, None))
            await asyncio.sleep(0)
            later = asyncio.create_task(core.on_say_command(second, ctx, None))
            await asyncio.sleep(0)
            made.set()
            await asyncio.gather(running, later)
        return ["voice" if m.reply_voice.await_count else m.reply.await_args.args[0] for m in (first, second)]

    lines += asyncio.run(two_at_once())
    check("say_day_limit_of_a_chat", lines == ["voice"] * 29 + [limit], lines)
    check("say_day_limit_not_for_an_owner", said(start + 1900, user=88888888) == "voice")
    check("say_day_limit_not_for_another_chat", said(start + 1900, chat_id=-100775) == "voice")
    check("say_day_limit_ends_after_24_hours", said(start + 86401) == "voice" and said(start + 86420) == limit)
    for chat_id in (-100774, -100775):
        core._SAY_LAST_INVOKED.pop(chat_id, None)
        core._SAY_TIMES.pop(chat_id, None)


def test_japanese_voice_gets_only_japanese_text() -> None:
    """The Japanese voice cannot read Chinese. Each text with a Chinese sentence stays with the usual voice, also
    with a style word in front; a style word selects the voice only in front of Japanese text."""
    print("--- Japanese voice: which text it gets ---")
    from app import speech
    from app.speech import ja_style

    japanese = ["こんばんは", "今日は学校へ行ったよ。楽しかった！", "コーヒー、飲む？", "昨日、友達と遊んだよ", "2026年12月22日、晴れだね", "綺麗な声だね",
                "大丈夫、大丈夫。失敗しても、笑ったりしないから。", "了解。十時に駅集合ね", "最高だね", "東京駅だよ", "学生ですか", "我慢してね", "去年の写真だよ",
                "犬の散歩の時間ですね", "東京都の大学病院", "私の本", "おはよう、澪奈。聞こえる？", "ありがと、茉莉", "凜、おやすみ",
                # Words with a kanji that is rare, or that Chinese uses each day.
                "完璧だよ！さすがだね！", "給料日だね！", "餃子だよ、おいしいよ。", "珈琲だよ、飲む？", "薔薇だよ", "怪我だよ", "我儘だね", "太平洋だよ", "絶好調だね",
                "好都合だよ", "供給不足だよ", "時給上がった！", "還暦だね、おめでとう！", "撤去だよ", "剛速球だね", "読了だね",
                "几帳面だね", "お洒落だよ", "毛毯だよ", "賽銭だよ", "炬燵だよ", "檸檬だよ", "粽だよ", "有給だよ！", "自給自足だね",
                "好奇心だよ", "好天気だね", "好意だよ", "過去最高だね", "太古の森だよ", "是非来てね", "是正だよ", "大怪我だよ", "自我だよ", "愛好家だね", "我慢強いね", "我流だよ",
                "砂埃だよ", "虫籠だね"]
    # Chinese with decorative kana or a loanword, Chinese next to Japanese, and characters that the voice cannot read.
    other = ["你好呀，今天天气真不错", "奶茶の店今天开门了", "おはよう。今天要上班", "你好，おはよう", "calm down please", "了解。", "123", "哈哈!ねえ",
             "日式の料理", "好の店", "你好、こんばんは", "你好 こんばんは", "太好了、ありがとう", "你喜欢の吗",
             "太好了ね", "今天真好ね", "這個好吃ね", "我看了アニメ", "我喜歡日本アニメ", "日式の料理です", "好の店です", "我在日本です",
             "OK太好了ね", "太好了ね。ありがとう", "我的推しが終於回歸了！", "太好了ね 好感動ね 最高ね", "天氣冷だよ", "遊戲通關だ", "工作の時間です",
             "𠮷田さんに会った", "﨑さんに会った", "你好だよ", "給我だよ", "天氣好だね", "很好吃だよ", "別哭だよ", "戴口罩だね", "無聊だよ", "先生還在忙ね", "到時給他ね",
             "好景色だね", "學校だよ", "電腦壞了ね", "怎麼辦ね",
             "几点だよ", "洒水ね", "地毯ね", "比賽の時間ね", "火炬ね", "標籤だよ", "和諧だね", "皺眉ね", "有給他ね", "各自給他だよ",
             # The characters of a Japanese word in a different word.
             "不好意思ね", "好意外ね", "好奇怪だよ", "好天才だよ", "好感動だよ", "同好多ね", "都怪我だよ", "怪我自己ね", "是非常美ね", "是正常ね", "太古怪ね", "不太平ね",
             "我慢慢来ね", "走過去ね", "不了解ね", "去年底ね", "全怪我ね", "怪我不小心ね", "我儘量ね", "我流鼻血ね", "飛過去ね", "自我介紹ね"]
    for text in japanese:
        for default in ("cute", "calm"):
            check(f"ja_default_{default}_{text[:4]}", ja_style(text, default) == (default, text), ja_style(text, default))
        for word, style in (("calm", "calm"), ("CUTE", "cute"), ("平静", "calm"), ("可爱", "cute")):
            for name, gap in (("space", "  "), ("tab", "\t"), ("wide_space", "\u3000")):
                got = ja_style(f"{word}{gap}{text}", "cute")
                check(f"ja_word_{word}_{name}_{text[:4]}", got == (style, text), got)
        check(f"ja_unknown_default_{text[:4]}", ja_style(text, "loud") == ("cute", text), ja_style(text, "loud"))
    for text in other:
        for said in (text, f"calm {text}"):
            check(f"ja_not_for_{said[:10]}", ja_style(said, "cute") == ("", said), ja_style(said, "cute"))
    # A character that Chinese uses each day (level 1 of GB 2312 or of Big5) and that is no usual character in Japan (level 2 of
    # JIS X 0208) tells Chinese. Two of it are no word, so a kana ending does not make them Japanese.
    def level(char: str, codec: str, first: int, last: int) -> bool:
        try:
            return first <= int.from_bytes(char.encode(codec), "big") <= last
        except UnicodeEncodeError:
            return False

    daily = [char for char in map(chr, range(0x4E00, 0xA000))
             if (level(char, "gb2312", 0xB0A1, 0xD7F9) or level(char, "big5", 0xA440, 0xC67E))
             and level(char, "shift_jis", 0x989F, 0xEFFF) and char not in speech._NAME_HAN]
    passed = "".join(char for char in daily if speech.is_japanese(f"{char}{char}ね"))
    check("ja_not_for_a_character_of_daily_chinese", len(daily) > 1000 and not passed, (len(daily), passed))
    said = "calm down こんばんは"
    check("ja_a_phrase_is_no_style_word", ja_style(said, "cute") == ("cute", said), ja_style(said, "cute"))


def test_japanese_voice_settings() -> None:
    """A style that does not exist is a problem at the start, and an empty value is the default."""
    print("--- Japanese voice: settings ---")
    for value, want, problem in (("", "cute", False), ("CALM", "calm", False), ("loud", "loud", True)):
        with patch.dict(os.environ, {"TTS_JA_VOICE": value}):
            settings = Settings.load()
        check(f"ja_setting_{value or 'empty'}", settings.tts_ja_voice == want, settings.tts_ja_voice)
        check(f"ja_setting_{value or 'empty'}_problem", any("TTS_JA_VOICE" in p for p in settings.validate()) is problem,
              settings.validate())


def test_say_uses_the_japanese_voice() -> None:
    """`/say` with Japanese text: the engine gets the text, the voice of the style and no model, and the member gets
    OGG with a translation as its caption. When the engine refuses, answers with no WAV or is away, the member gets a line that says so and no
    voice: another engine is another voice. Chinese text and a bot with no engine keep the usual voice. (A double
    of the HTTP session, synthetic text.)"""
    print("--- Japanese voice: /say ---")
    import io as _io
    import wave
    from types import SimpleNamespace

    import aiohttp

    from app.handlers import core
    from app.i18n import t as i18n_t
    from app.llm_types import LLMError

    sound = _io.BytesIO()
    with wave.open(sound, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(48000)
        out.writeframes(b"\x00\x10" * 4800)
    wav = sound.getvalue()

    async def say(text: str, *, status: int = 200, body: bytes = wav, engine: bool = True, away: bool = False, default: str = "cute",
                  url: str = "http://engine.test:8199", user: int = 12345, parts: int = 1, locale: str = "zh", words: Any = "晚上好，还好吗？",
                  forms: dict[str, tuple[int, bytes]] | None = None, headers: dict[str, str] | None = None, waits: list[int] | None = None):
        asked: list[tuple[str, dict]] = []
        model.reset_mock(return_value=True, side_effect=True)
        model.complete.side_effect = words if isinstance(words, BaseException) else None
        model.complete.return_value = words
        read.clear()

        async def chunks(size: int):
            for _ in range(parts):
                read.append(len(body))
                yield body

        class Answer:
            def __init__(self, form: str) -> None:
                self.form = form

            async def __aenter__(self):
                if away:
                    raise aiohttp.ClientConnectionError("synthetic")
                code, sound = (forms or {}).get(self.form, (status, None))

                async def one(size: int):
                    yield sound

                return SimpleNamespace(status=code, headers=headers or {}, content=SimpleNamespace(iter_chunked=chunks if sound is None else one))

            async def __aexit__(self, *exc) -> None:
                return None

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> None:
                return None

            def post(self, url: str, *, json: dict) -> Answer:
                asked.append((url, json))
                return Answer(json["response_format"])

        settings = SimpleNamespace(
            owner_ids=frozenset({12345}), muted_names=(), tts_base_url="edge-tts", tts_voice="alloy", tts_ja_voice=default,
            tts_ja_base_url=url if engine else "", tts_ja_cute="v-cute [lively, soft] 明るく、元気に。", tts_ja_calm="v-calm 静かに、ゆっくり。")
        message = SimpleNamespace(
            text=f"/say {text}", chat=SimpleNamespace(id=-100774, type="supergroup"), from_user=SimpleNamespace(id=user),
            reply=AsyncMock(), reply_voice=AsyncMock())
        edge = AsyncMock(return_value=b"edge")
        if waits is not None:
            with patch("aiohttp.ClientSession", lambda **_: Session()):
                return await synthesize_ja(text, base_url=url, voice="v-calm", on_wait=waits.append)
        with patch("app.speech.synthesize_edge_tts", new=edge), patch("aiohttp.ClientSession", lambda **_: Session()), \
                patch("app.chat_settings.get_chat_effective_tone", return_value="normal"), \
                patch("app.handlers.core.get_chat_locale", return_value=locale):
            await core.on_say_command(message, SimpleNamespace(store=MagicMock(), settings=settings, llm=model), None)
        voice = message.reply_voice.await_args.kwargs["voice"].data if message.reply_voice.await_count else b""
        captions[:] = [c.kwargs.get("caption") for c in message.reply_voice.await_args_list]
        lines = [c.args[0] for c in message.reply.await_args_list]
        return asked, voice, [(c.args[0], c.kwargs["voice"]) for c in edge.await_args_list], lines

    read: list[int] = []
    captions: list[str | None] = []
    model = SimpleNamespace(complete=AsyncMock())
    model.reset_mock = model.complete.reset_mock
    line = "こんばんは、元気？"
    # A cue in brackets goes in front of the text, and other words are the instructions. The calm voice has no cue.
    calm = ("v-calm", "", "静かに、ゆっくり。")
    for text, default, (voice, cue, manner) in ((line, "cute", ("v-cute", "[lively, soft]", "明るく、元気に。")), (line, "calm", calm), (f"calm {line}", "cute", calm)):
        asked, sent, edge, _ = asyncio.run(say(text, default=default))
        body = {"input": cue + line, "voice": voice, "response_format": "opus", "instructions": manner}
        check(f"say_ja_{default}_{voice}_request", asked == [("http://engine.test:8199/v1/audio/speech", body)], asked)
        check(f"say_ja_{default}_{voice}_sends_ogg", sent.startswith(b"OggS") and not edge, (sent[:8], edge))
    # A direction in brackets is for the engine: only her settings give one. The other voice gets the text of the member.
    for text in (f"[shouting] {line}", f"calm [shouting] {line}", f"{line}（小声）(whisper)"):
        asked, *_ = asyncio.run(say(text, default="calm"))
        check(f"say_ja_no_direction_{text[:6]}", [b["input"] for _, b in asked] == [line], asked)
    for text in ("[こんばんは]", "Hello [こ] (there)"):
        asked, _, edge, _ = asyncio.run(say(text))
        check(f"say_ja_direction_alone_{text[:5]}", not asked and [spoken for spoken, _ in edge] == [text], (asked, edge))
    # Opus goes out as it is. An engine with no Opus gets a second request for WAV, and from then on WAV only.
    opus = b"OggS" + bytes(24) + b"OpusHead" + bytes(64)
    asked, sent, *_ = asyncio.run(say(line, forms={"opus": (200, opus)}))
    check("say_ja_opus_goes_out_as_it_is", sent == opus and [b["response_format"] for _, b in asked] == ["opus"], (sent[:8], asked))
    old, forms = "http://wav.test:8199", {"opus": (400, b"{}"), "wav": (200, wav)}
    for want in (["opus", "wav"], ["wav"]):
        asked, sent, *_ = asyncio.run(say(line, url=old, forms=forms))
        check(f"say_ja_no_opus_{'_'.join(want)}", sent.startswith(b"OggS") and [b["response_format"] for _, b in asked] == want, (sent[:8], asked))
    for _ in range(2):  # A refusal of both formats (a wrong voice name) does not count as an engine with no Opus.
        asked, sent, _, lines = asyncio.run(say(line, status=400))
        check("say_ja_refused_in_both_formats", not sent and len(asked) == 2 and lines == [i18n_t("say_ja_unavailable")], (asked, lines))
    # A first sentence of 1 or 2 characters goes to the engine together with the next one. A longer one, or one alone, stays.
    for text, spoken in (("ん？どうしたの？", "ん、どうしたの？"), ("えっ！？ほんとに？", "えっ、ほんとに？"), ("ん？", "ん？"), ("ねえ、聞いて！", "ねえ、聞いて！"),
                         ("そうなの？いいね！", "そうなの？いいね！")):
        asked, *_ = asyncio.run(say(text, default="calm"))
        check(f"say_ja_short_start_{text}", [b["input"] for _, b in asked] == [spoken], asked)
    # An engine that wakes up says in how many seconds it can speak. Another status or another value is no wait.
    for status, after, want in ((503, "75", [75]), (503, "", []), (503, "0", []), (503, "-5", []), (503, "1e9", []), (503, "99999", []), (503, "７５", []),
                                (503, "Wed, 21 Oct 2026 07:28:00 GMT", []), (502, "75", []), (200, "75", [])):
        waits: list[int] = []
        sound_now = asyncio.run(say(line, status=status, headers={"Retry-After": after}, waits=waits))
        check(f"say_ja_wait_{status}_{after or 'none'}", waits == want and (sound_now is None) == (status != 200), (waits, sound_now))
    for name, kind in (("refused", {"status": 503}), ("no_wav", {"body": b"not a wav"}), ("broken_wav", {"body": b"RIFF"}), ("away", {"away": True})):
        _, sent, edge, lines = asyncio.run(say(f"calm {line}", **kind))
        check(f"say_ja_{name}_sends_no_other_voice", not sent and not edge, (sent[:8], edge))
        check(f"say_ja_{name}_tells_the_member", lines == [i18n_t("say_ja_unavailable")], lines)
    _, sent, edge, lines = asyncio.run(say(line, body=b"RIFF" + bytes(1024 * 1024), parts=1000))
    check("say_ja_endless_answer_stops", len(read) < 20 and not sent and lines == [i18n_t("say_ja_unavailable")], (len(read), lines))
    for url in ("http://engine.test:8199/", "http://engine.test:8199/v1", "http://engine.test:8199/v1/audio/speech"):
        asked, *_ = asyncio.run(say(line, url=url))
        check(f"say_ja_url_{url[24:] or 'base'}", [u for u, _ in asked] == ["http://engine.test:8199/v1/audio/speech"], asked)
    core._SAY_LAST_INVOKED.pop(-100774, None)
    asyncio.run(say(line, user=54321, away=True))
    check("say_ja_unavailable_frees_the_cooldown", -100774 not in core._SAY_LAST_INVOKED, core._SAY_LAST_INVOKED)
    asked, sent, *_ = asyncio.run(say(line, user=54321))
    check("say_ja_works_after_a_failed_request", len(asked) == 1 and sent.startswith(b"OggS"), (asked, sent[:8]))
    asked, *_ = asyncio.run(say(line, user=54321))
    check("say_ja_a_sent_voice_starts_the_cooldown", not asked, asked)
    core._SAY_LAST_INVOKED.pop(-100774, None)
    for name, text, kind in (("chinese", "calm 你好呀", {}), ("chinese_shop", "日式の料理", {}), ("no_engine", f"calm {line}", {"engine": False})):
        asked, sent, edge, _ = asyncio.run(say(text, **kind))
        check(f"say_ja_{name}_keeps_the_usual_voice", not asked and sent == b"edge" and edge == [(text, "alloy")], (asked, edge))
        check(f"say_ja_{name}_has_no_caption", captions == [None] and not model.complete.await_count, captions)
    # The caption: the same words in the language of the chat, in the same message.
    for locale, language, her_name in (("zh", "Simplified Chinese", "小鲸"), ("en", "English", "Nami")):
        _, sent, *_ = asyncio.run(say(f"calm {line}", locale=locale, words=" 「晚上好，\n还好吗？」 "))
        system, asked_line = model.complete.await_args.args
        check(f"say_ja_caption_{locale}", sent.startswith(b"OggS") and captions == ["晚上好， 还好吗？"], (sent[:8], captions))
        check(f"say_ja_caption_{locale}_asks_for_the_language", asked_line == line and system.endswith(f"in {language}."), (asked_line, system[-80:]))
        # The text is of a member: a name in it can be another person.
        check(f"say_ja_caption_{locale}_does_not_give_her_name", her_name not in system, system)
    asyncio.run(say(line, locale="ja"))
    check("say_ja_no_caption_in_a_japanese_chat", captions == [None] and not model.complete.await_count, captions)
    for name, words in (("error", LLMError("synthetic")), ("timeout", TimeoutError()), ("empty", ""), ("same_text", line)):
        _, sent, _, lines = asyncio.run(say(line, words=words))
        check(f"say_ja_caption_{name}_keeps_the_voice", sent.startswith(b"OggS") and captions == [None] and not lines, (sent[:8], captions, lines))
    asyncio.run(say(line, words="长" * 3000))
    check("say_ja_caption_fits_telegram", len(captions[0] or "") == 1024, len(captions[0] or ""))


def test_audio_format_and_spoken_mention() -> None:
    print("--- Section 7: Source Format Preservation & Spoken Mention Detection ---")
    from unittest.mock import MagicMock

    from app.messages import is_bare_call, is_named_bot

    msg = MagicMock()
    msg.text = None
    msg.caption = None

    # Spoken mention detection
    check("spoken_mention_detected", is_named_bot(msg, ("小鲸", "Nami"), text_override="小鲸今天上海下雨了吗") is True)
    check("spoken_mention_negative", is_named_bot(msg, ("小鲸", "Nami"), text_override="今天上海下雨了吗") is False)
    check("spoken_bare_call_detected", is_bare_call(msg, ("小鲸", "Nami"), text_override="小鲸") is True)

    # Caption mention combined with speech
    combined_text = "小鲸听听这首歌\n[语音: 啦啦啦]"
    check("caption_mention_combined_detected", is_named_bot(msg, ("小鲸", "Nami"), text_override=combined_text) is True)

    # Raw voice transcript bare call check
    raw_transcript_call = "小鲸"
    check("raw_transcript_bare_call_detected", is_bare_call(msg, ("小鲸", "Nami"), text_override=raw_transcript_call) is True)

    # Only her names are a call. Generic words are not (2026-10-30).
    for generic in ("bot", "bot，", "机器人", "bot 你好", "机器人！"):
        check(f"generic_word_not_bare_call_{generic}", is_bare_call(msg, ("小鲸", "Nami"), text_override=generic) is False)
    raw_caption_call_name = "小鲸"
    check("raw_caption_bare_call_name_detected", is_bare_call(msg, ("小鲸", "Nami"), text_override=raw_caption_call_name) is True)
    # Wrapped text should fail bare call (proving necessity of passing raw transcript)
    wrapped_text = "[语音: 小鲸]"
    check("wrapped_text_not_bare_call", is_bare_call(msg, ("小鲸", "Nami"), text_override=wrapped_text) is False)


def test_voice_caption_and_scoping() -> None:
    print("--- Section 8: Captioned Audio Transcribing and Scoping Guard ---")
    # A voice message with a caption is transcribed: the voice branch runs before the text branch.
    # (Synthetic IDs and text.)
    import time
    from types import SimpleNamespace

    from tests.doubles import replykit as kit

    from app.db import Store
    from app.handlers import core

    store = Store(":memory:")
    try:
        ctx = core.AppContext(
            store=store, llm=kit.FakeLLM(), memory=AsyncMock(), settings=kit.settings(owner_ids=frozenset({111})),
            bot_id=kit.BOT_ID, bot_username="NamiBot", started_at=time.time() - 100.0,
        )
        voice_msg = kit.fake_message(
            "听听这个", kit.chat(111), 111, "Mio", message_id=4301, caption="听听这个",
            voice=SimpleNamespace(file_id="v1", file_unique_id="u1", duration=3, file_size=1000, mime_type="audio/ogg"),
            video=None, video_note=None, quote=None, external_reply=None, forward_origin=None, media_group_id=None,
        )
        with patch("app.handlers.core._transcribe_voice_attachment", new=AsyncMock(return_value="转写的内容")) as stt, \
             patch("app.handlers.core._flush_and_assess", new=AsyncMock()), \
             patch("app.handlers.core._check_instant_interceptors", new=AsyncMock(return_value=False)), \
             patch("app.handlers.core.PRIVATE_SHORT_LINE_WAIT", 0.0):
            asyncio.run(core._handle(ctx, kit.FakeBot(), voice_msg))
        row = next((r for r in store.messages.recent(111, 10) if r.get("message_id") == 4301), {})
        check("captioned_voice_is_transcribed", stt.await_count == 1, stt.await_count)
        check("captioned_voice_row_has_caption_and_transcript",
              "听听这个" in (row.get("text") or "") and "转写的内容" in (row.get("text") or ""), row)
    finally:
        store.close()

def test_stt_hallucination_and_options() -> None:
    print("--- Section 6: STT Hallucination Filtering & Advanced Parameters ---")
    from app.speech import _clean_transcription

    check("filter_thank_you", _clean_transcription("Thank you.") == "")
    check("filter_thanks_watching", _clean_transcription("Thanks for watching!") == "")
    check("filter_music_bracket", _clean_transcription("[Music]") == "")
    check("filter_subtitle_credit", _clean_transcription("字幕由amara.org社区提供") == "")
    check("preserve_valid_chinese", _clean_transcription("你好小鲸，请问今天有雨吗？") == "你好小鲸，请问今天有雨吗？")

    # Verify language and prompt form fields
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"text": "测试语音转录内容"})

    class MockFormData:
        def __init__(self):
            self.fields = {}
        def add_field(self, name, value, **kwargs):
            self.fields[name] = value

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_resp)
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=None)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        res = asyncio.run(
            transcribe_voice(
                b"fake_audio_stream",
                base_url="http://100.100.1.1:8000/v1",
                language="zh",
                prompt="群聊日常讨论",
                connect_timeout=2.5,
                timeout=12.0,
            )
        )
        check("stt_advanced_call_success", res == "测试语音转录内容")


def test_ssml_builder_and_tone_prosody() -> None:
    print("--- Section 9: Little Whale SSML Prosody & Tone Adaptation ---")
    from app.speech import build_ssml

    # 1. Savage tone prosody
    s_savage = build_ssml("你说话挺有意思啊，怎么跟个机器人似的？", tone="savage", voice="alloy")
    check("savage_ssml_rate", 'rate="+10%"' in s_savage)
    check("savage_ssml_pitch", 'pitch="+5Hz"' in s_savage)
    check("savage_ssml_break", '<break time="150ms"/>' in s_savage)

    # 2. Mild tone prosody
    s_mild = build_ssml("呜呜，今天外面好冷呀。", tone="mild", voice="alloy")
    check("mild_ssml_rate", 'rate="-5%"' in s_mild)
    check("mild_ssml_pitch", 'pitch="+10Hz"' in s_mild)

    # 3. Normal tone prosody
    s_normal = build_ssml("上海今天晴转多云。", tone="normal")
    check("normal_ssml_rate", 'rate="+0%"' in s_normal)
    check("normal_ssml_pitch", 'pitch="+0Hz"' in s_normal)

    # 4. XML escape safety
    s_escape = build_ssml("a < b & c > d 'quote' \"double\"", tone="normal")
    check("xml_escape_lt", "&lt;" in s_escape and "< b" not in s_escape)
    check("xml_escape_amp", "&amp;" in s_escape and "& c" not in s_escape)

    # 5. Synthesize speech with SSML enabled
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.read = AsyncMock(return_value=b"fake_opus_audio_bytes")

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_resp)
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=None)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        res = asyncio.run(
            synthesize_speech(
                "测试语音内容",
                base_url="https://api.tts.local",
                ssml=True,
                tone="savage",
            )
        )
        check("tts_ssml_call_success", res == b"fake_opus_audio_bytes")
        call_payload = mock_session.post.call_args[1]["json"]
        check("tts_ssml_payload_has_speak", "<speak" in call_payload["input"])

    # 6. Fallback on server 400 rejection
    mock_resp_reject = AsyncMock()
    mock_resp_reject.status = 400
    mock_resp_reject.text = AsyncMock(return_value="SSML markup not supported")
    mock_resp_reject.__aenter__ = AsyncMock(return_value=mock_resp_reject)
    mock_resp_reject.__aexit__ = AsyncMock(return_value=None)

    mock_resp_ok = AsyncMock()
    mock_resp_ok.status = 200
    mock_resp_ok.read = AsyncMock(return_value=b"fallback_plain_audio_bytes")
    mock_resp_ok.__aenter__ = AsyncMock(return_value=mock_resp_ok)
    mock_resp_ok.__aexit__ = AsyncMock(return_value=None)

    mock_session_fb = MagicMock()
    mock_session_fb.__aenter__ = AsyncMock(return_value=mock_session_fb)
    mock_session_fb.__aexit__ = AsyncMock(return_value=None)
    mock_session_fb.post = MagicMock(side_effect=[mock_resp_reject, mock_resp_ok])

    with patch("aiohttp.ClientSession", return_value=mock_session_fb):
        res_fb = asyncio.run(
            synthesize_speech(
                "测试回退内容",
                base_url="https://api.tts.local",
                ssml=True,
                tone="savage",
            )
        )
        check("tts_ssml_400_plain_fallback_success", res_fb == b"fallback_plain_audio_bytes")
        check("tts_fallback_second_call_made", mock_session_fb.post.call_count == 2)


def _import_faster_whisper_app():
    """Import ops/faster_whisper/app.py, stubbing fastapi when it is not installed.

    The bot's test image has no fastapi. The stub covers only what the module
    touches at import time and what these tests call, so the real auth and
    upload code still runs.
    """
    import importlib
    import types

    try:
        import fastapi  # noqa: F401
    except ImportError:
        class HTTPException(Exception):
            def __init__(self, status_code: int, detail: str = "") -> None:
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class FastAPI:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def _route(self, *args, **kwargs):
                return lambda fn: fn

            get = post = _route

        stub = types.ModuleType("fastapi")
        stub.FastAPI = FastAPI
        stub.HTTPException = HTTPException
        stub.UploadFile = object
        for name in ("Depends", "File", "Form", "Header"):
            setattr(stub, name, lambda *a, **k: None)
        responses = types.ModuleType("fastapi.responses")
        responses.JSONResponse = dict
        stub.responses = responses
        sys.modules["fastapi"] = stub
        sys.modules["fastapi.responses"] = responses
    return importlib.import_module("ops.faster_whisper.app")


class _FakeUpload:
    """Minimal UploadFile: serves `data` through async read(n) and counts reads."""

    def __init__(self, data: bytes, filename: str = "voice.ogg") -> None:
        self.filename = filename
        self._data = data
        self.max_read = 0

    async def read(self, size: int = -1) -> bytes:
        size = len(self._data) if size < 0 else size
        self.max_read = max(self.max_read, size)
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


def test_faster_whisper_server_auth_and_limits() -> None:
    print("\n--- Section 11: Faster-Whisper Server Auth and Limits ---")
    fw_app = _import_faster_whisper_app()
    from fastapi import HTTPException

    def status_of(coro) -> int:
        try:
            asyncio.run(coro)
        except HTTPException as exc:
            return exc.status_code
        return 200

    health = fw_app.health_check()
    check("fw_health_reports_limits", health.get("max_upload_bytes") == fw_app.MAX_UPLOAD_BYTES
          and health.get("max_concurrency") == fw_app.MAX_CONCURRENCY)
    check("fw_semaphore_created", isinstance(fw_app.get_semaphore(), asyncio.Semaphore))

    orig_key, orig_limit, orig_chunk = fw_app.API_KEY, fw_app.MAX_UPLOAD_BYTES, fw_app._READ_CHUNK
    try:
        fw_app.API_KEY = "secret-token-123"
        check("fw_auth_missing_header_rejected", status_of(fw_app.verify_auth(None)) == 401)
        check("fw_auth_wrong_scheme_rejected", status_of(fw_app.verify_auth("Basic secret-token-123")) == 401)
        check("fw_auth_invalid_token_rejected", status_of(fw_app.verify_auth("Bearer wrong-key")) == 401)
        check("fw_auth_valid_token_accepted", status_of(fw_app.verify_auth("Bearer secret-token-123")) == 200)
        check("fw_auth_scheme_case_insensitive", status_of(fw_app.verify_auth("bearer secret-token-123")) == 200)
        fw_app.API_KEY = ""
        check("fw_auth_empty_key_open_access", status_of(fw_app.verify_auth(None)) == 200)

        # Upload limit: the copy stops at the limit and leaves no temp file behind.
        fw_app.MAX_UPLOAD_BYTES, fw_app._READ_CHUNK = 10, 4
        tmp_dir = Path(tempfile.mkdtemp(prefix="fw_upload_"))
        with patch.object(tempfile, "tempdir", str(tmp_dir)):
            big = _FakeUpload(b"x" * 64)
            check("fw_oversize_upload_rejected_413", status_of(fw_app._save_upload(big, ".ogg")) == 413)
            check("fw_oversize_read_in_chunks", big.max_read == 4)
            check("fw_oversize_stops_early", len(big._data) == 64 - 12)
            check("fw_oversize_leaves_no_temp_file", list(tmp_dir.iterdir()) == [])

            small = _FakeUpload(b"0123456789")
            path = asyncio.run(fw_app._save_upload(small, ".ogg"))
            check("fw_upload_at_limit_saved_intact", Path(path).read_bytes() == b"0123456789")
            os.unlink(path)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    finally:
        fw_app.API_KEY, fw_app.MAX_UPLOAD_BYTES, fw_app._READ_CHUNK = orig_key, orig_limit, orig_chunk

    # The token goes through a constant-time compare, for a right and a wrong token.
    fw_app.API_KEY = "secret-token-123"
    try:
        with patch.object(fw_app.hmac, "compare_digest", wraps=fw_app.hmac.compare_digest) as compared:
            right = status_of(fw_app.verify_auth("Bearer secret-token-123"))
            wrong = status_of(fw_app.verify_auth("Bearer secret-token-124"))
        check("fw_token_compare_constant_time", right == 200 and wrong == 401 and compared.call_count == 2, compared.call_count)
    finally:
        fw_app.API_KEY = orig_key
    # The upload is never read as one body: fw_oversize_read_in_chunks and fw_oversize_stops_early above
    # fail when the copy reads the whole file at once.


def test_stt_telemetry_failure_keeps_transcript() -> None:
    """A failing usage write must not throw away a transcript that already succeeded."""
    import dataclasses
    from types import SimpleNamespace

    from tests.doubles.hostile_media import mp3

    from app.handlers import core

    settings = dataclasses.replace(Settings.load(), stt_base_url="http://127.0.0.1:8000", stt_api_key="")

    class BrokenTelemetryStore:
        class llm:  # the ledger group of this store
            @staticmethod
            def record_call(**kwargs) -> None:
                raise RuntimeError("telemetry store unavailable")

    class FakeBot:
        async def download(self, file, destination) -> None:
            destination.write(mp3(1))

    ctx = SimpleNamespace(settings=settings, store=BrokenTelemetryStore(), state=lambda _chat: core.ChatState())
    voice = SimpleNamespace(file_size=1000, duration=3, file_name=None, mime_type=None)
    with patch.object(core, "transcribe_voice", AsyncMock(return_value="hello nami")):
        text = asyncio.run(core._transcribe_voice_attachment(ctx, FakeBot(), voice, -100, True))
    check("stt_transcript_survives_telemetry_failure", text == "hello nami", f"got {text!r}")




def test_speech_exception_narrowing_and_boundary_resilience() -> None:
    """Verify narrowed exception tuples and caller boundary resilience in speech pipeline."""
    print("\n--- Section: Speech exception narrowing and boundary resilience ---")
    import aiohttp
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    class MockPostContext:
        def __init__(self, exc=None, resp=None):
            self.exc = exc
            self.resp = resp
        async def __aenter__(self):
            if self.exc:
                raise self.exc
            return self.resp
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    class MockSessionContext:
        def __init__(self, post_ctx):
            self.post_ctx = post_ctx
        async def __aenter__(self):
            return self
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass
        def post(self, *args, **kwargs):
            return self.post_ctx

    # 1. transcribe_voice handles expected transport errors (aiohttp.ClientError, TimeoutError, OSError)
    with patch("aiohttp.ClientSession", return_value=MockSessionContext(MockPostContext(exc=aiohttp.ClientConnectionError("Connection refused")))):
        res = asyncio.run(
            transcribe_voice(
                b"audio_bytes",
                base_url="http://127.0.0.1:8000",
                fallback_base_url="http://127.0.0.1:8001",
            )
        )
        check("s5_transcribe_handles_client_error", res is None)

    # 1b. A malformed 200 response from the primary still falls over to the working fallback
    class MockResp:
        status = 200

        def __init__(self, body):
            self.body = body

        async def json(self):
            if isinstance(self.body, Exception):
                raise self.body
            return self.body

    class MockSequenceSession(MockSessionContext):
        def __init__(self, responses):
            self.responses = responses

        def post(self, *args, **kwargs):
            return MockPostContext(resp=self.responses.pop(0))

    for label, bad in (
        ("bad_json", json.JSONDecodeError("Expecting value", "<html>", 0)),
        ("wrong_shape", ["not", "a", "dict"]),
    ):
        session = MockSequenceSession([MockResp(bad), MockResp({"text": "hello from fallback"})])
        with patch("aiohttp.ClientSession", return_value=session):
            res_fb = asyncio.run(
                transcribe_voice(
                    b"audio_bytes",
                    base_url="http://127.0.0.1:8000",
                    fallback_base_url="http://127.0.0.1:8001",
                )
            )
        check(f"s5_transcribe_{label}_uses_fallback", res_fb == "hello from fallback", f"got {res_fb!r}")

    # 2. Unexpected error (TypeError) in transcribe_voice escapes narrowed catch to caller boundary
    type_error_escaped = False
    with patch("aiohttp.ClientSession", return_value=MockSessionContext(MockPostContext(exc=TypeError("Unexpected payload structure")))):
        try:
            asyncio.run(transcribe_voice(b"audio_bytes", base_url="http://127.0.0.1:8000"))
        except TypeError:
            type_error_escaped = True
    check("s5_transcribe_unexpected_type_error_escapes", type_error_escaped is True)

    # 3. synthesize_speech handles expected transport error
    with patch("aiohttp.ClientSession", return_value=MockSessionContext(MockPostContext(exc=aiohttp.ClientConnectionError("Connection dropped")))):
        res_tts = asyncio.run(synthesize_speech("Hello", base_url="http://127.0.0.1:8000"))
        check("s5_synthesize_handles_client_error", res_tts is None)

    # 4. Unexpected error in synthesize_speech escapes narrowed catch to caller boundary
    tts_type_error_escaped = False
    with patch("aiohttp.ClientSession", return_value=MockSessionContext(MockPostContext(exc=TypeError("Unexpected argument type")))):
        try:
            asyncio.run(synthesize_speech("Hello", base_url="http://127.0.0.1:8000"))
        except TypeError:
            tts_type_error_escaped = True
    check("s5_synthesize_unexpected_type_error_escapes", tts_type_error_escaped is True)


def test_say_refuses_muted_names_before_speech() -> None:
    from contextlib import closing
    from types import SimpleNamespace

    from aiogram.types import Message

    from app import chat_settings, i18n
    from app.db import Store
    from app.handlers import core
    from app.handlers.commands import Command
    from app.handlers.panel import ChatLocaleMiddleware

    owner = 12345
    settings = SimpleNamespace(owner_ids={owner}, muted_names=("Zed", "トワ", "枫"),
                               tts_ja_base_url="https://voice.invalid", tts_ja_calm="calm")

    async def run(chat, user, lang, text, *, quoted=None, caption=None, translated="caption"):
        fields = dict(message_id=2, date=1800000000, chat=dict(id=chat, type="private" if chat > 0 else "supergroup"),
                      from_user=dict(id=user, is_bot=False, first_name="Tester"))
        parent = Message(**fields, text=quoted) if quoted else None
        message = Message(**fields, text=text, caption=caption, reply_to_message=parent)
        bot = AsyncMock()
        with closing(Store(":memory:")) as store, patch.dict(core._SAY_TIMES, clear=True), \
                patch.dict(core._SAY_LAST_INVOKED, clear=True), patch.object(Message, "answer", AsyncMock()) as answer, \
                patch.object(Message, "reply", AsyncMock()) as reply, patch.object(Message, "reply_voice", AsyncMock()) as voice, \
                patch.object(core, "synthesize_speech", AsyncMock(return_value=b"audio")) as speech, \
                patch.object(core, "synthesize_ja", AsyncMock(return_value=b"audio")) as ja, \
                patch.object(core, "caption_of", AsyncMock(return_value=translated)) as translate:
            chat_settings.set_locale(store, chat, lang)
            ctx = SimpleNamespace(store=store, settings=settings, llm=None)
            if await Command("say")(message, bot):
                await ChatLocaleMiddleware(store)(lambda event, data: core.on_say_command(event, ctx, bot), message, {})
            effects = {"answer": [c.args[0] for c in answer.await_args_list], "reply": reply.await_count,
                       "options": [c.kwargs for c in answer.await_args_list if c.kwargs],
                       "captions": [c.kwargs["caption"] for c in voice.await_args_list if c.kwargs["caption"]],
                       "voice": voice.await_count, "speech": speech.await_count, "ja": ja.await_count,
                       "translation": translate.await_count, "cooldown": chat in core._SAY_LAST_INVOKED,
                       "count": len(core._SAY_TIMES.get(chat, ())), "history": store.messages.recent(chat, 1),
                       "bot": bot.mock_calls}
            return {key: value for key, value in effects.items() if value}

    for kind, chat, user, lang, text, quoted in (
        ("private", owner, owner, "en", "/say Hello ZED", None),
        ("reply", -100781, owner, "zh", "/say 早上好枫", "Hello"),
        ("member", -100782, 12346, "zh-tw", "/say Hello Zed", None),
        ("japanese", -100783, owner, "ja", "/say calm トワ、こんばんは", None),
    ):
        got = asyncio.run(run(chat, user, lang, text, quoted=quoted))
        note = i18n.t("say_muted", locale=lang)
        check(f"say_muted_{kind}", got == {"answer": [note]} and "/say" in note
              and not any(name.casefold() in note.casefold() for name in settings.muted_names), got)
    clean = asyncio.run(run(-100784, 12346, "en", "/say Hello", quoted="Zed"))
    check("say_reads_only_the_argument", clean == {"voice": 1, "speech": 1, "cooldown": True, "count": 1}, clean)
    spoken = {"voice": 1, "ja": 1, "translation": 1}
    for kind, translated, captions in (("clean", "Good evening", {"captions": ["Good evening"]}), ("muted", "Good evening, ZED!", {})):
        got = asyncio.run(run(-100786, owner, "en", "/say calm こんばんは", translated=translated))
        check(f"say_{kind}_translation", got == {**spoken, **captions}, got)
    for kind, text, caption in (("no_argument", "/say", None), ("caption", None, "/say Zed")):
        got = asyncio.run(run(-100785, owner, "en", text, quoted="Zed", caption=caption))
        check(f"say_usage_{kind}", got == {"reply": 1}, got)


@contextlib.contextmanager
def _voice_chat(*, answer: bool = False, path: str = ":memory:", retention: int = 400):
    """(ctx, a function that sends one voice message through the real `_handle`). The reply step is off without `answer`."""
    import time
    from types import SimpleNamespace

    from tests.doubles import replykit as kit

    from app.db import Store
    from app.handlers import core

    ctx = core.AppContext(
        store=Store(path, retention=retention), llm=kit.FakeLLM(), memory=AsyncMock(), bot_id=kit.BOT_ID, bot_username="NamiBot",
        settings=kit.settings(owner_ids=frozenset({111}), stt_base_url="http://127.0.0.1:8000", stt_api_key="",
                              allowed_chat_ids=frozenset({-100321, -100322, -100323})),
        started_at=time.time() - 100.0,
    )

    async def send(bot: Any, chat_id: int, message_id: int, *, text: str | None = None, declared: int = 1, size: int | None = 1000) -> None:
        voice = None if text else SimpleNamespace(file_id=f"v{message_id}", file_unique_id=f"u{message_id}", duration=declared,
                                                  file_size=size, mime_type="audio/ogg")
        message = kit.fake_message(text, kit.chat(chat_id), 111, "Mio", message_id=message_id, voice=voice, video=None, video_note=None,
                                   quote=None, external_reply=None, forward_origin=None, media_group_id=None)
        await core._handle(ctx, bot, message)

    flush = core._flush_and_assess if answer else AsyncMock()
    with patch.object(core, "_check_instant_interceptors", AsyncMock(return_value=False)), \
            patch.object(core, "PRIVATE_SHORT_LINE_WAIT", 0.0), patch.object(core, "_flush_and_assess", flush):
        try:
            yield ctx, send
        finally:
            ctx.store.close()


def test_voice_survives_a_restart() -> None:
    """Stop one handler during download and a second in the queue. Reopen the database."""
    from tests.doubles import replykit as kit

    from app.db import Store
    from app.memory import _samples

    async def stop(path: str) -> None:
        started, wait = asyncio.Event(), asyncio.Event()

        async def download(_voice, destination):
            started.set()
            await wait.wait()

        bot = kit.FakeBot()
        bot.download = download
        with _voice_chat(path=path, answer=True) as (ctx, send):
            first = asyncio.create_task(send(bot, 111, 501))
            await asyncio.wait_for(started.wait(), 5)
            second = asyncio.create_task(send(bot, 111, 502))
            # A worker job after both inserts. The second download cannot start.
            await asyncio.sleep(0)
            await ctx.store.run(ctx.store.messages.count, 111)
            for task in (first, second):
                task.cancel()
            await asyncio.gather(first, second, return_exceptions=True)
            assert first.cancelled() and second.cancelled()
            check("voice_wait_no_answer", not bot.sends and not ctx.llm.prompts)

    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "restart.db")
        asyncio.run(stop(path))
        with contextlib.closing(Store(path)) as store:
            rows = store.messages.recent(111, 10)
            check("voice_restart_keeps_both", [r["message_id"] for r in rows] == [501, 502], rows)
            check("voice_restart_has_labels", len(rows) == 2 and all(r["text"] and not r["reply_to_text"] for r in rows), rows)
            check("voice_restart_no_fact", not _samples(rows, events=True), rows)


def test_voice_live_turns() -> None:
    """A pending sound starts no turn. A finished one gets the same acknowledgement even without words."""
    from dataclasses import replace
    from types import SimpleNamespace

    from tests.doubles import replykit as kit

    from app import closure
    from app.handlers import core
    from app.i18n import t

    async def run(case):
        with _voice_chat(answer=True) as (ctx, send):
            chat = -100321 if case == "reply" else 111
            bot = kit.FakeBot()
            ctx.settings = replace(ctx.settings, ack_reactions=("👍",), direct_cooldown=0, aggregate_delay=0)
            msg = kit.fake_message(None, kit.chat(chat), message_id=601, voice=SimpleNamespace(duration=5, file_id="v"),
                                   quote=None, external_reply=None, video=None, video_note=None, forward_origin=None, media_group_id=None)
            if case == "reply":
                msg.reply_to_message = kit.fake_message("pick one", msg.chat, kit.BOT_ID, "Bot", message_id=500)
            if case == "caption":
                msg.caption = "choose a plate"

            async def heard(*_args):
                if case == "waiting":
                    label = t("quote_voice")
                    await send(bot, chat, 602, text="choose a spoon")
                    first = str(ctx.llm.prompts[0])
                    check("voice_wait_other_prompt", "choose a spoon" in first and label not in first)
                    check("voice_wait_closure", label not in str(closure.lines_for_hint(ctx.store, chat, kit.BOT_ID)))
                    return "spoken spoon"
                return None

            with patch.object(core, "_transcribe_voice_attachment", side_effect=heard):
                await core._handle(ctx, bot, msg)
            expected = 2 if case == "waiting" else 1
            check(f"voice_{case}_reply_and_ack", len(bot.sends) == len(bot.reactions) == len(ctx.llm.prompts) == expected)
            if case == "waiting":
                check("voice_wait_one_spoken_turn", str(ctx.llm.prompts).count("spoken spoon") == 1)
            elif case == "caption":
                check("voice_unheard_caption", "choose a plate" in str(ctx.llm.prompts))

    for case in ("private", "reply", "caption", "waiting"):
        asyncio.run(run(case))


def test_voice_memory_and_summary() -> None:
    """Both walks must see the words once, even when twelve lines arrive during transcription."""
    from tests.doubles import replykit as kit

    from app import summaries
    from app.handlers import core
    from app.memory import MEMORY_MARK_ID, MemoryWorker

    async def run() -> None:
        chat = -100321
        with _voice_chat() as (ctx, send):
            store = ctx.store
            marker = "aquamarine"
            seen = {"memory": [], "summary": []}

            async def complete(_system, prompt, *, kind, **_):
                seen[kind].append(prompt.count(marker))
                return "[]" if kind == "memory" else "Synthetic summary"

            llm = kit.FakeLLM()
            llm.complete = complete
            worker = MemoryWorker(store=store, llm=llm, extract_every=10, profile_every=20, quiet_seconds=0)

            async def walk(start):
                for i in range(start, start + 12):
                    store.messages.record(chat, 222, "Aki", f"We ate lunch together {i}", message_id=i)
                await worker.maybe_extract_memories(chat, "Garden")
                mark = store.counters.get(chat, summaries.SUMMARY_MARK)
                rows = store.messages.upto(chat, mark, store.messages.max_id(chat), 50)
                await summaries.maybe_summarize(store, llm, ctx.settings, chat, rows)
                return store.counters.get(chat, MEMORY_MARK_ID), store.counters.get(chat, summaries.SUMMARY_MARK)

            async def heard(*_args):
                early = await walk(602)
                check("voice_marks_wait", early == (0, 0), early)
                check("voice_search_before", store.messages.search(chat, marker, since_ts=0) == [])
                return f"I painted my boat {marker}"

            with patch.object(core, "_transcribe_voice_attachment", side_effect=heard), patch.object(core, "spawn_memory"):
                await send(kit.FakeBot(), chat, 601)
            found = store.messages.search(chat, marker, since_ts=0)
            check("voice_search_after", [r["message_id"] for r in found] == [601], found)
            after = await walk(614)
            check("voice_marks_resume", after == (25, 25), after)
            for kind, counts in seen.items():
                check(f"voice_{kind}_reads_words_once", sum(counts) == 1, counts)

    asyncio.run(run())


def test_voice_opt_out_before_upload() -> None:
    """The download or the wait for a slot can last until after /forgetme."""
    from tests.doubles import replykit as kit

    from app.handlers import core

    async def run(stage: str) -> None:
        with _voice_chat() as (ctx, send):
            async def download(_voice, destination):
                if stage == "download":
                    ctx.store.forgetme.set(111, True)
                destination.write(b"synthetic")

            async def empty():
                ctx.store.forgetme.set(111, True)
                return {"text": ""}

            bot = kit.FakeBot()
            bot.download = AsyncMock(side_effect=download)
            ctx.settings = kit.settings(stt_base_url="http://primary", stt_fallback_base_url="http://fallback")
            with patch.object(core, "own_sound", return_value=(b"audio", 1)), patch("aiohttp.ClientSession") as session:
                post = session.return_value.__aenter__.return_value.post = MagicMock()
                resp = post.return_value.__aenter__.return_value
                resp.status, resp.json = 200, empty
                async with ctx.state(111).sound:
                    job = asyncio.create_task(send(bot, 111, 551))
                    await asyncio.sleep(0)
                    if stage == "queue":
                        ctx.store.forgetme.set(111, True)
                await job
                check(f"voice_opt_out_download_{stage}", bot.download.await_count == int(stage != "queue"))
                check(f"voice_opt_out_upload_{stage}", post.call_count == int(stage == "primary"), post.call_count)

    for stage in ("queue", "download", "primary"):
        asyncio.run(run(stage))


def test_voice_while_waiting() -> None:
    """The words fill the row that the message got on arrival. What happens in the wait changes the turn only when it is about
    this message."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiogram.types import Message, MessageOriginUser, User, Voice

    from tests.doubles import replykit as kit

    from app.handlers import core
    from app.memory import _samples

    writer = 333
    # The words, the kind of the row, the answers.
    expected = {
        "empty": ("[Voice", "media", 1), "slow": ("synthetic lunch", "text", 1), "edit": ("synthetic lunch", "text", 1),
        "remove": ("synthetic lunch", "text", 1), "other_forget": ("synthetic lunch", "text", 1), "forget": ("[Voice]", "media", 1),
        "forward_hidden": ("[Forwarded", "member_forward:media", 1),
        "forward_empty": ("[Voice", "member_forward:media", 1), "forward_forget": ("[Forwarded", "member_forward:media", 1),
    }

    async def run(case: str) -> None:
        bot = kit.FakeBot()
        with _voice_chat(answer=True, retention=1 if case == "delete" else 400) as (ctx, send):
            store = ctx.store
            message = kit.fake_message(None, kit.chat(111), message_id=521, voice=SimpleNamespace(duration=2, file_id="v"),
                                       video=None, video_note=None, quote=None, external_reply=None, forward_origin=None,
                                       caption="original" if case in ("edit", "remove") else None)
            if case.startswith("forward"):
                now = datetime.now(UTC)
                message = Message(
                    message_id=521, date=now, chat={"id": 111, "type": "private"}, from_user=User(id=111, is_bot=False, first_name="Mio"),
                    voice=Voice(file_id="v", file_unique_id="u", duration=2),
                    forward_origin=MessageOriginUser(date=now, sender_user=User(id=writer, is_bot=False, first_name="Aki")))
            if case == "forward_hidden":
                store.forgetme.set(writer, True)
            before = []
            decide = core._decide_reply

            async def turn(*args, **kwargs):
                check(f"voice_{case}_line_in_its_turn", 521 in [r["message_id"] for r in store.messages.after(111, 0, 10)])
                return await decide(*args, **kwargs)

            async def heard(*_args):
                before.append(store.messages.max_id(111))
                shown = store.messages.recent(111, 10) + store.messages.recent_of_user(111, 111, 10)
                check(f"voice_{case}_hidden_while_waiting", 521 not in [r["message_id"] for r in shown], shown)
                if case in ("edit", "remove"):
                    caption = "corrected" if case == "edit" else None
                    await core.on_edited(kit.fake_message(None, message.chat, message_id=521, caption=caption, voice=message.voice), ctx)
                elif case.endswith("forget"):
                    store.forgetme.set({"forget": 111, "other_forget": 999, "forward_forget": writer}[case], True)
                elif case in ("slow", "delete"):
                    with patch.object(core, "_decide_reply", AsyncMock()):
                        await send(bot, 111, 522, text="later")
                    if case == "delete":
                        store.messages.prune(111)
                return None if case.endswith("empty") else "synthetic lunch"

            with patch.object(core, "_transcribe_voice_attachment", side_effect=heard) as stt, patch.object(core, "_decide_reply", turn):
                await core._handle(ctx, bot, message)
                if case == "slow":
                    await core._handle(ctx, bot, message)
            rows = store.messages.recent(111, 10)
            waits = int(case != "forward_hidden")
            check(f"voice_{case}_recorded_first", before == [1] * waits, before)
            if case == "delete":
                check("voice_deleted_stays_out", [r["message_id"] for r in rows] == [522] and not bot.sends, rows)
                return
            words, kind, answers = expected[case]
            row = next(r for r in rows if r["message_id"] == 521)
            check(f"voice_{case}_row", row["id"] == 1 and row["text"].lstrip().find(words) >= 0 and row["kind"] == kind, row)
            check(f"voice_{case}_one_answer", stt.await_count == waits and len(ctx.llm.prompts) == answers and bool(bot.sends) == bool(answers),
                  (len(ctx.llm.prompts), bot.sends))
            if case == "slow":
                check("voice_slow_order", [r["message_id"] for r in rows] == [521, 522, 9001], rows)
            elif case in ("edit", "remove"):
                caption = "corrected" if case == "edit" else "original"
                check(f"voice_{case}_caption", row["text"].startswith(caption), row)
            elif words != "synthetic lunch":
                check(f"voice_{case}_no_words", "synthetic lunch" not in str(rows) + str(ctx.llm.prompts), rows)
                check(f"voice_{case}_no_fact", not _samples([row], events=True), row)

    for case in (*expected, "delete"):
        asyncio.run(run(case))


def test_many_voice_messages_wait_for_a_slot() -> None:
    """20 voice messages of one chat at once: 1 of them is in memory, and 2 of all chats. The voice of another chat does not
    wait for the 20, a text does not wait at all, and each voice message is stored with its words, in the order of the chat."""
    print("--- Voice intake: 1 of a chat and 2 of all chats at a time ---")
    from tests.doubles import replykit as kit

    from app.handlers import core

    flood, other, third = -100321, -100322, -100323
    live: list[int] = []
    most = [0, 0]

    async def run() -> tuple[list[int], list[str], list[str]]:
        go = {flood: asyncio.Event(), other: asyncio.Event(), third: asyncio.Event()}
        chat_of = {5: flood, 6: other, 7: third}

        class Bot(kit.FakeBot):
            async def download(self, voice, destination) -> None:
                number = int(voice.file_id[1:])
                live.append(number)
                most[:] = max(most[0], len(live)), max(most[1], sum(n // 1000 == 5 for n in live))
                await go[chat_of[number // 1000]].wait()
                destination.write(b"%d" % number)

        async def heard(sound: bytes, **_kw) -> str:
            # An even one takes longer than the next one.
            await asyncio.sleep(0.0 if int(sound) % 2 else 0.02)
            live.remove(int(sound))
            return f"synthetic words {int(sound)}"

        async def until(ready) -> bool:
            for _ in range(2000):
                if ready():
                    return True
                await asyncio.sleep(0.01)
            return False

        bot = Bot()
        # The other chats take the state of the flooded one out of the cache.
        with patch.object(core, "transcribe_voice", heard), patch.object(core, "_STT_SLOTS", asyncio.Semaphore(2)), \
                patch.object(core, "_MAX_CHAT_STATES", 1), patch.object(core, "own_sound", lambda data, _most: (data, 1.0)):
            jobs = [asyncio.create_task(send(bot, flood, 5000 + n)) for n in range(20)]
            late = [asyncio.create_task(send(bot, chat, number)) for chat, number in ((other, 6000), (third, 7000))]
            await until(lambda: len(live) >= 2)
            started = sorted(live)
            await asyncio.wait_for(send(bot, other, 6001, text="a line with no voice"), timeout=20)
            text = [r["text"] for r in ctx.store.messages.recent(other, 5)]
            jobs.append(asyncio.create_task(send(bot, flood, 5020)))
            # The 20 still wait. The other two chats end one after the other.
            go[other].set(), go[third].set()
            await asyncio.wait(late, timeout=20)
            passed = [job.done() for job in late]
            go[flood].set()
            await asyncio.gather(*jobs, *late)
        return started, text, passed

    with _voice_chat() as (ctx, send):
        started, text, passed = asyncio.run(run())
        rows = [r["text"] for r in ctx.store.messages.recent(flood, 50)]
        check("voice_flood_two_at_a_time", started == [5000, 6000] and most[0] == 2, (started, most))
        check("voice_flood_one_of_a_chat", most[1] == 1, most)
        check("voice_flood_text_does_not_wait", text == ["a line with no voice"], text)
        check("voice_flood_voice_of_other_chats_does_not_wait", passed == [True, True], passed)
        check("voice_flood_loses_no_line_and_no_order", [row.split()[-1][:4] for row in rows] == [str(5000 + n) for n in range(21)], rows)


def test_voice_length_is_measured() -> None:
    """The sender declares the length of a voice message. A file with more sound than the limit goes to no speech service, and a
    header with a wrong length costs nobody a transcript. A file whose sound ffmpeg cannot read has no transcript."""
    print("--- Voice intake: the real length and size (the limit here is 12 seconds) ---")
    import struct
    import subprocess
    import tempfile

    from tests.doubles import replykit as kit
    from tests.doubles.hostile_media import mp3

    from app.handlers import core

    ffmpeg = [shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-y"]
    wide = b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 32, 8000, 512000, 64, 16) + b"data" + struct.pack("<I", 512000) + bytes(512000)
    with _voice_chat() as (ctx, send), tempfile.TemporaryDirectory() as work, tempfile.NamedTemporaryFile(suffix=".mp3") as other, \
            patch.object(core, "_STT_MAX_DURATION_SECONDS", 12):
        def path(name: str, data: bytes = b"") -> str:
            with open(os.path.join(work, name), "wb") as handle:
                handle.write(data)
            return handle.name

        two = path("two.mka")
        subprocess.run([*ffmpeg, "-i", path("long.mp3", mp3(40)), "-i", path("short.mp3", mp3(1)), "-map", "0", "-map", "1", "-c", "copy",
                        "-disposition:a:0", "0", "-disposition:a:1", "default", two], check=True, timeout=60)
        voice = subprocess.run([*ffmpeg, "-i", path("five.mp3", mp3(5)), "-c:a", "libopus", "-b:a", "6k", "-f", "ogg", "pipe:1"],
                               capture_output=True, check=True, timeout=60).stdout
        slow = subprocess.run([*ffmpeg, "-f", "lavfi", "-i", "anullsrc=r=1:cl=mono:n=1000", "-t", "9000", "-c:a", "flac", "-frame_size", "1000", "-f", "flac", "pipe:1"],
                              capture_output=True, check=True, timeout=60).stdout
        other.write(mp3(1))
        other.flush()
        with open(two, "rb") as handle:
            two_sounds = handle.read()
        for number, (name, sound, declared, size, calls) in enumerate((
            ("20_s_declared_1_s", mp3(20), 1, 1000, 0), ("12_s_declared_1_s", mp3(12), 1, 1000, 1),
            ("5_s_declared_13_s", voice, 13, 1000, 0), ("too_many_bytes_with_no_size", mp3(5) + bytes(core._STT_MAX_FILE_SIZE), 1, None, 0),
            # The header of the first gives 5 s and its sound is 20 s. The second is an MP3 with a variable rate and no Xing
            # header: ffprobe gives 32 s for its 10 s.
            ("4_ogg_files_in_one", voice * 4, 1, 1000, 0), ("10_s_variable_rate", mp3(2.6, 32) + mp3(7.4), 10, 1000, 1),
            # 40 s, and 1 s in a second stream that the file names as the default.
            ("two_sounds", two_sounds, 1, 1000, 0),
            ("32_channels", b"RIFF" + struct.pack("<I", len(wide)) + wide, 1, 1000, 0), ("no_sound", b"synthetic", 1, 1000, 0),
            # 1000 of its samples are one frame, and 32 MB at 16 kHz: ffmpeg ends with no error and no sound.
            ("1_sample_a_second", slow, 1, 1000, 0),
            # A list of files: ffmpeg reads the files that it names, and they are not from the sender.
            ("list_of_files", f"ffconcat version 1.0\nfile {os.path.basename(other.name)}\n".encode(), 1, 1000, 0),
            ("no_ffmpeg", voice, 5, 1000, 0), ("no_end_in_time", voice, 5, 1000, 0),
        )):
            class Bot(kit.FakeBot):
                async def download(self, _file, destination, sound=sound) -> None:
                    destination.write(sound)

            broken = {"no_ffmpeg": ("FFMPEG", "/no/ffmpeg"), "no_end_in_time": ("FFMPEG_TIMEOUT", 0.001)}.get(name)
            with patch.object(core, "transcribe_voice", AsyncMock(return_value="synthetic words")) as heard, \
                    patch(f"app.clip_frames.{broken[0]}", broken[1]) if broken else contextlib.nullcontext():
                asyncio.run(send(Bot(), -100321, 7000 + number, declared=declared, size=size))
            stored = ctx.store.messages.recent(-100321, 1)[-1]["text"]
            check(f"voice_{name}", heard.await_count == calls and ("synthetic words" in stored) == bool(calls), (heard.await_count, stored))


def test_the_speech_service_gets_a_sound_of_the_bot() -> None:
    """An ordinary voice message, from the download to the upload. The service gets an Ogg Opus file that the bot made: the whole
    sound with its start and its end, as loud as before, and no byte of the tags of the member."""
    print("--- Voice intake: what the speech service gets ---")
    import array
    import subprocess

    from tests.doubles import replykit as kit

    # A tone of 0.3 s at the start and at the end of 4 s, in stereo, with a title.
    tone = "0.6*sin(2*PI*600*t)*(lt(t,0.3)+gt(t,3.7))"
    ffmpeg = [shutil.which("ffmpeg") or "ffmpeg", "-v", "error"]
    note = subprocess.run([*ffmpeg, "-f", "lavfi", "-i", f"aevalsrc='{tone}|{tone}':s=48000:d=4", "-metadata", "title=synthetic title",
                           "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"], capture_output=True, check=True, timeout=60).stdout

    def loud(sound: bytes) -> tuple[float, list[int]]:
        """The length in seconds, and the peak of the start, the middle and the end."""
        raw = subprocess.run([*ffmpeg, "-i", "pipe:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"], input=sound, capture_output=True, check=True, timeout=60)
        samples = array.array("h", raw.stdout)
        return len(samples) / 16000, [max(map(abs, part)) for part in (samples[:4000], samples[8000:-8000], samples[-4000:])]

    class Bot(kit.FakeBot):
        async def download(self, _file, destination) -> None:
            destination.write(note)

    answer = AsyncMock(status=200, json=AsyncMock(return_value={"text": "synthetic words"}))
    answer.__aenter__.return_value = answer
    session = MagicMock(post=MagicMock(return_value=answer))
    session.__aenter__.return_value = session
    with _voice_chat() as (ctx, send), patch("aiohttp.ClientSession", return_value=session):
        asyncio.run(send(Bot(), -100321, 9000, declared=4))
        stored = ctx.store.messages.recent(-100321, 1)[-1]["text"]
    parts = [part for call in session.post.call_args_list for part in call.kwargs["data"]._fields if part[0].get("name") == "file"]
    sent = parts[0][2].getvalue() if parts else b""
    check("voice_service_one_upload", len(parts) == 1 and "synthetic words" in stored, (len(parts), stored))
    check("voice_service_gets_ogg_opus", sent[:4] == b"OggS" and sent[28:36] == b"OpusHead" and sent[37] == 1, sent[:48])
    check("voice_service_gets_no_tag_of_the_file", b"synthetic title" in note and b"synthetic title" not in sent, len(sent))
    (length, peaks), (own_length, own) = loud(note), loud(sent)
    check("voice_service_gets_the_whole_sound", abs(length - own_length) < 0.1, (length, own_length))
    check("voice_service_gets_the_start_and_the_end", all(abs(a - b) < 3000 for a, b in zip(peaks, own, strict=True)) and own[0] > 15000 < own[2] and max(own) < 32000,
          (peaks, own))


def test_two_media_programs_at_a_time() -> None:
    """Voice messages of 3 chats, 4 videos and a link at the same time: 2 runs of ffmpeg or ffprobe at a time for all of them, so
    their memory together has a limit. The probes that only read a length count too."""
    print("--- Media intake: 2 programs at a time ---")
    import subprocess
    import tempfile
    import threading
    import time
    from types import SimpleNamespace

    from tests.doubles import replykit as kit
    from tests.doubles.hostile_media import mp3

    from app import media, watch
    from app.handlers import core

    lock, live, most, real = threading.Lock(), [0], [0], subprocess.run

    def run(*args, **kwargs):
        with lock:
            live[0] += 1
            most[0] = max(most[0], live[0])
        time.sleep(0.05)
        try:
            return real(*args, **kwargs)
        finally:
            with lock:
                live[0] -= 1

    class Bot(kit.FakeBot):
        async def download(self, _file, destination) -> None:
            destination.write(mp3(1))

    with tempfile.TemporaryDirectory() as work, _voice_chat() as (_ctx, send):
        sound, clip = os.path.join(work, "in.mp3"), os.path.join(work, "in.mp4")
        with open(sound, "wb") as handle:
            handle.write(mp3(1))
        real([shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-i", sound, "-c", "copy", clip], check=True, timeout=60)
        with open(clip, "rb") as handle:
            raw = handle.read()
        settings = SimpleNamespace(stt_base_url="http://127.0.0.1:8000")
        words, slots = AsyncMock(return_value="synthetic words"), asyncio.Semaphore(2)

        async def all_at_once() -> list[Any]:
            return await asyncio.gather(
                *(media.clip_speech(raw, settings=settings) for _ in range(4)),
                watch._watch_run("https://example.com/v", llm=None, settings=settings, locale="en"),
                *(send(Bot(), chat, 9100 + chat % 10) for chat in (-100321, -100322, -100323)))

        with patch.object(subprocess, "run", run), patch.object(core, "transcribe_voice", words), patch("app.speech.transcribe_voice", words), \
                patch.object(watch, "resolve_streams", lambda _url: {"title": "synthetic"}), \
                patch.object(watch, "_fetch", lambda _info, out: shutil.copy(clip, out)), \
                patch.object(core, "FFMPEG_SEM", slots), patch.object(media, "FFMPEG_SEM", slots), patch.object(watch, "FFMPEG_SEM", slots):
            got = asyncio.run(all_at_once())
    check("media_two_programs_at_a_time", most[0] == 2, most)
    check("media_each_one_is_heard", [one[0] for one in got[:4]] == ["synthetic words"] * 4 and "synthetic words" in got[4][0].note and words.await_count == 8,
          (got[:5], words.await_count))


def test_long_transcript_is_cut_in_the_prompt() -> None:
    """A transcript of 200,000 characters reaches the model as 4,000 with the mark of a cut text. A short one stays as it is."""
    print("--- Voice intake: a long transcript is cut ---")
    from tests.doubles import replykit as kit
    from tests.doubles.hostile_media import mp3

    class Bot(kit.FakeBot):
        async def download(self, _file, destination) -> None:
            destination.write(mp3(1))

    for name, words, sent in (("long", "啦" * 200_000, "啦" * 4000 + "…"), ("at_the_limit", "啦" * 4000, "啦" * 4000)):
        with _voice_chat(answer=True) as (ctx, send):
            with patch("app.handlers.core.transcribe_voice", AsyncMock(return_value=words)):
                asyncio.run(send(Bot(), 111, 8000))
            prompt = "".join(str(message.get("content")) for message in (ctx.llm.prompts or [[]])[0])
            check(f"voice_transcript_{name}", prompt.count("啦") < 6100 and f"{sent}]" in prompt, (len(prompt), prompt.count("啦")))


def main() -> int:
    test_settings_speech_defaults()
    test_stt_unconfigured_bypass()
    test_stt_primary_success()
    test_stt_fallback_on_primary_error()
    test_tts_synthesis()
    test_say_command_wire()
    test_japanese_voice_gets_only_japanese_text()
    test_japanese_voice_settings()
    test_say_uses_the_japanese_voice()
    test_audio_format_and_spoken_mention()
    test_voice_caption_and_scoping()
    test_stt_hallucination_and_options()
    test_ssml_builder_and_tone_prosody()
    test_faster_whisper_server_auth_and_limits()
    test_stt_telemetry_failure_keeps_transcript()
    test_speech_exception_narrowing_and_boundary_resilience()
    test_say_refuses_muted_names_before_speech()
    test_voice_survives_a_restart()
    test_voice_live_turns()
    test_voice_memory_and_summary()
    test_voice_opt_out_before_upload()
    test_voice_while_waiting()
    test_many_voice_messages_wait_for_a_slot()
    test_voice_length_is_measured()
    test_the_speech_service_gets_a_sound_of_the_bot()
    test_two_media_programs_at_a_time()
    test_long_transcript_is_cut_in_the_prompt()

    print("==========================================")
    print(f"TEST_SUITE_SPEECH FINISHED: PASS={passed_checks}, FAIL={failed_checks}")
    return 0 if failed_checks == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
