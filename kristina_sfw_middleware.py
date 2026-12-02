"""Zero-touch group=-1 middleware for python-telegram-bot (v20+).

Attach to `kristina-revolutionary/bot.py` with a single call right before `application.run_polling(...)`:
    from kristina_sfw_middleware import attach_sfw_lava_middleware
    attach_sfw_lava_middleware(application)
"""

from __future__ import annotations

import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    TypeHandler,
)

from kristina_sfw_billing import (
    AGE_GATE_TEXT,
    LANDING_URL,
    EntitlementStore,
    check_sfw_input,
)

logger = logging.getLogger("kristina_sfw_middleware")
STORE = EntitlementStore()

PRO_ONLY_COMMANDS = {"/agent", "/trends"}
EXEMPT_COMMANDS = {"/forgetme", "/clear", "/shadow"}


async def _age_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    await query.answer()
    STORE.set_age_verified(query.from_user.id)
    await query.edit_message_text(
        "Отлично, добро пожаловать ✨ Напиши мне, как проходит твой день — я всё запомню."
    )
    raise ApplicationHandlerStop


async def _sfw_lava_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.is_bot:
        return
    user_id = user.id

    # Allow 18+ confirmation button to pass straight to _age_confirm_callback
    if update.callback_query and update.callback_query.data == "age_confirm_18":
        return

    msg = update.effective_message
    text = (msg.text or msg.caption or "").strip() if msg else ""
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    # 1. Redeem Lava.top deep-link token on `/start sub_<token>`
    if cmd == "/start":
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip().startswith("sub_"):
            _, reply = STORE.redeem_activation_token(user_id, parts[1].strip())
            if msg:
                await msg.reply_text(reply)

    # Exempt privacy/admin commands from age & quota gates
    if cmd in EXEMPT_COMMANDS:
        return

    # 2. Enforce 18+ age gate before any interaction
    if not STORE.is_age_verified(user_id):
        if msg:
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("Мне уже есть 18 лет", callback_data="age_confirm_18")]]
            )
            await msg.reply_text(AGE_GATE_TEXT, reply_markup=keyboard)
        raise ApplicationHandlerStop

    # Let `/start` continue to bot.py's greeting after age verification
    if cmd == "/start":
        return

    # 3. Gate Pro-only commands (/agent, /trends)
    if cmd in PRO_ONLY_COMMANDS and not STORE.is_pro(user_id):
        if msg:
            await msg.reply_text(
                f"Команда {cmd} доступна в Pro-подписке Кристины.\nОформить доступ: {LANDING_URL}"
            )
        raise ApplicationHandlerStop

    # 4. Gate /tts on Free (1 demo voice allowed) vs Pro
    if cmd == "/tts":
        parts = text.split(maxsplit=1)
        sub_arg = parts[1].strip().lower() if len(parts) == 2 else ""
        if sub_arg != "off":
            tts_q = STORE.check_and_consume_quota(user_id, action="tts")
            if not tts_q.allowed:
                if msg:
                    await msg.reply_text(tts_q.reason)
                raise ApplicationHandlerStop
        return

    # 5. For regular text messages: pre-LLM SFW boundary + daily chat quota
    if msg and text and not text.startswith("/"):
        safe_reply: Optional[str] = check_sfw_input(text)
        if safe_reply:
            await msg.reply_text(safe_reply)
            raise ApplicationHandlerStop

        chat_q = STORE.check_and_consume_quota(user_id, action="chat")
        if not chat_q.allowed:
            await msg.reply_text(chat_q.reason)
            raise ApplicationHandlerStop


def attach_sfw_lava_middleware(application: Application) -> None:
    """Register group=-1 SFW 18+ & Lava.top paywall handlers on an existing Application."""
    application.add_handler(
        CallbackQueryHandler(_age_confirm_callback, pattern=r"^age_confirm_18$"),
        group=-1,
    )
    application.add_handler(TypeHandler(Update, _sfw_lava_gate), group=-1)
    logger.info("Attached Kristina SFW (18+) & Lava.top middleware on group=-1")