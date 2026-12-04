"""Запасной сервис моделей.

Обычно бот работает с одним сервисом (LLM_BASE_URL): через него идут и диалог, и сводка
новостей, и поиск в интернете. Если задан второй (LLM_BACKUP_*), роли делятся:

- основной сервис отвечает в диалоге основной моделью (LLM_MODEL);
- запасной делает всё остальное — старшая модель, сводка новостей, поиск в интернете, разбор
  писем для правил — и подменяет основную модель, когда основной сервис отказал: кончилась
  квота, сервис недоступен или не ответил вовремя.

Так диалог можно вести через сервис с ограниченной квотой или без нужных моделей (например,
без модели, которая понимает фото) и не потерять бота, когда квота закончится.

Проверочный запрос. Некоторые сервисы после простоя отвечают на первый запрос ошибкой и при
этом списывают с квоты и неудачные запросы — по размеру запроса, а он у бота большой: правила
и описания всех инструментов. Поэтому после простоя основному сервису сначала уходит
крошечный запрос: его отказ почти ничего не стоит, а настоящий запрос отправляется только
живому сервису.
"""

from __future__ import annotations

import asyncio
import logging
import time

import openai
from openai import AsyncOpenAI

from app.llm.tier import ServiceTier

log = logging.getLogger(__name__)

# Столько секунд после отказа основного сервиса диалог ведёт запасная модель; потом бот
# пробует основной снова. Меньше — чаще ждать отказа, больше — дольше не замечать, что
# сервис вернулся.
DOWN_MEMORY = 600.0
# Почему шаг выполнила запасная модель, когда основной сервис в этот раз даже не спрашивали.
RESTING = "он недавно отказал"
# То же, когда основной сервис не ответил на проверочный запрос.
PROBE_FAILED = "он не ответил на проверочный запрос"
# Проверочный запрос: сколько раз его отправить и сколько секунд ждать ответа.
PROBE_ATTEMPTS = 2
PROBE_TIMEOUT = 15.0


class Backup:
    """Запасной сервис и память о том, что основной сейчас не отвечает."""

    def __init__(
        self,
        client: AsyncOpenAI,
        *,
        model: str,
        tier: ServiceTier | None = None,
        memory: float = DOWN_MEMORY,
        probe_after: float = 0.0,
    ) -> None:
        """`memory` — сколько секунд после отказа не трогать основной сервис; 0 — до перезапуска
        бота. `probe_after` — после скольких секунд простоя основного сервиса перед настоящим
        запросом отправлять ему проверочный; 0 — не отправлять.
        """
        self.client = client
        self.model = model
        self.tier = tier or ServiceTier()
        self.memory = memory
        self.probe_after = probe_after
        self._down_until = 0.0
        self._failing = False
        self._answered_at = float("-inf")

    @property
    def main_down(self) -> bool:
        """Основной сервис недавно отказал: пока диалог ведёт запасная модель."""
        return time.monotonic() < self._down_until

    @property
    def probe_due(self) -> bool:
        """Основной сервис давно не отвечал: перед настоящим запросом его стоит проверить."""
        return self.probe_after > 0 and time.monotonic() - self._answered_at >= self.probe_after

    @property
    def rest(self) -> str:
        """Сколько основной сервис не будут трогать после отказа — словами, для журнала."""
        return f"{int(self.memory // 60)} мин" if self.memory > 0 else "до перезапуска бота"

    def main_failed(self) -> bool:
        """Запоминает отказ основного сервиса. True — до этого он работал исправно."""
        first = not self._failing
        self._failing = True
        self._down_until = time.monotonic() + self.memory if self.memory > 0 else float("inf")
        return first

    def main_answered(self) -> None:
        self._failing = False
        self._down_until = 0.0
        self._answered_at = time.monotonic()


async def alive(client: AsyncOpenAI, model: str) -> bool:
    """Проверочный запрос: отвечает ли сервис. Он крошечный, и его отказ почти ничего не стоит."""
    for attempt in range(1, PROBE_ATTEMPTS + 1):
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                await client.chat.completions.create(
                    model=model, messages=[{"role": "user", "content": "Привет"}], max_tokens=1
                )
            return True
        except (TimeoutError, openai.APIError) as exc:
            log.warning(
                "основной сервис моделей не ответил на проверочный запрос (попытка %d из %d): %s",
                attempt, PROBE_ATTEMPTS, exc,
            )  # fmt: skip
    return False
