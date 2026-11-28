"""Новости из каналов: список каналов пользователя, период сводки, лимиты и расписание."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels import ChannelReader
from app.db.models import AppState, NewsChannel, User, WebSearchLog
from app.services.lists import normalize
from app.timeutils import parse_hhmm, utcnow

# Сводка охватывает время с прошлой сводки, но не больше суток.
PERIOD_LIMIT = dt.timedelta(hours=24)
# Как сводки записываются в журнал платных запросов.
SOURCE_REQUEST = "news"
SOURCE_SCHEDULE = "news_auto"
TELEGRAPH_TOKEN_KEY = "telegraph_token"
_OFF = {"off", "выкл", "нет"}
_NOT_WORD_RE = re.compile(r"[^\w]+")


class ChannelLimit(Exception):
    """У пользователя уже максимальное число каналов."""


@dataclass
class Removal:
    removed: list[NewsChannel] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


async def list_channels(session: AsyncSession, user_id: int) -> list[NewsChannel]:
    stmt = select(NewsChannel).where(NewsChannel.user_id == user_id).order_by(NewsChannel.id)
    return list((await session.scalars(stmt)).all())


async def add_channel(
    session: AsyncSession, user_id: int, reader: ChannelReader, reference: str, limit: int
) -> tuple[NewsChannel, bool]:
    """Проверяет канал и добавляет его пользователю. Возвращает канал и признак «новый».

    `ChannelError`, если канал не читается; `ChannelLimit`, если каналов уже максимум.
    """
    channel = await reader.resolve(reference)
    existing = await list_channels(session, user_id)
    for item in existing:
        if item.username.lower() == channel.username.lower():
            item.title = channel.title  # канал могли переименовать
            await session.flush()
            return item, False
    if len(existing) >= limit:
        raise ChannelLimit
    item = NewsChannel(user_id=user_id, username=channel.username, title=channel.title[:255])
    session.add(item)
    await session.flush()
    return item, True


async def remove_channel(session: AsyncSession, user_id: int, channel_id: int) -> bool:
    item = await session.get(NewsChannel, channel_id)
    if item is None or item.user_id != user_id:
        return False
    await session.delete(item)
    await session.flush()
    return True


def _words(text: str) -> list[str]:
    """Слова названия без знаков: «Ньюсач/Двач» → ["ньюсач", "двач"]."""
    return _NOT_WORD_RE.sub(" ", normalize(text)).split()


def _find(channels: list[NewsChannel], name: str) -> NewsChannel | None:
    """Канал по @имени, ссылке или названию, как его назвал пользователь."""
    wanted = name.strip().rstrip("/").rsplit("/", 1)[-1].removeprefix("@").lower()
    for item in channels:
        if item.username.lower() == wanted:
            return item
    query = _words(name)
    matched = [
        item
        for item in channels
        if query and all(any(tw.startswith(qw) for tw in _words(item.title)) for qw in query)
    ]
    # Название подходит нескольким каналам — не угадываем, какой имелся в виду.
    return matched[0] if len(matched) == 1 else None


async def remove_channels(session: AsyncSession, user_id: int, names: list[str]) -> Removal:
    result = Removal()
    channels = await list_channels(session, user_id)
    for name in names:
        item = _find(channels, name)
        if item is None:
            result.missing.append(name)
            continue
        channels.remove(item)
        result.removed.append(item)
        await session.delete(item)
    await session.flush()
    return result


def period_start(user: User, now: dt.datetime) -> tuple[dt.datetime, bool]:
    """С какого момента собирать новости и охватывает ли период полные сутки."""
    earliest = now - PERIOD_LIMIT
    if user.news_last_at is None or user.news_last_at <= earliest:
        return earliest, True
    return user.news_last_at, False


def set_news_time(user: User, value: str) -> None:
    """Время ежедневной сводки «ЧЧ:ММ» или «off»."""
    if value.strip().lower() in _OFF:
        user.news_time = None
        return
    user.news_time = parse_hhmm(value).strftime("%H:%M")
    # Сегодняшняя сводка придёт, если новое время ещё не прошло.
    user.news_last_sent = None


async def digests_last_day(session: AsyncSession, user_id: int) -> int:
    """Сколько сводок по запросу пользователь получил за последние сутки."""
    since = utcnow() - dt.timedelta(days=1)
    count = await session.scalar(
        select(func.count())
        .select_from(WebSearchLog)
        .where(
            WebSearchLog.user_id == user_id,
            WebSearchLog.source == SOURCE_REQUEST,
            WebSearchLog.created_at >= since,
        )
    )
    return count or 0


async def get_state(session: AsyncSession, key: str) -> str | None:
    item = await session.get(AppState, key)
    return item.value if item else None


async def set_state(session: AsyncSession, key: str, value: str) -> None:
    item = await session.get(AppState, key)
    if item is None:
        session.add(AppState(key=key, value=value))
    else:
        item.value = value
    await session.flush()
