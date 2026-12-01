"""Правила «когда X — сделай Y»: бот сам выполняет действие, когда наступает условие.

Условий четыре: пришло письмо определённого смысла, отмечено сделанным конкретное дело,
закончилось конкретное событие календаря, наступил названный день. Действия — только
безопасные: добавить дело, покупку или заметку, напомнить. Писать другим людям, менять
календарь и тратить деньги правило не может.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Rule
from app.timeutils import utcnow

ACTIVE = "active"
DONE = "done"
CANCELLED = "cancelled"

MAIL = "mail"
TODO = "todo"
EVENT = "event"
DATE = "date"
Trigger = Literal["mail", "todo", "event", "date"]

ONCE = "once"
ALWAYS = "always"
Repeat = Literal["once", "always"]

# Правило работает без присмотра, поэтому их немного и действий в каждом — тоже.
LIMIT = 10
MAX_ACTIONS = 4
MAX_SUMMARY = 500
MAX_CONDITION = 300
MAX_ACTION_TEXT = 300
# Сколько раз правило «каждый раз» может сработать за одну проверку почты.
MAX_FIRINGS_PER_CHECK = 3
# Событие так и не удалось проверить (Google отключён) — через столько правило отменяется.
EVENT_GRACE = dt.timedelta(days=1)


class RuleError(ValueError):
    """Правило нельзя завести; текст ошибки — для человека."""


async def create(
    session: AsyncSession,
    user_id: int,
    *,
    summary: str,
    trigger: Trigger,
    actions: list[dict[str, Any]],
    repeat: Repeat = ONCE,
    condition: str | None = None,
    todo_id: int | None = None,
    calendar: str | None = None,
    event_id: str | None = None,
    event_title: str | None = None,
    event_end: dt.datetime | None = None,
    fire_at: dt.datetime | None = None,
    now: dt.datetime | None = None,
) -> Rule:
    cleaned = " ".join(summary.split())
    if not cleaned:
        raise RuleError("правило не описано")
    if not actions:
        raise RuleError("не указано, что сделать")
    if len(actions) > MAX_ACTIONS:
        raise RuleError(f"в одном правиле не больше {MAX_ACTIONS} действий")
    if len(await list_active(session, user_id)) >= LIMIT:
        raise RuleError(f"правил уже {LIMIT} — сначала удали ненужные")
    rule = Rule(
        user_id=user_id,
        summary=cleaned[:MAX_SUMMARY],
        trigger=trigger,
        # Повторяться может только правило о письмах: дело, событие и день случаются один раз.
        repeat=repeat if trigger == MAIL else ONCE,
        condition=condition,
        todo_id=todo_id,
        calendar=calendar,
        event_id=event_id,
        event_title=event_title,
        event_end=event_end,
        fire_at=fire_at,
        actions=actions,
        status=ACTIVE,
        # Письма, пришедшие до появления правила, его не запускают.
        mail_cursor=(now or utcnow()) if trigger == MAIL else None,
    )
    session.add(rule)
    await session.flush()
    return rule


async def list_active(
    session: AsyncSession, user_id: int | None = None, triggers: tuple[str, ...] = ()
) -> list[Rule]:
    """Действующие правила: одного человека или всех, если `user_id` не задан."""
    stmt = select(Rule).where(Rule.status == ACTIVE).order_by(Rule.id)
    if user_id is not None:
        stmt = stmt.where(Rule.user_id == user_id)
    if triggers:
        stmt = stmt.where(Rule.trigger.in_(triggers))
    return list((await session.scalars(stmt)).all())


async def get_active(session: AsyncSession, user_id: int, rule_id: int) -> Rule | None:
    rule = await session.get(Rule, rule_id)
    if rule is None or rule.user_id != user_id or rule.status != ACTIVE:
        return None
    return rule


def cancel(rule: Rule) -> None:
    rule.status = CANCELLED
    rule.closed_at = utcnow()


def fired(rule: Rule, now: dt.datetime) -> None:
    """Правило сработало: одноразовое на этом закрывается."""
    rule.fired_count = (rule.fired_count or 0) + 1
    rule.last_fired_at = now
    if rule.repeat != ALWAYS:
        rule.status = DONE
        rule.closed_at = now
