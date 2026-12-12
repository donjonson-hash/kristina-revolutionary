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
