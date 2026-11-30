"""Будильники и напоминания о событиях календаря.

Все отложенные сообщения лежат в таблице `reminders`. Планировщик периодически выбирает
наступившие, поэтому после перезапуска бота ничего не теряется.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Reminder
from app.timeutils import UTC, utcnow

Repeat = Literal["none", "daily", "weekdays", "weekly"]

REPEAT_LABELS: dict[str, str] = {
    "none": "один раз",
    "daily": "каждый день",
    "weekdays": "по будням",
    "weekly": "каждую неделю",
}


def next_occurrence(
    fire_at: dt.datetime, repeat: str, tz: ZoneInfo, now: dt.datetime
) -> dt.datetime | None:
    """Следующий момент срабатывания повторяющегося будильника после `now`.

    Шаг считается по местным часам, поэтому «каждый день в 7:00» остаётся в 7:00
    и при переводе часов.
    """
    if repeat == "none":
        return None
    local = fire_at.astimezone(tz).replace(tzinfo=None)
    while True:
        if repeat == "weekly":
            local += dt.timedelta(days=7)
        else:
            local += dt.timedelta(days=1)
            if repeat == "weekdays":
                while local.weekday() >= 5:
                    local += dt.timedelta(days=1)
        candidate = local.replace(tzinfo=tz).astimezone(UTC)
        if candidate > now:
            return candidate


def when(reminder: Reminder) -> dt.datetime:
    """На какое время назначено напоминание.

    У настойчивого `fire_at` — это момент следующего сообщения (предупреждения, повтора),
    а сам срок хранится отдельно.
    """
    return reminder.due_at or reminder.fire_at


async def create_alarm(
    session: AsyncSession,
    user_id: int,
    *,
    fire_at: dt.datetime,
    text: str,
    repeat: Repeat = "none",
) -> Reminder:
    reminder = Reminder(
        user_id=user_id,
        kind="alarm",
        text=text.strip() or "Будильник",
        fire_at=fire_at.astimezone(UTC),
        repeat=repeat,
    )
    session.add(reminder)
    await session.flush()
    return reminder


async def list_alarms(session: AsyncSession, user_id: int) -> list[Reminder]:
    stmt = (
        select(Reminder)
        .where(Reminder.user_id == user_id, Reminder.kind == "alarm", Reminder.status == "pending")
        .order_by(Reminder.fire_at)
    )
    return sorted((await session.scalars(stmt)).all(), key=when)


async def get_owned(session: AsyncSession, user_id: int, reminder_id: int) -> Reminder | None:
    reminder = await session.get(Reminder, reminder_id)
    if reminder is None or reminder.user_id != user_id:
        return None
    return reminder


async def cancel(session: AsyncSession, user_id: int, reminder_id: int) -> Reminder | None:
    reminder = await get_owned(session, user_id, reminder_id)
    if reminder is None or reminder.status != "pending":
        return None
    reminder.status = "cancelled"
    return reminder


async def snooze(session: AsyncSession, reminder: Reminder, minutes: int) -> Reminder:
    """Создаёт разовый повтор уже сработавшего напоминания."""
    return await create_alarm(
        session,
        reminder.user_id,
        fire_at=utcnow() + dt.timedelta(minutes=minutes),
        text=reminder.text,
    )


async def due(session: AsyncSession, now: dt.datetime, limit: int = 100) -> list[Reminder]:
    stmt = (
        select(Reminder)
        .where(Reminder.status == "pending", Reminder.fire_at <= now)
        .order_by(Reminder.fire_at)
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


def mark_fired(reminder: Reminder, tz: ZoneInfo, now: dt.datetime) -> None:
    """Отмечает отправку: разовое закрывается, повторяющееся переносится на следующий раз."""
    reminder.sent_at = now
    following = next_occurrence(reminder.fire_at, reminder.repeat, tz, now)
    if following is None:
        reminder.status = "sent"
    else:
        reminder.fire_at = following


async def ensure_event_reminder(
    session: AsyncSession,
    user_id: int,
    *,
    dedupe_key: str,
    fire_at: dt.datetime,
    text: str,
    meta: dict[str, Any],
) -> bool:
    """Создаёт напоминание о событии, если такого ещё не было. Возвращает True, если создано."""
    exists = await session.scalar(select(Reminder.id).where(Reminder.dedupe_key == dedupe_key))
    if exists is not None:
        return False
    session.add(
        Reminder(
            user_id=user_id,
            kind="event",
            text=text,
            fire_at=fire_at.astimezone(UTC),
            dedupe_key=dedupe_key,
            meta=meta,
        )
    )
    await session.flush()
    return True


async def cancel_all_for_user(session: AsyncSession, user_id: int) -> None:
    await session.execute(
        update(Reminder)
        .where(Reminder.user_id == user_id, Reminder.status == "pending")
        .values(status="cancelled")
    )


async def purge_old(session: AsyncSession, older_than: dt.datetime) -> int:
    result = await session.execute(
        delete(Reminder).where(Reminder.status != "pending", Reminder.fire_at < older_than)
    )
    return result.rowcount or 0
