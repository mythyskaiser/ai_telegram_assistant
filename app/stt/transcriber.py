"""Распознавание речи.

Используется faster-whisper: работает локально на CPU без PyTorch, сам декодирует OGG/Opus
из Telegram, сам режет длинные записи на окна и понимает несколько языков. Движок спрятан
за протоколом `Transcriber`, поэтому заменить его можно, не трогая бота.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from app.config import Settings

# В Windows без режима разработчика кэш моделей работает без символических ссылок.
# Это безвредно, а предупреждение об этом занимает пол-экрана.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

log = logging.getLogger(__name__)

# Примерный размер загрузки, чтобы человек понимал, чего ждать.
MODEL_SIZES: dict[str, str] = {
    "tiny": "75 МБ",
    "base": "145 МБ",
    "small": "0,5 ГБ",
    "medium": "1,5 ГБ",
    "large-v3": "3 ГБ",
    "large-v3-turbo": "1,6 ГБ",
    "turbo": "1,6 ГБ",
}


class Transcriber(Protocol):
    @property
    def ready(self) -> bool:
        """Модель загружена, распознавание начнётся сразу."""
        ...

    async def transcribe(self, path: Path) -> str:
        """Возвращает распознанный текст аудиофайла (пустую строку, если речи нет)."""
        ...

    async def warm_up(self) -> None:
        """Заранее готовит движок к работе."""
        ...


async def run_in_daemon_thread[T](func: Callable[..., T], *args: Any) -> T:
    """Выполняет блокирующую функцию в фоновом потоке, который не мешает завершить программу.

    `asyncio.to_thread` для этого не годится: при выходе Python ждёт его потоки, и Ctrl+C
    во время скачивания модели подвешивал бы бота до конца загрузки.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def resolve(result: Any, error: BaseException | None) -> None:
        if future.cancelled():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def worker() -> None:
        result, error = None, None
        try:
            result = func(*args)
        except Exception as exc:
            error = exc
        # RuntimeError означает, что цикл событий уже закрыт: бот остановлен, результат не нужен.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(resolve, result, error)

    threading.Thread(target=worker, daemon=True, name="stt").start()
    return await future


class FasterWhisperTranscriber:
    def __init__(
        self, *, model: str, device: str = "cpu", compute_type: str = "int8", language: str = "ru"
    ) -> None:
        self._model_name = model
        self._device = device
        self._compute_type = compute_type
        self._language = None if language.lower() == "auto" else language
        self._model: Any = None
        # Распознавание нагружает все ядра, поэтому записи обрабатываются по одной.
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self._model is not None

    def _ensure_model(self) -> Any:
        if self._model is None:
            from faster_whisper import WhisperModel

            options = {"device": self._device, "compute_type": self._compute_type}
            started = time.monotonic()
            try:
                # Если модель уже скачана, сеть не нужна и загрузка занимает секунды.
                model = WhisperModel(self._model_name, local_files_only=True, **options)
            except Exception:
                size = MODEL_SIZES.get(self._model_name)
                log.info(
                    "скачиваю модель распознавания речи %s%s — это разовая загрузка, "
                    "ход скачивания не отображается; текстовые сообщения работают",
                    self._model_name,
                    f" (около {size})" if size else "",
                )
                model = WhisperModel(self._model_name, **options)
            self._model = model
            log.info(
                "модель распознавания речи %s готова за %.0f с",
                self._model_name,
                time.monotonic() - started,
            )
        return self._model

    def _run(self, path: Path) -> str:
        segments, _info = self._ensure_model().transcribe(
            str(path),
            language=self._language,
            vad_filter=True,  # пропускает тишину и шум без речи
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()

    async def transcribe(self, path: Path) -> str:
        async with self._lock:
            return await run_in_daemon_thread(self._run, path)

    async def warm_up(self) -> None:
        """Заранее скачивает и загружает модель, чтобы первое голосовое не ждало."""
        async with self._lock:
            await run_in_daemon_thread(self._ensure_model)


def build_transcriber(settings: Settings) -> FasterWhisperTranscriber | None:
    if settings.stt_backend == "none":
        return None
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        log.warning("faster-whisper не установлен — голосовые сообщения отключены")
        return None
    return FasterWhisperTranscriber(
        model=settings.stt_model,
        device=settings.stt_device,
        compute_type=settings.stt_compute_type,
        language=settings.stt_language,
    )
