"""Сборка диспетчера aiogram: маршруты, промежуточный слой, меню команд."""

from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, ErrorEvent

from app.bot.handlers import (
    agenda,
    alarms,
    booking,
    broadcast,
    chat,
    confirm,
    features,
    feedback,
    files,
    food,
    friends,
    google,
    insight,
    leisure,
    life,
    lists,
    menu,
    nag,
    news,
    nextsteps,
    places,
    rules,
    settings,
    start,
    waiting,
    weekly,
)
from app.bot.middlewares import ContextMiddleware
from app.deps import Deps
from app.services import activity

log = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="today", description="Обзор сегодняшнего дня"),
    BotCommand(command="tomorrow", description="Планы на завтра"),
    BotCommand(command="week", description="События на неделю"),
    BotCommand(command="mail", description="Непрочитанные письма"),
    BotCommand(command="shop", description="Список покупок"),
    BotCommand(command="todo", description="Список дел"),
    BotCommand(command="habits", description="Привычки"),
    BotCommand(command="dates", description="Дни рождения и важные даты"),
    BotCommand(command="alarms", description="Будильники и напоминания"),
    BotCommand(command="notes", description="Заметки"),
    BotCommand(command="me", description="Что я о тебе помню"),
    BotCommand(command="evening", description="Итоги дня и планы на завтра"),
    BotCommand(command="summary", description="Итоги недели"),
    BotCommand(command="food", description="Дневник калорий"),
    BotCommand(command="friends", description="Друзья и общее свободное время"),
    BotCommand(command="waiting", description="Чего и от кого я жду"),
    BotCommand(command="freetime", description="Чем заняться в свободное время"),
    BotCommand(command="rules", description="Правила: когда случится X — сделай Y"),
    BotCommand(command="bookings", description="Записи в салоны"),
    BotCommand(command="contacts", description="Важные отправители почты"),
    BotCommand(command="news", description="Новости из каналов"),
    BotCommand(command="subs", description="Сводки из интернета"),
    BotCommand(command="settings", description="Настройки"),
    BotCommand(command="features", description="Заморозить ненужные функции"),
    BotCommand(command="menu", description="Настроить кнопки меню"),
    BotCommand(command="debug", description="Показывать, как я отвечал"),
    BotCommand(command="idea", description="Идея для разработчиков"),
    BotCommand(command="connect", description="Подключить Google"),
    BotCommand(command="help", description="Что я умею"),
]

# Ассистент работает с личными данными, поэтому отвечает только в личных чатах.
# Порядок важен: команды и служебные обработчики идут раньше разбора свободного текста.
_private = Router(name="private")
_private.message.filter(F.chat.type == "private")
_private.include_routers(
    friends.router,
    start.router,
    agenda.router,
    lists.router,
    alarms.router,
    life.router,
    news.router,
    feedback.router,
    broadcast.router,
    insight.router,
    features.router,
    menu.router,
    weekly.router,
    nextsteps.router,
    food.router,
    waiting.router,
    leisure.router,
    rules.router,
    booking.router,
    places.router,
    nag.router,
    google.router,
    settings.router,
    confirm.router,
    files.router,
    chat.router,
)


def build_dispatcher(deps: Deps) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(ContextMiddleware(deps))
    dispatcher.include_router(_private)
    dispatcher.errors.register(on_error)
    return dispatcher


async def on_error(event: ErrorEvent, bot: Bot) -> bool:
    """Неожиданная ошибка в обработчике: пишем в журнал и честно говорим пользователю."""
    update = event.update
    actor = update.message or update.callback_query
    user_id = actor.from_user.id if actor is not None and actor.from_user else None
    # В журнал идёт вид действия, а не текст сообщения: эту запись увидят разработчики.
    log.error(
        "ошибка при обработке обновления: пользователь %s, %s",
        user_id,
        activity.describe(update),
        exc_info=event.exception,
    )
    chat_id = None
    if update.message is not None:
        chat_id = update.message.chat.id
    elif update.callback_query is not None:
        chat_id = update.callback_query.from_user.id
    if chat_id is not None:
        try:
            await bot.send_message(
                chat_id, "😔 Что-то пошло не так. Я записал ошибку — попробуй ещё раз."
            )
        except TelegramAPIError:
            log.warning("не удалось сообщить пользователю об ошибке")
    return True


async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(COMMANDS)
