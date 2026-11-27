"""История диалога — краткосрочный контекст для LLM.

Сообщения хранятся в формате Chat Completions вместе с вызовами инструментов, чтобы модель
могла ссылаться на уже полученные данные («перенеси её на час позже»).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage
from app.timeutils import utcnow

# Длинные результаты инструментов в сохранённой истории укорачиваются.
MAX_STORED_TOOL_RESULT = 4000


async def append(session: AsyncSession, user_id: int, messages: list[dict[str, Any]]) -> None:
    now = utcnow()
    for message in messages:
        payload = dict(message)
        content = payload.get("content")
        if (
            payload.get("role") == "tool"
            and isinstance(content, str)
            and len(content) > MAX_STORED_TOOL_RESULT
        ):
            payload["content"] = content[:MAX_STORED_TOOL_RESULT] + "… [обрезано]"
        session.add(ChatMessage(user_id=user_id, payload=payload, created_at=now))
    await session.flush()


async def load(
    session: AsyncSession, user_id: int, *, max_messages: int, max_age: dt.timedelta
) -> list[dict[str, Any]]:
    """Последние сообщения диалога в хронологическом порядке.

    История всегда начинается с реплики пользователя: иначе в начале мог бы оказаться
    результат инструмента без вызова, а такие последовательности API отклоняет.
    """
    stmt = (
        select(ChatMessage.payload)
        .where(ChatMessage.user_id == user_id, ChatMessage.created_at >= utcnow() - max_age)
        .order_by(ChatMessage.id.desc())
        .limit(max_messages)
    )
    messages = list(reversed((await session.scalars(stmt)).all()))
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            return messages[index:]
    return []


async def clear(session: AsyncSession, user_id: int) -> None:
    await session.execute(delete(ChatMessage).where(ChatMessage.user_id == user_id))


async def purge_old(session: AsyncSession, older_than: dt.datetime) -> int:
    result = await session.execute(delete(ChatMessage).where(ChatMessage.created_at < older_than))
    return result.rowcount or 0
