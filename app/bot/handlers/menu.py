"""Своё нижнее меню: экран /menu, его кнопки и нажатия на дополнительные кнопки меню."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app import menu
from app.bot import views
from app.bot.formatting import esc
from app.bot.keyboards import MenuCb, main_menu
from app.bot.screens import send_screen
from app.bot.sending import edit_or_ignore, menu_state, refresh_menu
from app.db.models import User
from app.deps import Deps
from app.menu import MenuError

router = Router(name="menu")

# По этому началу бот узнаёт ответ на своё приглашение написать фразу для кнопки.
PHRASE_PROMPT = "⌨️ Напиши фразу для своей кнопки"
ASK_FOR_PHRASE = (
    f"{PHRASE_PROMPT} ответом на это сообщение — например: «Что у меня завтра?» или «Курс "
    "доллара». Нажатие на такую кнопку отправит эту фразу мне, как будто ты её написал."
)
# Кнопки меню, у которых нет собственного обработчика: они просто открывают экран.
SCREEN_BUTTONS = {button.label: button.screen for button in menu.BUTTONS if button.screen}


@router.message(Command("menu"))
async def cmd_menu(message: Message, user: User) -> None:
    text, keyboard = views.menu_view(user)
    await message.answer(text, reply_markup=keyboard)


@router.message(F.text.in_(set(SCREEN_BUTTONS)))
async def on_screen_button(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    assert message.text is not None
    await send_screen(deps, session, user, SCREEN_BUTTONS[message.text])


@router.message(F.text, F.reply_to_message.text.startswith(PHRASE_PROMPT))
async def on_phrase(message: Message, user: User) -> None:
    """Ответ на приглашение: фраза становится кнопкой меню."""
    assert message.text is not None
    try:
        phrase = menu.add_phrase(user, message.text)
    except MenuError as exc:
        await message.answer(f"⚠️ Не получилось: {esc(exc)}.")
        return
    await message.answer(
        f"⌨️ Добавил кнопку «{esc(phrase)}». Убрать её можно в /menu.",
        reply_markup=main_menu(user),
    )


@router.callback_query(MenuCb.filter())
async def on_menu_button(query: CallbackQuery, callback_data: MenuCb, user: User) -> None:
    action, value = callback_data.action, callback_data.value
    before = menu_state(user)
    notice = ""
    try:
        if action == "toggle" and value in menu.BY_KEY:
            button = menu.BY_KEY[value]
            if value in menu.layout_of(user).keys:
                menu.hide(user, [value])
                notice = f"Убрал кнопку «{button.title}»"
            else:
                menu.show(user, [value])
                notice = f"Добавил кнопку «{button.title}»"
        elif action == "cols":
            menu.set_columns(user, int(value))
            notice = f"Кнопок в ряду: {value}"
        elif action == "drop":
            phrases = menu.layout_of(user).phrases
            index = int(value)
            if 0 <= index < len(phrases):
                menu.remove_phrase(user, phrases[index])
                notice = f"Убрал кнопку «{phrases[index]}»"
        elif action == "reset":
            menu.reset(user)
            notice = "Вернул меню как было"
        elif action == "add" and isinstance(query.message, Message):
            await query.message.answer(ASK_FOR_PHRASE, reply_markup=ForceReply(selective=True))
    except (MenuError, ValueError) as exc:
        notice = str(exc)
    text, keyboard = views.menu_view(user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer(notice[:190] or None)
    if query.bot is not None:
        await refresh_menu(query.bot, user, before)
