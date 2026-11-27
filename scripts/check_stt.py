"""Проверка распознавания речи на своём файле.

Использует те же настройки, что и бот (STT_MODEL, STT_LANGUAGE …). При первом запуске
скачивает модель. Подойдёт голосовое из Telegram (.ogg/.oga), а также mp3, m4a, wav.

    python -m scripts.check_stt путь/к/записи.ogg
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.stt.transcriber import FasterWhisperTranscriber


class STTSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    stt_model: str = "large-v3-turbo"
    stt_device: str = "cpu"
    stt_compute_type: str = "int8"
    stt_language: str = "ru"


async def run(path: Path) -> int:
    if not path.is_file():
        print(f"Файл не найден: {path}", file=sys.stderr)
        return 2
    settings = STTSettings()
    transcriber = FasterWhisperTranscriber(
        model=settings.stt_model,
        device=settings.stt_device,
        compute_type=settings.stt_compute_type,
        language=settings.stt_language,
    )
    started = time.monotonic()
    await transcriber.warm_up()
    loaded = time.monotonic()
    text = await transcriber.transcribe(path)
    print(f"Модель {settings.stt_model}: загрузка {loaded - started:.1f} с, "
          f"распознавание {time.monotonic() - loaded:.1f} с")  # fmt: skip
    print(f"Текст: {text or '(речь не найдена)'}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(asyncio.run(run(Path(sys.argv[1]))))
