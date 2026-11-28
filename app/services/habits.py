"""Привычки: пользователь заводит свои, отмечает выполнение по дням, бот считает серии."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Habit, HabitLog
from app.services.lists import clean_title, matches_title, normalize
from app.timeutils import parse_hhmm

MAX_HABITS = 30
# Серию длиннее смотреть незачем, а выборка отметок остаётся небольшой.
STREAK_LOOKBACK_DAYS = 400


@dataclass(frozen=True)
class HabitState:
    """Привычка вместе с тем, что о ней известно на сегодня."""

    habit: Habit
    done_today: bool
    streak: int  # сколько дней подряд выполняется, считая сегодняшний, если он отмечен


@dataclass
class Resolution:
    found: list[Habit] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    ambiguous: dict[str, list[Habit]] = field(default_factory=dict)


def count_streak(days: set[dt.date], today: dt.date) -> int:
    """Длина серии. Сегодняшний день её не обрывает: его ещё можно отметить до вечера."""
    cursor = today if today in days else today - dt.timedelta(days=1)
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= dt.timedelta(days=1)
    return streak


async def list_habits(session: AsyncSession, user_id: int) -> list[Habit]:
    stmt = select(Habit).where(Habit.user_id == user_id).order_by(Habit.id)
    return list((await session.scalars(stmt)).all())


REMINDER_OFF = {"off", "выкл", "нет"}


async def add(
    session: AsyncSession, user_id: int, title: str, reminder_time: str | None = None
) -> tuple[Habit, bool]:
    """Заводит привычку. Если такая уже есть, меняет ей время напоминания и возвращает её.

    `reminder_time` — «ЧЧ:ММ» или «off», чтобы убрать напоминание у существующей привычки.
    """
    title = clean_title(title)[:200]
    turn_off = bool(reminder_time) and reminder_time.strip().lower() in REMINDER_OFF
    time_text = (
        parse_hhmm(reminder_time).strftime("%H:%M") if reminder_time and not turn_off else None
    )
    existing = await list_habits(session, user_id)
    for habit in existing:
        if normalize(habit.title) == normalize(title):
            if turn_off:
                habit.reminder_time = None
            elif time_text:
                habit.reminder_time = time_text
                habit.last_reminded = None  # новое время может наступить ещё сегодня
            return habit, False
    if len(existing) >= MAX_HABITS:
        raise ValueError(f"привычек не может быть больше {MAX_HABITS}")
    habit = Habit(user_id=user_id, title=title, reminder_time=time_text)
    session.add(habit)
    await session.flush()
    return habit, True


async def get_owned(session: AsyncSession, user_id: int, habit_id: int) -> Habit | None:
    habit = await session.get(Habit, habit_id)
    return habit if habit is not None and habit.user_id == user_id else None


async def remove(session: AsyncSession, habit: Habit) -> None:
    await session.execute(delete(HabitLog).where(HabitLog.habit_id == habit.id))
    await session.delete(habit)
    await session.flush()


async def resolve(
    session: AsyncSession, user_id: int, *, ids: Iterable[int] = (), names: Iterable[str] = ()
) -> Resolution:
    """Находит привычки по id и названиям так же нестрого, как позиции списков."""
    habits = await list_habits(session, user_id)
    by_id = {h.id: h for h in habits}
    result = Resolution()
    for habit_id in ids:
        if habit_id in by_id:
            if by_id[habit_id] not in result.found:
                result.found.append(by_id[habit_id])
        else:
            result.missing.append(f"id={habit_id}")
    for name in names:
        query = normalize(name)
        if not query:
            continue
        exact = [h for h in habits if normalize(h.title) == query]
        candidates = exact or [h for h in habits if matches_title(query, normalize(h.title))]
        if len(candidates) == 1:
            if candidates[0] not in result.found:
                result.found.append(candidates[0])
        elif candidates:
            result.ambiguous[name] = candidates
        else:
            result.missing.append(name)
    return result


async def set_done(session: AsyncSession, habit: Habit, day: dt.date, done: bool = True) -> None:
    stmt = select(HabitLog).where(HabitLog.habit_id == habit.id, HabitLog.day == day)
    log = await session.scalar(stmt)
    if done and log is None:
        session.add(HabitLog(habit_id=habit.id, user_id=habit.user_id, day=day))
    elif not done and log is not None:
        await session.delete(log)
    await session.flush()


async def toggle(
    session: AsyncSession, user_id: int, habit_id: int, day: dt.date
) -> tuple[Habit, bool] | None:
    """Переключает отметку за день. Возвращает привычку и новое состояние."""
    habit = await get_owned(session, user_id, habit_id)
    if habit is None:
        return None
    stmt = select(HabitLog.id).where(HabitLog.habit_id == habit.id, HabitLog.day == day)
    done = await session.scalar(stmt) is None
    await set_done(session, habit, day, done)
    return habit, done


async def states(session: AsyncSession, user_id: int, today: dt.date) -> list[HabitState]:
    """Все привычки пользователя с отметкой за сегодня и длиной серии."""
    habits = await list_habits(session, user_id)
    if not habits:
        return []
    stmt = select(HabitLog.habit_id, HabitLog.day).where(
        HabitLog.user_id == user_id,
        HabitLog.day >= today - dt.timedelta(days=STREAK_LOOKBACK_DAYS),
    )
    days: dict[int, set[dt.date]] = {}
    for habit_id, day in (await session.execute(stmt)).all():
        days.setdefault(habit_id, set()).add(day)
    return [
        HabitState(
            habit=habit,
            done_today=today in days.get(habit.id, set()),
            streak=count_streak(days.get(habit.id, set()), today),
        )
        for habit in habits
    ]
