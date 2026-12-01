"""«На свободное время»: занятия, к которым человек вернётся, когда появится время.

Бот о них сам не напоминает: они всплывают только по вопросу «чем заняться?». Если человек
говорит, сколько у него времени, сначала называется то, что в это время помещается.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import LeisureItem
from app.timeutils import utcnow

OPEN = "open"
DONE = "done"
DROPPED = "dropped"
Outcome = Literal["done", "dropped"]

# Длиннее список уже не помогает выбрать, чем заняться.
LIMIT = 50
MAX_TITLE = 300
# Дольше суток «занятием на свободное время» не бывает: это уже опечатка модели.
MAX_MINUTES = 24 * 60


class LeisureError(ValueError):
    """Занятие нельзя записать; текст ошибки — для человека."""


@dataclass(frozen=True, slots=True)
class Choice:
    """Что предложить человеку, у которого есть столько-то свободных минут."""

    fits: list[LeisureItem]  # помещается в это время — от самого долгого
    unknown: list[LeisureItem]  # сколько займёт, неизвестно
    longer: list[LeisureItem]  # дольше, чем есть времени, — от самого короткого


async def add(
    session: AsyncSession, user_id: int, *, title: str, minutes: int | None
) -> LeisureItem:
    cleaned = " ".join(title.split())
    if not cleaned:
        raise LeisureError("не указано, чем заняться")
    if minutes is not None and not 0 < minutes <= MAX_MINUTES:
        raise LeisureError("длительность — от минуты до суток")
    if len(await list_open(session, user_id)) >= LIMIT:
        raise LeisureError(f"в списке уже {LIMIT} занятий — сначала убери лишние")
    item = LeisureItem(user_id=user_id, title=cleaned[:MAX_TITLE], minutes=minutes, status=OPEN)
    session.add(item)
    await session.flush()
    return item


async def list_open(session: AsyncSession, user_id: int) -> list[LeisureItem]:
    """Открытые занятия в том порядке, в каком человек их называл."""
    stmt = (
        select(LeisureItem)
        .where(LeisureItem.user_id == user_id, LeisureItem.status == OPEN)
        .order_by(LeisureItem.id)
    )
    return list((await session.scalars(stmt)).all())


async def get_open(session: AsyncSession, user_id: int, item_id: int) -> LeisureItem | None:
    item = await session.get(LeisureItem, item_id)
    if item is None or item.user_id != user_id or item.status != OPEN:
        return None
    return item


def close(item: LeisureItem, outcome: Outcome) -> None:
    item.status = outcome
    item.closed_at = utcnow()


def choose(items: Sequence[LeisureItem], free_minutes: int) -> Choice:
    """Делит занятия на те, что помещаются в свободное время, и остальные."""
    timed = [item for item in items if item.minutes is not None]
    fits = [item for item in timed if (item.minutes or 0) <= free_minutes]
    longer = [item for item in timed if (item.minutes or 0) > free_minutes]
    return Choice(
        # Сначала то, что займёт свободное время целиком: час — на часовое дело.
        fits=sorted(fits, key=lambda item: -(item.minutes or 0)),
        unknown=[item for item in items if item.minutes is None],
        longer=sorted(longer, key=lambda item: item.minutes or 0),
    )
