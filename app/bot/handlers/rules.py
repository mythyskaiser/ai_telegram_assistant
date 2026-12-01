"""Правила «когда X — сделай Y»: команда /rules и кнопки под сообщениями о правилах."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import rules as view
from app.bot.formatting import esc
from app.bot.keyboards import RuleCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.services import history, rules

router = Router(name="rules")

OUTDATED = "Этого правила уже нет."


@router.message(Command("rules"))
async def cmd_rules(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await view.rules_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(RuleCb.filter())
async def on_rule(
    query: CallbackQuery, callback_data: RuleCb, session: AsyncSession, user: User
) -> None:
    rule = await rules.get_active(session, user.id, callback_data.rule_id)
    action = callback_data.action
    if rule is None:
        await query.answer(OUTDATED, show_alert=True)
        if action == "screen_del":
            screen, keyboard = await view.rules_view(session, user)
            await edit_or_ignore(query, screen, keyboard)
        else:
            await drop_keyboard(query)
        return
    if action in (rules.ONCE, rules.ALWAYS):
        # Ответ на вопрос «один раз или каждый раз?» под только что созданным правилом.
        rule.repeat = action
        label = view.REPEAT_LABELS[action]
        await query.answer(f"Правило сработает {label}")
        await drop_keyboard(query)
        note = f"Пользователь выбрал: правило «{rule.summary}» срабатывает {label}."
        await history.note_bot_message(session, user.id, note)
        if query.message is not None:
            await query.message.answer(f"⚡ Хорошо, правило сработает <b>{label}</b>.")
        return
    if action not in ("del", "screen_del"):
        await query.answer()
        return
    rules.cancel(rule)
    await query.answer("Правило удалено")
    await history.note_bot_message(
        session, user.id, f"Пользователь удалил правило «{rule.summary}»."
    )
    if action == "screen_del":
        await session.flush()
        screen, keyboard = await view.rules_view(session, user)
        await edit_or_ignore(query, screen, keyboard)
        return
    await drop_keyboard(query)
    if query.message is not None:
        await query.message.answer(f"🗑 Правило удалено.\n<i>{esc(rule.summary)}</i>")
