"""Наблюдения по данным человека — строка-другая в утреннем и вечернем сообщениях.

Это не отдельные уведомления: бот замечает то, что легко упустить, и говорит об этом там,
где человек и так читает о своём дне. Правила заданы кодом, модель не участвует; за раз
показывается не больше двух наблюдений, от самого важного.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter

from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import formatting as fmt
from app.db.models import ShoppingItem, TodoItem, User
from app.deps import Deps
from app.errors import AssistantError
from app.google.calendar import CalendarEvent
from app.services import habits, lists, nagging, reminders
from app.services.users import now_for, tz_of
from app.timeutils import day_bounds, fmt_time, utcnow

log = logging.getLogger(__name__)

MAX_PER_MESSAGE = 2
# Встречи идут «подряд», если между ними меньше стольких минут.
BACK_TO_BACK_GAP = dt.timedelta(minutes=10)
BACK_TO_BACK_FROM = 3
BUSY_DAY_FROM = 4
# Событие раньше этого часа считается ранним: о нём стоит напомнить будильником.
EARLY_HOUR = 10
STALE_SHOPPING_DAYS = 5
OLD_OVERDUE_DAYS = 7
MISSED_FROM = 2
STREAK_TO_PROTECT = 5


def _block(notes: list[str]) -> str | None:
    if not notes:
        return None
    lines = [f"• {note}" for note in notes[:MAX_PER_MESSAGE]]
    return "\n".join(["💡 <b>Заметил</b>", *lines])


async def _timed_events(
    deps: Deps, session: AsyncSession, user: User, day: dt.date
) -> list[CalendarEvent]:
    """События дня со временем; пусто, если календари недоступны."""
    if not deps.google.configured or len(user.calendars) < 2:
        return []
    start, end = day_bounds(day, tz_of(user))
    try:
        service = await deps.google.calendar(session, user)
        events = await service.get_events(start, end)
    except AssistantError as exc:
        log.info("наблюдения для пользователя %s без календаря: %s", user.id, exc)
        return []
    return [event for event in events if not event.all_day]


def back_to_back(events: list[CalendarEvent]) -> list[CalendarEvent]:
    """Самая длинная цепочка встреч без перерывов."""
    best: list[CalendarEvent] = []
    chain: list[CalendarEvent] = []
    for event in events:
        if chain and event.start - max(e.end for e in chain) <= BACK_TO_BACK_GAP:
            chain.append(event)
        else:
            chain = [event]
        if len(chain) > len(best):
            best = list(chain)
    return best


def overlapping(events: list[CalendarEvent]) -> tuple[CalendarEvent, CalendarEvent] | None:
    """Первая пара событий, которые накладываются друг на друга."""
    for index, first in enumerate(events):
        for second in events[index + 1 :]:
            if second.start < first.end:
                return first, second
    return None


def _meetings(count: int) -> str:
    return f"{count} {fmt.plural(count, 'встреча', 'встречи', 'встреч')}"


def _days(count: int) -> str:
    return f"{count} {fmt.plural(count, 'день', 'дня', 'дней')}"


async def _stale_shopping(session: AsyncSession, user: User, now: dt.datetime) -> str | None:
    items: list[ShoppingItem] = await lists.get_items(session, user.id, "shopping")  # type: ignore[assignment]
    limit = now - dt.timedelta(days=STALE_SHOPPING_DAYS)
    stale = sorted((i for i in items if i.created_at <= limit), key=lambda i: i.created_at)
    if not stale:
        return None
    oldest = stale[0]
    age = _days((now - oldest.created_at).days)
    if len(stale) == 1:
        return f"«{fmt.esc(oldest.title)}» в списке покупок уже {age}."
    count = (
        f"{len(stale)} {fmt.plural(len(stale), 'позиция лежит', 'позиции лежат', 'позиций лежат')}"
    )
    return (
        f"В списке покупок {count} дольше {STALE_SHOPPING_DAYS} дней; дольше всех — "
        f"«{fmt.esc(oldest.title)}» ({age})."
    )


async def _old_overdue(session: AsyncSession, user: User, today: dt.date) -> str | None:
    todos: list[TodoItem] = await lists.get_items(session, user.id, "todo")  # type: ignore[assignment]
    limit = today - dt.timedelta(days=OLD_OVERDUE_DAYS)
    old = sorted(
        (t for t in todos if t.due_date is not None and t.due_date <= limit),
        key=lambda t: t.due_date or today,
    )
    if not old:
        return None
    if len(old) == 1:
        late = _days((today - (old[0].due_date or today)).days)
        return f"Дело «{fmt.esc(old[0].title)}» просрочено на {late} — перенести срок или убрать?"
    count = (
        f"{len(old)} {fmt.plural(len(old), 'дело просрочено', 'дела просрочены', 'дел просрочены')}"
    )
    return f"{count} больше недели — может, перенести сроки или убрать лишнее?"


async def _missed_reminders(session: AsyncSession, user: User, now: dt.datetime) -> str | None:
    rows = await nagging.outcomes(session, user.id, now - dt.timedelta(days=7), now)
    missed = Counter(row.text for row in rows if row.outcome != "done")
    if not missed:
        return None
    text, count = missed.most_common(1)[0]
    if count < MISSED_FROM:
        return None
    times = f"{count} {fmt.plural(count, 'раз', 'раза', 'раз')}"
    return f"Напоминание «{fmt.esc(text)}» за неделю пропущено {times}."


async def for_morning(deps: Deps, session: AsyncSession, user: User) -> str | None:
    """Что стоит заметить о сегодняшнем дне."""
    on = features.active_keys(user, utcnow())
    now = utcnow()
    today = now_for(user).date()
    notes: list[str] = []
    if "calendar" in on:
        chain = back_to_back(await _timed_events(deps, session, user, today))
        if len(chain) >= BACK_TO_BACK_FROM:
            end = max(event.end for event in chain)
            notes.append(
                f"Сегодня {_meetings(len(chain))} подряд, с {fmt_time(chain[0].start)} до "
                f"{fmt_time(end)} — без перерывов."
            )
    if "alarms" in on:
        missed = await _missed_reminders(session, user, now)
        if missed:
            notes.append(missed)
    if "todo" in on:
        overdue = await _old_overdue(session, user, today)
        if overdue:
            notes.append(overdue)
    if "shopping" in on:
        stale = await _stale_shopping(session, user, now)
        if stale:
            notes.append(stale)
    return _block(notes)


async def for_evening(deps: Deps, session: AsyncSession, user: User) -> str | None:
    """Что стоит заметить о завтрашнем дне, пока ещё можно что-то поменять."""
    on = features.active_keys(user, utcnow())
    tz = tz_of(user)
    today = now_for(user).date()
    tomorrow = today + dt.timedelta(days=1)
    notes: list[str] = []
    events = await _timed_events(deps, session, user, tomorrow) if "calendar" in on else []
    clash = overlapping(events)
    if clash:
        first, second = clash
        notes.append(
            f"Завтра пересекаются «{fmt.esc(first.title)}» ({fmt_time(first.start)}) и "
            f"«{fmt.esc(second.title)}» ({fmt_time(second.start)})."
        )
    if events and events[0].start.hour < EARLY_HOUR and "alarms" in on:
        first_event = events[0]
        alarms = await reminders.list_alarms(session, user.id)
        has_alarm = any(
            reminders.when(alarm).astimezone(tz).date() == tomorrow
            and reminders.when(alarm) <= first_event.start
            for alarm in alarms
        )
        if not has_alarm:
            notes.append(
                f"Завтра в {fmt_time(first_event.start)} «{fmt.esc(first_event.title)}», а "
                "будильника на утро нет."
            )
    if "habits" in on:
        at_risk = [
            state
            for state in await habits.states(session, user.id, today)
            if not state.done_today and state.streak >= STREAK_TO_PROTECT
        ]
        if at_risk:
            best = max(at_risk, key=lambda state: state.streak)
            notes.append(
                f"Привычка «{fmt.esc(best.habit.title)}»: серия {_days(best.streak)}, а сегодня "
                "она ещё не отмечена."
            )
    if len(events) >= BUSY_DAY_FROM:
        count = f"{len(events)} {fmt.plural(len(events), 'событие', 'события', 'событий')}"
        notes.append(f"Завтра {count}, первое — в {fmt_time(events[0].start)}.")
    return _block(notes)
