"""Справочник функций бота.

Каждая функция описана здесь один раз: как она называется для человека, какие инструменты
получает модель, пока функция включена, и без каких других функций она работать не может.
По этому списку согласованно работают заморозка функций, набор инструментов в запросе к
модели и статистика использования — названия и поведение везде одни и те же.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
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
    # Команды бота, которые открывают экран этой функции и без неё не имеют смысла.
    commands: tuple[str, ...] = ()
    # Функция выключена, пока человек сам её не включит: например, дневник калорий нужен
    # не всем, а его инструменты удлиняли бы каждый запрос к модели.
    opt_in: bool = False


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
        commands=("week",),
    ),
    Feature("mail", "Почта", "📬", ("get_unread_emails",), commands=("mail",)),
    Feature(
        "contacts",
        "Важные отправители",
        "✉️",
        ("add_mail_contacts", "remove_mail_contacts"),
        requires=("mail",),
        commands=("contacts",),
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
        commands=("shop",),
    ),
    Feature(
        "todo",
        "Дела",
        "✅",
        ("get_todo_list", "add_todo", "mark_todo_done", "remove_todo"),
        commands=("todo",),
    ),
    Feature("plan", "План дня", "🗓", ("propose_day_plan",), requires=("calendar", "todo")),
    Feature(
        "alarms",
        "Будильники и напоминания",
        "⏰",
        ("set_alarm", "list_alarms", "cancel_alarm"),
        commands=("alarms",),
    ),
    Feature(
        "notes", "Заметки", "📝", ("save_note", "find_notes", "delete_note"), commands=("notes",)
    ),
    Feature("memory", "Память обо мне", "🧠", ("remember_fact", "forget_fact"), commands=("me",)),
    Feature(
        "dates",
        "Важные даты",
        "🎂",
        ("add_important_date", "list_important_dates", "delete_important_date"),
        commands=("dates",),
    ),
    Feature(
        "habits",
        "Привычки",
        "🔥",
        ("start_habit_tracking", "list_habits", "mark_habit_done", "remove_habit"),
        commands=("habits",),
    ),
    Feature(
        "web",
        "Поиск в интернете",
        "🔎",
        (
            "offer_web_search",
            "search_web",
            "create_web_subscription",
            "list_web_subscriptions",
            "delete_web_subscription",
        ),
        commands=("subs",),
    ),
    Feature("places", "Места рядом (2ГИС)", "📍", ("find_places",)),
    Feature(
        "news",
        "Новости из каналов",
        "📰",
        ("add_news_channels", "remove_news_channels", "make_news_digest"),
        commands=("news",),
    ),
    Feature(
        "waiting",
        "Жду ответа",
        "⏳",
        ("add_waiting", "list_waiting", "update_waiting"),
        commands=("waiting",),
    ),
    Feature(
        "leisure",
        "На свободное время",
        "🛋",
        ("add_leisure", "list_leisure", "close_leisure"),
        commands=("freetime",),
    ),
    Feature(
        "rules",
        "Правила «когда — сделай»",
        "⚡",
        ("create_rule", "list_rules", "delete_rule"),
        commands=("rules",),
    ),
    Feature(
        "friends",
        "Друзья и общее время",
        "🤝",
        ("invite_friend", "find_time_with_friend", "propose_meeting"),
        requires=("calendar",),
        commands=("friends",),
        opt_in=True,
    ),
    Feature(
        "booking",
        "Запись в салоны",
        "💈",
        (
            "find_salon",
            "find_booking_slots",
            "propose_booking",
            "move_booking",
            "cancel_booking",
            "set_booking_contact",
        ),
        commands=("bookings",),
        opt_in=True,
    ),
    Feature(
        "calories",
        "Калории и вес",
        "🍽",
        ("log_food", "get_food_log", "edit_food_entry", "log_weight", "set_calorie_goal"),
        commands=("food",),
        opt_in=True,
    ),
)

# Инструменты, которые есть всегда: через них человек управляет самим ассистентом.
ALWAYS_ON_TOOLS: frozenset[str] = frozenset(
    {"get_screen", "update_settings", "customize_menu", "forget_conversation", "send_feedback"}
)

BY_KEY: dict[str, Feature] = {feature.key: feature for feature in FEATURES}
_TOOL_OWNER: dict[str, Feature] = {tool: f for f in FEATURES for tool in f.tools}
_COMMAND_OWNER: dict[str, Feature] = {name: f for f in FEATURES for name in f.commands}
_STATS_ALIASES = {"today": "calendar", "tomorrow": "calendar"}


def owner_of(tool: str) -> Feature | None:
    """Функция, которой принадлежит инструмент; None — инструмент доступен всегда."""
    return _TOOL_OWNER.get(tool)


def owner_of_command(command: str) -> Feature | None:
    """Функция, экран которой открывает команда («week» → календарь)."""
    return _COMMAND_OWNER.get(command.lstrip("/").lower())


def stats_owner_of_command(command: str) -> Feature | None:
    """К какой функции отнести команду в статистике.

    Обзор дня (/today, /tomorrow) собран из нескольких функций и работает без календаря,
    но в статистике считается его использованием: это главный экран с событиями.
    """
    name = command.lstrip("/").lower()
    return owner_of_command(name) or BY_KEY.get(_STATS_ALIASES.get(name, ""))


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


def not_enabled(user: User) -> set[str]:
    """Функции «по желанию», которые человек ещё ни разу не включал."""
    enabled = set(user.enabled_features or [])
    return {feature.key for feature in FEATURES if feature.opt_in and feature.key not in enabled}


def frozen_by_person(user: User, now: dt.datetime) -> set[str]:
    """Функции, которые человек заморозил сам и срок заморозки которых ещё не вышел."""
    frozen = set()
    for key, until in (user.frozen_features or {}).items():
        if key not in BY_KEY:
            continue
        if until is not None and dt.datetime.fromisoformat(until) <= now:
            continue  # срок заморозки истёк
        frozen.add(key)
    return frozen


def frozen_keys(user: User, now: dt.datetime) -> set[str]:
    """Функции, которые сейчас выключены самим человеком.

    Это замороженные им функции (заморозка «до даты» кончается без напоминаний) и функции
    «по желанию», которые он ещё не включал.
    """
    return not_enabled(user) | frozen_by_person(user, now)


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


def is_on(user: User, key: str, now: dt.datetime | None = None) -> bool:
    """Работает ли функция у этого человека прямо сейчас."""
    return key in active_keys(user, now or dt.datetime.now(dt.UTC))


def freeze(user: User, keys: Iterable[str], until: dt.datetime | None = None) -> None:
    """Замораживает функции: они пропадают из меню и сообщений, данные остаются.

    `until` — момент, когда заморозка кончится сама; None — пока человек не включит.
    """
    frozen = dict(user.frozen_features or {})
    for key in keys:
        if key in BY_KEY:
            frozen[key] = until.isoformat() if until is not None else None
    user.frozen_features = frozen  # новый словарь: так ORM видит изменение


def unfreeze(user: User, keys: Iterable[str]) -> None:
    """Возвращает функции в работу; функцию «по желанию» этим же включают в первый раз."""
    frozen = dict(user.frozen_features or {})
    enabled = list(user.enabled_features or [])
    for key in keys:
        frozen.pop(key, None)
        if key in BY_KEY and BY_KEY[key].opt_in and key not in enabled:
            enabled.append(key)
    user.frozen_features = frozen
    user.enabled_features = enabled


def frozen_until(user: User, now: dt.datetime) -> dict[str, dt.datetime | None]:
    """Замороженные сейчас функции и до какого момента каждая (None — бессрочно)."""
    stored = user.frozen_features or {}
    return {
        key: dt.datetime.fromisoformat(stored[key]) if stored.get(key) else None
        for key in frozen_keys(user, now)
    }
