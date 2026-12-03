"""Какой модели доверить шаг: основной или старшей.

Основная модель быстрая и почти всегда права, но изредка делает лишнее действие. Старшая
вдвое медленнее и аккуратнее. Поэтому первой отвечает основная, а бот до выполнения смотрит,
что она предложила. Простое — чтение и обычные действия в одной области — выполняется сразу.
Сложное решает старшая модель: её просят заново, и выполняется уже её ответ. Ничего из
предложенного основной моделью к этому моменту не выполнено, так что передача безопасна.

Сложным считается:

* действие, где ошибку трудно исправить или она касается других людей и денег;
* действия сразу в нескольких областях («добавь бахилы и напомни взять паспорт») — и когда
  они названы в одном шаге, и когда вторая область появляется в следующем.

Просьбу с фото или файлом старшая модель получает сразу: это решает агент, а не этот модуль.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from app import features

# Инструменты, которые ничего не меняют: только читают данные или показывают экран и кнопку.
READ_TOOLS: frozenset[str] = frozenset(
    {
        "get_calendar_events",
        "find_free_slots",
        "get_unread_emails",
        "get_weather",
        "get_shopping_list",
        "get_todo_list",
        "find_notes",
        "list_important_dates",
        "list_habits",
        "list_alarms",
        "list_web_subscriptions",
        "get_food_log",
        "find_time_with_friend",
        "get_screen",
        "offer_web_search",
        "search_web",
        "list_waiting",
        "list_leisure",
        "list_rules",
        "find_salon",
        "find_booking_slots",
        "find_places",
    }
)

# Действия, где ошибка дорого стоит: чужое время, существующие события, деньги, история.
CAREFUL_TOOLS: frozenset[str] = frozenset(
    {
        "update_calendar_event",
        "delete_calendar_event",
        "propose_day_plan",
        "propose_meeting",
        "invite_friend",
        "send_feedback",
        "create_web_subscription",
        "forget_conversation",
        # Правило работает без присмотра: условие и действия должны быть поняты точно.
        "create_rule",
        # Запись в салон занимает время мастера: салон, услуга и час должны быть поняты точно.
        "propose_booking",
        "move_booking",
        "cancel_booking",
    }
)

_FEATURE_OF: dict[str, str] = {
    tool: feature.key for feature in features.FEATURES for tool in feature.tools
}


def area_of(tool: str) -> str:
    """Область, которую меняет инструмент: функция бота либо сам инструмент, если он общий."""
    return _FEATURE_OF.get(tool, tool)


def action_areas(tools: Sequence[str]) -> set[str]:
    """Области, в которых эти вызовы что-то меняют. Чтение областью не считается."""
    return {area_of(tool) for tool in tools if tool not in READ_TOOLS}


# Основная модель не ответила из-за своего фильтра содержания: отвечает старшая.
REFUSED = "основная модель отказалась отвечать: сработал её фильтр содержания"


def why_strong(tools: Sequence[str], acted: Collection[str] = ()) -> str | None:
    """Причина передать шаг старшей модели; None — основная справится сама.

    `tools` — что модель предложила вызвать в этом шаге, `acted` — области, в которых в этом
    ходе уже что-то изменено.
    """
    careful = [tool for tool in tools if tool in CAREFUL_TOOLS]
    if careful:
        return f"действие, где ошибка дорого стоит ({', '.join(dict.fromkeys(careful))})"
    if len(action_areas(tools) | set(acted)) >= 2:
        return "действия сразу в нескольких областях"
    return None
