"""C1 slice 2: proactive delivery routing + multi-channel guard.

Контракт 2026-11-29, п. 3 (пример: «5 минут назад в Web»):
- Гард: Telegram-пинг удерживается, пока активен другой канал в окне
  кулдауна. Удержание строго канальное: доставка в целевой аккаунт живёт
  своей жизнью, а вот пуш в Telegram (основной путь и фолбэк) не
  отправляется.
- Роутинг: доставка строго в ``last_active_account_id`` (handle
  ``provider:external_id``, ключ ``person_accounts``). Telegram-аккаунт
  (или неизвестный хендл) — основной путь ``send_message``; иной провайдер
  (web) — доставка записью в тред сессии аккаунта (push у web-моста нет,
  пользователь видит сообщение в своём треде). При ошибке доставки —
  фолбэк на основной аккаунт (Telegram-чат цикла), но только если гард
  его не держит.
"""

import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional, Tuple

from conversation_context import conversation_session_id

logger = logging.getLogger(__name__)

PRIMARY_PROVIDER = "telegram"


def account_provider(account_id: Optional[str]) -> Optional[str]:
    """Provider part of a ``provider:external_id`` handle; None for garbage."""
    if not isinstance(account_id, str) or ":" not in account_id:
        return None
    provider, _, ext = account_id.partition(":")
    if not provider or not ext:
        return None
    return provider


def other_channel_active(person_state: Optional[dict], now: datetime,
                         cooldown_window: timedelta) -> bool:
    """Guard: другой провайдер активен внутри окна кулдауна.

    Контрактный пример «5 минут назад в Web»: ``last_active_account_id``
    указывает на не-Telegram аккаунт, а ``last_interaction_at`` свежее окна
    кулдауна -> Telegram-пинг удерживается. Свежее в будущем (skew часов)
    тоже считается активным — удержание безопаснее пинга.
    """
    if not person_state:
        return False
    handle = person_state.get("last_active_account_id")
    provider = account_provider(handle)
    if provider is None or provider == PRIMARY_PROVIDER:
        return False
    raw = person_state.get("last_interaction_at")
    if not raw:
        return False
    try:
        seen = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=now.tzinfo)
    window = cooldown_window if isinstance(cooldown_window, timedelta) else timedelta(0)
    return (now - seen) <= window


def delivery_target(person_state: Optional[dict], default_session: str,
                    session_lookup: Optional[Callable[[str], Optional[str]]] = None,
                    ) -> Tuple[str, str]:
    """(target_session_id, channel) строго по ``last_active_account_id``.

    Telegram-хендл или неизвестный -> сессия цикла, канал ``telegram``
    (основной путь). Иной провайдер -> сессия аккаунта в сторе: сначала
    СУЩЕСТВУЮЩИЙ тред аккаунта (``session_lookup``, чтобы не плодить
    параллельную переписку рядом с легаси ``user_<id>``), иначе каноническая
    сессия ``[provider, ext, ext]``.
    """
    handle = (person_state or {}).get("last_active_account_id")
    provider = account_provider(handle)
    if not isinstance(handle, str) or provider is None or provider == PRIMARY_PROVIDER:
        return default_session, PRIMARY_PROVIDER
    ext = handle.partition(":")[2]
    if session_lookup is not None:
        existing = session_lookup(handle)
        if existing:
            return existing, provider
    canonical = conversation_session_id(
        {"channel": provider, "chat_id": ext, "user_id": ext})
    return (canonical or default_session), provider


async def deliver_proactive(
    *,
    channel: str,
    guard_hold: bool,
    send_primary: Callable[[], Awaitable[None]],
    commit_target: Callable[[str], bool],
    commit_primary: Callable[[str], bool],
) -> Tuple[Optional[str], bool]:
    """Доставка строго в целевой канал; фолбэк на основной аккаунт при ошибке.

    Возвращает ``(delivered_channel, committed)``:
    - ``delivered_channel`` — канал, куда сообщение реально ушло
      (None = удержано гардом или доставка невозможна);
    - ``committed`` — закоммичено ли состояние диалога треда.

    Telegram-путь (основной): пуш ``send_primary`` + коммит треда; пуш может
    бросить — как и раньше, исключение уходит в вызывающий цикл («uncertain
    network send must not cause automatic redelivery»). Web-путь: коммит
    треда и ЕСТЬ доставка (push у моста нет); при отказе/ошибке коммита —
    фолбэк-пуш в основной аккаунт, но только когда гард его не держит.
    """
    if channel == PRIMARY_PROVIDER:
        if guard_hold:
            logger.info("Proactive held: telegram ping suppressed by guard")
            return None, False
        await send_primary()
        return PRIMARY_PROVIDER, bool(commit_target(PRIMARY_PROVIDER))
    try:
        committed = bool(commit_target(channel))
    except Exception as exc:
        logger.warning("Proactive target delivery failed channel=%s error=%s",
                       channel, type(exc).__name__)
        committed = False
    if committed:
        return channel, True
    if guard_hold:
        # Контракт: не пинговать Telegram, пока активен другой канал.
        logger.info("Proactive held: fallback telegram ping suppressed by guard")
        return None, False
    await send_primary()
    try:
        committed = bool(commit_primary(PRIMARY_PROVIDER))
    except Exception as exc:
        logger.warning("Proactive fallback commit unavailable error=%s", type(exc).__name__)
        committed = False
    return PRIMARY_PROVIDER, committed