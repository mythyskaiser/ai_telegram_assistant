"""Действия, ожидающие нажатия кнопки в Telegram.

В callback-данные кнопки помещается только короткий идентификатор, а сами параметры
(какое событие удалить, какие календари предложены) лежат в БД.
"""

from __future__ import annotations

import datetime as dt
import secrets
from typing import Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PendingAction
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


async def purge_old(session: AsyncSession) -> int:
    result = await session.execute(
        delete(PendingAction).where(PendingAction.created_at < utcnow() - ACTION_TTL)
    )
    return result.rowcount or 0
