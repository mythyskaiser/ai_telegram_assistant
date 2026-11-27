"""Списки покупок и дел: команды и кнопки-галочки."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.keyboards import BTN_SHOP, BTN_TODO, ListCb
from app.bot.sending import edit_or_ignore
from app.db.models import User
from app.services import lists
from app.services.lists import ListKind, NewItem

router = Router(name="lists")

_SEPARATORS = re.compile(r"[,;\n]+")


async def _show(message: Message, session: AsyncSession, user: User, kind: ListKind) -> None:
    text, keyboard = await views.list_view(session, user, kind)
    await message.answer(text, reply_markup=keyboard)


async def _add_and_show(
    message: Message, session: AsyncSession, user: User, kind: ListKind, args: str | None
) -> None:
    """`/shop молоко, хлеб` сразу добавляет позиции, без аргументов — просто показывает список."""
    titles = [part.strip() for part in _SEPARATORS.split(args or "") if part.strip()]
    if titles:
        await lists.add_items(session, user.id, kind, [NewItem(title) for title in titles])
    await _show(message, session, user, kind)


@router.message(Command("shop"))
async def cmd_shop(
    message: Message, command: CommandObject, session: AsyncSession, user: User
) -> None:
    await _add_and_show(message, session, user, "shopping", command.args)


@router.message(Command("todo"))
async def cmd_todo(
    message: Message, command: CommandObject, session: AsyncSession, user: User
) -> None:
    await _add_and_show(message, session, user, "todo", command.args)


@router.message(F.text == BTN_SHOP)
async def btn_shop(message: Message, session: AsyncSession, user: User) -> None:
    await _show(message, session, user, "shopping")


@router.message(F.text == BTN_TODO)
async def btn_todo(message: Message, session: AsyncSession, user: User) -> None:
    await _show(message, session, user, "todo")


@router.callback_query(ListCb.filter())
async def on_list_button(
    query: CallbackQuery, callback_data: ListCb, session: AsyncSession, user: User
) -> None:
    kind: ListKind = "todo" if callback_data.kind == "todo" else "shopping"
    notice = ""
    if callback_data.action == "toggle":
        item = await lists.toggle(session, user.id, kind, callback_data.item_id)
        if item is None:
            notice = "Этой позиции уже нет в списке"
        else:
            notice = ("✅ " if item.is_done else "↩️ ") + item.title
    elif callback_data.action == "clear":
        removed = await lists.clear_done(session, user.id, kind)
        notice = f"Убрано: {removed}"
    await session.flush()
    text, keyboard = await views.list_view(session, user, kind)
    await edit_or_ignore(query, text, keyboard)
    await query.answer(notice[:200])
