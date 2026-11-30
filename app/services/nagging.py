"""Настойчивые напоминания: расписание сообщений и исходы.

Обычный будильник срабатывает один раз. Настойчивое напоминание не отстаёт, пока человек
его не отметит:

    16:00  через 2 часа: сдать отчёт        — предупреждения заранее (у разовых)
    17:30  через 30 минут
    17:55  через 5 минут
    18:00  пора: сдать отчёт
    18:05  напоминаю, уже сделано?           — и дальше каждые 15 минут
    20:00  отмечаю как пропущенное

У регулярных (каждый день, по будням) предупреждений заранее нет: иначе о лекарстве «в
12:00» приходило бы по три лишних сообщения в день. Все интервалы человек может поменять —
для одного напоминания или для всех будущих.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Reminder, ReminderOutcome, User
from app.services.reminders import next_occurrence
from app.timeutils import UTC

Stage = Literal["pre", "due", "ask", "missed"]
Outcome = Literal["done", "missed", "skipped"]

MAX_WARNINGS = 5
PRE_LIMITS = (1, 24 * 60)
ASK_AFTER_LIMITS = (1, 120)
EVERY_LIMITS = (5, 240)
GIVE_UP_LIMITS = (10, 24 * 60)


class NagError(ValueError):
    """Интервалы заданы неверно; текст ошибки — для человека."""


@dataclass(frozen=True)
class Plan:
    """Интервалы одного настойчивого напоминания, в минутах."""

    pre: tuple[int, ...]  # за сколько предупредить заранее
    ask_after: int  # через сколько после срока спросить в первый раз
    every: int  # как часто переспрашивать
    give_up: int  # сколько после срока переспрашивать, прежде чем отметить пропущенным

    def to_meta(self) -> dict[str, Any]:
        return {
            "pre": list(self.pre),
            "ask_after": self.ask_after,
            "every": self.every,
            "give_up": self.give_up,
        }


ONCE = Plan(pre=(120, 30, 5), ask_after=5, every=15, give_up=120)
REGULAR = Plan(pre=(), ask_after=5, every=15, give_up=120)


def _checked(name: str, value: int, limits: tuple[int, int]) -> int:
    low, high = limits
    if not low <= value <= high:
        raise NagError(f"{name}: от {low} до {high} минут, а не {value}")
    return int(value)


def make_plan(
    base: Plan,
    *,
    pre: Iterable[int] | None = None,
    ask_after: int | None = None,
    every: int | None = None,
    give_up: int | None = None,
) -> Plan:
    """Интервалы на основе `base` с названными человеком правками."""
    warnings = base.pre
    if pre is not None:
        unique = sorted({_checked("предупреждение заранее", m, PRE_LIMITS) for m in pre})
        if len(unique) > MAX_WARNINGS:
            raise NagError(f"предупреждений заранее может быть не больше {MAX_WARNINGS}")
        warnings = tuple(reversed(unique))
    plan = Plan(
        pre=warnings,
        ask_after=(
            base.ask_after
            if ask_after is None
            else _checked("первый вопрос", ask_after, ASK_AFTER_LIMITS)
        ),
        every=base.every if every is None else _checked("повтор", every, EVERY_LIMITS),
        give_up=(
            base.give_up
            if give_up is None
            else _checked("сколько переспрашивать", give_up, GIVE_UP_LIMITS)
        ),
    )
    if plan.ask_after >= plan.give_up:
        raise NagError("переспрашивать нужно дольше, чем ждать первого вопроса")
    return plan


def _from_meta(base: Plan, meta: dict[str, Any] | None) -> Plan:
    stored = meta or {}
    try:
        return make_plan(
            base,
            pre=stored.get("pre"),
            ask_after=stored.get("ask_after"),
            every=stored.get("every"),
            give_up=stored.get("give_up"),
        )
    except (NagError, TypeError):
        return base  # испорченная запись не должна остановить напоминания


def default_plan(user: User, *, repeating: bool) -> Plan:
    """Интервалы по умолчанию для этого человека. У регулярных предупреждений заранее нет."""
    plan = _from_meta(ONCE, user.nag_defaults)
    return Plan((), plan.ask_after, plan.every, plan.give_up) if repeating else plan


def plan_of(reminder: Reminder, user: User) -> Plan:
    return _from_meta(default_plan(user, repeating=reminder.repeat != "none"), reminder.meta)


def timeline(due: dt.datetime, plan: Plan) -> list[tuple[dt.datetime, Stage]]:
    """Все сообщения напоминания со сроком `due` по порядку."""
    minute = dt.timedelta(minutes=1)
    steps: list[tuple[dt.datetime, Stage]] = [(due - m * minute, "pre") for m in plan.pre]
    steps.append((due, "due"))
    offset = plan.ask_after
    while offset < plan.give_up:
        steps.append((due + offset * minute, "ask"))
        offset += plan.every
    steps.append((due + plan.give_up * minute, "missed"))
    return steps


def current_step(
    due: dt.datetime, plan: Plan, now: dt.datetime
) -> tuple[dt.datetime, Stage] | None:
    """Последнее сообщение, время которого уже наступило; None — ещё рано."""
    passed = [step for step in timeline(due, plan) if step[0] <= now]
    return passed[-1] if passed else None


def next_step(due: dt.datetime, plan: Plan, after: dt.datetime) -> tuple[dt.datetime, Stage] | None:
    """Первое сообщение строго после момента `after`; None — напоминание закончилось."""
    for step in timeline(due, plan):
        if step[0] > after:
            return step
    return None


def first_moment(due: dt.datetime, plan: Plan, now: dt.datetime) -> dt.datetime:
    """Когда напомнить в первый раз: ближайшее предупреждение, которое ещё впереди, или срок.

    Напоминание, созданное за 20 минут до срока, начнётся с предупреждения «за 5 минут»:
    предупреждения, время которых уже прошло, не приходят задним числом.
    """
    for moment, stage in timeline(due, plan):
        if stage in ("pre", "due") and moment > now:
            return moment
    return due


async def create(
    session: AsyncSession,
    user: User,
    *,
    due: dt.datetime,
    text: str,
    repeat: str,
    plan: Plan,
    now: dt.datetime,
) -> Reminder:
    due_utc = due.astimezone(UTC)
    reminder = Reminder(
        user_id=user.id,
        kind="alarm",
        text=text.strip() or "Напоминание",
        repeat=repeat,
        persistent=True,
        due_at=due_utc,
        fire_at=first_moment(due_utc, plan, now),
        meta=plan.to_meta(),
    )
    session.add(reminder)
    await session.flush()
    return reminder


def make_persistent(reminder: Reminder, user: User, now: dt.datetime) -> Plan:
    """Превращает обычный будильник, который ещё не сработал, в настойчивое напоминание."""
    plan = default_plan(user, repeating=reminder.repeat != "none")
    reminder.persistent = True
    reminder.due_at = reminder.fire_at
    reminder.meta = {**(reminder.meta or {}), **plan.to_meta()}
    reminder.fire_at = first_moment(reminder.due_at, plan, now)
    return plan


def is_waiting(reminder: Reminder, now: dt.datetime) -> bool:
    """Срок уже наступил, а отметки ещё нет — напоминание ждёт ответа."""
    return bool(
        reminder.persistent
        and reminder.status == "pending"
        and reminder.due_at is not None
        and reminder.due_at <= now
    )


async def waiting(session: AsyncSession, user_id: int, now: dt.datetime) -> list[Reminder]:
    """Настойчивые напоминания человека, которые сейчас ждут отметки."""
    stmt = (
        select(Reminder)
        .where(
            Reminder.user_id == user_id,
            Reminder.persistent.is_(True),
            Reminder.status == "pending",
            Reminder.due_at <= now,
        )
        .order_by(Reminder.due_at)
    )
    return list((await session.scalars(stmt)).all())


def postpone(reminder: Reminder, plan: Plan, now: dt.datetime) -> dt.datetime:
    """«Ещё нет»: следующий вопрос — через обычный интервал, но не позже конца ожидания."""
    assert reminder.due_at is not None
    last = reminder.due_at + dt.timedelta(minutes=plan.give_up)
    reminder.fire_at = min(now + dt.timedelta(minutes=plan.every), last)
    return reminder.fire_at


def close(
    session: AsyncSession,
    reminder: Reminder,
    user: User,
    tz: ZoneInfo,
    now: dt.datetime,
    outcome: Outcome | None,
) -> dt.datetime | None:
    """Закрывает текущий срок напоминания и возвращает следующий, если оно повторяется.

    `outcome` записывается для итогов недели; None — срок прошёл без записи (функция была
    заморожена).
    """
    assert reminder.due_at is not None
    if outcome is not None:
        session.add(
            ReminderOutcome(
                user_id=reminder.user_id,
                reminder_id=reminder.id,
                text=reminder.text,
                due_at=reminder.due_at,
                outcome=outcome,
                closed_at=now,
            )
        )
    reminder.sent_at = now
    meta = dict(reminder.meta or {})
    meta.pop("message_id", None)
    reminder.meta = meta
    following = next_occurrence(reminder.due_at, reminder.repeat, tz, now)
    if following is None:
        reminder.status = "sent"
        return None
    plan = plan_of(reminder, user)
    reminder.due_at = following
    reminder.fire_at = first_moment(following, plan, now)
    return following


async def outcomes(
    session: AsyncSession, user_id: int, start: dt.datetime, end: dt.datetime
) -> Sequence[ReminderOutcome]:
    """Исходы настойчивых напоминаний, срок которых пришёлся на период."""
    stmt = (
        select(ReminderOutcome)
        .where(
            ReminderOutcome.user_id == user_id,
            ReminderOutcome.due_at >= start,
            ReminderOutcome.due_at < end,
        )
        .order_by(ReminderOutcome.due_at)
    )
    return (await session.scalars(stmt)).all()
