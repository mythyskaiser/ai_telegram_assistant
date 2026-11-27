"""Подтверждение действий кнопками. Сейчас это отмена события календаря."""

from __future__ import annotations

from aiogram import Router
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import ConfirmCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.services import actions, history

router = Router(name="confirm")


@router.callback_query(ConfirmCb.filter())
async def on_confirm(
    query: CallbackQuery,
    callback_data: ConfirmCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    action = await actions.pop(session, callback_data.action_id, user.id, "delete_event")
    if action is None:
        await drop_keyboard(query)
        await query.answer("Запрос устарел. Попроси отменить событие ещё раз.", show_alert=True)
        return
    summary: str = action.payload["summary"]

    if not callback_data.ok:
        await edit_or_ignore(query, f"👌 Оставил как есть: {esc(summary)}")
        outcome = f"Пользователь отказался отменять событие {summary}. Событие осталось."
    else:
        try:
            service = await deps.google.calendar(session, user)
            await service.delete_event(action.payload["calendar"], action.payload["event_id"])
        except AssistantError as exc:
            await edit_or_ignore(query, f"⚠️ Не удалось отменить событие: {esc(exc)}")
            await query.answer()
            return
        await edit_or_ignore(query, f"🗑 Отменено: {esc(summary)}")
        outcome = f"Пользователь подтвердил кнопкой: событие {summary} удалено из календаря."

    # Итог попадает в историю, чтобы модель в следующих репликах знала, чем всё закончилось.
    await history.append(session, user.id, [{"role": "assistant", "content": f"({outcome})"}])
    await query.answer()
