"""Память о пользователе: устойчивые факты, которые ассистент учитывает в каждом ответе.

В отличие от заметок, факты не нужно искать: они целиком входят в системный промпт.
Поэтому их число и длина ограничены.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import UserFact
from app.services.lists import normalize

MAX_FACTS = 60
MAX_FACT_LENGTH = 300


class MemoryFull(Exception):
    """Достигнут предел числа фактов."""


async def list_all(session: AsyncSession, user_id: int) -> list[UserFact]:
    stmt = select(UserFact).where(UserFact.user_id == user_id).order_by(UserFact.id)
    return list((await session.scalars(stmt)).all())


async def add(session: AsyncSession, user_id: int, text: str) -> tuple[UserFact, bool]:
    """Сохраняет факт. Возвращает его и признак того, что он новый, а не повтор."""
    text = " ".join(text.split())[:MAX_FACT_LENGTH]
    existing = await list_all(session, user_id)
    for fact in existing:
        if normalize(fact.text) == normalize(text):
            return fact, False
    if len(existing) >= MAX_FACTS:
        raise MemoryFull
    fact = UserFact(user_id=user_id, text=text)
    session.add(fact)
    await session.flush()
    return fact, True


async def remove(session: AsyncSession, user_id: int, fact_id: int) -> UserFact | None:
    fact = await session.get(UserFact, fact_id)
    if fact is None or fact.user_id != user_id:
        return None
    await session.delete(fact)
    await session.flush()
    return fact
