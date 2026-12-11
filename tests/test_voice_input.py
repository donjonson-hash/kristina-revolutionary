"""Входящие голосовые (C-голос): транскрипт — как обычное сообщение.

Договорённости 2026-12-11: STT — Groq Whisper (ключ GROQ_API_KEY), ответ
на голосовое — текстом, аудио не хранится (только транскрипт в память),
нераспознанное — короткое «Не расслышала».
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot
from voice_transcriber import VoiceTranscriber


# --- транскрибер ---

def test_transcribe_without_key_is_silent(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    stt = VoiceTranscriber()
    called = []
    monkeypatch.setattr(stt, "_request_sync", lambda *a: called.append(a))
    import asyncio
    assert asyncio.run(stt.transcribe(b"OggS")) is None
    assert called == []


def test_transcribe_empty_audio_is_none():
    stt = VoiceTranscriber(api_key="k")
    import asyncio
    assert asyncio.run(stt.transcribe(b"")) is None


def test_transcribe_success_and_strip(monkeypatch):
    stt = VoiceTranscriber(api_key="k")
    monkeypatch.setattr(stt, "_request_sync", lambda *a: "  привет из голоса  ")
    import asyncio
    assert asyncio.run(stt.transcribe(b"OggS")) == "привет из голоса"


def test_transcribe_blank_text_is_none(monkeypatch):
    stt = VoiceTranscriber(api_key="k")
    monkeypatch.setattr(stt, "_request_sync", lambda *a: "   ")
    import asyncio
    assert asyncio.run(stt.transcribe(b"OggS")) is None


def test_transcribe_api_error_is_none(monkeypatch):
    stt = VoiceTranscriber(api_key="k")

    def boom(audio, filename):
        raise RuntimeError("api down")

    monkeypatch.setattr(stt, "_request_sync", boom)
    import asyncio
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


@pytest.fixture
def message_sink(monkeypatch):
    sink = AsyncMock()
    monkeypatch.setattr(bot, "handle_message", sink)
    return sink


def install_stt(monkeypatch, result):
    fake = FakeTranscriber(result)
    monkeypatch.setattr("voice_transcriber.get_transcriber", lambda: fake)
    return fake


def test_voice_transcript_feeds_normal_message(monkeypatch, message_sink):
    update = voice_update()
    fake = install_stt(monkeypatch, "привет из голоса")
    import asyncio
    asyncio.run(bot.handle_voice(update, SimpleNamespace()))
    assert fake.calls == [(b"OggS-fake", "voice.oga")]
    message_sink.assert_awaited_once()
    assert message_sink.call_args.kwargs["message_text"] == "привет из голоса"
    update.message.reply_text.assert_not_awaited()


def test_voice_unrecognized_replies_short(monkeypatch, message_sink):
    update = voice_update()
    install_stt(monkeypatch, None)
    import asyncio
    asyncio.run(bot.handle_voice(update, SimpleNamespace()))
    update.message.reply_text.assert_awaited_once_with("Не расслышала 🙂")
    message_sink.assert_not_awaited()


def test_voice_download_error_replies_short(monkeypatch, message_sink):
    update = voice_update()
    update.message.voice.get_file = AsyncMock(side_effect=RuntimeError("tg down"))
    install_stt(monkeypatch, "неважно")
    import asyncio
    asyncio.run(bot.handle_voice(update, SimpleNamespace()))
    update.message.reply_text.assert_awaited_once_with("Не расслышала 🙂")
    message_sink.assert_not_awaited()
