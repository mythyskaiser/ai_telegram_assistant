"""Пользователи и их настройки."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.timeutils import WEEKDAYS_SHORT, get_tz, parse_hhmm, utcnow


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
        try:
            await session.flush()
        except IntegrityError:
            # Первые два сообщения нового человека пришли одновременно, и запись о нём уже
            # создал соседний обработчик. Берём её вместо ошибки.
            await session.rollback()
            user = await session.get(User, user_id)
            if user is None:
                raise
            return user, False
        return user, True
    if user.first_name != first_name or user.username != username:
        user.first_name, user.username = first_name, username
    return user, False


async def ids_except(session: AsyncSession, user_id: int) -> list[int]:
    """Все, кто пользовался ботом, кроме указанного человека: получатели оповещения."""
    stmt = select(User.id).where(User.id != user_id).order_by(User.created_at, User.id)
    return list((await session.scalars(stmt)).all())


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


WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_OFF = {"off", "выкл", "нет"}
_DEFAULT = {"default", "по умолчанию", "как обычно"}


def _parse_interval(value: str) -> tuple[str, str]:
    """«23:00-07:00» → («23:00», «07:00»); «off» → пустой интервал."""
    if value.strip().lower() in _OFF:
        return "00:00", "00:00"
    parts = value.replace("–", "-").replace("—", "-").split("-")
    if len(parts) != 2:
        raise ValueError("тихие часы задаются как «ЧЧ:ММ-ЧЧ:ММ», например 23:00-07:00")
    return parse_hhmm(parts[0]).strftime("%H:%M"), parse_hhmm(parts[1]).strftime("%H:%M")


def set_quiet_hours(user: User, value: str, days: Sequence[str] | None = None) -> None:
    """Задаёт тихие часы: «23:00-07:00» или «off».

    Без `days` меняется основной график на все дни. С `days` («sat», «sun» …) — только для
    этих дней, а «default» возвращает их к основному графику.
    """
    reset = value.strip().lower() in _DEFAULT
    if not days:
        if reset:
            raise ValueError("укажи, для каких дней вернуть основной график тихих часов")
        user.quiet_start, user.quiet_end = _parse_interval(value)
        return
    unknown = [day for day in days if day not in WEEKDAY_KEYS]
    if unknown:
        raise ValueError(f"неизвестные дни недели: {', '.join(unknown)}")
    overrides = dict(user.quiet_overrides or {})
    for day in days:
        key = str(WEEKDAY_KEYS.index(day))
        if reset:
            overrides.pop(key, None)
        else:
            overrides[key] = list(_parse_interval(value))
    # Новый словарь вместо правки на месте: так ORM видит, что значение изменилось.
    user.quiet_overrides = overrides or None


def quiet_interval(user: User, weekday: int) -> tuple[str, str]:
    """Тихие часы дня недели (0 — понедельник).

    День — тот, в который тихие часы заканчиваются: интервал «23:00–07:00» для субботы
    начинается вечером в пятницу. Так «в выходные сплю до 10» означает утро субботы и
    воскресенья.
    """
    override = (user.quiet_overrides or {}).get(str(weekday))
    if override:
        return override[0], override[1]
    return user.quiet_start, user.quiet_end


def _quiet_at(user: User, weekday: int, time_text: str) -> bool:
    """Идут ли тихие часы в этот день недели в момент «ЧЧ:ММ»."""
    start, end = quiet_interval(user, weekday)
    if start < end and start <= time_text < end:
        return True
    if start > end and time_text < end:  # утренний хвост интервала, начавшегося накануне
        return True
    next_start, next_end = quiet_interval(user, (weekday + 1) % 7)
    return next_start > next_end and time_text >= next_start  # вечернее начало завтрашнего


def in_quiet_hours(user: User, now: dt.datetime | None = None) -> bool:
    """Идут ли сейчас тихие часы пользователя."""
    moment = now or now_for(user)
    return _quiet_at(user, moment.weekday(), moment.strftime("%H:%M"))


def _days_label(days: Sequence[int]) -> str:
    return ", ".join(WEEKDAYS_SHORT[day] for day in days)


def quiet_hours_text(user: User) -> str:
    """«23:00–07:00; сб, вс — 02:00–10:00» — для экрана настроек и предупреждений."""

    def span(start: str, end: str) -> str:
        return "нет" if start == end else f"{start}–{end}"

    text = span(user.quiet_start, user.quiet_end)
    groups: dict[str, list[int]] = {}
    for key, (start, end) in sorted((user.quiet_overrides or {}).items()):
        groups.setdefault(span(start, end), []).append(int(key))
    for label, days in groups.items():
        text += f"; {_days_label(days)} — {label}"
    return text


def schedule_conflicts(user: User) -> list[str]:
    """Ежедневные сообщения, назначенные на тихие часы.

    Тихие часы останавливают только уведомления о письмах: сообщения по расписанию приходят в
    своё время. Поэтому о совпадении нужно сказать пользователю, а не молча будить его.
    """

    def check(name: str, time_text: str) -> str | None:
        days = [day for day in range(7) if _quiet_at(user, day, time_text)]
        if not days:
            return None
        suffix = "" if len(days) == 7 else f" ({_days_label(days)})"
        return f"{name} в {time_text}{suffix}"

    found = [
        check("утреннее сообщение", user.digest_time) if user.digest_enabled else None,
        check("вечерние итоги", user.evening_time) if user.evening_enabled else None,
    ]
    return [item for item in found if item]


def set_place(user: User, *, city: str, latitude: float, longitude: float) -> None:
    user.city, user.latitude, user.longitude = city[:128], latitude, longitude
