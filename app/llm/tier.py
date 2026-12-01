"""Ускоренный тариф провайдера: тот же запрос к той же модели, но без очереди.

Замер 1 декабря 2026 года, обычный и ускоренный тариф по очереди: просьба из двух обращений
на gpt-6-luna заняла 5,9 с и 3,6 с, на gpt-6-luna-pro — 11,1 с и 7,7 с. Разброс на ускоренном
тоже меньше: на обычном отдельные обращения зависали на 12–56 с.

Тариф — пожелание, а не условие работы. Если провайдер или модель его не принимают, запрос
тут же повторяется без него, а отказ запоминается на несколько минут, чтобы не платить
лишним обращением за каждую реплику.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import openai

log = logging.getLogger(__name__)

# Столько секунд после отказа запросы к этой модели идут на обычном тарифе.
REFUSAL_MEMORY = 600.0
# Ответы, которыми провайдер отклоняет сам запрос, а не сообщает о своей поломке.
_REFUSAL_CODES = frozenset({400, 403, 404, 422})


class ServiceTier:
    """Отправляет запросы к модели на заданном тарифе и откатывается на обычный при отказе."""

    def __init__(self, name: str = "") -> None:
        self._name = name.strip()
        self._refused_until: dict[str, float] = {}

    @property
    def name(self) -> str:
        return self._name

    def _wanted(self, model: str) -> bool:
        return bool(self._name) and time.monotonic() >= self._refused_until.get(model, 0.0)

    async def create(self, client: Any, **request: Any) -> Any:
        """Запрос к модели: на ускоренном тарифе, если он задан и модель его принимает."""
        model = str(request.get("model", ""))
        if not self._wanted(model):
            return await client.chat.completions.create(**request)
        try:
            return await client.chat.completions.create(**request, service_tier=self._name)
        except openai.APIStatusError as exc:
            if exc.status_code not in _REFUSAL_CODES:
                raise
            # Отклонён сам запрос. Если дело в тарифе, без него он пройдёт; если нет — тот же
            # отказ придёт ещё раз и уйдёт выше как обычная ошибка.
            response = await client.chat.completions.create(**request)
            self._refused_until[model] = time.monotonic() + REFUSAL_MEMORY
            log.warning(
                "модель %s не приняла тариф «%s» (ошибка %s): %d мин работаю на обычном",
                model, self._name, exc.status_code, int(REFUSAL_MEMORY // 60),
            )  # fmt: skip
            return response
