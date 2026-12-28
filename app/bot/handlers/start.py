import re
import sqlite3

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.keyboards.miniapp import (
    miniapp_keyboard,
)


from app.services.auth.mobile_telegram import CALLBACK_PREFIX, START_PREFIX, mobile_telegram_sessions
from app.services.user_service import user_service


router = Router()


WELCOME_TEXT = """
👋 <b>Добро пожаловать в JustVPN</b>

Быстрый и удобный VPN без сложных настроек.

🔐 Безопасное подключение
📱 Управление устройствами
🌍 Выбор VPN-сервера
💳 Баланс и тариф в одном месте
💬 Поддержка прямо в приложении

Всё управление JustVPN доступно
в нашем приложении.

Нажмите кнопку ниже 👇
"""


@router.message(CommandStart())
async def start(message: Message, command: CommandObject):
    payload = command.args or ""
    if payload.startswith(START_PREFIX):
        nonce = payload[len(START_PREFIX):]
        sender = message.from_user
        if (
            message.chat.type != "private"
            or sender is None
            or not re.fullmatch(r"[A-Za-z0-9_-]{32}", nonce)
            or not mobile_telegram_sessions.can_confirm(nonce)
        ):
            await message.answer("Запрос недействителен или истёк.")
            return
        await message.answer(
            f"Код запроса: <code>{nonce[:6]}</code>. Подтвердите вход, только если сами начали его в JustVPN и код совпадает.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить вход", callback_data=f"{CALLBACK_PREFIX}{nonce}")
            ]]),
        )
        return

    await message.answer(WELCOME_TEXT, parse_mode="HTML", reply_markup=miniapp_keyboard)


@router.callback_query(F.data.startswith(CALLBACK_PREFIX))
async def confirm_mobile_login(callback: CallbackQuery):
    nonce = (callback.data or "")[len(CALLBACK_PREFIX):]
    sender = callback.from_user
    if (
        callback.message is None
        or callback.message.chat.type != "private"
        or callback.message.chat.id != sender.id
        or not re.fullmatch(r"[A-Za-z0-9_-]{32}", nonce)
        or not mobile_telegram_sessions.can_confirm(nonce)
    ):
        await callback.answer("Запрос истёк или уже использован.", show_alert=True)
        return
    try:
        _, user = user_service.sync_user(sender.id, sender.username, sender.first_name)
    except sqlite3.IntegrityError:
        user = user_service.get_by_telegram(sender.id)
    if user is None or user.is_blocked or user.id is None:
        await callback.answer("Вход в этот аккаунт недоступен.", show_alert=True)
        return
    if not mobile_telegram_sessions.approve(nonce, user.id):
        await callback.answer("Запрос истёк или уже использован.", show_alert=True)
        return
    await callback.answer("Вход подтверждён. Вернитесь в JustVPN.", show_alert=True)
