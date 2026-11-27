"""Распознавание речи.

Используется faster-whisper: работает локально на CPU без PyTorch, сам декодирует OGG/Opus
из Telegram, сам режет длинные записи на окна и понимает несколько языков. Движок спрятан
за протоколом `Transcriber`, поэтому заменить его можно, не трогая бота.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Protocol

from app.config import Settings

log = logging.getLogger(__name__)


class Transcriber(Protocol):
    async def transcribe(self, path: Path) -> str:
        """Возвращает распознанный текст аудиофайла (пустую строку, если речи нет)."""
        ...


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

    def _ensure_model(self) -> Any:
        if self._model is None:
            from faster_whisper import WhisperModel

            log.info("загружаю модель распознавания речи %s", self._model_name)
            self._model = WhisperModel(
                self._model_name, device=self._device, compute_type=self._compute_type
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
            return await asyncio.to_thread(self._run, path)

    async def warm_up(self) -> None:
        """Заранее скачивает и загружает модель, чтобы первое голосовое не ждало."""
        async with self._lock:
            await asyncio.to_thread(self._ensure_model)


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
