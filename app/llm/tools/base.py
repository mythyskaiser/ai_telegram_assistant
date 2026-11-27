"""Общий реестр инструментов и типы аргументов, которые используют несколько модулей."""

from __future__ import annotations

from typing import Literal

from app.llm.tools.registry import ToolRegistry

registry = ToolRegistry()

CalendarKey = Literal["work", "family"]
