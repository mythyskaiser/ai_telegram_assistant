"""Кнопки следующего шага под ответом ассистента.

Какие кнопки предложить, решает код по тому, что ассистент только что сделал: записал
событие — «Напомнить за час» и «Отменить», добавил третье дело — «Разложить по времени».
Модель в этом не участвует, поэтому подсказки предсказуемы и ничего не стоят. Это кнопки,
а не сообщения: не нужна — её просто не нажимают.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot.keyboards import NewsCb, NextCb
from app.db.models import User
from app.deps import Deps
from app.llm.agent import AgentReply, ToolCall
from app.services import actions, lists
from app.services.users import now_for
from app.timeutils import utcnow

# Больше трёх кнопок под ответом — уже меню, а не подсказка.
MAX_BUTTONS = 3
ACTION_KIND = "next_event"
FOOD_ACTION = "next_food"
# Текст будильника без дела: его незачем делать настойчивым.
PLAIN_ALARM = "Будильник"
REMIND_BEFORE = dt.timedelta(hours=1)
# Сколько открытых дел должно накопиться, чтобы предложить разложить их по времени.
PLAN_FROM_TODOS = 3
# Фразы, которые кнопка отправляет ассистенту от имени человека.
PHRASES = {"plan": "Разложи мои дела на завтра по времени"}


@dataclass(frozen=True)
class Step:
    key: str  # название подсказки — для статистики показов и нажатий
    label: str
    callback: str


def _screen(name: str, label: str) -> Step:
    return Step(f"screen:{name}", label, NextCb(action="screen", ref=name).pack())


def _can_remind(event: dict[str, Any], user: User, on: set[str]) -> bool:
    """Есть ли смысл предлагать напоминание за час до только что созданного события."""
    if "alarms" not in on or event.get("all_day") or "start" not in event:
        return False
    if user.event_reminders_enabled and user.reminder_lead_minutes == 60:
        return False  # бот и так напомнит об этом событии за час
    start = dt.datetime.fromisoformat(event["start"])
    return start - now_for(user) > REMIND_BEFORE + dt.timedelta(minutes=5)


async def _can_plan(deps: Deps, session: AsyncSession, user: User, on: set[str]) -> bool:
    if "plan" not in on or not deps.google.configured or len(user.calendars) < 2:
        return False
    if await deps.google.account(session, user.id) is None:
        return False
    return len(await lists.get_items(session, user.id, "todo")) >= PLAN_FROM_TODOS


def _viewed_only_today(calls: list[ToolCall], today: dt.date) -> bool:
    """Человек спросил про сегодняшние планы и ничего не менял."""
    if not calls or any(call.name != "get_calendar_events" for call in calls):
        return False
    day = today.isoformat()
    return all(call.result.get("date_from") == call.result.get("date_to") == day for call in calls)


async def suggest(deps: Deps, session: AsyncSession, user: User, reply: AgentReply) -> list[Step]:
    """Кнопки следующего шага для этого ответа, от самой уместной."""
    if reply.confirmations:
        return []  # под ответом уже есть вопрос с кнопками — второй ряд только запутает
    calls = [call for call in reply.calls if "error" not in call.result]
    names = {call.name for call in calls}
    on = features.active_keys(user, utcnow())
    steps: list[Step] = []

    created = [
        call.result["event"]
        for call in calls
        if call.name == "create_calendar_event" and "event" in call.result
    ]
    if len(created) == 1:
        event = created[0]
        action = await actions.create(
            session,
            user.id,
            ACTION_KIND,
            {key: event.get(key) for key in ("id", "calendar", "title", "start")},
        )
        if _can_remind(event, user, on):
            steps.append(
                Step(
                    "remind_hour",
                    "🔔 Напомнить за час",
                    NextCb(action="remind", ref=action.id).pack(),
                )
            )
        steps.append(Step("undo_event", "↩️ Отменить", NextCb(action="undo", ref=action.id).pack()))
    logged = [
        entry
        for call in calls
        if call.name == "log_food"
        for entry in call.result.get("logged", [])
    ]
    if logged:
        # Оценка по фото грубая, поэтому убрать или поправить запись можно в одно нажатие.
        pending = await actions.create(session, user.id, FOOD_ACTION, {"entries": logged})
        steps += [
            Step("food_undo", "🗑 Убрать", NextCb(action="food_undo", ref=pending.id).pack()),
            Step("food_fix", "✏️ Исправить", NextCb(action="food_fix", ref=pending.id).pack()),
            _screen("food", "🍽 За сегодня"),
        ]
    elif names & {"log_weight", "edit_food_entry", "set_calorie_goal"}:
        steps.append(_screen("food", "🍽 Дневник"))
    if "add_todo" in names:
        if await _can_plan(deps, session, user, on):
            steps.append(
                Step("plan_day", "🗓 Разложить по времени", NextCb(action="say", ref="plan").pack())
            )
        else:
            steps.append(_screen("todo", "✅ Список дел"))
    if names & {"add_to_shopping_list", "mark_shopping_done"}:
        steps.append(_screen("shopping", "🛒 Список покупок"))
    alarms = [
        call.result["alarm"]
        for call in calls
        if call.name == "set_alarm" and "alarm" in call.result
    ]
    if len(alarms) == 1 and not alarms[0].get("persistent") and alarms[0]["text"] != PLAIN_ALARM:
        # Напоминание о деле можно сделать настойчивым одним нажатием; будильнику это ни к чему.
        steps.append(
            Step(
                "make_persistent",
                "🔁 Сделать настойчивым",
                NextCb(action="nag", ref=str(alarms[0]["id"])).pack(),
            )
        )
    if alarms:
        steps.append(_screen("alarms", "⏰ Все будильники"))
    if names & {"start_habit_tracking", "mark_habit_done"}:
        steps.append(_screen("habits", "🔥 Привычки"))
    if "add_important_date" in names:
        steps.append(_screen("dates", "🎂 Все даты"))
    if "save_note" in names:
        steps.append(_screen("notes", "📝 Заметки"))
    if any(call.name == "add_news_channels" and call.result.get("added") for call in calls):
        steps.append(Step("digest_now", "📰 Сводка сейчас", NewsCb(action="digest").pack()))
    if "create_web_subscription" in names:
        steps.append(_screen("subscriptions", "🔎 Мои сводки"))
    if _viewed_only_today(calls, now_for(user).date()):
        steps.append(_screen("tomorrow", "🌅 А завтра?"))
    return steps[:MAX_BUTTONS]


def keyboard(steps: list[Step]) -> InlineKeyboardMarkup | None:
    if not steps:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=step.label, callback_data=step.callback) for step in steps]
        ]
    )
