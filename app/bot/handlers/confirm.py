"""Подтверждение действий кнопками: отмена события календаря и применение плана дня."""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable

from aiogram import Router
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import ConfirmCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import PendingAction, User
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
    action = await actions.pop(session, callback_data.action_id, user.id)
    handler = _HANDLERS.get(action.kind) if action is not None else None
    if action is None or handler is None:
        await drop_keyboard(query)
        await query.answer("Запрос устарел. Попроси меня ещё раз.", show_alert=True)
        return
    try:
        message, outcome = await handler(action, callback_data.ok, deps, session, user)
    except AssistantError as exc:
        await edit_or_ignore(query, f"⚠️ Не получилось: {esc(exc)}")
        await query.answer()
        return
    await edit_or_ignore(query, message)
    # Итог попадает в историю, чтобы модель в следующих репликах знала, чем всё закончилось.
    await history.append(session, user.id, [{"role": "assistant", "content": f"({outcome})"}])
    await query.answer()


async def _delete_event(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Отмена события календаря. Возвращает текст для пользователя и запись для истории."""
    summary: str = action.payload["summary"]
    if not ok:
        return (
            f"👌 Оставил как есть: {esc(summary)}",
            f"Пользователь отказался отменять событие {summary}. Событие осталось.",
        )
    service = await deps.google.calendar(session, user)
    await service.delete_event(action.payload["calendar"], action.payload["event_id"])
    return (
        f"🗑 Отменено: {esc(summary)}",
        f"Пользователь подтвердил кнопкой: событие {summary} удалено из календаря.",
    )


async def _apply_day_plan(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """План дня: каждый блок становится событием в своём календаре."""
    summary: str = action.payload["summary"]
    if not ok:
        return (
            "👌 План не применяю. Скажи, что поменять, — предложу другой.",
            "Пользователь отклонил предложенный план дня. В календарь ничего не добавлено.",
        )
    service = await deps.google.calendar(session, user)
    for block in action.payload["blocks"]:
        await service.create_event(
            block["calendar"],
            title=block["title"],
            start=dt.datetime.fromisoformat(block["start"]),
            end=dt.datetime.fromisoformat(block["end"]),
            description="Запланировано ассистентом из списка дел.",
        )
    return (
        f"✅ План в календаре.\n\n{esc(summary)}",
        f"Пользователь подтвердил кнопкой план дня, блоки добавлены в календарь. {summary}",
    )


_HANDLERS: dict[str, Callable[..., Awaitable[tuple[str, str]]]] = {
    "delete_event": _delete_event,
    "day_plan": _apply_day_plan,
}
