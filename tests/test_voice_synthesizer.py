"""TTS-провайдеры (голос Кристины v1): выбор провайдера, тюнинг, фолбэк.

Провайдер «edge» (edge-tts, en-US-AvaMultilingualNeural) включается флагом
KRISTINA_TTS_PROVIDER=edge; тюнинг — KRISTINA_TTS_VOICE/_RATE/_PITCH.
Пакет edge-tts подменяется фейком (сеть не трогаем).
"""
import importlib
import sys
import types

import pytest


def _reload(monkeypatch, provider=None):
    monkeypatch.delenv("KRISTINA_TTS_PROVIDER", raising=False)
    if provider:
        monkeypatch.setenv("KRISTINA_TTS_PROVIDER", provider)
    import voice_synthesizer
    return importlib.reload(voice_synthesizer)


class FakeCommunicate:
    calls = []

    def __init__(self, text, voice, rate="+0%", pitch="+0Hz", **kwargs):
        FakeCommunicate.calls.append(
            {"text": text, "voice": voice, "rate": rate, "pitch": pitch})

    async def save(self, path):
        with open(path, "wb") as f:
            f.write(b"FAKE_MP3")


@pytest.fixture
def fake_edge(monkeypatch):
    FakeCommunicate.calls = []
    fake_mod = types.ModuleType("edge_tts")
    fake_mod.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake_mod)
    return FakeCommunicate


def test_default_provider_is_gtts(monkeypatch):
    mod = _reload(monkeypatch)
    assert mod.VoiceSynthesizer().primary == "gtts"


async def test_edge_provider_uses_voice_and_tuning(monkeypatch, tmp_path, fake_edge):
    mod = _reload(monkeypatch, "edge")
    monkeypatch.setenv("KRISTINA_TTS_VOICE", "en-US-AvaMultilingualNeural")
    monkeypatch.setenv("KRISTINA_TTS_RATE", "-4%")
    monkeypatch.setenv("KRISTINA_TTS_PITCH", "-2Hz")
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "edge"
    out = tmp_path / "out.mp3"
    result = await tts.synthesize("Привет, я Кристина", str(out))
    assert result == str(out)
    assert out.read_bytes() == b"FAKE_MP3"
    call = fake_edge.calls[0]
    assert call["voice"] == "en-US-AvaMultilingualNeural"
    assert call["rate"] == "-4%"
    assert call["pitch"] == "-2Hz"


async def test_edge_default_voice_and_bytes_output(monkeypatch, fake_edge):
    mod = _reload(monkeypatch, "edge")
    tts = mod.VoiceSynthesizer()
    data = await tts.synthesize("Привет")
    assert data == b"FAKE_MP3"
    assert fake_edge.calls[0]["voice"] == mod.DEFAULT_EDGE_VOICE
    assert fake_edge.calls[0]["rate"] == "+0%"
    assert fake_edge.calls[0]["pitch"] == "+0Hz"


def test_edge_missing_falls_back_to_gtts(monkeypatch, fake_edge):
    mod = _reload(monkeypatch, "edge")
    monkeypatch.setattr(mod, "EDGE_AVAILABLE", False)
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "gtts"
    assert tts.get_status()["edge_available"] is False


async def test_text_capped_at_500_chars(monkeypatch, fake_edge):
    mod = _reload(monkeypatch, "edge")
    tts = mod.VoiceSynthesizer()
    await tts.synthesize("х" * 600, "/tmp/voice-cap-test.mp3")
    text = fake_edge.calls[0]["text"]
    assert len(text) == 500
    assert text.endswith("...")


class FakeXttsModel:
    calls = []

    def tts_to_file(self, **kwargs):
        FakeXttsModel.calls.append(kwargs)
        with open(kwargs["file_path"], "wb") as f:
            f.write(b"FAKE_WAV")


@pytest.fixture
def fake_xtts(monkeypatch):
    FakeXttsModel.calls = []
    fake_api = types.ModuleType("TTS.api")
    fake_api.TTS = lambda model_name: FakeXttsModel()
    fake_pkg = types.ModuleType("TTS")
    fake_pkg.api = fake_api
    monkeypatch.setitem(sys.modules, "TTS", fake_pkg)
    monkeypatch.setitem(sys.modules, "TTS.api", fake_api)
    return FakeXttsModel


def test_xtts_provider_selected(monkeypatch, fake_xtts):
    mod = _reload(monkeypatch, "xtts")
    monkeypatch.setattr(mod, "XTTS_AVAILABLE", True)
    monkeypatch.setattr(mod, "_xtts_model", None)
    monkeypatch.setattr(mod, "_load_xtts_model", lambda: fake_xtts())
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "xtts"


async def test_xtts_uses_speaker_and_delivery_params(monkeypatch, tmp_path, fake_xtts):
    mod = _reload(monkeypatch, "xtts")
    monkeypatch.setattr(mod, "XTTS_AVAILABLE", True)
    monkeypatch.setattr(mod, "_xtts_model", None)
    monkeypatch.setattr(mod, "_load_xtts_model", lambda: fake_xtts())
    monkeypatch.delenv("KRISTINA_TTS_SPEAKER_WAV", raising=False)
    tts = mod.VoiceSynthesizer()
    out = tmp_path / "voice.wav"
    result = await tts.synthesize("Привет, я Кристина", str(out))
    assert result == str(out)
    assert out.read_bytes() == b"FAKE_WAV"
    call = fake_xtts.calls[0]
    assert call["speaker_wav"] == mod.DEFAULT_XTTS_SPEAKER
    assert call["language"] == "ru"
    assert call["speed"] == 0.97
    assert call["temperature"] == 0.85
    assert call["text"] == "Привет, я Кристина"


def test_xtts_missing_falls_back_to_gtts(monkeypatch, fake_xtts):
    mod = _reload(monkeypatch, "xtts")
    monkeypatch.setattr(mod, "XTTS_AVAILABLE", False)
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "gtts"
    assert tts.get_status()["xtts_available"] is False


def test_elevenlabs_provider_selected_with_key(monkeypatch):
    mod = _reload(monkeypatch, "elevenlabs")
    monkeypatch.setenv("KRISTINA_ELEVENLABS_API_KEY", "sk-test-not-real")
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "elevenlabs"
    assert tts.get_status()["elevenlabs_key_present"] is True


async def test_elevenlabs_request_shape(monkeypatch, tmp_path):
    mod = _reload(monkeypatch, "elevenlabs")
    monkeypatch.setenv("KRISTINA_ELEVENLABS_API_KEY", "***")
    captured = {}

    def fake_el(api_key, voice_id, model, text, settings, base_url="", relay_token=""):
        captured.update(api_key=api_key, voice_id=voice_id, model=model,
                        text=text, settings=settings,
                        base_url=base_url, relay_token=relay_token)
        return b"FAKE_MP3"

    monkeypatch.setattr(mod, "_el_request", fake_el)
    monkeypatch.delenv("KRISTINA_ELEVENLABS_VOICE_ID", raising=False)
    monkeypatch.delenv("KRISTINA_ELEVENLABS_BASE_URL", raising=False)
    monkeypatch.delenv("KRISTINA_ELEVENLABS_RELAY_TOKEN", raising=False)
    tts = mod.VoiceSynthesizer()
    out = tmp_path / "el.mp3"
    result = await tts.synthesize("Привет, я Кристина", str(out))
    assert result == str(out)
    assert out.read_bytes() == b"FAKE_MP3"
    assert captured["voice_id"] == mod.DEFAULT_ELEVENLABS_VOICE_ID
    assert captured["model"] == mod.ELEVENLABS_MODEL
    assert captured["settings"] == mod.ELEVENLABS_SETTINGS
    assert captured["text"] == "Привет, я Кристина"
    assert captured["base_url"] == "https://api.elevenlabs.io"
    assert captured["relay_token"] == ""


async def test_elevenlabs_relay_override(monkeypatch, tmp_path):
    mod = _reload(monkeypatch, "elevenlabs")
    monkeypatch.setenv("KRISTINA_ELEVENLABS_API_KEY", "***")
    monkeypatch.setenv("KRISTINA_ELEVENLABS_BASE_URL", "https://relay.example.workers.dev/")
    monkeypatch.setenv("KRISTINA_ELEVENLABS_RELAY_TOKEN", "tok-123")
    captured = {}

    def fake_el(api_key, voice_id, model, text, settings, base_url="", relay_token=""):
        captured.update(base_url=base_url, relay_token=relay_token)
        return b"FAKE_MP3"

    monkeypatch.setattr(mod, "_el_request", fake_el)
    tts = mod.VoiceSynthesizer()
    await tts.synthesize("Привет", str(tmp_path / "el.mp3"))
    assert captured["base_url"] == "https://relay.example.workers.dev/"
    assert captured["relay_token"] == "tok-123"


def test_elevenlabs_without_key_falls_back_to_gtts(monkeypatch):
    mod = _reload(monkeypatch, "elevenlabs")
    monkeypatch.delenv("KRISTINA_ELEVENLABS_API_KEY", raising=False)
    tts = mod.VoiceSynthesizer()
    assert tts.primary == "gtts"
    assert tts.get_status()["elevenlabs_key_present"] is False
