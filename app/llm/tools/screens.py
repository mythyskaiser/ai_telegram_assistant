"""Инструмент, который открывает готовый экран бота по просьбе словами."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext, plain_if

# Имена совпадают с app.bot.screens.ScreenName; слой LLM не зависит от слоя Telegram.
Screen = Literal[
    "today",
    "tomorrow",
    "week",
    "mail",
    "morning",
    "evening",
    "shopping",
    "todo",
    "habits",
    "dates",
    "alarms",
    "notes",
    "memory",
    "settings",
    "subscriptions",
    "news",
    "contacts",
    "features",
    "menu",
    "summary",
    "food",
    "friends",
    "waiting",
    "leisure",
    "rules",
    "bookings",
]


class ShowScreenArgs(ToolArgs):
    screen: Screen = Field(
        description="today, tomorrow — обзор дня; week — неделя; mail — письма; morning — "
        "утреннее сообщение; evening — итоги дня и планы на завтра; shopping, todo — списки; "
        "habits — привычки; dates — важные даты; alarms — будильники; notes — заметки; "
        "memory — что бот помнит о пользователе; settings — настройки; subscriptions — "
        "подписки на сводки из интернета; news — каналы для новостей; contacts — важные "
        "отправители почты; features — какие функции включены и заморожены; menu — настройка "
        "кнопок меню; summary — итоги недели; food — дневник калорий за сегодня; friends — "
        "друзья; waiting — чего и от кого пользователь ждёт; leisure — чем заняться в "
        "свободное время; rules — правила «когда X — сделай Y»; "
        "bookings — записи в салоны."
    )


@registry.tool(
    "get_screen",
    """Присылает пользователю готовый экран бота — тот же, что по команде, с кнопками.
    Используй, только когда он прямо просит показать, прислать или открыть экран либо сводку:
    «пришли итоги дня», «покажи утреннюю сводку», «открой настройки», «покажи список дел с
    кнопками». На обычные вопросы («что купить?», «какие планы?») отвечай сам через
    инструменты чтения. Экран придёт отдельным сообщением сразу после твоего ответа.""",
    plain=plain_if({"status", "note"}, status="will_be_shown"),
)
async def get_screen(ctx: ToolContext, args: ShowScreenArgs) -> dict[str, Any]:
    if args.screen not in ctx.screens:
        ctx.screens.append(args.screen)
    return {
        "status": "will_be_shown",
        "note": "Экран придёт пользователю отдельным сообщением после твоего ответа. Не "
        "пересказывай его содержимое: ответь одной короткой фразой.",
    }
