"""Заморозка функций: экран /features и его кнопки."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import freeze
from app.bot.formatting import esc
from app.bot.keyboards import FeatureCb, feature_choice_keyboard
from app.bot.sending import edit_or_ignore, menu_state, refresh_menu
from app.db.models import User
from app.services import freezing
from app.services.freezing import Outcome
from app.timeutils import utcnow

router = Router(name="features")


@router.message(Command("features"))
async def cmd_features(message: Message, user: User) -> None:
    text, keyboard = freeze.features_view(user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(FeatureCb.filter())
async def on_feature(
    query: CallbackQuery, callback_data: FeatureCb, session: AsyncSession, user: User
) -> None:
    feature = features.BY_KEY.get(callback_data.key)
    if feature is None:
        await query.answer()
        return
    now = utcnow()
    action = callback_data.action
    menu_before = menu_state(user)
    frozen = features.frozen_keys(user, now)
    waiting = features.missing_requirements(user, now)

    if action == "toggle" and feature.key not in frozen and feature.key in waiting:
        # Функцию не замораживали — она стоит, потому что заморожено то, что ей нужно.
        text = (
            f"⏸ «{esc(feature.title)}» не работает: заморожено "
            f"{esc(freeze.names(waiting[feature.key]))}. Включить?"
        )
        await edit_or_ignore(query, text, feature_choice_keyboard(feature.key, "need", "Включить"))
        await query.answer()
        return

    if action == "toggle" and feature.key not in frozen:
        active = features.active_keys(user, now)
        stops = [f for f in features.dependents(feature.key) if f.key in active]
        if stops:
            # Перед заморозкой говорим, что остановится вместе с функцией.
            text = (
                f"Вместе с функцией «{esc(feature.title)}» перестанут работать: "
                f"{esc(freeze.names(stops))}. Данные сохранятся. Заморозить?"
            )
            keyboard = feature_choice_keyboard(feature.key, "freeze", "❄️ Заморозить")
            await edit_or_ignore(query, text, keyboard)
            await query.answer()
            return
        action = "freeze"

    outcome: Outcome | None = None
    notice = ""
    if action == "freeze":
        outcome = await freezing.apply(session, user, freeze=[feature.key])
        notice = f"«{feature.title}»: заморожено"
    elif action == "toggle":  # функция была заморожена — возвращаем
        first_time = feature.key in features.not_enabled(user)
        outcome = await freezing.apply(session, user, unfreeze=[feature.key])
        still = outcome.waiting.get(feature.key)
        if still:
            notice = f"Включил, но не хватает: {freeze.names(still)}"
        elif first_time:
            notice = f"«{feature.title}» включено"
        else:
            notice = f"«{feature.title}» снова работает"
    elif action in ("need", "on"):
        first_time = feature.key in features.not_enabled(user)
        outcome = await freezing.apply(session, user, unfreeze=freeze.needed_keys(feature.key))
        notice = f"«{feature.title}» {'включено' if first_time else 'снова работает'}"

    if action == "on":
        # Кнопка под сообщением «функция заморожена»: экран функций здесь не нужен.
        await edit_or_ignore(query, f"✅ {esc(notice)}.")
    else:
        text, keyboard = freeze.features_view(user)
        await edit_or_ignore(query, text, keyboard)
    await query.answer(notice[:190] or None)
    if query.bot is not None:
        await refresh_menu(query.bot, user, menu_before)
