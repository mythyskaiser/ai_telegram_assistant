"""Действия, ожидающие нажатия кнопки в Telegram.

В callback-данные кнопки помещается только короткий идентификатор, а сами параметры
(какое событие удалить, какие календари предложены) лежат в БД.
"""

from __future__ import annotations

import datetime as dt
import secrets
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, PendingAction
from app.timeutils import utcnow

ACTION_TTL = dt.timedelta(minutes=30)


async def create(
    session: AsyncSession, user_id: int, kind: str, payload: dict[str, Any]
) -> PendingAction:
    action = PendingAction(id=secrets.token_urlsafe(8), user_id=user_id, kind=kind, payload=payload)
    session.add(action)
    await session.flush()
    return action


async def get(
    session: AsyncSession, action_id: str, user_id: int, kind: str | None = None
) -> PendingAction | None:
    """Возвращает действие, если оно принадлежит пользователю и не устарело."""
    action = await session.get(PendingAction, action_id)
    if action is None or action.user_id != user_id:
        return None
    if kind is not None and action.kind != kind:
        return None
    if utcnow() - action.created_at > ACTION_TTL:
        await session.delete(action)
        return None
    return action


async def pop(
    session: AsyncSession, action_id: str, user_id: int, kind: str | None = None
) -> PendingAction | None:
    """Как `get`, но действие сразу удаляется: повторное нажатие кнопки ничего не сделает."""
    action = await get(session, action_id, user_id, kind)
    if action is not None:
        await session.delete(action)
        await session.flush()
    return action


async def drop_kind(session: AsyncSession, user_id: int, kind: str) -> None:
    """Убирает все отложенные действия этого вида: вопрос решён другим способом."""
    await session.execute(
        delete(PendingAction).where(PendingAction.user_id == user_id, PendingAction.kind == kind)
    )


# Действия, которые подтверждаются кнопками «да / нет».
CONFIRMABLE = (
    "delete_event",
    "day_plan",
    "web_search",
    "freeze",
    "meeting_proposal",
    "booking",
    "booking_move",
    "booking_cancel",
)


async def awaiting_reply(session: AsyncSession, user_id: int) -> PendingAction | None:
    """Подтверждение, на которое сейчас можно ответить словом «да» или «нет».

    Условие строгое: вопрос задан в последней реплике бота и он один. Иначе «да» могло бы
    относиться к чему-то другому, а подтверждается необратимое — например, отмена события.
    """
    stmt = (
        select(PendingAction)
        .where(
            PendingAction.user_id == user_id,
            PendingAction.kind.in_(CONFIRMABLE),
            PendingAction.created_at >= utcnow() - ACTION_TTL,
        )
        .order_by(PendingAction.created_at.desc())
    )
    pending = list((await session.scalars(stmt)).all())
    if not pending:
        return None
    current = []
    for action in pending:
        # Реплики пользователя, сохранённые после создания вопроса: ровно одна означает, что
        # с тех пор был только тот обмен репликами, в котором вопрос и появился.
        later = select(ChatMessage.payload).where(
            ChatMessage.user_id == user_id, ChatMessage.created_at > action.created_at
        )
        user_turns = sum(1 for m in (await session.scalars(later)).all() if m.get("role") == "user")
        if user_turns == 1:
            current.append(action)
    return current[0] if len(current) == 1 else None


async def purge_old(session: AsyncSession) -> int:
    result = await session.execute(
        delete(PendingAction).where(PendingAction.created_at < utcnow() - ACTION_TTL)
    )
    return result.rowcount or 0
