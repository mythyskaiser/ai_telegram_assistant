"""Google Calendar: два календаря пользователя — рабочий и семейный."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.errors import AssistantError, GoogleApiError
from app.google.client import GoogleClient

API = "https://www.googleapis.com/calendar/v3"

CALENDAR_TITLES: dict[str, str] = {"work": "рабочий", "family": "семейный"}
CALENDAR_EMOJI: dict[str, str] = {"work": "💼", "family": "🏠"}

MAX_PAGES = 4


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    calendar: str  # «work» или «family»
    title: str
    start: dt.datetime  # в поясе пользователя; у событий на весь день — местная полночь
    end: dt.datetime
    all_day: bool = False
    location: str | None = None
    description: str | None = None
    link: str | None = None
    # У отдельного повтора регулярного события — идентификатор всей серии.
    series_id: str | None = None

    @property
    def calendar_title(self) -> str:
        return CALENDAR_TITLES.get(self.calendar, self.calendar)

    @property
    def last_day(self) -> dt.date:
        """Последний день события на весь день (в API конец задан не включительно)."""
        return (self.end - dt.timedelta(days=1)).date() if self.all_day else self.end.date()


def sort_events(events: Iterable[CalendarEvent]) -> list[CalendarEvent]:
    """По времени начала; события на весь день идут первыми в своём дне."""
    return sorted(events, key=lambda e: (e.start, not e.all_day, e.end, e.title))


def parse_event(raw: dict[str, Any], calendar: str, tz: ZoneInfo) -> CalendarEvent:
    start_raw, end_raw = raw.get("start", {}), raw.get("end", {})
    if "dateTime" in start_raw:
        start = dt.datetime.fromisoformat(start_raw["dateTime"]).astimezone(tz)
        end = dt.datetime.fromisoformat(end_raw["dateTime"]).astimezone(tz)
        all_day = False
    else:
        start = dt.datetime.combine(dt.date.fromisoformat(start_raw["date"]), dt.time.min, tz)
        end = dt.datetime.combine(dt.date.fromisoformat(end_raw["date"]), dt.time.min, tz)
        all_day = True
    return CalendarEvent(
        id=raw["id"],
        calendar=calendar,
        title=raw.get("summary") or "(без названия)",
        start=start,
        end=end,
        all_day=all_day,
        location=raw.get("location"),
        description=raw.get("description"),
        link=raw.get("htmlLink"),
        series_id=raw.get("recurringEventId"),
    )


def _time_fields(
    start: dt.datetime, end: dt.datetime, all_day: bool, tz: ZoneInfo
) -> dict[str, Any]:
    if all_day:
        last = max(end.date(), start.date())
        return {
            "start": {"date": start.date().isoformat()},
            # Конец события на весь день в API не включается в интервал.
            "end": {"date": (last + dt.timedelta(days=1)).isoformat()},
        }
    return {
        "start": {"dateTime": start.isoformat(), "timeZone": tz.key},
        "end": {"dateTime": end.isoformat(), "timeZone": tz.key},
    }


_RRULE: dict[str, str] = {
    "daily": "FREQ=DAILY",
    "weekdays": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
    "weekly": "FREQ=WEEKLY",
    "monthly": "FREQ=MONTHLY",
    "yearly": "FREQ=YEARLY",
}


def build_recurrence(
    repeat: str, until: dt.date | None, *, all_day: bool, tz: ZoneInfo
) -> list[str] | None:
    """Правило повторения в формате iCalendar; None, если событие разовое."""
    rule = _RRULE.get(repeat)
    if rule is None:
        return None
    if until is not None:
        if all_day:
            rule += f";UNTIL={until.strftime('%Y%m%d')}"
        else:
            # Для событий со временем граница задаётся моментом в UTC: конец названного дня.
            last_moment = dt.datetime.combine(until, dt.time(23, 59, 59), tz).astimezone(dt.UTC)
            rule += f";UNTIL={last_moment.strftime('%Y%m%dT%H%M%SZ')}"
    return [f"RRULE:{rule}"]


class CalendarService:
    """Операции над календарями одного пользователя.

    `calendars` — ключ («work», «family») → идентификатор календаря в Google.
    """

    def __init__(self, client: GoogleClient, calendars: dict[str, str], tz: ZoneInfo) -> None:
        self._client = client
        self._calendars = calendars
        self._tz = tz

    def _calendar_url(self, key: str) -> str:
        try:
            calendar_id = self._calendars[key]
        except KeyError:
            raise AssistantError(f"Календарь «{key}» не настроен.") from None
        return f"{API}/calendars/{quote(calendar_id, safe='')}"

    def _event_url(self, key: str, event_id: str) -> str:
        return f"{self._calendar_url(key)}/events/{quote(event_id, safe='')}"

    # --- список календарей аккаунта ---

    async def list_calendars(self) -> list[dict[str, Any]]:
        """Календари аккаунта, в которые можно писать."""
        data = await self._client.get(
            f"{API}/users/me/calendarList", params={"minAccessRole": "writer", "maxResults": 250}
        )
        items = [
            {
                "id": item["id"],
                "name": item.get("summaryOverride") or item.get("summary") or item["id"],
                "primary": bool(item.get("primary")),
            }
            for item in data.get("items", [])
            if not item.get("deleted")
        ]
        return sorted(items, key=lambda c: (not c["primary"], c["name"].casefold()))

    async def create_calendar(self, name: str) -> dict[str, Any]:
        data = await self._client.post(
            f"{API}/calendars", json={"summary": name, "timeZone": self._tz.key}
        )
        return {"id": data["id"], "name": data.get("summary", name), "primary": False}

    # --- события ---

    async def get_events(
        self,
        time_min: dt.datetime,
        time_max: dt.datetime,
        calendars: Iterable[str] | None = None,
    ) -> list[CalendarEvent]:
        """События из выбранных календарей одним списком, отсортированным по времени."""
        keys = list(dict.fromkeys(calendars)) if calendars else list(self._calendars)
        chunks = await asyncio.gather(*(self._fetch(key, time_min, time_max) for key in keys))
        return sort_events(event for chunk in chunks for event in chunk)

    async def _fetch(
        self, key: str, time_min: dt.datetime, time_max: dt.datetime
    ) -> list[CalendarEvent]:
        params: dict[str, Any] = {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
            "singleEvents": "true",  # повторяющиеся события разворачиваются в отдельные
            "orderBy": "startTime",
            "maxResults": 250,
            "timeZone": self._tz.key,
        }
        events: list[CalendarEvent] = []
        for _ in range(MAX_PAGES):
            data = await self._client.get(f"{self._calendar_url(key)}/events", params=params)
            events.extend(
                parse_event(raw, key, self._tz)
                for raw in data.get("items", [])
                if raw.get("status") != "cancelled"
            )
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return events

    async def get_event(self, key: str, event_id: str) -> CalendarEvent | None:
        """Событие по идентификатору или None, если оно удалено либо не существует."""
        try:
            raw = await self._client.get(self._event_url(key, event_id))
        except GoogleApiError as exc:
            if exc.status in (404, 410):
                return None
            raise
        if raw.get("status") == "cancelled":
            return None
        return parse_event(raw, key, self._tz)

    async def create_event(
        self,
        key: str,
        *,
        title: str,
        start: dt.datetime,
        end: dt.datetime,
        all_day: bool = False,
        location: str | None = None,
        description: str | None = None,
        repeat: str = "none",
        repeat_until: dt.date | None = None,
    ) -> CalendarEvent:
        body: dict[str, Any] = {"summary": title, **_time_fields(start, end, all_day, self._tz)}
        if location:
            body["location"] = location
        if description:
            body["description"] = description
        recurrence = build_recurrence(repeat, repeat_until, all_day=all_day, tz=self._tz)
        if recurrence:
            body["recurrence"] = recurrence
        raw = await self._client.post(f"{self._calendar_url(key)}/events", json=body)
        return parse_event(raw, key, self._tz)

    async def update_event(
        self,
        key: str,
        event_id: str,
        *,
        title: str | None = None,
        start: dt.datetime | None = None,
        end: dt.datetime | None = None,
        all_day: bool = False,
        location: str | None = None,
        description: str | None = None,
    ) -> CalendarEvent:
        """Меняет только переданные поля. Время задаётся парой `start` и `end`."""
        body: dict[str, Any] = {}
        if title is not None:
            body["summary"] = title
        if location is not None:
            body["location"] = location
        if description is not None:
            body["description"] = description
        if start is not None and end is not None:
            body.update(_time_fields(start, end, all_day, self._tz))
        raw = await self._client.patch(self._event_url(key, event_id), json=body)
        return parse_event(raw, key, self._tz)

    async def move_event(self, key: str, event_id: str, destination: str) -> CalendarEvent:
        """Переносит событие в другой календарь."""
        destination_id = self._calendars.get(destination)
        if destination_id is None:
            raise AssistantError(f"Календарь «{destination}» не настроен.")
        raw = await self._client.post(
            f"{self._event_url(key, event_id)}/move", params={"destination": destination_id}
        )
        return parse_event(raw, destination, self._tz)

    async def delete_event(self, key: str, event_id: str) -> None:
        try:
            await self._client.delete(self._event_url(key, event_id))
        except GoogleApiError as exc:
            if exc.status not in (404, 410):  # уже удалено — цель достигнута
                raise


def overlapping(
    events: Iterable[CalendarEvent],
    start: dt.datetime,
    end: dt.datetime,
    *,
    exclude_ids: Iterable[str] = (),
) -> list[CalendarEvent]:
    """События со временем, которые пересекаются с интервалом. События на весь день не в счёт."""
    skip = set(exclude_ids)
    return [
        e
        for e in events
        if not e.all_day
        and e.start < end
        and e.end > start
        and e.id not in skip
        and (e.series_id is None or e.series_id not in skip)
    ]


def free_slots(
    events: Iterable[CalendarEvent],
    window_start: dt.datetime,
    window_end: dt.datetime,
    min_duration: dt.timedelta,
) -> list[tuple[dt.datetime, dt.datetime]]:
    """Свободные промежутки внутри окна. События на весь день время не занимают."""
    busy = sorted(
        (max(e.start, window_start), min(e.end, window_end))
        for e in events
        if not e.all_day and e.end > window_start and e.start < window_end
    )
    slots: list[tuple[dt.datetime, dt.datetime]] = []
    cursor = window_start
    for start, end in busy:
        if start - cursor >= min_duration:
            slots.append((cursor, start))
        cursor = max(cursor, end)
    if window_end - cursor >= min_duration:
        slots.append((cursor, window_end))
    return slots
