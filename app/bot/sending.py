"""Отправка и правка сообщений с учётом ограничений Telegram."""

from __future__ import annotations

import contextlib
import logging
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from app import menu
from app.bot.formatting import esc, render_llm_text, split_message
from app.bot.keyboards import (
    confirm_keyboard,
    main_menu,
    portion_keyboard,
    saved_fact_keyboard,
)
from app.db.models import User
from app.llm.agent import AgentReply
from app.timeutils import utcnow

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"</?(?:b|i|s|u|code|pre|a|blockquote)(?:\s[^>]*)?>")

Markup = InlineKeyboardMarkup | ReplyKeyboardMarkup | ReplyKeyboardRemove | None


async def send_html(bot: Bot, chat_id: int, text: str, reply_markup: Markup = None) -> None:
    """Отправляет HTML-текст, деля длинный на части. Клавиатура прикрепляется к последней.

    Если Telegram не принял разметку, та же часть уходит простым текстом — сообщение
    важнее оформления.
    """
    parts = split_message(text)
    for index, part in enumerate(parts):
        markup = reply_markup if index == len(parts) - 1 else None
        try:
            await bot.send_message(chat_id, part, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "parse entities" not in str(exc).lower():
                raise
            log.warning("Telegram не принял разметку, отправляю простым текстом: %s", exc)
            await bot.send_message(
                chat_id, _TAG_RE.sub("", part), reply_markup=markup, parse_mode=None
            )


async def send_agent_reply(
    message: Message, reply: AgentReply, next_steps: InlineKeyboardMarkup | None = None
) -> None:
    """Ответ ассистента и, если нужно, отдельные сообщения с кнопками подтверждения.

    `next_steps` — кнопки следующего шага: они прикрепляются под самим ответом.
    """
    assert message.bot is not None
    await send_html(message.bot, message.chat.id, render_llm_text(reply.text), next_steps)
    for confirmation in reply.confirmations:
        await message.answer(
            f"❓ {render_llm_text(confirmation.text)}",
            reply_markup=confirm_keyboard(
                confirmation.action_id, confirmation.yes_label, confirmation.no_label
            ),
        )
    for question in reply.portion_questions:
        await message.answer(
            f"🍽 {esc(question.text)}", reply_markup=portion_keyboard(question.action_id)
        )
    for fact in reply.saved_facts:
        # Память пополняется без спроса, поэтому каждый новый факт виден и отменяется кнопкой.
        await message.answer(
            f"🧠 Запомнил: <i>{esc(fact.text)}</i>", reply_markup=saved_fact_keyboard(fact.fact_id)
        )


MENU_UPDATED = "⌨️ Обновил кнопки меню."
MENU_REMOVED = "⌨️ Убрал кнопки меню. Вернуть их — /menu."

MenuState = tuple[tuple[str, ...], ...]


def menu_state(user: User) -> MenuState:
    """Нижнее меню человека как оно есть сейчас: ряды с текстами кнопок."""
    return tuple(tuple(row) for row in menu.rows(user, utcnow()))


async def refresh_menu(bot: Bot, user: User, before: MenuState) -> None:
    """Присылает нижнее меню заново, если с момента `before` оно изменилось.

    Telegram меняет нижнее меню только вместе с новым сообщением бота.
    """
    state = menu_state(user)
    if state != before:
        text = MENU_UPDATED if state else MENU_REMOVED
        await bot.send_message(user.id, text, reply_markup=main_menu(user))


async def edit_or_ignore(
    query: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    """Правит сообщение с кнопкой. Ошибка «сообщение не изменилось» не считается сбоем."""
    if not isinstance(query.message, Message):
        return
    try:
        await query.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def drop_keyboard(query: CallbackQuery) -> None:
    if isinstance(query.message, Message):
        with contextlib.suppress(TelegramBadRequest):
            await query.message.edit_reply_markup(reply_markup=None)
