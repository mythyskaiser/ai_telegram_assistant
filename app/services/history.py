"""История диалога — краткосрочный контекст для LLM.

Сообщения хранятся в формате Chat Completions вместе с вызовами инструментов, чтобы модель
могла ссылаться на уже полученные данные («перенеси её на час позже»).
"""

from __future__ import annotations

import datetime as dt
import html
import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage
from app.timeutils import utcnow

# Длинные результаты инструментов в сохранённой истории укорачиваются.
MAX_STORED_TOOL_RESULT = 4000
# Сообщения, которые бот прислал сам, хранятся в истории в сокращённом виде.
MAX_NOTE_LENGTH = 1200
BOT_NOTE_PREFIX = "(Бот сам прислал пользователю сообщение:"

_TAG_RE = re.compile(r"</?[a-z][^>]*>")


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

    История начинается с реплики пользователя или с простой реплики ассистента: иначе в
    начале мог бы оказаться результат инструмента без вызова, а такие последовательности
    API отклоняет.
    """
    stmt = (
        select(ChatMessage.payload)
        .where(ChatMessage.user_id == user_id, ChatMessage.created_at >= utcnow() - max_age)
        .order_by(ChatMessage.id.desc())
        .limit(max_messages)
    )
    messages = list(reversed((await session.scalars(stmt)).all()))
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "user" or (role == "assistant" and not message.get("tool_calls")):
            return messages[index:]
    return []


async def last_message_at(session: AsyncSession, user_id: int) -> dt.datetime | None:
    """Когда в диалоге появилось последнее сообщение — человека, ассистента или бота."""
    stmt = (
        select(ChatMessage.created_at)
        .where(ChatMessage.user_id == user_id)
        .order_by(ChatMessage.id.desc())
        .limit(1)
    )
    return await session.scalar(stmt)


def to_plain(text: str) -> str:
    """Убирает HTML-разметку Telegram: в историю для модели идёт простой текст."""
    return html.unescape(_TAG_RE.sub("", text)).strip()


async def note_bot_message(session: AsyncSession, user_id: int, text: str) -> None:
    """Запоминает, что бот сам прислал пользователю: будильник, напоминание, сводку.

    Без этого модель не знает, на что человек отвечает «отложи на 10 минут» или
    «что за письмо?».
    """
    plain = to_plain(text)
    if len(plain) > MAX_NOTE_LENGTH:
        plain = plain[:MAX_NOTE_LENGTH] + "…"
    await append(
        session, user_id, [{"role": "assistant", "content": f"{BOT_NOTE_PREFIX}\n{plain})"}]
    )


async def clear(session: AsyncSession, user_id: int) -> None:
    await session.execute(delete(ChatMessage).where(ChatMessage.user_id == user_id))


async def purge_old(session: AsyncSession, older_than: dt.datetime) -> int:
    result = await session.execute(delete(ChatMessage).where(ChatMessage.created_at < older_than))
    return result.rowcount or 0
