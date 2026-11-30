"""Итоги недели: что сделано за семь дней и что впереди.

Сводку собирает код, без модели: она приходит вовремя, ничего не стоит и не зависит от
доступности LLM. В ней только разделы, по которым есть данные, и только включённые функции.
"""

from __future__ import annotations

import datetime as dt
import logging

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import food
from app.bot import formatting as fmt
from app.bot.keyboards import weekly_subscribe_keyboard
from app.db.models import (
    Activity,
    HabitLog,
    Note,
    Reminder,
    ShoppingItem,
    TodoItem,
    User,
    UserFact,
)
from app.deps import Deps
from app.errors import AssistantError
from app.google.calendar import CalendarEvent
from app.services import dates, habits, nagging, nutrition
from app.services.activity import MESSAGE_KINDS
from app.services.users import now_for, tz_of
from app.timeutils import MONTHS_GEN, WEEKDAYS, WEEKDAYS_SHORT, day_bounds, fmt_time, utcnow

log = logging.getLogger(__name__)

# Итоги приходят в воскресенье вечером; если бот в это время был выключен — в течение суток.
SEND_WEEKDAY = 6
SEND_TIME = dt.time(20, 0)
CATCH_UP = dt.timedelta(hours=24)
DAYS = 7
TITLES_LIMIT = 5

SCHEDULE_TEXT = "по воскресеньям в 20:00"
OFFER = (
    "📊 Могу по воскресеньям в 20:00 присылать итоги недели: сделанные дела, привычки, встречи "
    "и то, что ждёт на следующей неделе. Присылать?"
)
OFFER_ACCEPTED = (
    f"📊 Буду присылать итоги недели {SCHEDULE_TEXT}. Отключить — в /settings или словами."
)
OFFER_DECLINED = "👌 Не буду. Итоги недели в любой момент покажет команда /summary."
NOTHING = (
    "📊 За последние семь дней подводить пока нечего: нет ни сделанных дел, ни привычек, ни "
    "событий. Запиши что-нибудь — и итоги появятся."
)


def anchor(now: dt.datetime) -> dt.datetime:
    """Последнее воскресенье 20:00, которое уже наступило, — в часовом поясе `now`."""
    back = (now.weekday() - SEND_WEEKDAY) % 7
    moment = dt.datetime.combine(now.date() - dt.timedelta(days=back), SEND_TIME, now.tzinfo)
    return moment if moment <= now else moment - dt.timedelta(days=7)


def is_due(user: User, now: dt.datetime) -> bool:
    """Пора ли заняться итогами недели для этого человека."""
    moment = anchor(now)
    return now - moment < CATCH_UP and user.weekly_last_sent != moment.date()


def _period_label(first: dt.date, last: dt.date) -> str:
    if first.month == last.month:
        return f"{first.day}–{last.day} {MONTHS_GEN[last.month - 1]}"
    return f"{first.day} {MONTHS_GEN[first.month - 1]} – {last.day} {MONTHS_GEN[last.month - 1]}"


def _titles(titles: list[str]) -> list[str]:
    lines = [f"• {fmt.esc(title)}" for title in titles[:TITLES_LIMIT]]
    if len(titles) > TITLES_LIMIT:
        lines.append(f"…и ещё {len(titles) - TITLES_LIMIT}")
    return lines


def _duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} ч {rest} мин"
    return f"{hours} ч" if hours else f"{rest} мин"


async def _todo_section(
    session: AsyncSession, user: User, start: dt.datetime, end: dt.datetime, today: dt.date
) -> str | None:
    items = (await session.scalars(select(TodoItem).where(TodoItem.user_id == user.id))).all()
    done = sorted(
        (t for t in items if t.is_done and t.done_at is not None and start <= t.done_at < end),
        key=lambda t: t.done_at or start,
    )
    open_items = [t for t in items if not t.is_done]
    if not done and not open_items:
        return None
    lines = ["✅ <b>Дела</b>"]
    if done:
        lines += [f"Сделано: {len(done)}", *_titles([t.title for t in done])]
    else:
        lines.append("За неделю ничего не отмечено сделанным.")
    if open_items:
        overdue = sum(1 for t in open_items if t.due_date is not None and t.due_date < today)
        rest = f"Осталось: {len(open_items)}"
        lines.append(f"{rest}, из них просрочено: {overdue}" if overdue else rest)
    return "\n".join(lines)


async def _habit_section(
    session: AsyncSession, user: User, first: dt.date, last: dt.date, today: dt.date
) -> str | None:
    states = await habits.states(session, user.id, today)
    if not states:
        return None
    stmt = select(HabitLog.habit_id, HabitLog.day).where(
        HabitLog.user_id == user.id, HabitLog.day >= first, HabitLog.day <= last
    )
    done: dict[int, int] = {}
    for habit_id, _day in (await session.execute(stmt)).all():
        done[habit_id] = done.get(habit_id, 0) + 1
    tz = tz_of(user)
    lines = ["🔥 <b>Привычки</b>"]
    for state in states:
        # Привычка, заведённая посреди недели, считается с дня, когда её завели.
        since = max(first, state.habit.created_at.astimezone(tz).date())
        tracked = max(1, (last - since).days + 1)
        line = f"• {fmt.esc(state.habit.title)} — {done.get(state.habit.id, 0)} из {tracked}"
        if state.streak > 1:
            line += f" · серия {state.streak} {fmt.plural(state.streak, 'день', 'дня', 'дней')}"
        lines.append(line)
    return "\n".join(lines)


def _calendar_section(events: list[CalendarEvent]) -> str | None:
    timed = [event for event in events if not event.all_day]
    if not timed:
        return None
    work = sum(1 for event in timed if event.calendar == "work")
    family = len(timed) - work
    parts = [f"рабочих {work}" if work else "", f"семейных {family}" if family else ""]
    minutes = sum(int((event.end - event.start).total_seconds() // 60) for event in timed)
    per_day: dict[dt.date, int] = {}
    for event in timed:
        per_day[event.start.date()] = per_day.get(event.start.date(), 0) + 1
    busiest = max(per_day, key=lambda day: (per_day[day], -day.toordinal()))
    lines = [
        "📅 <b>Календарь</b>",
        f"Событий: {len(timed)} — {', '.join(part for part in parts if part)}",
        f"На них ушло {_duration(minutes)}",
    ]
    if per_day[busiest] > 1 and len(per_day) > 1:
        lines.append(f"Самый плотный день — {WEEKDAYS[busiest.weekday()]} ({per_day[busiest]})")
    return "\n".join(lines)


async def _nag_section(
    session: AsyncSession, user: User, start: dt.datetime, end: dt.datetime
) -> str | None:
    """Чем закончились настойчивые напоминания: «Лекарство — 6 из 7, пропущено: ср»."""
    tz = tz_of(user)
    by_text: dict[str, list[tuple[dt.datetime, str]]] = {}
    for row in await nagging.outcomes(session, user.id, start, end):
        by_text.setdefault(row.text, []).append((row.due_at.astimezone(tz), row.outcome))
    if not by_text:
        return None
    lines = ["🔁 <b>Настойчивые напоминания</b>"]
    for text, results in by_text.items():
        done = sum(1 for _, outcome in results if outcome == "done")
        missed = [WEEKDAYS_SHORT[due.weekday()] for due, outcome in results if outcome != "done"]
        if len(results) == 1:
            verdict = "сделано" if done else "пропущено"
        else:
            verdict = f"{done} из {len(results)}"
            if missed:
                verdict += f", пропущено: {', '.join(missed)}"
        lines.append(f"• {fmt.esc(text)} — {verdict}")
    return "\n".join(lines)


async def _count(session: AsyncSession, stmt: object) -> int:
    return int(await session.scalar(stmt) or 0)  # type: ignore[call-overload]


async def _small_sections(
    session: AsyncSession, user: User, start: dt.datetime, end: dt.datetime, on: set[str]
) -> list[str]:
    """Короткие разделы в одну строку: покупки, напоминания, заметки и память."""
    lines = []
    if "shopping" in on:
        bought = await _count(
            session,
            select(func.count())
            .select_from(ShoppingItem)
            .where(
                ShoppingItem.user_id == user.id,
                ShoppingItem.is_done,
                ShoppingItem.done_at >= start,
                ShoppingItem.done_at < end,
            ),
        )
        if bought:
            lines.append(f"🛒 Куплено по списку: {bought}")
    if "alarms" in on:
        fired = await _count(
            session,
            select(func.count())
            .select_from(Reminder)
            .where(
                Reminder.user_id == user.id,
                Reminder.kind == "alarm",
                Reminder.sent_at >= start,
                Reminder.sent_at < end,
            ),
        )
        if fired:
            lines.append(f"⏰ Сработало будильников и напоминаний: {fired}")
    saved = []
    if "notes" in on:
        count = await _count(
            session,
            select(func.count())
            .select_from(Note)
            .where(Note.user_id == user.id, Note.created_at >= start, Note.created_at < end),
        )
        if count:
            saved.append(f"заметок — {count}")
    if "memory" in on:
        count = await _count(
            session,
            select(func.count())
            .select_from(UserFact)
            .where(
                UserFact.user_id == user.id,
                UserFact.created_at >= start,
                UserFact.created_at < end,
            ),
        )
        if count:
            saved.append(f"фактов о тебе — {count}")
    if saved:
        lines.append(f"📝 Сохранил: {', '.join(saved)}")
    return lines


async def _messages_line(
    session: AsyncSession, user: User, first: dt.date, last: dt.date
) -> str | None:
    rows = (
        await session.execute(
            select(Activity.kind, func.sum(Activity.count))
            .where(
                Activity.user_id == user.id,
                Activity.kind.in_(MESSAGE_KINDS),
                Activity.day >= first,
                Activity.day <= last,
            )
            .group_by(Activity.kind)
        )
    ).all()
    by_kind = {kind: int(count) for kind, count in rows}
    total = sum(by_kind.values())
    if not total:
        return None
    extra = [
        f"{label} {by_kind[kind]}"
        for kind, label in (("voice", "голосом"), ("photo", "с фото"), ("file", "с файлами"))
        if by_kind.get(kind)
    ]
    tail = f" ({', '.join(extra)})" if extra else ""
    return f"💬 Сообщений мне за неделю: {total}{tail}"


async def _ahead_section(
    session: AsyncSession,
    user: User,
    today: dt.date,
    upcoming_events: list[CalendarEvent] | None,
    on: set[str],
) -> str | None:
    """Что ждёт в ближайшие семь дней: важные даты, события и дела со сроком."""
    lines = []
    if "dates" in on:
        soon = [e for e in await dates.upcoming(session, user.id, today, DAYS) if e.days_left > 0]
        lines += [fmt.date_line(entry) for entry in soon]
    timed = [event for event in upcoming_events or [] if not event.all_day]
    if timed:
        first = timed[0]
        when = f"{WEEKDAYS_SHORT[first.start.weekday()]} {fmt_time(first.start)}"
        lines.append(
            f"📅 Событий: {len(timed)}, первое — {when} «{fmt.esc(first.title)}» "
            f"({first.calendar_title})"
        )
    if "todo" in on:
        horizon = today + dt.timedelta(days=DAYS)
        due = await _count(
            session,
            select(func.count())
            .select_from(TodoItem)
            .where(
                TodoItem.user_id == user.id,
                TodoItem.is_done.is_(False),
                TodoItem.due_date > today,
                TodoItem.due_date <= horizon,
            ),
        )
        if due:
            lines.append(f"✅ Дел со сроком: {due}")
    return "\n".join(["🔭 <b>Впереди на неделе</b>", *lines]) if lines else None


async def _events(
    deps: Deps, session: AsyncSession, user: User, start: dt.datetime, end: dt.datetime
) -> list[CalendarEvent] | None:
    """События периода; None, если календари недоступны — тогда раздел просто пропускается."""
    if not deps.google.configured or len(user.calendars) < 2:
        return None
    try:
        service = await deps.google.calendar(session, user)
        return await service.get_events(start, end)
    except AssistantError as exc:
        log.info("итоги недели пользователя %s без календаря: %s", user.id, exc)
        return None


async def summary(
    deps: Deps, session: AsyncSession, user: User, last_day: dt.date | None = None
) -> str | None:
    """Итоги семи дней, последний из которых — `last_day` (по умолчанию сегодня).

    Возвращает None, когда подводить нечего.
    """
    tz = tz_of(user)
    today = now_for(user).date()
    last = last_day or today
    first = last - dt.timedelta(days=DAYS - 1)
    start, _ = day_bounds(first, tz)
    _, end = day_bounds(last, tz)
    on = features.active_keys(user, utcnow())

    sections: list[str] = []
    if "todo" in on:
        todo = await _todo_section(session, user, start, end, today)
        if todo:
            sections.append(todo)
    if "habits" in on:
        habit = await _habit_section(session, user, first, last, today)
        if habit:
            sections.append(habit)
    upcoming_events = None
    if "calendar" in on:
        calendar = _calendar_section(await _events(deps, session, user, start, end) or [])
        if calendar:
            sections.append(calendar)
        upcoming_events = await _events(deps, session, user, end, end + dt.timedelta(days=DAYS))
    if "alarms" in on:
        nagged = await _nag_section(session, user, start, end)
        if nagged:
            sections.append(nagged)
    if "calories" in on:
        eaten = food.period_section(await nutrition.period_stats(session, user, first, last))
        if eaten:
            sections.append(eaten)
    small = await _small_sections(session, user, start, end, on)
    if small:
        sections.append("\n".join(small))
    if not sections:
        return None

    ahead = await _ahead_section(session, user, today, upcoming_events, on)
    if ahead:
        sections.append(ahead)
    messages = await _messages_line(session, user, first, last)
    if messages:
        sections.append(messages)
    return "\n\n".join([f"📊 <b>Итоги недели</b> · {_period_label(first, last)}", *sections])


async def summary_view(
    deps: Deps, session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Итоги по команде /summary: за последние семь дней, с предложением получать их самому."""
    text = await summary(deps, session, user)
    keyboard = None if user.weekly_enabled else weekly_subscribe_keyboard()
    return text or NOTHING, keyboard
