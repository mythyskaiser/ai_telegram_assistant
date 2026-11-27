"""Пользователи и их настройки."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.timeutils import get_tz, parse_hhmm, utcnow


async def get_or_create(
    session: AsyncSession,
    user_id: int,
    *,
    first_name: str | None,
    username: str | None,
    default_timezone: str,
) -> tuple[User, bool]:
    """Возвращает пользователя и признак того, что он создан только что."""
    user = await session.get(User, user_id)
    if user is None:
        user = User(id=user_id, first_name=first_name, username=username, timezone=default_timezone)
        session.add(user)
        await session.flush()
        return user, True
    if user.first_name != first_name or user.username != username:
        user.first_name, user.username = first_name, username
    return user, False


def tz_of(user: User) -> ZoneInfo:
    return get_tz(user.timezone)


def now_for(user: User) -> dt.datetime:
    """Текущее время в поясе пользователя."""
    return utcnow().astimezone(tz_of(user))


def set_timezone(user: User, name: str) -> ZoneInfo:
    tz = get_tz(name)
    user.timezone = tz.key
    return tz


def set_digest(user: User, value: str) -> None:
    """`value` — время «ЧЧ:ММ» или «off»."""
    if value.strip().lower() in {"off", "выкл", "нет"}:
        user.digest_enabled = False
        return
    user.digest_time = parse_hhmm(value).strftime("%H:%M")
    user.digest_enabled = True
    # Если время сегодняшней сводки уже прошло, она придёт завтра, а не сразу после настройки.
    now = now_for(user)
    if now.strftime("%H:%M") >= user.digest_time:
        user.digest_last_sent = now.date()
    else:
        user.digest_last_sent = None


def set_reminder_lead(user: User, minutes: int) -> None:
    """0 выключает напоминания о событиях календаря."""
    if not 0 <= minutes <= 24 * 60:
        raise ValueError("интервал напоминания должен быть от 0 до 1440 минут")
    if minutes == 0:
        user.event_reminders_enabled = False
    else:
        user.event_reminders_enabled = True
        user.reminder_lead_minutes = minutes
