"""Друзья и общее свободное время.

Дружба появляется только с согласия второй стороны: человек получает ссылку-приглашение,
открывает её в боте и подтверждает кнопкой. Друг видит не события, а лишь то, когда оба
свободны: пересечение считает код, и модель получает только общие окна.

Свободным считается время, в которое у человека нет событий в календарях и которое не
попадает в его тихие часы. У кого тихие часы выключены, ночью считается время с 23:00 до
07:00 — иначе бот предлагал бы встречу в три часа ночи.
"""

from __future__ import annotations

import datetime as dt
import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FriendInvite, Friendship, MeetingProposal, User
from app.google.calendar import CalendarEvent
from app.services.lists import normalize
from app.services.users import quiet_interval, tz_of
from app.timeutils import UTC, parse_hhmm, utcnow

# Просьба добавить друга или найти общее время: по ней «Друзья» включаются сами (см.
# Agent.run). «День рождения друга» и «позвони другу» сюда не попадают.
_ASK = re.compile(
    r"\b(?:добав|приглас|позов|позва|завед)\w*[^.?!\n]{0,25}"
    r"(?:\bдруг(?:а|у)?\b|\bдрузей\b|\bподруг\w*|\bв друзья\b)"
    r"|\b(?:мы|нам)\s+с\s+\w+[^.?!\n]{0,30}\bсвободн"
)
_NOT_ABOUT_FRIENDS = re.compile(r"день рождения|\bдр\b|годовщин|в покупки|в дела|в календар")


def is_request(text: str) -> bool:
    """Похоже ли сообщение на просьбу добавить друга или найти с ним общее время."""
    said = text.casefold().replace("ё", "е")
    return bool(_ASK.search(said)) and not _NOT_ABOUT_FRIENDS.search(said)


INVITE_TTL = dt.timedelta(days=7)
PROPOSAL_TTL = dt.timedelta(hours=48)
FRIEND_LIMIT = 20
MAX_SEARCH_DAYS = 14
MAX_SLOTS = 12
# Ночь для тех, у кого тихие часы выключены.
DEFAULT_NIGHT = ("23:00", "07:00")
INVITE_PREFIX = "friend_"

Interval = tuple[dt.datetime, dt.datetime]


class FriendError(ValueError):
    """Действие с другом невозможно; текст ошибки — для человека."""


def display_name(user: User) -> str:
    """Как назвать человека его другу."""
    return user.first_name or (f"@{user.username}" if user.username else f"пользователь {user.id}")


def _pair(first: int, second: int) -> tuple[int, int]:
    return (first, second) if first < second else (second, first)


# --- приглашения ---


async def create_invite(session: AsyncSession, user_id: int) -> FriendInvite:
    """Новая ссылка-приглашение. Прежние приглашения человека остаются действительны."""
    if len(await list_friends(session, user_id)) >= FRIEND_LIMIT:
        raise FriendError(f"друзей уже {FRIEND_LIMIT} — это предел")
    invite = FriendInvite(token=secrets.token_urlsafe(9), user_id=user_id)
    session.add(invite)
    await session.flush()
    return invite


async def get_invite(session: AsyncSession, token: str) -> FriendInvite | None:
    """Приглашение, если оно существует и не устарело."""
    invite = await session.get(FriendInvite, token)
    if invite is None or utcnow() - invite.created_at > INVITE_TTL:
        return None
    return invite


async def accept_invite(session: AsyncSession, invite: FriendInvite, user: User) -> User:
    """Принимает приглашение и возвращает того, кто приглашал."""
    if invite.user_id == user.id:
        raise FriendError("это твоё собственное приглашение — перешли его другу")
    inviter = await session.get(User, invite.user_id)
    if inviter is None:
        raise FriendError("приглашение больше не действует")
    if await are_friends(session, user.id, inviter.id):
        raise FriendError(f"вы с {display_name(inviter)} уже друзья")
    for person in (user, inviter):
        if len(await list_friends(session, person.id)) >= FRIEND_LIMIT:
            raise FriendError(f"у одного из вас уже {FRIEND_LIMIT} друзей — это предел")
    first, second = _pair(user.id, inviter.id)
    session.add(Friendship(user_id=first, friend_id=second))
    # Приглашение одноразовое: по той же ссылке второй человек в друзья не попадёт.
    await session.delete(invite)
    await session.flush()
    return inviter


# --- друзья ---


async def list_friends(session: AsyncSession, user_id: int) -> list[User]:
    rows = (
        await session.execute(
            select(Friendship.user_id, Friendship.friend_id).where(
                or_(Friendship.user_id == user_id, Friendship.friend_id == user_id)
            )
        )
    ).all()
    ids = [second if first == user_id else first for first, second in rows]
    if not ids:
        return []
    found = (await session.scalars(select(User).where(User.id.in_(ids)))).all()
    return sorted(found, key=lambda person: display_name(person).lower())


async def are_friends(session: AsyncSession, first: int, second: int) -> bool:
    low, high = _pair(first, second)
    stmt = select(Friendship.id).where(Friendship.user_id == low, Friendship.friend_id == high)
    return await session.scalar(stmt) is not None


async def remove(session: AsyncSession, user_id: int, friend_id: int) -> bool:
    low, high = _pair(user_id, friend_id)
    result = await session.execute(
        delete(Friendship).where(Friendship.user_id == low, Friendship.friend_id == high)
    )
    return bool(result.rowcount)


async def find(session: AsyncSession, user_id: int, name: str) -> User:
    """Друг по имени или @имени, как его назвал человек. `FriendError`, если неясно, кто это."""
    friends = await list_friends(session, user_id)
    if not friends:
        raise FriendError("друзей пока нет — сначала нужно пригласить друга (invite_friend)")
    wanted = normalize(name).lstrip("@")
    roots = [word[:-1] if len(word) > 3 else word for word in wanted.split()]

    def matches(person: User) -> bool:
        if person.username and person.username.lower() == wanted:
            return True
        first = normalize(person.first_name or "")
        return bool(roots) and all(any(w.startswith(r) for w in first.split()) for r in roots)

    found = [person for person in friends if matches(person)]
    if len(found) == 1:
        return found[0]
    names = ", ".join(display_name(person) for person in friends)
    if not found:
        raise FriendError(f"среди друзей нет «{name}». Друзья: {names}")
    raise FriendError(f"«{name}» подходит нескольким друзьям — уточни, кто именно: {names}")


# --- общее свободное время ---


def night_intervals(user: User, start: dt.datetime, end: dt.datetime) -> list[Interval]:
    """Ночи человека внутри периода: его тихие часы, а если они выключены — 23:00–07:00."""
    tz = tz_of(user)
    day = start.astimezone(tz).date() - dt.timedelta(days=1)
    last = end.astimezone(tz).date() + dt.timedelta(days=1)
    nights: list[Interval] = []
    while day <= last:
        begin_text, end_text = quiet_interval(user, day.weekday())
        if begin_text == end_text:
            begin_text, end_text = DEFAULT_NIGHT
        wake = dt.datetime.combine(day, parse_hhmm(end_text), tz)
        # Тихие часы дня — те, что в этот день заканчиваются: «23:00–07:00» начинается накануне.
        sleep_day = day - dt.timedelta(days=1) if begin_text > end_text else day
        sleep = dt.datetime.combine(sleep_day, parse_hhmm(begin_text), tz)
        nights.append((sleep.astimezone(UTC), wake.astimezone(UTC)))
        day += dt.timedelta(days=1)
    return nights


def busy_intervals(events: Iterable[CalendarEvent]) -> list[Interval]:
    """Когда человек занят. События на весь день (чей-то день рождения) время не занимают."""
    return [
        (event.start.astimezone(UTC), event.end.astimezone(UTC))
        for event in events
        if not event.all_day
    ]


def free_between(
    busy: Sequence[Interval], start: dt.datetime, end: dt.datetime, min_duration: dt.timedelta
) -> list[Interval]:
    """Промежутки внутри периода, не занятые ни одним из интервалов."""
    slots: list[Interval] = []
    cursor = start
    for begin, finish in sorted(busy):
        if finish <= cursor or begin >= end:
            continue
        if begin - cursor >= min_duration:
            slots.append((cursor, begin))
        cursor = max(cursor, finish)
    if end - cursor >= min_duration:
        slots.append((cursor, end))
    return slots


@dataclass(frozen=True)
class Person:
    """Человек и то, когда он занят."""

    user: User
    events: Sequence[CalendarEvent]


def common_free_time(
    people: Sequence[Person], start: dt.datetime, end: dt.datetime, min_duration: dt.timedelta
) -> list[Interval]:
    """Когда все свободны: нет событий и не ночь ни у одного из них."""
    busy: list[Interval] = []
    for person in people:
        busy += busy_intervals(person.events)
        busy += night_intervals(person.user, start, end)
    return free_between(busy, start, end, min_duration)


# --- предложения встреч ---


async def create_proposal(
    session: AsyncSession,
    sender: User,
    receiver: User,
    *,
    title: str,
    start: dt.datetime,
    end: dt.datetime,
) -> MeetingProposal:
    proposal = MeetingProposal(
        from_user_id=sender.id,
        to_user_id=receiver.id,
        title=" ".join(title.split())[:200] or "Встреча",
        start_at=start.astimezone(UTC),
        end_at=end.astimezone(UTC),
    )
    session.add(proposal)
    await session.flush()
    return proposal


def is_open(proposal: MeetingProposal, now: dt.datetime) -> bool:
    """Можно ли ещё ответить на предложение: оно не устарело и встреча не в прошлом."""
    return (
        proposal.status == "pending"
        and now - proposal.created_at <= PROPOSAL_TTL
        and proposal.start_at > now
    )


async def purge_old(session: AsyncSession, now: dt.datetime) -> None:
    """Убирает устаревшие приглашения и давно закрытые предложения."""
    await session.execute(delete(FriendInvite).where(FriendInvite.created_at < now - INVITE_TTL))
    await session.execute(
        delete(MeetingProposal).where(MeetingProposal.created_at < now - dt.timedelta(days=30))
    )
