"""Работа с датами и часовыми поясами.

В БД и во внешних API время хранится в UTC, пользователю показывается в его поясе.
"""

from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = dt.UTC

WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
WEEKDAYS_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
MONTHS_GEN = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)  # fmt: skip

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def get_tz(name: str) -> ZoneInfo:
    """Возвращает пояс по имени IANA; `ValueError`, если такого нет."""
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"неизвестный часовой пояс: {name!r}") from exc


def localize(value: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    """Наивное время считается местным, время со смещением переводится в пояс пользователя."""
    if value.tzinfo is None:
        return value.replace(tzinfo=tz)
    return value.astimezone(tz)


def day_bounds(day: dt.date, tz: ZoneInfo) -> tuple[dt.datetime, dt.datetime]:
    """Начало этого дня и начало следующего в поясе пользователя."""
    start = dt.datetime.combine(day, dt.time.min, tz)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min, tz)
    return start, end


def parse_hhmm(text: str) -> dt.time:
    match = _HHMM_RE.match(text.strip())
    if not match:
        raise ValueError(f"время должно быть в формате ЧЧ:ММ, получено {text!r}")
    return dt.time(int(match.group(1)), int(match.group(2)))


def tz_offset(tz: ZoneInfo, at: dt.datetime | None = None) -> str:
    """Смещение пояса в виде «UTC+09:00»."""
    offset = (at or utcnow()).astimezone(tz).utcoffset() or dt.timedelta()
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def fmt_time(value: dt.datetime) -> str:
    return value.strftime("%H:%M")


def fmt_date(day: dt.date, *, with_weekday: bool = True) -> str:
    """«пятница, 27 ноября»."""
    text = f"{day.day} {MONTHS_GEN[day.month - 1]}"
    return f"{WEEKDAYS[day.weekday()]}, {text}" if with_weekday else text


def fmt_day_relative(day: dt.date, today: dt.date) -> str:
    """«сегодня», «завтра», «вчера» или «пт, 27 ноября»."""
    delta = (day - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    if delta == -1:
        return "вчера"
    return f"{WEEKDAYS_SHORT[day.weekday()]}, {day.day} {MONTHS_GEN[day.month - 1]}"


def fmt_datetime_relative(value: dt.datetime, now: dt.datetime) -> str:
    """«завтра в 15:00». Оба аргумента должны быть в одном поясе."""
    return f"{fmt_day_relative(value.date(), now.date())} в {fmt_time(value)}"
