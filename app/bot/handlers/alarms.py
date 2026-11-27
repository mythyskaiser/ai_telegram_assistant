"""Будильники: список, отмена, «отложить» под сработавшим напоминанием."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.keyboards import BTN_ALARMS, AlarmCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.services import reminders
from app.services.users import tz_of
from app.timeutils import fmt_time

router = Router(name="alarms")


@router.message(Command("alarms"))
@router.message(F.text == BTN_ALARMS)
async def cmd_alarms(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.alarms_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(AlarmCb.filter(F.action == "cancel"))
async def on_cancel(
    query: CallbackQuery, callback_data: AlarmCb, session: AsyncSession, user: User
) -> None:
    alarm = await reminders.cancel(session, user.id, callback_data.alarm_id)
    await session.flush()
    text, keyboard = await views.alarms_view(session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer("Отменено" if alarm else "Этот будильник уже неактивен")


@router.callback_query(AlarmCb.filter(F.action == "snooze"))
async def on_snooze(
    query: CallbackQuery, callback_data: AlarmCb, session: AsyncSession, user: User
) -> None:
    original = await reminders.get_owned(session, user.id, callback_data.alarm_id)
    if original is None:
        await drop_keyboard(query)
        await query.answer("Не нашёл это напоминание", show_alert=True)
        return
    snoozed = await reminders.snooze(session, original, callback_data.minutes)
    until = fmt_time(snoozed.fire_at.astimezone(tz_of(user)))
    await drop_keyboard(query)
    await query.answer(f"💤 Напомню в {until}")


@router.callback_query(AlarmCb.filter(F.action == "done"))
async def on_done(query: CallbackQuery) -> None:
    await drop_keyboard(query)
    await query.answer("👌")
