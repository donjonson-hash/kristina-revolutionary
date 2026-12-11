"""STT для входящих голосовых: Groq Whisper API (cloud, быстрый, хороший ru).

Зеркало voice_synthesizer: тот же минимальный сервисный стиль. Аудио не
хранится — байты уходят в API из памяти и выбрасываются; в память диалога
попадает только транскрипт (Zero-PII, контракт 2026-12-11).

Ключ: переменная окружения ``GROQ_API_KEY`` (Groq Console -> API Keys).
Модель: ``KRISTINA_STT_MODEL`` (по умолчанию whisper-large-v3-turbo).
"""

import asyncio
import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
DEFAULT_MODEL = os.getenv("KRISTINA_STT_MODEL", "whisper-large-v3-turbo")


class VoiceTranscriber:
    """Распознавание голосового через Groq Whisper.

    ``transcribe`` возвращает текст или None («не расслышал»): пустой или
    нераспознанный звук, отсутствие ключа, сбой API — все провалы одного
    вида, вызывающий код отвечает пользователю одинаково.
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key if api_key is not None else os.getenv("GROQ_API_KEY", "")
        self.model = DEFAULT_MODEL
        logger.info("🎧 STT: groq/%s %s", self.model, "ready" if self.api_key else "NO KEY")

    def _request_sync(self, audio: bytes, filename: str) -> str:
        """Синхронный вызов API (гоняется в потоке, как в voice_synthesizer)."""
        import mimetypes
        mime = mimetypes.guess_type(filename)[0] or "audio/ogg"
        with httpx.Client(timeout=60.0) as client:
            response = client.post(
                GROQ_STT_URL,
                headers={"Authorization": "Bearer " + self.api_key},
                files={"file": (filename, audio, mime)},
                data={"model": self.model, "response_format": "json"},
            )
            response.raise_for_status()
            return str(response.json().get("text") or "").strip()

    async def transcribe(self, audio: bytes, filename: str = "voice.oga") -> Optional[str]:
        if not self.api_key:
            logger.error("STT unavailable: GROQ_API_KEY is not set")
            return None
        if not audio:
            return None
        try:
            text = await asyncio.to_thread(self._request_sync, audio, filename)
        except Exception as exc:
            logger.warning("STT failed error=%s", type(exc).__name__)
            return None
        return text.strip() or None

    def get_status(self) -> dict:
        return {"provider": "groq", "model": self.model, "enabled": bool(self.api_key)}


_transcriber: Optional[VoiceTranscriber] = None


def get_transcriber() -> VoiceTranscriber:
    global _transcriber
    if _transcriber is None:
        _transcriber = VoiceTranscriber()
    return _transcriber