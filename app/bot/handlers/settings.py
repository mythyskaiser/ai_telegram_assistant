"""Настройки пользователя: часовой пояс, утренняя сводка, напоминания, Google."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.formatting import esc
from app.bot.handlers.google import (
    NOT_CONFIGURED,
    ask_calendar,
    disconnect_google,
    send_connect_link,
)
from app.bot.keyboards import SettingsCb
from app.bot.sending import edit_or_ignore
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.services import users
from app.services.users import now_for, tz_of
from app.timeutils import fmt_time, tz_offset

router = Router(name="settings")

TZ_HELP = (
    "🌍 Чтобы сменить часовой пояс, отправь команду с названием пояса, например:\n"
    "<code>/tz Europe/Moscow</code>\n<code>/tz Asia/Tokyo</code>\n\n"
    "Или просто напиши мне: «я сейчас в Новосибирске» — пояс подберу сам."
)


@router.message(Command("settings"))
async def cmd_settings(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.settings_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.message(Command("tz"))
async def cmd_tz(message: Message, command: CommandObject, user: User) -> None:
    if not command.args:
        await message.answer(TZ_HELP)
        return
    try:
        users.set_timezone(user, command.args.strip())
    except ValueError:
        await message.answer(
            f"Не знаю пояса «{esc(command.args.strip())}». Нужен формат Регион/Город, "
            "например Europe/Moscow."
        )
        return
    await message.answer(
        f"🌍 Часовой пояс: {esc(user.timezone)} ({tz_offset(tz_of(user))}), "
        f"сейчас {fmt_time(now_for(user))}."
    )


@router.callback_query(SettingsCb.filter())
async def on_settings_button(
    query: CallbackQuery,
    callback_data: SettingsCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    action, value = callback_data.action, callback_data.value
    notice = ""
    if action == "digest":
        users.set_digest(user, value.replace(".", ":"))
        notice = f"Сводка в {user.digest_time}" if user.digest_enabled else "Сводка выключена"
    elif action == "lead":
        users.set_reminder_lead(user, int(value))
        notice = (
            f"Напомню за {user.reminder_lead_minutes} мин"
            if user.event_reminders_enabled
            else "Напоминания о событиях выключены"
        )
    elif action == "tz":
        await deps.bot.send_message(user.id, TZ_HELP)
    elif action == "calendars":
        try:
            await ask_calendar(deps, session, user, "work")
        except AssistantError as exc:
            notice = str(exc)
    elif action == "google":
        if not deps.google.configured:
            await deps.bot.send_message(user.id, NOT_CONFIGURED)
        elif await deps.google.account(session, user.id) is None:
            await send_connect_link(deps, session, user)
        else:
            await disconnect_google(deps, session, user)
            notice = "Google отключён"
    await session.flush()
    text, keyboard = await views.settings_view(deps, session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer(notice[:200])
