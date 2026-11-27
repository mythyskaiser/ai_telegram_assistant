"""Важные даты: дни рождения, годовщины и всё, что повторяется каждый год."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ImportantDate

# За сколько дней напоминать; 0 — в сам день.
REMIND_DAYS = (7, 3, 1, 0)


@dataclass(frozen=True)
class Upcoming:
    """Ближайшее наступление важной даты."""

    item: ImportantDate
    when: dt.date
    days_left: int

    @property
    def years(self) -> int | None:
        """Сколько лет исполняется в этот раз, если год события известен."""
        if self.item.year is None:
            return None
        years = self.when.year - self.item.year
        return years if years > 0 else None


def validate(month: int, day: int) -> None:
    """Проверяет, что такой день существует (29 февраля допустимо)."""
    try:
        dt.date(2000, month, day)  # 2000-й — високосный
    except ValueError as exc:
        raise ValueError(f"нет такой даты: день {day}, месяц {month}") from exc


def next_occurrence(month: int, day: int, today: dt.date) -> dt.date:
    """Ближайшая дата не раньше сегодняшней. 29 февраля в обычный год отмечается 28-го."""

    def in_year(year: int) -> dt.date:
        try:
            return dt.date(year, month, day)
        except ValueError:
            return dt.date(year, 2, 28)

    candidate = in_year(today.year)
    return candidate if candidate >= today else in_year(today.year + 1)


async def add(
    session: AsyncSession, user_id: int, *, title: str, month: int, day: int, year: int | None
) -> ImportantDate:
    validate(month, day)
    item = ImportantDate(
        user_id=user_id, title=" ".join(title.split())[:200], month=month, day=day, year=year
    )
    session.add(item)
    await session.flush()
    return item


async def upcoming(
    session: AsyncSession, user_id: int, today: dt.date, within_days: int | None = None
) -> list[Upcoming]:
    """Все даты пользователя по порядку наступления; с `within_days` — только ближайшие."""
    stmt = select(ImportantDate).where(ImportantDate.user_id == user_id)
    result = []
    for item in (await session.scalars(stmt)).all():
        when = next_occurrence(item.month, item.day, today)
        days_left = (when - today).days
        if within_days is None or days_left <= within_days:
            result.append(Upcoming(item, when, days_left))
    return sorted(result, key=lambda u: (u.days_left, u.item.title))


async def to_remind(session: AsyncSession, user_id: int, today: dt.date) -> list[Upcoming]:
    """Даты, о которых сегодня пора напомнить: за неделю, за три дня, за день и в сам день."""
    return [
        u for u in await upcoming(session, user_id, today, max(REMIND_DAYS))
        if u.days_left in REMIND_DAYS
    ]  # fmt: skip


async def remove(session: AsyncSession, user_id: int, date_id: int) -> ImportantDate | None:
    item = await session.get(ImportantDate, date_id)
    if item is None or item.user_id != user_id:
        return None
    await session.delete(item)
    await session.flush()
    return item
