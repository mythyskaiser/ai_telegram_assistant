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
    """Время утреннего сообщения «ЧЧ:ММ» или «off»."""
    _set_daily_time(user, value, "digest")


def set_reminder_lead(user: User, minutes: int) -> None:
    """0 выключает напоминания о событиях календаря."""
    if not 0 <= minutes <= 24 * 60:
        raise ValueError("интервал напоминания должен быть от 0 до 1440 минут")
    if minutes == 0:
        user.event_reminders_enabled = False
    else:
        user.event_reminders_enabled = True
        user.reminder_lead_minutes = minutes


def _set_daily_time(user: User, value: str, prefix: str) -> None:
    """Общая логика для утреннего и вечернего сообщений: время «ЧЧ:ММ» или «off»."""
    if value.strip().lower() in {"off", "выкл", "нет"}:
        setattr(user, f"{prefix}_enabled", False)
        return
    time_text = parse_hhmm(value).strftime("%H:%M")
    setattr(user, f"{prefix}_time", time_text)
    setattr(user, f"{prefix}_enabled", True)
    # Если сегодняшнее время уже прошло, сообщение придёт завтра, а не сразу после настройки.
    now = now_for(user)
    passed = now.strftime("%H:%M") >= time_text
    setattr(user, f"{prefix}_last_sent", now.date() if passed else None)


def set_evening(user: User, value: str) -> None:
    """Время вечерних итогов «ЧЧ:ММ» или «off»."""
    _set_daily_time(user, value, "evening")


def set_quiet_hours(user: User, value: str) -> None:
    """Тихие часы в виде «23:00-07:00»; «off» их отключает."""
    if value.strip().lower() in {"off", "выкл", "нет"}:
        user.quiet_start = user.quiet_end = "00:00"
        return
    parts = value.replace("–", "-").replace("—", "-").split("-")
    if len(parts) != 2:
        raise ValueError("тихие часы задаются как «ЧЧ:ММ-ЧЧ:ММ», например 23:00-07:00")
    user.quiet_start = parse_hhmm(parts[0]).strftime("%H:%M")
    user.quiet_end = parse_hhmm(parts[1]).strftime("%H:%M")


def _within(time_text: str, start: str, end: str) -> bool:
    """Попадает ли время «ЧЧ:ММ» в интервал. Интервал может переходить через полночь."""
    if start == end:
        return False
    if start < end:
        return start <= time_text < end
    return time_text >= start or time_text < end


def in_quiet_hours(user: User, now: dt.datetime | None = None) -> bool:
    """Идут ли сейчас тихие часы пользователя."""
    current = (now or now_for(user)).strftime("%H:%M")
    return _within(current, user.quiet_start, user.quiet_end)


def schedule_conflicts(user: User) -> list[str]:
    """Ежедневные сообщения, назначенные на тихие часы.

    Тихие часы останавливают только уведомления о письмах: сообщения по расписанию приходят в
    своё время. Поэтому о совпадении нужно сказать пользователю, а не молча будить его.
    """
    conflicts = []
    if user.digest_enabled and _within(user.digest_time, user.quiet_start, user.quiet_end):
        conflicts.append(f"утреннее сообщение в {user.digest_time}")
    if user.evening_enabled and _within(user.evening_time, user.quiet_start, user.quiet_end):
        conflicts.append(f"вечерние итоги в {user.evening_time}")
    return conflicts


def set_place(user: User, *, city: str, latitude: float, longitude: float) -> None:
    user.city, user.latitude, user.longitude = city[:128], latitude, longitude
