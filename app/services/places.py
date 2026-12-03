"""Поиск мест: геопозиция человека, сохранённые результаты и суточный лимит запросов.

Сам поиск — в app.dgis; здесь то, что бот помнит у себя. Результаты хранятся недолго: по ним
работают кнопки «На карте» под сообщением со списком мест.
"""

from __future__ import annotations

import datetime as dt
import secrets
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PlaceSearch, User
from app.dgis import DgisClient, Place
from app.timeutils import utcnow

Where = Literal["nearby", "city"]

# Геопозицией человек делится на время: через час он, скорее всего, уже в другом месте.
GEO_FRESH = dt.timedelta(minutes=60)
# Сколько живут кнопки под списком мест.
CARD_TTL = dt.timedelta(days=2)
# Отложенное действие: человек спросил «что рядом», бот ждёт геопозицию.
DRAFT = "places_draft"
SHOWN = 5
RADIUS_NEARBY = 3_000
RADIUS_CITY = 40_000
MAX_QUERY = 120


class PlacesError(ValueError):
    """Искать нельзя; текст ошибки — для человека."""


def fresh_location(user: User, now: dt.datetime | None = None) -> tuple[float, float] | None:
    """Недавняя геопозиция человека (широта, долгота) или None, если её нет или она устарела."""
    if user.geo_lat is None or user.geo_lon is None or user.geo_at is None:
        return None
    if (now or utcnow()) - user.geo_at > GEO_FRESH:
        return None
    return user.geo_lat, user.geo_lon


def set_location(user: User, lat: float, lon: float) -> None:
    user.geo_lat, user.geo_lon, user.geo_at = lat, lon, utcnow()


async def used_last_day(session: AsyncSession, user_id: int) -> int:
    """Сколько поисков мест человек сделал за последние сутки."""
    since = utcnow() - dt.timedelta(days=1)
    count = await session.scalar(
        select(func.count())
        .select_from(PlaceSearch)
        .where(PlaceSearch.user_id == user_id, PlaceSearch.created_at >= since)
    )
    return int(count or 0)


async def get(session: AsyncSession, user_id: int, search_id: str) -> PlaceSearch | None:
    found = await session.get(PlaceSearch, search_id)
    if found is None or found.user_id != user_id:
        return None
    return found


def places_of(search: PlaceSearch) -> list[Place]:
    return [Place.from_dict(item) for item in search.places or []]


async def purge_old(session: AsyncSession, older_than: dt.datetime) -> int:
    result = await session.execute(delete(PlaceSearch).where(PlaceSearch.created_at < older_than))
    return result.rowcount or 0


async def find(
    client: DgisClient,
    session: AsyncSession,
    user: User,
    *,
    query: str,
    center: tuple[float, float],
    label: str,
    nearby: bool,
    now: dt.datetime,
    daily_limit: int,
    sort: str | None = None,
    open_now: bool = False,
) -> PlaceSearch:
    """Ищет места вокруг точки и сохраняет найденное. `now` — время в поясе пользователя."""
    cleaned = " ".join(query.split())[:MAX_QUERY]
    if not cleaned:
        raise PlacesError("не сказано, что искать")
    if await used_last_day(session, user.id) >= daily_limit:
        raise PlacesError(
            f"на сегодня поиск мест закончился: доступно {daily_limit} поисков в сутки"
        )
    places = await client.search(
        cleaned,
        lat=center[0],
        lon=center[1],
        radius=RADIUS_NEARBY if nearby else RADIUS_CITY,
        now=now,
        # Рядом важнее расстояние, в городе — насколько место подходит и нравится людям.
        sort=sort or ("distance" if nearby else "relevance"),
        open_now=open_now,
    )
    search = PlaceSearch(
        id=secrets.token_urlsafe(8),
        user_id=user.id,
        query=cleaned,
        label=label[:200],
        places=[place.to_dict() for place in places[:SHOWN]],
    )
    session.add(search)
    await session.flush()
    return search
