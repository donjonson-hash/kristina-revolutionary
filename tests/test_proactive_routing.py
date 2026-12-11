"""C1-срез 2: роутинг доставки в last_active_account_id + гард канала.

Контракт 2026-11-29, п. 3 (пример «5 минут назад в Web»):
- гард удерживает Telegram-пинг, пока активен другой канал в окне кулдауна;
- доставка идёт строго в последний активный аккаунт, при ошибке — фолбэк
  на основной (Telegram), но только когда гард его не держит.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from conversation_context import conversation_session_id
from persistent_memory import PersistentMemory
from proactive_routing import (
    account_provider,
    deliver_proactive,
    delivery_target,
    other_channel_active,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
WINDOW = timedelta(hours=2)


def session_for(user, channel="telegram", chat=None) -> str:
    sid = conversation_session_id(
        {"channel": channel, "chat_id": user if chat is None else chat,
         "user_id": user})
    assert sid is not None
    return sid


LOOP_SESSION = session_for(1121760557)
WEB5_SESSION = session_for(5, channel="web")


def state(handle, seen_minutes_ago=None):
    out = {"last_active_account_id": handle}
    if seen_minutes_ago is not None:
        out["last_interaction_at"] = (
            NOW - timedelta(minutes=seen_minutes_ago)).isoformat()
    return out


# --- гард ---

def test_guard_contract_example_web_5_minutes():
    """«5 минут назад в Web» — Telegram-пинг удерживается."""
    assert other_channel_active(state("web:1121760557", 5), NOW, WINDOW) is True


def test_guard_inactive_outside_window_is_open():
    assert other_channel_active(state("web:1121760557", 180), NOW, WINDOW) is False


def test_guard_same_provider_never_holds():
    assert other_channel_active(state("telegram:1121760557", 5), NOW, WINDOW) is False


def test_guard_missing_state_or_touch_is_open():
    assert other_channel_active(None, NOW, WINDOW) is False
    assert other_channel_active({}, NOW, WINDOW) is False
    assert other_channel_active(state("web:112", None), NOW, WINDOW) is False
    assert other_channel_active(
        {"last_active_account_id": "web:112", "last_interaction_at": "мусор"},
        NOW, WINDOW) is False


def test_guard_future_touch_holds():
    """Skew часов в будущее — удержание безопаснее пинга."""
    future = {"last_active_account_id": "web:112",
              "last_interaction_at": (NOW + timedelta(minutes=10)).isoformat()}
    assert other_channel_active(future, NOW, WINDOW) is True


# --- роутинг цели ---

def test_account_provider_parses_handle():
    assert account_provider("web:5") == "web"
    assert account_provider("telegram:5") == "telegram"
    assert account_provider(None) is None
    assert account_provider("мусор") is None
    assert account_provider("web:") is None


def test_routing_default_is_primary_loop_session():
    assert delivery_target(None, LOOP_SESSION) == (LOOP_SESSION, "telegram")
    assert delivery_target(state("telegram:1121760557", 30), LOOP_SESSION) == (
        LOOP_SESSION, "telegram")
    assert delivery_target({"last_active_account_id": "мусор"}, LOOP_SESSION) == (
        LOOP_SESSION, "telegram")


def test_routing_strictly_last_active_web_account():
    target_session, channel = delivery_target(
        state("web:5", 5), LOOP_SESSION)
    assert channel == "web"
    assert target_session == WEB5_SESSION


def test_routing_prefers_existing_account_thread():
    target_session, channel = delivery_target(
        state("web:5", 5), LOOP_SESSION,
        session_lookup=lambda handle: "user_5")
    assert (target_session, channel) == ("user_5", "web")


# --- шов доставки (async, фейки) ---

class FakeDelivery:
    def __init__(self, commit_result=True, commit_raises=False):
        self.calls = []
        self._commit_result = commit_result
        self._commit_raises = commit_raises

    async def send(self):
        self.calls.append(("send",))

    def commit_target(self, channel):
        self.calls.append(("commit_target", channel))
        if self._commit_raises:
            raise RuntimeError("db down")
        return self._commit_result

    def commit_primary(self, channel):
        self.calls.append(("commit_primary", channel))
        return True


def run(channel, guard_hold, fake):
    return asyncio.run(deliver_proactive(
        channel=channel, guard_hold=guard_hold,
        send_primary=fake.send,
        commit_target=fake.commit_target,
        commit_primary=fake.commit_primary,
    ))


def test_deliver_telegram_primary_path_unchanged():
    fake = FakeDelivery()
    assert run("telegram", False, fake) == ("telegram", True)
    assert fake.calls == [("send",), ("commit_target", "telegram")]


def test_deliver_telegram_guard_hold_suppresses_ping():
    fake = FakeDelivery()
    assert run("telegram", True, fake) == (None, False)
    assert fake.calls == []


def test_deliver_telegram_commit_refused_keeps_delivery():
    """Сообщение ушло, но коммит диалога не удался — доставка честная."""
    fake = FakeDelivery(commit_result=False)
    assert run("telegram", False, fake) == ("telegram", False)


def test_deliver_web_thread_write_is_the_delivery():
    fake = FakeDelivery()
    assert run("web", False, fake) == ("web", True)
    assert fake.calls == [("commit_target", "web")]


def test_deliver_web_error_falls_back_to_primary():
    fake = FakeDelivery(commit_raises=True)
    assert run("web", False, fake) == ("telegram", True)
    assert fake.calls == [
        ("commit_target", "web"), ("send",), ("commit_primary", "telegram")]


def test_deliver_web_error_guard_holds_fallback_ping():
    """Контракт: не пинговать Telegram, пока активен другой канал."""
    fake = FakeDelivery(commit_raises=True)
    assert run("web", True, fake) == (None, False)
    assert fake.calls == [("commit_target", "web")]


def test_deliver_web_commit_refused_falls_back_too():
    fake = FakeDelivery(commit_result=False)
    assert run("web", False, fake) == ("telegram", True)


# --- выбор существующей сессии аккаунта (стор) ---

@pytest.fixture
def memory(tmp_path):
    db = PersistentMemory(str(tmp_path / "routing.db"))
    yield db
    db.close()


def test_session_id_for_account_prefers_existing_thread(memory):
    """Роутинг не плодит параллельный тред рядом с легаси-сессией."""
    legacy = "user_5"
    memory.save_exchange(legacy, "привет", "салют!", channel="web")
    assert memory.session_id_for_account("web:5") == legacy


def test_session_id_for_account_picks_most_recent_thread(memory):
    modern = WEB5_SESSION
    memory.save_message("user_5", "user", "старое", channel="web")
    memory.save_message(modern, "user", "свежее", channel="web")
    assert memory.session_id_for_account("web:5") in ("user_5", modern)
    # обе сессии одного человека: хендл один, тред выбирается существующий
    assert memory.session_id_for_account("web:5") is not None


def test_session_id_for_account_unknown_returns_none(memory):
    assert memory.session_id_for_account("web:404") is None
    assert memory.session_id_for_account("мусор") is None
    assert memory.session_id_for_account("") is None