import os
import io
import json
import tempfile
import logging
import asyncio
import urllib.request
from typing import Optional, Union

logger = logging.getLogger(__name__)

try:
    from gtts import gTTS
    GTTS_AVAILABLE = True
except ImportError:
    GTTS_AVAILABLE = False

# Провайдер «edge» — голос Кристины v1 (по умолчанию
# en-US-AvaMultilingualNeural). Выбор и тюнинг — через env:
# KRISTINA_TTS_PROVIDER=edge, KRISTINA_TTS_VOICE / _RATE / _PITCH.
try:
    import edge_tts
    EDGE_AVAILABLE = True
except ImportError:
    edge_tts = None
    EDGE_AVAILABLE = False

DEFAULT_EDGE_VOICE = "en-US-AvaMultilingualNeural"

# Провайдер «xtts» — ГОЛОС КРИСТИНЫ v1 (клон по voice_assets/kristina-v1).
# Движок coqui-tts грузится лениво (_load_xtts_model); без пакета — фолбэк
# на gTTS. Путь спикера и параметры подачи — через env.
import importlib.util as _ilu

try:
    XTTS_AVAILABLE = _ilu.find_spec("TTS") is not None
except Exception:
    XTTS_AVAILABLE = False

DEFAULT_XTTS_SPEAKER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "voice_assets", "kristina-v1", "kristina-v1-speaker.mp3")

_xtts_model = None


def _load_xtts_model():
    """Ленивая загрузка XTTS v2 (совместимость numpy/transformers — см. pitfalls)."""
    global _xtts_model
    if _xtts_model is not None:
        return _xtts_model
    import numpy as np
    # шимы numpy>=1.24 (coqui-код использует вырезанные алиасы)
    for _alias, _typ in (("long", np.int64), ("ulong", np.uint64),
                         ("short", np.int16), ("ushort", np.uint16),
                         ("byte", np.int8), ("ubyte", np.uint8),
                         ("float_", np.float64), ("int_", np.int64)):
        if not hasattr(np, _alias):
            setattr(np, _alias, _typ)
    try:
        import transformers.generation  # noqa: F401
        import transformers.generation.utils  # noqa: F401
        import transformers.models.gpt2.modeling_gpt2  # noqa: F401
    except Exception:
        pass
    from TTS.api import TTS
    _xtts_model = TTS("tts_models/multilingual/multi-dataset/xtts_v2")
    try:
        import torch
        if torch.cuda.is_available():
            _xtts_model = _xtts_model.to("cuda")
    except Exception:
        pass
    return _xtts_model


# Провайдер «elevenlabs» — ГОЛОС КРИСТИНЫ v1 через ElevenLabs API.
# Ключ — env KRISTINA_ELEVENLABS_API_KEY (секрет, только env/.env).
# Голос: клон Kristina GXT0hreMUNeqWhXtsFJU (утверждён 2026-12-12,
# el-kristina-ironic.mp3); запасной — дизайн Carla ZP7ctTmcovXNUmOj695o.
DEFAULT_ELEVENLABS_VOICE_ID = "GXT0hreMUNeqWhXtsFJU"
ELEVENLABS_MODEL = "eleven_multilingual_v2"
# подача по спеке-карте «Кристина» (эмоциональность, сходство с образом)
ELEVENLABS_SETTINGS = {"stability": 0.45, "similarity_boost": 0.8,
                       "style": 0.3, "use_speaker_boost": True}


def _el_request(api_key: str, voice_id: str, model: str, text: str,
                settings: dict, base_url: str = "https://api.elevenlabs.io",
                relay_token: str = "") -> bytes:
    """Синтез через ElevenLabs REST (шов для тестов).

    base_url — прямой API или наш Cloudflare-релей (гео-блок IP прода);
    relay_token — токен нашего релея (заголовок x-relay-token).
    """
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/text-to-speech/{voice_id}"
        f"?output_format=mp3_44100_128", method="POST")
    req.add_header("xi-api-key", api_key)
    req.add_header("Content-Type", "application/json")
    # workers.dev режет дефолтный python-urllib UA бот-защитой (error 1010)
    req.add_header("User-Agent", "kristina-voice/1.0")
    if relay_token:
        req.add_header("x-relay-token", relay_token)
    req.data = json.dumps({"text": text, "model_id": model,
                           "voice_settings": settings}).encode()
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


class VoiceSynthesizer:
    """Простой TTS через gTTS (быстрый, не грузит сервер)"""
    
    def __init__(self):
        provider = os.getenv("KRISTINA_TTS_PROVIDER", "gtts").strip().lower()
        if provider == "edge" and EDGE_AVAILABLE:
            self.primary = "edge"
        elif provider == "xtts" and XTTS_AVAILABLE:
            self.primary = "xtts"
        elif provider == "elevenlabs" and os.getenv("KRISTINA_ELEVENLABS_API_KEY", "").strip():
            self.primary = "elevenlabs"
        else:
            if provider == "edge":
                logger.warning("edge-tts запрошен, но пакет не установлен — фолбэк на gTTS")
            if provider == "xtts" and not XTTS_AVAILABLE:
                logger.warning("xtts запрошен, но coqui-tts не установлен — фолбэк на gTTS")
            if provider == "elevenlabs":
                logger.warning("elevenlabs запрошен, но нет ключа в env — фолбэк на gTTS")
            self.primary = "gtts" if GTTS_AVAILABLE else "none"
        logger.info(f"🎙️ TTS: {self.primary}")
    
    async def synthesize(self, text: str, output_path: Optional[str] = None) -> Union[str, bytes]:
        """Синтез: xtts (голос v1) / edge-tts / gTTS"""
        if len(text) > 500:
            text = text[:497] + "..."
        if self.primary == "xtts":
            return await self._synthesize_xtts(text, output_path)
        if self.primary == "elevenlabs":
            return await self._synthesize_elevenlabs(text, output_path)
        if self.primary == "edge":
            return await self._synthesize_edge(text, output_path)
        if not GTTS_AVAILABLE:
            raise RuntimeError("gTTS не установлен: pip install gtts")
        
        def _generate():
            tts = gTTS(text=text, lang='ru')
            if output_path:
                tts.save(output_path)
                return output_path
            else:
                fp = io.BytesIO()
                tts.write_to_fp(fp)
                return fp.getvalue()
        
        return await asyncio.to_thread(_generate)

    async def _synthesize_xtts(self, text: str, output_path: Optional[str]) -> Union[str, bytes]:
        """Синтез XTTS v2 — ГОЛОС КРИСТИНЫ v1 (клон voice_assets/kristina-v1)."""
        speaker = os.getenv("KRISTINA_TTS_SPEAKER_WAV", DEFAULT_XTTS_SPEAKER)
        speed = float(os.getenv("KRISTINA_TTS_XTTS_SPEED", "0.97"))
        temperature = float(os.getenv("KRISTINA_TTS_XTTS_TEMPERATURE", "0.85"))
        lang = os.getenv("KRISTINA_TTS_LANG", "ru")

        def _generate():
            model = _load_xtts_model()
            fd, path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            try:
                model.tts_to_file(text=text, speaker_wav=speaker, language=lang,
                                  file_path=path, speed=speed, temperature=temperature)
                if output_path:
                    os.replace(path, output_path)
                    return output_path
                with open(path, "rb") as f:
                    return f.read()
            finally:
                if os.path.exists(path):
                    os.remove(path)

        return await asyncio.to_thread(_generate)

    async def _synthesize_elevenlabs(self, text: str, output_path: Optional[str]) -> Union[str, bytes]:
        """Синтез через ElevenLabs — ГОЛОС КРИСТИНЫ v1 (клон Kristina)."""
        api_key = os.getenv("KRISTINA_ELEVENLABS_API_KEY", "").strip()
        voice_id = os.getenv("KRISTINA_ELEVENLABS_VOICE_ID", DEFAULT_ELEVENLABS_VOICE_ID)
        model = os.getenv("KRISTINA_ELEVENLABS_MODEL", ELEVENLABS_MODEL)

        def _generate():
            base_url = os.getenv("KRISTINA_ELEVENLABS_BASE_URL", "https://api.elevenlabs.io")
            relay_token = os.getenv("KRISTINA_ELEVENLABS_RELAY_TOKEN", "").strip()
            data = _el_request(api_key, voice_id, model, text, ELEVENLABS_SETTINGS,
                               base_url=base_url, relay_token=relay_token)
            if output_path:
                with open(output_path, "wb") as f:
                    f.write(data)
                return output_path
            return data

        return await asyncio.to_thread(_generate)

    async def _synthesize_edge(self, text: str, output_path: Optional[str]) -> Union[str, bytes]:
        """Синтез через edge-tts (голос Кристины v1)."""
        voice = os.getenv("KRISTINA_TTS_VOICE", DEFAULT_EDGE_VOICE)
        rate = os.getenv("KRISTINA_TTS_RATE", "+0%")
        pitch = os.getenv("KRISTINA_TTS_PITCH", "+0Hz")

        async def _save(path: str) -> None:
            await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(path)

        if output_path:
            await _save(output_path)
            return output_path
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            await _save(path)
            with open(path, "rb") as f:
                return f.read()
        finally:
            self.cleanup(path)

    def synthesize_to_file(self, text: str, speaker: str = "Kristina") -> str:
        """Синхронный интерфейс"""
        suffix = ".wav" if self.primary == "xtts" else ".mp3"
        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        
        result = loop.run_until_complete(self.synthesize(text, path))
        return result if isinstance(result, str) else path
    
    async def synthesize_to_file_async(self, text: str, speaker: str = "Kristina") -> str:
        """Асинхронная версия для bot.py"""
        suffix = ".wav" if self.primary == "xtts" else ".mp3"
        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        
        result = await self.synthesize(text, path)
        return result if isinstance(result, str) else path
    
    def cleanup(self, path: str):
        """Удаляем временный файл"""
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
    
    def get_status(self) -> dict:
        return {
            "primary": self.primary,
            "gtts_available": GTTS_AVAILABLE,
            "edge_available": EDGE_AVAILABLE,
            "xtts_available": XTTS_AVAILABLE,
            "elevenlabs_key_present": bool(os.getenv("KRISTINA_ELEVENLABS_API_KEY", "").strip()),
            "silero_available": False
        }


# Singleton
_tts_instance = None

def get_tts():
    global _tts_instance
    if _tts_instance is None:
        _tts_instance = VoiceSynthesizer()
    return _tts_instance

# Экспортируем для bot.py
tts = get_tts()
