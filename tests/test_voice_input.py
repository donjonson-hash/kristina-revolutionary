"""Входящие голосовые (C-голос): транскрипт — как обычное сообщение.

Договорённости 2026-12-11: STT — Groq Whisper (ключ GROQ_API_KEY), ответ
на голосовое — текстом, аудио не хранится (только транскрипт в память),
нераспознанное — короткое «Не расслышала».

Канон репо: ``import bot`` — только внутри теста после токена-заглушки
(bot.py делает sys.exit(1) без KRISTINA_TELEGRAM_TOKEN).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from voice_transcriber import VoiceTranscriber


# --- транскрибер ---

def test_provider_priority_groq_then_openai(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_x")
    monkeypatch.setenv("OPENAI_API_KEY", "sk_y")
    assert VoiceTranscriber().provider == "groq"
    monkeypatch.delenv("GROQ_API_KEY")
    assert VoiceTranscriber().provider == "openai"
    monkeypatch.delenv("OPENAI_API_KEY")
    assert VoiceTranscriber().provider == "none"


def test_transcribe_without_key_is_silent(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    stt = VoiceTranscriber()
    called = []
    monkeypatch.setattr(stt, "_request_sync", lambda *a: called.append(a))
    assert asyncio.run(stt.transcribe(b"OggS")) is None
    assert called == []


def test_transcribe_empty_audio_is_none():
    stt = VoiceTranscriber(groq_key="k", openai_key="")
    assert asyncio.run(stt.transcribe(b"")) is None


def test_transcribe_success_and_strip(monkeypatch):
    stt = VoiceTranscriber(groq_key="k", openai_key="")
    monkeypatch.setattr(stt, "_request_sync", lambda *a: "  привет из голоса  ")
    assert asyncio.run(stt.transcribe(b"OggS")) == "привет из голоса"


def test_transcribe_blank_text_is_none(monkeypatch):
    stt = VoiceTranscriber(groq_key="k", openai_key="")
    monkeypatch.setattr(stt, "_request_sync", lambda *a: "   ")
    assert asyncio.run(stt.transcribe(b"OggS")) is None


def test_transcribe_api_error_is_none(monkeypatch):
    stt = VoiceTranscriber(groq_key="k", openai_key="")

    def boom(audio, filename):
        raise RuntimeError("api down")

    monkeypatch.setattr(stt, "_request_sync", boom)
    assert asyncio.run(stt.transcribe(b"OggS")) is None


# --- handle_voice ---

class FakeFile:
    def __init__(self, payload: bytes):
        self._payload = payload

    async def download_to_memory(self, out):
        out.write(self._payload)


def voice_update(payload=b"OggS-fake"):
    attachment = SimpleNamespace(
        file_name=None,
        get_file=AsyncMock(return_value=FakeFile(payload)),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1, type="private"),
        message=SimpleNamespace(
            voice=attachment, audio=None, text=None,
            reply_text=AsyncMock(),
        ),
    )


class FakeTranscriber:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def transcribe(self, audio, filename="voice.oga"):
        self.calls.append((audio, filename))
        return self.result


def install_stt(monkeypatch, result):
    fake = FakeTranscriber(result)
    monkeypatch.setattr("voice_transcriber.get_transcriber", lambda: fake)
    return fake


@pytest.fixture
def bot_module(monkeypatch):
    monkeypatch.setenv("KRISTINA_TELEGRAM_TOKEN", "12345:test-not-a-real-token")
    import bot
    return bot


@pytest.fixture
def message_sink(bot_module, monkeypatch):
    sink = AsyncMock()
    monkeypatch.setattr(bot_module, "handle_message", sink)
    return sink


def test_voice_transcript_feeds_normal_message(bot_module, message_sink, monkeypatch):
    update = voice_update()
    fake = install_stt(monkeypatch, "привет из голоса")
    asyncio.run(bot_module.handle_voice(update, SimpleNamespace()))
    assert fake.calls == [(b"OggS-fake", "voice.oga")]
    message_sink.assert_awaited_once()
    assert message_sink.call_args.kwargs["message_text"] == "привет из голоса"
    update.message.reply_text.assert_not_awaited()


def test_voice_unrecognized_replies_short(bot_module, message_sink, monkeypatch):
    update = voice_update()
    install_stt(monkeypatch, None)
    asyncio.run(bot_module.handle_voice(update, SimpleNamespace()))
    update.message.reply_text.assert_awaited_once_with("Не расслышала 🙂")
    message_sink.assert_not_awaited()


def test_voice_download_error_replies_short(bot_module, message_sink, monkeypatch):
    update = voice_update()
    update.message.voice.get_file = AsyncMock(side_effect=RuntimeError("tg down"))
    install_stt(monkeypatch, "неважно")
    asyncio.run(bot_module.handle_voice(update, SimpleNamespace()))
    update.message.reply_text.assert_awaited_once_with("Не расслышала 🙂")
    message_sink.assert_not_awaited()