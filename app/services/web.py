"""Подписки на сводки из интернета и учёт платных поисков."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WebSearchLog, WebSubscription
from app.services.lists import normalize
from app.timeutils import parse_hhmm, utcnow

SubscriptionRepeat = Literal["daily", "weekdays", "weekly"]

REPEAT_LABELS: dict[str, str] = {
    "daily": "каждый день",
    "weekdays": "по будням",
    "weekly": "раз в неделю",
}
MAX_QUERY_LENGTH = 300


class SubscriptionLimit(Exception):
    """У пользователя уже максимальное число подписок."""


async def list_subscriptions(session: AsyncSession, user_id: int) -> list[WebSubscription]:
    stmt = (
        select(WebSubscription)
        .where(WebSubscription.user_id == user_id)
        .order_by(WebSubscription.time, WebSubscription.id)
    )
    return list((await session.scalars(stmt)).all())


async def subscribe(
    session: AsyncSession,
    user_id: int,
    *,
    query: str,
    time: str,
    repeat: SubscriptionRepeat,
    today: dt.date,
    now_time: str,
    limit: int,
) -> tuple[WebSubscription, bool]:
    """Заводит подписку или, если такой запрос уже есть, меняет ей время и повтор.

    `today` и `now_time` — местные дата и время пользователя. Возвращает подписку и признак
    того, что она новая.
    """
    query = " ".join(query.split())[:MAX_QUERY_LENGTH]
    time_text = parse_hhmm(time).strftime("%H:%M")
    existing = await list_subscriptions(session, user_id)
    current = next((s for s in existing if normalize(s.query) == normalize(query)), None)
    created = current is None
    if current is None:
        if len(existing) >= limit:
            raise SubscriptionLimit
        current = WebSubscription(user_id=user_id, query=query)
        session.add(current)
    current.time = time_text
    current.repeat = repeat
    current.weekday = today.weekday() if repeat == "weekly" else None
    # Если время сегодня уже прошло, первая сводка придёт в следующий подходящий день.
    current.last_sent = today if now_time >= time_text else None
    await session.flush()
    return current, created


async def unsubscribe(
    session: AsyncSession, user_id: int, subscription_id: int
) -> WebSubscription | None:
    item = await session.get(WebSubscription, subscription_id)
    if item is None or item.user_id != user_id:
        return None
    await session.delete(item)
    await session.flush()
    return item


def is_day_for(subscription: WebSubscription, day: dt.date) -> bool:
    """Подходит ли этот день под правило повтора подписки."""
    if subscription.repeat == "weekdays":
        return day.weekday() < 5
    if subscription.repeat == "weekly":
        return day.weekday() == subscription.weekday
    return True


async def log_search(
    session: AsyncSession, user_id: int, query: str, source: str, cost: float | None
) -> None:
    session.add(WebSearchLog(user_id=user_id, query=query[:500], source=source, cost=cost))
    await session.flush()


# Откуда пришёл поиск: по кнопке под ответом или его сразу запустил ассистент. В суточный
# предел идут оба; сводки по подписке считаются отдельно.
SOURCE_BUTTON = "button"
SOURCE_AUTO = "auto"
ASKED_SOURCES = (SOURCE_BUTTON, SOURCE_AUTO)


async def searches_last_day(session: AsyncSession, user_id: int) -> int:
    """Сколько поисков человек получил за последние сутки — по кнопке и без неё."""
    since = utcnow() - dt.timedelta(days=1)
    count = await session.scalar(
        select(func.count())
        .select_from(WebSearchLog)
        .where(
            WebSearchLog.user_id == user_id,
            WebSearchLog.source.in_(ASKED_SOURCES),
            WebSearchLog.created_at >= since,
        )
    )
    return count or 0


async def spending(
    session: AsyncSession, since: dt.datetime, sources: Sequence[str] | None = None
) -> tuple[int, float]:
    """Число платных запросов и их стоимость в рублях с указанного момента, по всем людям.

    `sources` ограничивает подсчёт: например, только сводки новостей.
    """
    stmt = select(func.count(), func.coalesce(func.sum(WebSearchLog.cost), 0.0)).where(
        WebSearchLog.created_at >= since
    )
    if sources is not None:
        stmt = stmt.where(WebSearchLog.source.in_(sources))
    row = (await session.execute(stmt)).one()
    return int(row[0]), float(row[1])


async def purge_old_log(session: AsyncSession, before: dt.datetime) -> None:
    await session.execute(delete(WebSearchLog).where(WebSearchLog.created_at < before))
