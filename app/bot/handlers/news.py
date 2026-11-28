"""Новости из каналов: экран /news, добавление каналов командой и кнопки."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.formatting import esc
from app.bot.keyboards import BTN_NEWS, NewsCb
from app.bot.news import NEWS_OFF, run_digest
from app.bot.sending import edit_or_ignore
from app.channels import ChannelError
from app.db.models import User
from app.deps import Deps
from app.services import news

router = Router(name="news")

_SEPARATORS_RE = re.compile(r"[\s,;]+")
MAX_CHANNELS_PER_COMMAND = 10


async def _add_from_command(
    message: Message, text: str, deps: Deps, session: AsyncSession, user: User
) -> None:
    """«/news @durov t.me/telegram» — добавляет каналы без участия модели."""
    assert message.bot is not None and deps.channels is not None
    limit = deps.settings.news_channel_limit
    lines = []
    references = [part for part in _SEPARATORS_RE.split(text) if part]
    async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
        for reference in references[:MAX_CHANNELS_PER_COMMAND]:
            try:
                item, created = await news.add_channel(
                    session, user.id, deps.channels, reference, limit
                )
            except ChannelError as exc:
                lines.append(f"⚠️ {esc(exc)}")
            except news.ChannelLimit:
                lines.append(
                    f"⚠️ {esc(reference)}: каналов уже {limit} — это предел. Убери лишний "
                    "кнопкой ниже."
                )
            else:
                mark = "✅ Добавил" if created else "Уже есть"
                lines.append(f"{mark}: {esc(item.title)} — @{esc(item.username)}")
    await message.answer("\n".join(lines))


@router.message(Command("news"))
async def cmd_news(
    message: Message, command: CommandObject, deps: Deps, session: AsyncSession, user: User
) -> None:
    if deps.channels is None or not deps.settings.news_enabled:
        await message.answer(NEWS_OFF)
        return
    if command.args and command.args.strip():
        await _add_from_command(message, command.args, deps, session, user)
    text, keyboard = await views.news_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.message(F.text == BTN_NEWS)
async def btn_news(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    if deps.channels is None or not deps.settings.news_enabled:
        await message.answer(NEWS_OFF)
        return
    text, keyboard = await views.news_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(NewsCb.filter(F.action == "digest"))
async def on_digest(query: CallbackQuery, deps: Deps, user: User) -> None:
    await query.answer()
    deps.spawn(run_digest(deps, user.id, "request", announce=True))


@router.callback_query(NewsCb.filter(F.action == "remove"))
async def on_remove(
    query: CallbackQuery, callback_data: NewsCb, deps: Deps, session: AsyncSession, user: User
) -> None:
    removed = await news.remove_channel(session, user.id, callback_data.channel_id)
    text, keyboard = await views.news_view(deps, session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer("Канал убран" if removed else "Этого канала уже нет в списке")
