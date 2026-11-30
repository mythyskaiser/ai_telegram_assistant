"""Друзья в боте: экран /friends, приглашения и предложения встреч."""

from __future__ import annotations

import datetime as dt

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import formatting as fmt
from app.bot.keyboards import friends_keyboard, proposal_keyboard
from app.bot.sending import send_html
from app.db.models import MeetingProposal, User
from app.deps import Deps
from app.llm.tools.friends import when_text
from app.services import friends
from app.services.friends import INVITE_PREFIX, display_name
from app.services.users import tz_of

WHAT_FRIENDS_SEE = (
    "Друг видит только то, когда вы оба свободны, — названий и времени твоих событий он не узнает."
)
EMPTY = (
    "🤝 <b>Друзья</b>\n\nПока никого. Пригласи друга — и я смогу находить время, когда вы оба "
    f"свободны, и предлагать ему встречу от твоего имени.\n\n<i>{WHAT_FRIENDS_SEE}</i>"
)
INVITE_OUTDATED = "Приглашение устарело или уже использовано. Попроси друга прислать новое."


def name(user: User) -> str:
    return fmt.esc(display_name(user))


def when_for(user: User, start: dt.datetime, end: dt.datetime) -> str:
    """Время встречи по часам этого человека."""
    tz = tz_of(user)
    return when_text(start.astimezone(tz), end.astimezone(tz))


async def friends_view(session: AsyncSession, user: User) -> tuple[str, InlineKeyboardMarkup]:
    people = await friends.list_friends(session, user.id)
    if not people:
        return EMPTY, friends_keyboard([])
    lines = ["🤝 <b>Друзья</b>", ""]
    for person in people:
        handle = f" (@{fmt.esc(person.username)})" if person.username else ""
        lines.append(f"• {name(person)}{handle}")
    lines += [
        "",
        "<i>Спроси: «когда мы с Машей оба свободны в субботу?» или «предложи Маше встречу в "
        f"субботу в 15:00». {WHAT_FRIENDS_SEE} Нажми на друга, чтобы убрать его.</i>",
    ]
    return "\n".join(lines), friends_keyboard(people)


async def send_invite(deps: Deps, session: AsyncSession, user: User) -> None:
    """Присылает человеку ссылку-приглашение, которую он сам перешлёт другу."""
    try:
        invite = await friends.create_invite(session, user.id)
    except friends.FriendError as exc:
        await send_html(deps.bot, user.id, f"⚠️ Не получилось: {fmt.esc(exc)}.")
        return
    bot = await deps.bot.me()
    link = f"https://t.me/{bot.username}?start={INVITE_PREFIX}{invite.token}"
    await send_html(
        deps.bot,
        user.id,
        f"🤝 Перешли это приглашение другу:\n{link}\n\n"
        "Когда он откроет ссылку и согласится, мы сможем искать время, когда вы оба свободны. "
        "Ссылка действует 7 дней и срабатывает один раз.\n\n"
        f"<i>{WHAT_FRIENDS_SEE}</i>",
    )


def invite_question(inviter: User) -> str:
    """Что видит человек, открывший приглашение."""
    return (
        f"🤝 <b>{name(inviter)}</b> приглашает тебя в друзья.\n\n"
        "Друзья могут искать время, когда оба свободны, и предлагать друг другу встречи. "
        f"{WHAT_FRIENDS_SEE}\n\nПринять приглашение?"
    )


async def send_proposal(
    deps: Deps, sender: User, receiver: User, proposal: MeetingProposal
) -> None:
    """Отправляет другу предложение встречи — по его часам и с кнопками ответа."""
    when = when_for(receiver, proposal.start_at, proposal.end_at)
    await send_html(
        deps.bot,
        receiver.id,
        f"📅 <b>{name(sender)}</b> предлагает встречу: «{fmt.esc(proposal.title)}»\n{when}",
        proposal_keyboard(proposal.id),
    )
