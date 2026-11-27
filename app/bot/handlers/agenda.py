"""Быстрые экраны без LLM: день, неделя, почта, сводка, заметки."""

from __future__ import annotations

import datetime as dt

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.keyboards import BTN_MAIL, BTN_TODAY, BTN_WEEK
from app.bot.sending import send_html
from app.db.models import User
from app.deps import Deps
from app.services.users import now_for

router = Router(name="agenda")


def _typing(message: Message) -> ChatActionSender:
    assert message.bot is not None
    return ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id)


@router.message(Command("today"))
@router.message(F.text == BTN_TODAY)
async def cmd_today(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    async with _typing(message):
        text = await views.day_overview(
            deps, session, user, now_for(user).date(), heading="📅 Сегодня"
        )
    await send_html(deps.bot, message.chat.id, text)


@router.message(Command("tomorrow"))
async def cmd_tomorrow(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    tomorrow = now_for(user).date() + dt.timedelta(days=1)
    async with _typing(message):
        text = await views.day_overview(deps, session, user, tomorrow, heading="📅 Завтра")
    await send_html(deps.bot, message.chat.id, text)


@router.message(Command("week"))
@router.message(F.text == BTN_WEEK)
async def cmd_week(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    async with _typing(message):
        text = await views.week_overview(deps, session, user)
    await send_html(deps.bot, message.chat.id, text)


@router.message(Command("mail"))
@router.message(F.text == BTN_MAIL)
async def cmd_mail(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    async with _typing(message):
        text = await views.mail_overview(deps, session, user)
    await send_html(deps.bot, message.chat.id, text)


@router.message(Command("digest"))
@router.message(Command("morning"))
async def cmd_morning(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Утреннее сообщение прямо сейчас."""
    async with _typing(message):
        text = await views.morning(deps, session, user)
    if not user.digest_enabled:
        text += "\n\n<i>Присылать такое сообщение каждое утро — /settings</i>"
    await send_html(deps.bot, message.chat.id, text)


@router.message(Command("notes"))
async def cmd_notes(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    await send_html(deps.bot, message.chat.id, await views.notes_view(session, user))
