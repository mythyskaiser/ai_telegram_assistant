"""Итоги недели: команда /summary и ответ на предложение присылать их по воскресеньям."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import weekly
from app.bot.keyboards import WeeklyCb
from app.bot.sending import drop_keyboard, edit_or_ignore, send_html
from app.db.models import User
from app.deps import Deps
from app.services import history

router = Router(name="weekly")


@router.message(Command("summary"))
async def cmd_summary(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    text, keyboard = await weekly.summary_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(WeeklyCb.filter())
async def on_weekly_button(
    query: CallbackQuery, callback_data: WeeklyCb, deps: Deps, session: AsyncSession, user: User
) -> None:
    user.weekly_offered = True
    if callback_data.action != "on":
        user.weekly_enabled = False
        await edit_or_ignore(query, weekly.OFFER_DECLINED)
        await query.answer()
        return
    was_enabled = user.weekly_enabled
    user.weekly_enabled = True
    await query.answer("Буду присылать итоги недели")
    if isinstance(query.message, Message) and query.message.text == weekly.OFFER:
        # Согласие на предложение: подтверждаем и сразу показываем, как выглядят итоги.
        await edit_or_ignore(query, weekly.OFFER_ACCEPTED)
        text = await weekly.summary(deps, session, user)
        if text:
            await send_html(deps.bot, user.id, text)
            await history.note_bot_message(session, user.id, text)
        return
    # Кнопка под итогами, открытыми по команде: сами итоги уже на экране.
    await drop_keyboard(query)
    if not was_enabled:
        await send_html(deps.bot, user.id, weekly.OFFER_ACCEPTED)
