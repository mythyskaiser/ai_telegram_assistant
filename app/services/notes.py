"""Заметки: то, что пользователь просит запомнить."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Note
from app.services.lists import normalize

MAX_NOTES = 500


async def add(session: AsyncSession, user_id: int, text: str) -> Note:
    note = Note(user_id=user_id, text=text.strip())
    session.add(note)
    await session.flush()
    return note


async def find(
    session: AsyncSession, user_id: int, query: str | None = None, limit: int = 20
) -> list[Note]:
    """Свежие заметки, а с `query` — те, где встречаются все слова запроса.

    Поиск идёт в Python: LIKE в SQLite не умеет сравнивать кириллицу без учёта регистра.
    """
    stmt = select(Note).where(Note.user_id == user_id).order_by(Note.id.desc()).limit(MAX_NOTES)
    notes = list((await session.scalars(stmt)).all())
    if query and query.strip():
        words = normalize(query).split()
        notes = [n for n in notes if all(w in normalize(n.text) for w in words)]
    return notes[:limit]


async def remove(session: AsyncSession, user_id: int, note_id: int) -> Note | None:
    note = await session.get(Note, note_id)
    if note is None or note.user_id != user_id:
        return None
    await session.delete(note)
    await session.flush()
    return note
