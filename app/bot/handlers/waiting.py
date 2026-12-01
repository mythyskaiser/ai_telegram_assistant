"""«Жду ответа»: команда /waiting и кнопки под напоминаниями."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import waiting as view
from app.bot.formatting import esc
from app.bot.keyboards import WaitCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.services import history, waiting
from app.services.users import now_for

router = Router(name="waiting")

OUTDATED = "Это ожидание уже закрыто."


@router.message(Command("waiting"))
async def cmd_waiting(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await view.waiting_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(WaitCb.filter())
async def on_waiting(
    query: CallbackQuery, callback_data: WaitCb, session: AsyncSession, user: User
) -> None:
    item = await waiting.get_open(session, user.id, callback_data.waiting_id)
    if item is None:
        await drop_keyboard(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    action = callback_data.action
    if action == "more":
        waiting.wait_more(item, now_for(user))
        text = f"⏳ Жду дальше, напомню завтра.\n<i>{esc(item.text)}</i>"
        note = f"Пользователь всё ещё ждёт: «{item.text}». Бот напомнит завтра."
    elif action == "drop":
        waiting.close(item, waiting.DROPPED)
        text = f"👌 Больше не жду.\n<i>{esc(item.text)}</i>"
        note = f"Пользователь больше не ждёт: «{item.text}». Ожидание закрыто."
    elif action == "got":
        waiting.close(item, waiting.RECEIVED)
        text = f"✅ Получено.\n<i>{esc(item.text)}</i>"
        note = f"Пользователь отметил, что получил: «{item.text}». Ожидание закрыто."
    else:
        await query.answer()
        return
    await query.answer()
    # Итог попадает в историю: дальше ассистент знает, что этого уже не ждут.
    await history.note_bot_message(session, user.id, note)
    if callback_data.screen:
        # Нажато на экране со списком: показываем его заново, уже без закрытого ожидания.
        await session.flush()
        screen, keyboard = await view.waiting_view(session, user)
        await edit_or_ignore(query, screen, keyboard)
        return
    await edit_or_ignore(query, text)
