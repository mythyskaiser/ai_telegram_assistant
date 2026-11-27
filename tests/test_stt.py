"""Распознавание речи: загрузка модели и работа в фоновом потоке."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from app.stt.transcriber import FasterWhisperTranscriber, run_in_daemon_thread


class FakeWhisperModel:
    """Заменяет WhisperModel: модель «не скачана», пока её не загрузят с доступом в сеть."""

    downloaded = False
    created: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, name: str, **options: Any) -> None:
        type(self).created.append({"name": name, **options})
        if options.get("local_files_only") and not type(self).downloaded:
            raise FileNotFoundError("модели нет в кэше")
        type(self).downloaded = True

    def transcribe(self, path: str, **options: Any) -> tuple[Any, Any]:
        assert options["vad_filter"] is True and options["language"] == "ru"
        segments = (SimpleNamespace(text=text) for text in (" Купи молоко ", " и хлеб. "))
        return segments, SimpleNamespace(language="ru")


@pytest.fixture
def whisper(monkeypatch: pytest.MonkeyPatch) -> type[FakeWhisperModel]:
    FakeWhisperModel.downloaded = False
    FakeWhisperModel.created = []
    monkeypatch.setattr("faster_whisper.WhisperModel", FakeWhisperModel)
    return FakeWhisperModel


async def test_model_is_downloaded_once_and_then_loaded_from_cache(
    whisper: type[FakeWhisperModel], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    first = FasterWhisperTranscriber(model="large-v3-turbo")
    assert first.ready is False
    await first.warm_up()
    assert first.ready is True
    # Сначала попытка без сети, затем скачивание — и понятная запись в журнале о размере.
    assert [c.get("local_files_only", False) for c in whisper.created] == [True, False]
    assert "около 1,6 ГБ" in caplog.text and "разовая загрузка" in caplog.text

    assert await first.transcribe(Path("voice.ogg")) == "Купи молоко и хлеб."
    assert len(whisper.created) == 2  # модель не создаётся заново на каждую запись

    caplog.clear()
    second = FasterWhisperTranscriber(model="large-v3-turbo")
    await second.warm_up()
    assert whisper.created[-1]["local_files_only"] is True  # после перезапуска сеть не нужна
    assert "скачиваю" not in caplog.text


async def test_blocking_work_runs_in_daemon_thread() -> None:
    thread = await run_in_daemon_thread(threading.current_thread)
    assert thread is not threading.main_thread() and thread.daemon

    def fail() -> None:
        raise ValueError("сбой")

    with pytest.raises(ValueError, match="сбой"):
        await run_in_daemon_thread(fail)
