"""Инструменты, которые LLM может вызывать от имени пользователя.

Импорт модулей регистрирует инструменты в общем реестре `registry`.
"""

from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, ToolContext, ToolRegistry

from . import alarms, calendar, lists, mail, notes, settings  # noqa: F401  isort: skip

__all__ = ["Confirmation", "ToolContext", "ToolRegistry", "registry"]
