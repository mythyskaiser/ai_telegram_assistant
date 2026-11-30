"""Справочник функций бота.

Каждая функция описана здесь один раз: как она называется для человека, какие инструменты
получает модель, пока функция включена, и без каких других функций она работать не может.
По этому списку согласованно работают заморозка функций, набор инструментов в запросе к
модели и статистика использования — названия и поведение везде одни и те же.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from app.db.models import User


@dataclass(frozen=True)
class Feature:
    key: str
    title: str  # как функция называется для человека
    emoji: str
    # Инструменты, которые модель получает, пока функция включена.
    tools: tuple[str, ...] = ()
    # Функции, без которых эта работать не может: заморозили календарь — нет и плана дня.
    requires: tuple[str, ...] = ()


FEATURES: tuple[Feature, ...] = (
    Feature(
        "calendar",
        "Календарь",
        "📅",
        (
            "get_calendar_events",
            "create_calendar_event",
            "update_calendar_event",
            "delete_calendar_event",
            "find_free_slots",
        ),
    ),
    Feature("mail", "Почта", "📬", ("get_unread_emails",)),
    Feature(
        "contacts",
        "Важные отправители",
        "✉️",
        ("add_mail_contacts", "remove_mail_contacts"),
        requires=("mail",),
    ),
    Feature("weather", "Погода", "🌤", ("get_weather",)),
    Feature(
        "shopping",
        "Покупки",
        "🛒",
        (
            "get_shopping_list",
            "add_to_shopping_list",
            "mark_shopping_done",
            "remove_from_shopping_list",
        ),
    ),
    Feature("todo", "Дела", "✅", ("get_todo_list", "add_todo", "mark_todo_done", "remove_todo")),
    Feature("plan", "План дня", "🗓", ("propose_day_plan",), requires=("calendar", "todo")),
    Feature(
        "alarms", "Будильники и напоминания", "⏰", ("set_alarm", "list_alarms", "cancel_alarm")
    ),
    Feature("notes", "Заметки", "📝", ("save_note", "find_notes", "delete_note")),
    Feature("memory", "Память обо мне", "🧠", ("remember_fact", "forget_fact")),
    Feature(
        "dates",
        "Важные даты",
        "🎂",
        ("add_important_date", "list_important_dates", "delete_important_date"),
    ),
    Feature(
        "habits",
        "Привычки",
        "🔥",
        ("start_habit_tracking", "list_habits", "mark_habit_done", "remove_habit"),
    ),
    Feature(
        "web",
        "Поиск в интернете",
        "🔎",
        (
            "offer_web_search",
            "create_web_subscription",
            "list_web_subscriptions",
            "delete_web_subscription",
        ),
    ),
    Feature(
        "news",
        "Новости из каналов",
        "📰",
        ("add_news_channels", "remove_news_channels", "make_news_digest"),
    ),
)

# Инструменты, которые есть всегда: через них человек управляет самим ассистентом.
ALWAYS_ON_TOOLS: frozenset[str] = frozenset(
    {"get_screen", "update_settings", "forget_conversation", "send_feedback"}
)

BY_KEY: dict[str, Feature] = {feature.key: feature for feature in FEATURES}
_TOOL_OWNER: dict[str, Feature] = {tool: f for f in FEATURES for tool in f.tools}


def owner_of(tool: str) -> Feature | None:
    """Функция, которой принадлежит инструмент; None — инструмент доступен всегда."""
    return _TOOL_OWNER.get(tool)


def dependents(key: str) -> list[Feature]:
    """Функции, которые перестанут работать, если заморозить эту (со всей цепочкой)."""
    found: list[Feature] = []
    stack = [key]
    while stack:
        current = stack.pop()
        for feature in FEATURES:
            if current in feature.requires and feature not in found:
                found.append(feature)
                stack.append(feature.key)
    return found


def frozen_keys(user: User, now: dt.datetime) -> set[str]:
    """Функции, которые человек заморозил сам. Заморозка «до даты» кончается без напоминаний."""
    frozen = set()
    for key, until in (user.frozen_features or {}).items():
        if key not in BY_KEY:
            continue
        if until is not None and dt.datetime.fromisoformat(until) <= now:
            continue  # срок заморозки истёк
        frozen.add(key)
    return frozen


def active_keys(user: User, now: dt.datetime) -> set[str]:
    """Функции, которые сейчас работают: не заморожены сами и не лишены нужных им функций."""
    active = set(BY_KEY) - frozen_keys(user, now)
    changed = True
    while changed:
        changed = False
        for feature in FEATURES:
            if feature.key in active and not set(feature.requires) <= active:
                active.discard(feature.key)
                changed = True
    return active


def missing_requirements(user: User, now: dt.datetime) -> dict[str, list[Feature]]:
    """Функции, которые человек не замораживал, но которые стоят: чего им не хватает."""
    frozen = frozen_keys(user, now)
    active = active_keys(user, now)
    return {
        feature.key: [BY_KEY[key] for key in feature.requires if key not in active]
        for feature in FEATURES
        if feature.key not in active and feature.key not in frozen
    }


def allowed_tools(user: User, now: dt.datetime) -> set[str]:
    """Инструменты, которые модель получает для этого человека."""
    active = active_keys(user, now)
    return set(ALWAYS_ON_TOOLS) | {tool for f in FEATURES if f.key in active for tool in f.tools}
