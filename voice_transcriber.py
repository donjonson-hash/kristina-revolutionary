"""STT для входящих голосовых: Groq Whisper (приоритет) → OpenAI Whisper (фолбэк).

Зеркало voice_synthesizer: тот же минимальный сервисный стиль. Аудио не
хранится — байты уходят в API из памяти и выбрасываются; в память диалога
попадает только транскрипт (Zero-PII, договорённости 2026-12-11).

Провайдер выбирается по ключам: ``GROQ_API_KEY`` (gsk_..., console.groq.com)
побеждает — выбор пользователя 2026-12-11; без него — ``OPENAI_API_KEY`` и
Whisper OpenAI. Ключ xAI/Grok для STT не годится: у xAI нет аудио-эндпоинтов
(проверено 2026-12-11: Groq 401 / xAI 200 на одном ключе).
"""

import asyncio
import logging
import mimetypes
import os
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv

# Ключи живут в .env проекта (как в config.py) — модуль самодостаточен.
load_dotenv(Path(__file__).parent / ".env")

logger = logging.getLogger(__name__)

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OPENAI_STT_URL = "https://api.openai.com/v1/audio/transcriptions"
GROQ_MODEL = os.getenv("KRISTINA_STT_MODEL", "whisper-large-v3-turbo")
OPENAI_MODEL = "whisper-1"


class VoiceTranscriber:
    """Распознавание голосового через Groq/Whisper OpenAI.

    ``transcribe`` возвращает текст или None («не расслышал»): пустой или
    нераспознанный звук, отсутствие ключа, сбой API — все провалы одного
    вида, вызывающий код отвечает пользователю одинаково.
    """

    def __init__(self, groq_key: Optional[str] = None, openai_key: Optional[str] = None):
        self.groq_key = groq_key if groq_key is not None else os.getenv("GROQ_API_KEY", "")
        self.openai_key = openai_key if openai_key is not None else os.getenv("OPENAI_API_KEY", "")
        if self.groq_key:
            self.provider = "groq"
            self.model = GROQ_MODEL
        elif self.openai_key:
            self.provider = "openai"
            self.model = OPENAI_MODEL
        else:
            self.provider = "none"
            self.model = ""
        logger.info("🎧 STT: %s/%s %s", self.provider, self.model,
                    "ready" if self.provider != "none" else "NO KEY")

    @property
    def api_key(self) -> str:
        return self.groq_key if self.provider == "groq" else self.openai_key

    def _request_sync(self, audio: bytes, filename: str) -> str:
        """Синхронный вызов API (гоняется в потоке, как в voice_synthesizer)."""
        url = GROQ_STT_URL if self.provider == "groq" else OPENAI_STT_URL
        mime = mimetypes.guess_type(filename)[0] or "audio/ogg"
        with httpx.Client(timeout=60.0) as client:
            response = client.post(
                url,
                headers={"Authorization": "Bearer " + self.api_key},
                files={"file": (filename, audio, mime)},
                data={"model": self.model, "response_format": "json"},
            )
            response.raise_for_status()
            return str(response.json().get("text") or "").strip()

    async def transcribe(self, audio: bytes, filename: str = "voice.oga") -> Optional[str]:
        if self.provider == "none":
            logger.error("STT unavailable: neither GROQ_API_KEY nor OPENAI_API_KEY is set")
            return None
        if not audio:
            return None
        try:
            text = await asyncio.to_thread(self._request_sync, audio, filename)
        except Exception as exc:
            logger.warning("STT failed provider=%s error=%s", self.provider, type(exc).__name__)
            return None
        return text.strip() or None

    def get_status(self) -> dict:
        return {"provider": self.provider, "model": self.model,
                "enabled": self.provider != "none"}


_transcriber: Optional[VoiceTranscriber] = None


def get_transcriber() -> VoiceTranscriber:
    global _transcriber
    if _transcriber is None:
        _transcriber = VoiceTranscriber()
    return _transcriber