"""Заморозка функций в самом боте: экран /features и отказ на обращение к замороженному."""

from __future__ import annotations

import datetime as dt

from aiogram import Bot
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, Update

from app import features
from app.bot.formatting import esc
from app.bot.keyboards import (
    CALLBACK_FEATURES,
    MENU_FEATURES,
    feature_on_keyboard,
    features_keyboard,
    main_menu,
)
from app.db.models import User
from app.features import Feature
from app.services.users import tz_of
from app.timeutils import MONTHS_GEN, utcnow

HINT = (
    "<i>Нажми на функцию, чтобы заморозить её или вернуть. Замороженная пропадает из меню и "
    "сообщений и не присылает напоминаний; данные сохраняются. Можно и словами: «заморозь "
    "привычки до понедельника».</i>"
)


# Отметка работающей функции. Не «✅»: это значок функции «Дела», рядом они сливались бы.
ACTIVE_MARK = "🟢"


def names(items: list[Feature]) -> str:
    return ", ".join(f"«{item.title}»" for item in items)


def until_label(until: dt.datetime | None, user: User) -> str:
    """«до 7 декабря» для заморозки на срок; пусто — для бессрочной."""
    if until is None:
        return ""
    local = until.astimezone(tz_of(user))
    return f"до {local.day} {MONTHS_GEN[local.month - 1]}"


def features_view(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Экран функций: что работает, что заморожено и что стоит без нужной функции."""
    now = utcnow()
    frozen = features.frozen_until(user, now)
    waiting = features.missing_requirements(user, now)
    lines = ["🧩 <b>Функции</b>", ""]
    states = []
    for feature in features.FEATURES:
        title = f"{feature.emoji} {esc(feature.title)}"
        if feature.key in frozen:
            mark = "❄️"
            term = until_label(frozen[feature.key], user)
            lines.append(f"❄️ {title} — {term or 'заморожено'}")
        elif feature.key in waiting:
            mark = "⏸"
            needs = ", ".join(item.title.lower() for item in waiting[feature.key])
            lines.append(f"⏸ {title} — не хватает: {esc(needs)}")
        else:
            mark = ACTIVE_MARK
            lines.append(f"{ACTIVE_MARK} {title}")
        states.append((feature.key, mark, feature.title))
    lines += ["", HINT]
    return "\n".join(lines), features_keyboard(states)


def target(update: Update) -> str | None:
    """К какой функции обращается человек командой, кнопкой меню или кнопкой под сообщением."""
    if update.callback_query is not None:
        parts = (update.callback_query.data or "").split(":")
        if parts[0] == "ls" and len(parts) > 1:
            return parts[1] if parts[1] in features.BY_KEY else None  # shopping | todo
        return CALLBACK_FEATURES.get(parts[0])
    message = update.message
    if message is None or not message.text:
        return None
    if message.text.startswith("/"):
        owner = features.owner_of_command(message.text[1:].split()[0].split("@")[0])
        return owner.key if owner else None
    return MENU_FEATURES.get(message.text)


def blocked(update: Update, user: User) -> Feature | None:
    """Функция, к которой обратились, если она сейчас не работает."""
    key = target(update)
    if key is None or features.is_on(user, key):
        return None
    return features.BY_KEY[key]


def refusal(feature: Feature, user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Что ответить на обращение к неработающей функции и какой кнопкой её вернуть."""
    now = utcnow()
    waiting = features.missing_requirements(user, now).get(feature.key)
    if waiting:
        text = (
            f"⏸ «{esc(feature.title)}» сейчас не работает: заморожено {esc(names(waiting))}. "
            "Включить?"
        )
        return text, feature_on_keyboard(feature.key, "Включить всё нужное")
    term = until_label(features.frozen_until(user, now).get(feature.key), user)
    term = f" {term}" if term else ""
    text = f"❄️ Функция «{esc(feature.title)}» заморожена{term}. Данные на месте."
    return text, feature_on_keyboard(feature.key, "Включить")


async def refuse(update: Update, feature: Feature, user: User) -> None:
    text, keyboard = refusal(feature, user)
    if isinstance(update.message, Message):
        await update.message.answer(text, reply_markup=keyboard)
    elif isinstance(update.callback_query, CallbackQuery):
        await update.callback_query.answer(
            f"Функция «{feature.title}» заморожена. Включить — /features", show_alert=True
        )


MENU_UPDATED = "⌨️ Обновил кнопки меню."


def menu_keys(user: User) -> frozenset[str]:
    """Работающие функции, у которых есть кнопка в нижнем меню."""
    return frozenset(features.active_keys(user, utcnow()) & set(MENU_FEATURES.values()))


async def refresh_menu(bot: Bot, user: User, before: frozenset[str]) -> None:
    """Присылает нижнее меню заново, если с момента `before` его кнопки изменились.

    Telegram меняет нижнее меню только вместе с новым сообщением бота.
    """
    if menu_keys(user) != before:
        active = features.active_keys(user, utcnow())
        await bot.send_message(user.id, MENU_UPDATED, reply_markup=main_menu(active))


def needed_keys(key: str) -> list[str]:
    """Сама функция и всё, без чего она не работает (по цепочке)."""
    found = [key]
    for required in features.BY_KEY[key].requires:
        for item in needed_keys(required):
            if item not in found:
                found.append(item)
    return found
