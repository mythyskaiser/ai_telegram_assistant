"""Идеи и замечания пользователей для разработчиков."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Feedback
from app.timeutils import utcnow

DAILY_LIMIT = 10
MAX_LENGTH = 3000
# Среди скольких последних обращений искать то, на которое отвечает разработчик.
LOOKUP_DEPTH = 300


class FeedbackLimit(Exception):
    """Пользователь исчерпал суточный лимит обращений."""


async def add(session: AsyncSession, user_id: int, text: str) -> Feedback:
    """Сохраняет обращение. `FeedbackLimit`, если за сутки их уже слишком много."""
    since = utcnow() - dt.timedelta(days=1)
    sent = await session.scalar(
        select(func.count())
        .select_from(Feedback)
        .where(Feedback.user_id == user_id, Feedback.created_at >= since)
    )
    if (sent or 0) >= DAILY_LIMIT:
        raise FeedbackLimit
    item = Feedback(user_id=user_id, text=" ".join(text.split())[:MAX_LENGTH])
    session.add(item)
    await session.flush()
    return item


async def recent(session: AsyncSession, limit: int = 10) -> list[Feedback]:
    stmt = select(Feedback).order_by(Feedback.id.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


def mark_delivered(item: Feedback, admin_id: int, message_id: int) -> None:
    # Новый словарь вместо правки на месте: так ORM видит, что значение изменилось.
    item.deliveries = {**(item.deliveries or {}), str(admin_id): message_id}


async def find_by_delivery(
    session: AsyncSession, admin_id: int, message_id: int
) -> Feedback | None:
    """Обращение, которое было доставлено разработчику этим сообщением."""
    for item in await recent(session, LOOKUP_DEPTH):
        if (item.deliveries or {}).get(str(admin_id)) == message_id:
            return item
    return None
