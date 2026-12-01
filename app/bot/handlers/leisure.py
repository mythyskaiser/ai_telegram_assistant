"""«На свободное время»: команда /freetime и кнопки «сделано» на экране со списком."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import leisure as view
from app.bot.keyboards import LeisureCb
from app.bot.sending import edit_or_ignore
from app.db.models import User
from app.services import history, leisure

router = Router(name="leisure")

OUTDATED = "Этого занятия в списке уже нет."


@router.message(Command("freetime"))
async def cmd_freetime(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await view.leisure_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(LeisureCb.filter())
async def on_leisure(
    query: CallbackQuery, callback_data: LeisureCb, session: AsyncSession, user: User
) -> None:
    item = await leisure.get_open(session, user.id, callback_data.item_id)
    if item is None:
        await query.answer(OUTDATED, show_alert=True)
    else:
        leisure.close(item, leisure.DONE)
        await query.answer("Убрал из списка")
        # Итог попадает в историю: дальше ассистент знает, что это уже сделано.
        note = f"Пользователь отметил сделанным занятие на свободное время: «{item.title}»."
        await history.note_bot_message(session, user.id, note)
        await session.flush()
    # Экран показываем заново в любом случае: так с него уходит и устаревшая кнопка.
    text, keyboard = await view.leisure_view(session, user)
    await edit_or_ignore(query, text, keyboard)
