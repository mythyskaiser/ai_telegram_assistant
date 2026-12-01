"""«Жду ответа»: человек ждёт чего-то от кого-то к сроку, бот напоминает накануне и в срок.

Напоминаний у ожидания три: накануне срока, в день срока и — если человек так и не отметил,
что получил, — один вопрос на следующий день. В первые два дня ожидание ещё и попадает строкой
в утреннее сообщение, а отдельное напоминание приходит через час после него, чтобы не
потеряться в сводке. Если человек назвал время («до пятницы, 15:00»), оно приходит в это
время. У кого утреннее сообщение выключено, получают его сразу после тихих часов.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User, Waiting
from app.services.users import quiet_interval, tz_of
from app.timeutils import parse_hhmm, utcnow

OPEN = "open"
RECEIVED = "received"
DROPPED = "dropped"
Outcome = Literal["received", "dropped"]
# before — накануне срока, due — в день срока, after — вопрос на следующий день.
Stage = Literal["before", "due", "after"]

# Больше открытых ожиданий список уже не помогает, а мешает.
LIMIT = 30
MAX_WHO = 120
MAX_TEXT = 500
# Отдельное напоминание приходит через столько после утреннего сообщения.
AFTER_MORNING = dt.timedelta(hours=1)
# Время напоминания, когда нет ни утреннего сообщения, ни тихих часов.
DEFAULT_TIME = dt.time(9, 0)
ONE_DAY = dt.timedelta(days=1)


class WaitingError(ValueError):
    """Ожидание нельзя завести или изменить; текст ошибки — для человека."""


def slot(user: User, day: dt.date, due_time: str | None = None) -> dt.datetime:
    """Момент отдельного напоминания в этот день, в поясе пользователя."""
    tz = tz_of(user)
    if due_time:
        return dt.datetime.combine(day, parse_hhmm(due_time), tz)
    if user.digest_enabled:
        morning = dt.datetime.combine(day, parse_hhmm(user.digest_time), tz)
        # Утреннее сообщение почти в полночь — редкость, но в свой день напоминание остаётся.
        return min(morning + AFTER_MORNING, dt.datetime.combine(day, dt.time(23, 59), tz))
    start, end = quiet_interval(user, day.weekday())
    return dt.datetime.combine(day, DEFAULT_TIME if start == end else parse_hhmm(end), tz)


def stage_on(item: Waiting, today: dt.date) -> Stage | None:
    """Какое напоминание положено этому ожиданию сегодня, если оно ещё не отправлено."""
    if item.status != OPEN:
        return None
    if today == item.due_date - ONE_DAY:
        return None if item.sent_before else "before"
    if today == item.due_date:
        return None if item.sent_due else "due"
    if today > item.due_date:
        return None if item.sent_after else "after"
    return None


def pending(item: Waiting, user: User, now: dt.datetime) -> Stage | None:
    """Напоминание, которое пора отправить прямо сейчас. `now` — в поясе пользователя."""
    stage = stage_on(item, now.date())
    if stage is None:
        return None
    # Вопрос «получил?» на следующий день всегда приходит утром, каким бы ни было время срока.
    moment = slot(user, now.date(), None if stage == "after" else item.due_time)
    return stage if now >= moment else None


def mark_sent(item: Waiting, stage: Stage) -> None:
    if stage == "before":
        item.sent_before = True
    elif stage == "due":
        item.sent_due = True
    else:
        item.sent_after = True


def _skip_passed(item: Waiting, user: User, now: dt.datetime) -> None:
    """Помечает отправленными напоминания, время которых уже прошло.

    Иначе ожидание, заведённое днём со сроком «сегодня», тут же напомнило бы о себе.
    """
    today = now.date()
    for day, stage in ((item.due_date - ONE_DAY, "before"), (item.due_date, "due")):
        passed = day < today or (day == today and now >= slot(user, day, item.due_time))
        if stage == "before":
            item.sent_before = passed
        else:
            item.sent_due = passed
    item.sent_after = False


def _clean(value: str, limit: int, what: str) -> str:
    cleaned = " ".join(value.split())
    if not cleaned:
        raise WaitingError(f"не указано, {what}")
    return cleaned[:limit]


async def add(
    session: AsyncSession,
    user: User,
    *,
    who: str,
    text: str,
    due_date: dt.date,
    due_time: str | None,
    now: dt.datetime,
) -> Waiting:
    """Заводит ожидание. `now` — текущее время в поясе пользователя."""
    if due_date < now.date():
        raise WaitingError(f"срок {due_date.isoformat()} уже прошёл")
    if due_time is not None:
        due_time = parse_hhmm(due_time).strftime("%H:%M")
    if len(await list_open(session, user.id)) >= LIMIT:
        raise WaitingError(f"ожиданий уже {LIMIT} — сначала закрой те, что не нужны")
    item = Waiting(
        user_id=user.id,
        who=_clean(who, MAX_WHO, "от кого ждёшь"),
        text=_clean(text, MAX_TEXT, "чего ждёшь"),
        due_date=due_date,
        due_time=due_time,
        status=OPEN,
    )
    _skip_passed(item, user, now)
    session.add(item)
    await session.flush()
    return item


def move(
    item: Waiting, user: User, due_date: dt.date, due_time: str | None, now: dt.datetime
) -> None:
    """Переносит срок. Напоминания считаются заново, прошедшие не присылаются."""
    if due_date < now.date():
        raise WaitingError(f"срок {due_date.isoformat()} уже прошёл")
    item.due_date = due_date
    item.due_time = parse_hhmm(due_time).strftime("%H:%M") if due_time else None
    _skip_passed(item, user, now)


def wait_more(item: Waiting, now: dt.datetime) -> None:
    """«Жду ещё»: срок переносится на завтра, и завтра придёт напоминание «сегодня срок»."""
    item.due_date = now.date() + ONE_DAY
    item.sent_before, item.sent_due, item.sent_after = True, False, False


def close(item: Waiting, outcome: Outcome) -> None:
    item.status = outcome
    item.closed_at = utcnow()


async def list_open(session: AsyncSession, user_id: int) -> list[Waiting]:
    """Открытые ожидания: сначала те, у которых срок ближе."""
    stmt = (
        select(Waiting)
        .where(Waiting.user_id == user_id, Waiting.status == OPEN)
        .order_by(Waiting.due_date, Waiting.id)
    )
    return list((await session.scalars(stmt)).all())


async def get_open(session: AsyncSession, user_id: int, waiting_id: int) -> Waiting | None:
    item = await session.get(Waiting, waiting_id)
    if item is None or item.user_id != user_id or item.status != OPEN:
        return None
    return item


def near(items: Sequence[Waiting], today: dt.date) -> list[Waiting]:
    """Ожидания, о которых стоит сказать сегодня утром: срок завтра, сегодня или уже прошёл."""
    return [item for item in items if item.due_date <= today + ONE_DAY]
