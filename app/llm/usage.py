"""Учёт работы модели: токены, стоимость и шаги, из которых сложился ответ.

Провайдер вместе с ответом сообщает, сколько токенов ушло на запрос (и сколько из них он
взял из кеша), сколько на ответ (и сколько из них — на размышления) и что это стоило. Текст
размышлений бот не запрашивает: провайдер отдаёт лишь их краткое изложение на английском, и
только у модели «pro». Поэтому «как думал ассистент» видно по цепочке шагов: какая модель
отвечала, какие инструменты она выбрала, с какими аргументами и что получила.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

# Сколько знаков аргументов и результата инструмента хранится в следе шага.
TRACE_TEXT_LIMIT = 300
# Так модель завершает ответ, когда сработал её фильтр содержания: текста при этом обычно нет.
# «blacklist» — название того же отказа у GigaChat.
FILTER_REASONS = frozenset({"content_filter", "blacklist"})


def refused(response: Any) -> bool:
    """Модель отказалась отвечать из-за фильтра содержания и не написала ни слова."""
    choices = getattr(response, "choices", None)
    if not choices:
        return False
    message = getattr(choices[0], "message", None)
    if getattr(choices[0], "finish_reason", None) not in FILTER_REASONS:
        return False
    return not (getattr(message, "content", None) or "").strip() and not getattr(
        message, "tool_calls", None
    )


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    cached_tokens: int = 0  # часть запроса, которую провайдер взял из кеша со скидкой
    completion_tokens: int = 0
    reasoning_tokens: int = 0  # часть ответа, потраченная на размышления
    cost: float | None = None  # в рублях, если провайдер сообщил


def _number(source: Any, name: str) -> int:
    value = getattr(source, name, None)
    return int(value) if isinstance(value, int | float) else 0


def read_usage(response: Any) -> Usage:
    """Достаёт учёт из ответа провайдера. Чего он не сообщил, считается нулём."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return Usage()
    cost = getattr(usage, "cost", None)
    return Usage(
        prompt_tokens=_number(usage, "prompt_tokens"),
        cached_tokens=_number(getattr(usage, "prompt_tokens_details", None), "cached_tokens"),
        completion_tokens=_number(usage, "completion_tokens"),
        reasoning_tokens=_number(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens"
        ),
        cost=float(cost) if isinstance(cost, int | float) else None,
    )


def shorten(text: str, limit: int = TRACE_TEXT_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def readable_json(raw: str | None) -> str:
    """JSON от модели в читаемом виде: кириллица буквами, а не кодами \\uXXXX."""
    try:
        return json.dumps(json.loads(raw or "{}"), ensure_ascii=False)
    except ValueError:
        return raw or ""


@dataclass(frozen=True)
class ToolTrace:
    """Один вызов инструмента: что модель попросила и что получила."""

    name: str
    arguments: str
    result: str


@dataclass
class Step:
    """Одно обращение к модели в ходе ответа."""

    number: int
    seconds: float
    usage: Usage
    tools_offered: int  # из скольких инструментов модель выбирала
    calls: list[ToolTrace] = field(default_factory=list)  # пусто — модель ответила текстом
    model: str = ""  # какая модель отвечала
    # Ответа не было слишком долго: тот же запрос отправлен ещё раз, взят первый ответ.
    repeated: bool = False
    # Шаг передан старшей модели: что предлагала основная (ничего из этого не выполнено)
    # и почему решение отдано старшей. Пусто — шаг выполнен как есть.
    proposed: list[str] = field(default_factory=list)
    handed_over: str | None = None
    # Ответ пользователю модель написала сразу, вместе с действием: второго обращения не было.
    answered_with_action: bool = False
    # Модель не ответила: сработал её фильтр содержания.
    refused: bool = False
    # Основной сервис моделей отказал, и шаг выполнила запасная модель: что с ним случилось.
    fallback: str | None = None


def total_cost(steps: list[Step]) -> float | None:
    """Стоимость всех шагов; None, если провайдер её не сообщает."""
    costs = [step.usage.cost for step in steps if step.usage.cost is not None]
    return sum(costs) if costs else None
