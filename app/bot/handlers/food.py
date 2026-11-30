"""Дневник калорий: команда /food, выбор части блюда и удаление записей кнопками."""

from __future__ import annotations

import datetime as dt

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import food
from app.bot.keyboards import FoodCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.llm.tools.nutrition import PORTION_ACTION
from app.services import actions, history, nutrition
from app.services.nutrition import NewFood, NutritionError

router = Router(name="food")

# Как называть выбранную часть в записи и в ответе.
PART_NAMES = {25: "четверть", 50: "половину", 100: "всё"}
PART_SUFFIX = {25: " (четверть)", 50: " (половина)", 100: ""}
OUTDATED = "Вопрос устарел. Напиши, сколько ты съел, — запишу."


@router.message(Command("food"))
async def cmd_food(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await food.food_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(FoodCb.filter(F.action == "portion"))
async def on_portion(
    query: CallbackQuery, callback_data: FoodCb, session: AsyncSession, user: User
) -> None:
    """Человек выбрал, какую часть блюда записать."""
    percent = callback_data.value
    action = await actions.pop(session, callback_data.ref, user.id, PORTION_ACTION)
    if action is None or percent not in PART_NAMES:
        await drop_keyboard(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    day = dt.date.fromisoformat(action.payload["day"])
    items = [
        NewFood(
            title=f"{item['title']}{PART_SUFFIX[percent]}",
            kcal=max(1, round(item["kcal"] * percent / 100)),
            grams=round(item["grams"] * percent / 100) if item.get("grams") else None,
        )
        for item in action.payload["items"]
    ]
    try:
        created = await nutrition.add_food(session, user.id, day, items)
    except NutritionError as exc:
        await query.answer(str(exc)[:190], show_alert=True)
        return
    total = await nutrition.day_total(session, user.id, day)
    lines = [f"🍽 Записал {PART_NAMES[percent]}:"]
    lines += [food.entry_line(entry) for entry in created]
    lines.append(f"За день: {food.total_line(total, user.calorie_goal)}")
    await edit_or_ignore(query, "\n".join(lines))
    await query.answer()
    names = "; ".join(f"{entry.title} — {entry.kcal} ккал (id {entry.id})" for entry in created)
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь выбрал кнопкой, какую часть блюда записать: "
                f"{PART_NAMES[percent]}. В дневник калорий записано: {names}. За день "
                f"{total} ккал.)",
            }
        ],
    )


@router.callback_query(FoodCb.filter(F.action == "drop"))
async def on_drop(
    query: CallbackQuery, callback_data: FoodCb, session: AsyncSession, user: User
) -> None:
    removed = await nutrition.remove_entries(session, user.id, [callback_data.value])
    text, keyboard = await food.food_view(session, user)
    await edit_or_ignore(query, text, keyboard)
    if not removed:
        await query.answer("Этой записи уже нет")
        return
    entry = removed[0]
    await query.answer(f"Убрал: {entry.title}"[:190])
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь убрал кнопкой запись дневника калорий: "
                f"{entry.title} — {entry.kcal} ккал.)",
            }
        ],
    )
