"""Инструменты, которые LLM может вызывать от имени пользователя.

Импорт модулей регистрирует инструменты в общем реестре `registry`.
"""

from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, ToolContext, ToolRegistry

# Порядок импорта задаёт порядок инструментов в запросе к модели, и он важен. Когда список
# открывал set_alarm, модель при нескольких одновременных вызовах время от времени добавляла
# лишний будильник (5 запросов из 12 на openai/gpt-6-luna-pro). Со списком, который начинается
# с чтения календаря, лишних вызовов не было. Поэтому сначала идут инструменты чтения.
# Инструменты функций «по желанию» (калории) стоят последними: порядок остальных, на котором
# проверено поведение модели, от них не зависит.
from . import (  # noqa: F401  isort: skip
    calendar,
    mail,
    weather,
    screens,
    lists,
    notes,
    dates,
    habits,
    memory,
    planning,
    alarms,
    settings,
    menu,
    web,
    places,
    news,
    waiting,
    leisure,
    rules,
    feedback,
    nutrition,
    friends,
    booking,
)

__all__ = ["Confirmation", "ToolContext", "ToolRegistry", "registry"]
