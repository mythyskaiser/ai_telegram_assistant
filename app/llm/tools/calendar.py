"""Инструменты календарей: чтение, создание, перенос, отмена, поиск свободного времени."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app.errors import AssistantError
from app.google.calendar import CalendarEvent, CalendarService, free_slots, overlapping
from app.llm.tools.base import CalendarKey, registry
from app.llm.tools.registry import Confirmation, ToolArgs, ToolContext, plain_if
from app.services import actions
from app.timeutils import day_bounds, fmt_datetime_relative, fmt_time, localize, parse_hhmm

EventRepeat = Literal["none", "daily", "weekdays", "weekly", "monthly", "yearly"]

MAX_RANGE_DAYS = 92
DESCRIPTION_LIMIT = 200


def event_to_dict(event: CalendarEvent) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": event.id,
        "calendar": event.calendar,
        "calendar_title": event.calendar_title,
        "title": event.title,
    }
    if event.all_day:
        data["all_day"] = True
        data["date"] = event.start.date().isoformat()
        if event.last_day != event.start.date():
            data["last_date"] = event.last_day.isoformat()
    else:
        data["start"] = event.start.isoformat(timespec="minutes")
        data["end"] = event.end.isoformat(timespec="minutes")
    if event.location:
        data["location"] = event.location
    if event.description:
        data["description"] = event.description[:DESCRIPTION_LIMIT]
    if event.series_id:
        # Это один повтор регулярного события. По series_id меняется или отменяется вся серия.
        data["repeats"] = True
        data["series_id"] = event.series_id
    return data


async def find_conflicts(
    service: CalendarService,
    start: dt.datetime,
    end: dt.datetime,
    *,
    exclude_ids: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """События обоих календарей, с которыми пересекается интервал."""
    events = await service.get_events(start, end)
    return [event_to_dict(e) for e in overlapping(events, start, end, exclude_ids=exclude_ids)]


def with_conflicts(result: dict[str, Any], conflicts: list[dict[str, Any]]) -> dict[str, Any]:
    if conflicts:
        result["conflicts"] = conflicts
        result["warning"] = (
            "время пересекается с другими событиями — обязательно скажи об этом пользователю"
        )
    return result


def describe_event(event: CalendarEvent, now: dt.datetime) -> str:
    """«Встреча с врачом» — завтра в 15:00, семейный календарь."""
    when = (
        f"{event.start.date().strftime('%d.%m')}, весь день"
        if event.all_day
        else fmt_datetime_relative(event.start, now)
    )
    return f"«{event.title}» — {when}, {event.calendar_title} календарь"


class GetEventsArgs(ToolArgs):
    date_from: dt.date = Field(description="Первый день периода, ГГГГ-ММ-ДД.")
    date_to: dt.date | None = Field(
        default=None,
        description="Последний день периода включительно. По умолчанию равен date_from.",
    )
    calendars: list[CalendarKey] | None = Field(
        default=None,
        description="Какие календари читать. По умолчанию оба: work и family.",
    )


@registry.tool(
    "get_calendar_events",
    """Возвращает события календарей пользователя за период. События из рабочего (work) и
    семейного (family) календарей уже объединены и отсортированы по времени, у каждого указан
    календарь. Используй для вопросов о планах на сегодня, завтра, неделю и для поиска
    события перед переносом или отменой.""",
)
async def get_calendar_events(ctx: ToolContext, args: GetEventsArgs) -> dict[str, Any]:
    date_to = args.date_to or args.date_from
    if date_to < args.date_from:
        raise AssistantError("date_to раньше date_from")
    if (date_to - args.date_from).days > MAX_RANGE_DAYS:
        raise AssistantError(f"слишком большой период, максимум {MAX_RANGE_DAYS} дня")
    start, _ = day_bounds(args.date_from, ctx.tz)
    _, end = day_bounds(date_to, ctx.tz)
    service = await ctx.google.calendar(ctx.session, ctx.user)
    events = await service.get_events(start, end, args.calendars)
    return {
        "date_from": args.date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "timezone": ctx.tz.key,
        "count": len(events),
        "events": [event_to_dict(e) for e in events],
    }


class CreateEventArgs(ToolArgs):
    calendar: CalendarKey = Field(description="В какой календарь записать: work или family.")
    title: str = Field(min_length=1, max_length=300, description="Название события.")
    start: dt.datetime = Field(
        description="Начало в местном времени пользователя, например 2026-11-28T15:00. "
        "Для события на весь день — любое время этого дня."
    )
    end: dt.datetime | None = Field(
        default=None, description="Конец события. Если не задан, берётся duration_minutes."
    )
    duration_minutes: int = Field(
        default=60, ge=5, le=24 * 60, description="Длительность, если не задан end."
    )
    all_day: bool = Field(default=False, description="Событие на весь день, без времени.")
    location: str | None = Field(default=None, max_length=300, description="Место.")
    description: str | None = Field(default=None, max_length=2000, description="Описание.")
    repeat: EventRepeat = Field(
        default="none",
        description="Повторение: none — разовое, daily — каждый день, weekdays — по будням, "
        "weekly — каждую неделю в этот день недели, monthly — каждый месяц, yearly — каждый год.",
    )
    repeat_until: dt.date | None = Field(
        default=None, description="Последний день повторений, если пользователь его назвал."
    )


@registry.tool(
    "create_calendar_event",
    """Создаёт событие в рабочем или семейном календаре, разовое или повторяющееся. Примеры:
    «Запиши встречу с врачом на завтра в 15:00 в семейный», «каждый вторник в 10:00 планёрка».
    В ответе может прийти conflicts — события, с которыми новое пересекается по времени.""",
    plain=plain_if({"status", "event", "repeat"}, status="created"),
)
async def create_calendar_event(ctx: ToolContext, args: CreateEventArgs) -> dict[str, Any]:
    start = localize(args.start, ctx.tz)
    end = (
        localize(args.end, ctx.tz)
        if args.end
        else start + dt.timedelta(minutes=args.duration_minutes)
    )
    if not args.all_day and end <= start:
        raise AssistantError("конец события должен быть позже начала")
    service = await ctx.google.calendar(ctx.session, ctx.user)
    # Пересечения ищутся до создания, чтобы новое событие не попало в их список.
    conflicts = [] if args.all_day else await find_conflicts(service, start, end)
    event = await service.create_event(
        args.calendar,
        title=args.title.strip(),
        start=start,
        end=end,
        all_day=args.all_day,
        location=args.location,
        description=args.description,
        repeat=args.repeat,
        repeat_until=args.repeat_until,
    )
    result: dict[str, Any] = {"status": "created", "event": event_to_dict(event)}
    if args.repeat != "none":
        result["repeat"] = args.repeat
    if not args.all_day and start < ctx.now:
        result["warning"] = "событие создано в прошлом — проверь дату"
    return with_conflicts(result, conflicts)


class UpdateEventArgs(ToolArgs):
    calendar: CalendarKey = Field(description="Календарь, в котором событие находится сейчас.")
    event_id: str = Field(description="id события из get_calendar_events.")
    title: str | None = Field(default=None, max_length=300, description="Новое название.")
    start: dt.datetime | None = Field(
        default=None,
        description="Новое начало в местном времени. Если end не задан, длительность сохраняется.",
    )
    end: dt.datetime | None = Field(default=None, description="Новый конец.")
    duration_minutes: int | None = Field(
        default=None, ge=5, le=24 * 60, description="Новая длительность в минутах."
    )
    location: str | None = Field(default=None, max_length=300, description="Новое место.")
    description: str | None = Field(default=None, max_length=2000, description="Новое описание.")
    move_to_calendar: CalendarKey | None = Field(
        default=None, description="Перенести событие в другой календарь."
    )


@registry.tool(
    "update_calendar_event",
    """Изменяет существующее событие: переносит на другое время, меняет название, место,
    длительность или переносит в другой календарь. Передавай только то, что меняется.
    Сначала найди событие через get_calendar_events и возьми его id.""",
    plain=plain_if({"status", "event"}, status="updated"),
)
async def update_calendar_event(ctx: ToolContext, args: UpdateEventArgs) -> dict[str, Any]:
    service = await ctx.google.calendar(ctx.session, ctx.user)
    current = await service.get_event(args.calendar, args.event_id)
    if current is None:
        raise AssistantError("событие не найдено — проверь id и календарь")

    start = end = None
    if args.start or args.end or args.duration_minutes:
        start = localize(args.start, ctx.tz) if args.start else current.start
        if args.end:
            end = localize(args.end, ctx.tz)
        elif args.duration_minutes:
            end = start + dt.timedelta(minutes=args.duration_minutes)
        else:
            end = start + (current.end - current.start)
        if current.all_day:
            # Событие на весь день: переносим на другую дату, сохраняя число дней.
            end = start + (current.end - current.start) - dt.timedelta(days=1)
        elif end <= start:
            raise AssistantError("конец события должен быть позже начала")

    changes = (args.title, start, args.location, args.description)
    event = current
    if any(value is not None for value in changes):
        event = await service.update_event(
            args.calendar,
            args.event_id,
            title=args.title.strip() if args.title else None,
            start=start,
            end=end,
            all_day=current.all_day,
            location=args.location,
            description=args.description,
        )
    if args.move_to_calendar and args.move_to_calendar != args.calendar:
        event = await service.move_event(args.calendar, args.event_id, args.move_to_calendar)
    elif event is current:
        raise AssistantError("не указано, что изменить")
    result: dict[str, Any] = {"status": "updated", "event": event_to_dict(event)}
    if start is not None and end is not None and not current.all_day:
        own = tuple(i for i in (args.event_id, current.series_id) if i)
        return with_conflicts(result, await find_conflicts(service, start, end, exclude_ids=own))
    return result


class DeleteEventArgs(ToolArgs):
    calendar: CalendarKey = Field(description="Календарь, в котором находится событие.")
    event_id: str = Field(description="id события из get_calendar_events.")


@registry.tool(
    "delete_calendar_event",
    """Запрашивает отмену (удаление) события. Событие удаляется НЕ сразу: пользователь получает
    кнопки подтверждения и решает сам. После вызова коротко скажи, что ждёшь подтверждения, и не
    утверждай, что событие уже удалено. Сначала найди событие через get_calendar_events.""",
)
async def delete_calendar_event(ctx: ToolContext, args: DeleteEventArgs) -> dict[str, Any]:
    service = await ctx.google.calendar(ctx.session, ctx.user)
    event = await service.get_event(args.calendar, args.event_id)
    if event is None:
        raise AssistantError("событие не найдено — возможно, оно уже удалено")
    summary = describe_event(event, ctx.now)
    action = await actions.create(
        ctx.session,
        ctx.user.id,
        "delete_event",
        {"calendar": event.calendar, "event_id": event.id, "summary": summary},
    )
    ctx.confirmations.append(Confirmation(action.id, f"Отменить событие {summary}?"))
    return {
        "status": "awaiting_user_confirmation",
        "event": event_to_dict(event),
        "note": "Пользователю показаны кнопки «Да, отменить» и «Нет». Событие пока не удалено.",
    }


class FreeSlotsArgs(ToolArgs):
    date: dt.date = Field(description="День, в котором искать свободное время.")
    min_duration_minutes: int = Field(default=30, ge=5, le=12 * 60)
    day_start: str = Field(default="09:00", description="Начало рассматриваемого окна, ЧЧ:ММ.")
    day_end: str = Field(default="21:00", description="Конец рассматриваемого окна, ЧЧ:ММ.")


@registry.tool(
    "find_free_slots",
    """Находит свободные промежутки в заданный день с учётом обоих календарей. Используй для
    вопросов «когда я свободен?» и для подбора времени новой встречи.""",
)
async def find_free_slots(ctx: ToolContext, args: FreeSlotsArgs) -> dict[str, Any]:
    try:
        window_start = dt.datetime.combine(args.date, parse_hhmm(args.day_start), ctx.tz)
        window_end = dt.datetime.combine(args.date, parse_hhmm(args.day_end), ctx.tz)
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    if window_end <= window_start:
        raise AssistantError("day_end должен быть позже day_start")
    # В сегодняшнем дне прошедшее время свободным не считается.
    window_start = max(window_start, ctx.now.replace(second=0, microsecond=0))
    if window_start >= window_end:
        return {"date": args.date.isoformat(), "free_slots": [], "note": "окно уже прошло"}
    service = await ctx.google.calendar(ctx.session, ctx.user)
    events = await service.get_events(window_start, window_end)
    slots = free_slots(
        events, window_start, window_end, dt.timedelta(minutes=args.min_duration_minutes)
    )
    return {
        "date": args.date.isoformat(),
        "free_slots": [
            {
                "start": fmt_time(start),
                "end": fmt_time(end),
                "minutes": int((end - start).total_seconds() // 60),
            }
            for start, end in slots
        ],
        "busy": [event_to_dict(e) for e in events if not e.all_day],
    }
