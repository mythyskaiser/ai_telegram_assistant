"""Друзья: команда /friends, приглашения по ссылке и ответы на предложения встреч."""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import friends as view
from app.bot.formatting import esc
from app.bot.keyboards import FriendCb, MeetCb, invite_answer_keyboard
from app.bot.sending import drop_keyboard, edit_or_ignore, send_html
from app.db.models import MeetingProposal, User
from app.deps import Deps
from app.errors import AssistantError
from app.services import freezing, friends, history
from app.services.friends import INVITE_PREFIX, FriendError, display_name
from app.timeutils import utcnow

log = logging.getLogger(__name__)
router = Router(name="friends")

PROPOSAL_CLOSED = "Это предложение уже неактуально."
FAMILY = "family"


@router.message(CommandStart(deep_link=True, magic=F.args.startswith(INVITE_PREFIX)))
async def on_invite_link(
    message: Message, command: CommandObject, session: AsyncSession, user: User
) -> None:
    """Человек открыл ссылку-приглашение: спрашиваем, согласен ли он."""
    token = (command.args or "").removeprefix(INVITE_PREFIX)
    invite = await friends.get_invite(session, token)
    inviter = await session.get(User, invite.user_id) if invite else None
    if invite is None or inviter is None:
        await message.answer(view.INVITE_OUTDATED)
        return
    if inviter.id == user.id:
        await message.answer("Это твоё собственное приглашение — перешли ссылку другу.")
        return
    if await friends.are_friends(session, user.id, inviter.id):
        await message.answer(f"Вы с {esc(display_name(inviter))} уже друзья 🤝")
        return
    await message.answer(
        view.invite_question(inviter), reply_markup=invite_answer_keyboard(invite.token)
    )


@router.message(Command("friends"))
async def cmd_friends(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await view.friends_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(FriendCb.filter(F.action == "invite"))
async def on_invite(query: CallbackQuery, deps: Deps, session: AsyncSession, user: User) -> None:
    await query.answer()
    await view.send_invite(deps, session, user)


@router.callback_query(FriendCb.filter(F.action == "remove"))
async def on_remove(
    query: CallbackQuery, callback_data: FriendCb, session: AsyncSession, user: User
) -> None:
    friend_id = int(callback_data.ref) if callback_data.ref.isdigit() else 0
    removed = await friends.remove(session, user.id, friend_id)
    text, keyboard = await view.friends_view(session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer("Убрал из друзей" if removed else "Этого человека уже нет в друзьях")


@router.callback_query(FriendCb.filter(F.action.in_({"accept", "decline"})))
async def on_invite_answer(
    query: CallbackQuery, callback_data: FriendCb, deps: Deps, session: AsyncSession, user: User
) -> None:
    invite = await friends.get_invite(session, callback_data.ref)
    if invite is None:
        await edit_or_ignore(query, view.INVITE_OUTDATED)
        await query.answer()
        return
    if callback_data.action == "decline":
        await edit_or_ignore(query, "👌 Приглашение отклонено.")
        await query.answer()
        return
    try:
        inviter = await friends.accept_invite(session, invite, user)
    except FriendError as exc:
        await edit_or_ignore(query, f"⚠️ {esc(str(exc)).capitalize()}.")
        await query.answer()
        return
    # Согласие на дружбу — это и согласие пользоваться функцией: включаем её обоим.
    await freezing.apply(session, user, unfreeze=["friends"])
    await freezing.apply(session, inviter, unfreeze=["friends"])
    await edit_or_ignore(
        query,
        f"🤝 Вы с <b>{view.name(inviter)}</b> теперь друзья.\n\nСпроси меня: «когда мы с "
        f"{view.name(inviter)} оба свободны в субботу?» — найду время по обоим календарям. "
        "Все друзья — в /friends.",
    )
    await query.answer()
    try:
        await send_html(
            deps.bot,
            inviter.id,
            f"🤝 <b>{view.name(user)}</b> принял приглашение — вы теперь друзья. Спроси меня, "
            "когда вы оба свободны.",
        )
    except TelegramAPIError as exc:
        log.info("не удалось сообщить пользователю %s о новом друге: %s", inviter.id, exc)


@router.callback_query(MeetCb.filter())
async def on_proposal_answer(
    query: CallbackQuery, callback_data: MeetCb, deps: Deps, session: AsyncSession, user: User
) -> None:
    proposal = await session.get(MeetingProposal, callback_data.proposal_id)
    now = utcnow()
    if proposal is None or proposal.to_user_id != user.id or not friends.is_open(proposal, now):
        await drop_keyboard(query)
        await query.answer(PROPOSAL_CLOSED, show_alert=True)
        return
    sender = await session.get(User, proposal.from_user_id)
    if sender is None:
        await drop_keyboard(query)
        await query.answer(PROPOSAL_CLOSED, show_alert=True)
        return
    title = esc(proposal.title)
    mine = view.when_for(user, proposal.start_at, proposal.end_at)
    theirs = view.when_for(sender, proposal.start_at, proposal.end_at)
    if not callback_data.ok:
        proposal.status = "declined"
        await edit_or_ignore(query, f"👌 Отказ отправлен: «{title}» с {view.name(sender)}, {mine}.")
        await query.answer()
        await _tell(
            deps, sender, f"🙅 <b>{view.name(user)}</b>: не подходит — «{title}», {theirs}."
        )
        await _note(
            session, sender, f"{display_name(user)} отказался от встречи «{proposal.title}»."
        )
        return

    # Сначала записываем встречу тому, кто согласился: если не вышло, согласие не засчитано.
    if not features.is_on(user, "calendar"):
        await query.answer("Календарь у тебя заморожен — включи его в /features.", show_alert=True)
        return
    try:
        await _add_event(deps, session, user, proposal, with_whom=sender)
    except AssistantError as exc:
        await query.answer(f"Не получилось записать встречу: {exc}"[:190], show_alert=True)
        return
    proposal.status = "accepted"
    await edit_or_ignore(
        query,
        f"✅ Договорились: «{title}» с {view.name(sender)}, {mine}. Записал в семейный календарь.",
    )
    await query.answer()
    await _note(session, user, f"Встреча «{proposal.title}» с {display_name(sender)} согласована.")
    try:
        await _add_event(deps, session, sender, proposal, with_whom=user)
        saved = "Записал в твой семейный календарь."
    except AssistantError as exc:
        saved = f"В твой календарь записать не получилось: {esc(str(exc))}"
    await _tell(deps, sender, f"✅ <b>{view.name(user)}</b> согласен: «{title}», {theirs}. {saved}")
    await _note(session, sender, f"{display_name(user)} согласился на встречу «{proposal.title}».")


async def _add_event(
    deps: Deps, session: AsyncSession, owner: User, proposal: MeetingProposal, *, with_whom: User
) -> None:
    service = await deps.google.calendar(session, owner)
    await service.create_event(
        FAMILY,
        title=f"{proposal.title} — с {display_name(with_whom)}",
        start=proposal.start_at,
        end=proposal.end_at,
        description="Встреча согласована через ассистента.",
    )


async def _tell(deps: Deps, user: User, text: str) -> None:
    try:
        await send_html(deps.bot, user.id, text)
    except TelegramAPIError as exc:
        log.info("не удалось написать пользователю %s о встрече: %s", user.id, exc)


async def _note(session: AsyncSession, user: User, text: str) -> None:
    await history.append(session, user.id, [{"role": "assistant", "content": f"({text})"}])
