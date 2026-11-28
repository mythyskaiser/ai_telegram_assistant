"""Разбор присланных фото и документов.

Текст из документов извлекается здесь, на стороне бота: это бесплатно и работает для Word,
который модель как файл не принимает. В модель «как есть» уходят только изображения и PDF
без текстового слоя (сканы) — прочитать их может лишь она.
"""

from __future__ import annotations

import base64
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree

from app.errors import AssistantError

# Сколько текста из одного документа передаётся модели.
MAX_TEXT_CHARS = 40_000
# Сколько текста документа остаётся в истории диалога.
HISTORY_TEXT_CHARS = 3_000
# Больший PDF без текстового слоя и большее изображение в модель не отправляются.
MAX_NATIVE_PDF_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PDF_PAGES = 60
# Меньше этого числа знаков на странице — считаем, что текстового слоя нет (скан).
MIN_CHARS_PER_PAGE = 40

IMAGE_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".ini", ".yaml", ".yml", ".xml"}
SUPPORTED = "фото, PDF, Word (.docx) и текстовые файлы (.txt, .md, .csv)"

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class UnsupportedFile(AssistantError):
    """Файл такого типа бот прочитать не умеет."""


@dataclass(frozen=True)
class Attachment:
    """Содержимое присланного файла в том виде, в котором оно пойдёт в модель."""

    kind: Literal["image", "pdf", "text"]
    name: str
    text: str | None = None  # для kind="text"
    data: bytes | None = None  # для kind="image" и "pdf"
    mime: str | None = None
    truncated: bool = False

    def content_part(self) -> dict[str, Any] | None:
        """Часть сообщения для модели; None, если файл передаётся текстом."""
        if self.kind == "text":
            return None
        encoded = base64.b64encode(self.data or b"").decode()
        url = f"data:{self.mime};base64,{encoded}"
        if self.kind == "image":
            return {"type": "image_url", "image_url": {"url": url}}
        return {"type": "file", "file": {"filename": self.name, "file_data": url}}

    def as_text(self) -> str | None:
        """Текст документа с заголовком — добавляется к реплике пользователя."""
        if self.kind != "text":
            return None
        tail = (
            "\n[…документ обрезан: он длиннее, чем можно передать за один раз]"
            if self.truncated
            else ""
        )
        return f"[Файл «{self.name}»]\n{self.text}{tail}"

    def history_note(self) -> str:
        """Что остаётся в истории диалога: без картинок и без длинных текстов."""
        if self.kind == "image":
            return f"[пользователь прислал изображение «{self.name}»]"
        if self.kind == "pdf":
            return f"[пользователь прислал PDF «{self.name}» без текстового слоя]"
        text = self.text or ""
        if len(text) > HISTORY_TEXT_CHARS:
            text = text[:HISTORY_TEXT_CHARS] + "…"
        return f"[пользователь прислал файл «{self.name}»]\n{text}"


def _limit(text: str) -> tuple[str, bool]:
    text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        return text[:MAX_TEXT_CHARS], True
    return text, False


def _text_attachment(name: str, text: str) -> Attachment:
    if not text.strip():
        raise UnsupportedFile(f"В файле «{name}» нет текста, который я мог бы прочитать.")
    limited, truncated = _limit(text)
    return Attachment(kind="text", name=name, text=limited, truncated=truncated)


def _read_docx(path: Path) -> str:
    """Текст документа Word: абзацы и ячейки таблиц по порядку."""
    try:
        with zipfile.ZipFile(path) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise UnsupportedFile("Не получилось открыть документ Word: файл повреждён.") from exc
    lines = []
    for paragraph in root.iter(f"{_WORD}p"):
        parts = []
        for node in paragraph.iter():
            if node.tag == f"{_WORD}t":
                parts.append(node.text or "")
            elif node.tag == f"{_WORD}tab":
                parts.append("\t")
            elif node.tag in (f"{_WORD}br", f"{_WORD}cr"):
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _read_pdf(path: Path, name: str) -> Attachment:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise UnsupportedFile(f"PDF «{name}» защищён паролем — прочитать его не могу.")
        pages = reader.pages[:MAX_PDF_PAGES]
        text = "\n\n".join((page.extract_text() or "").strip() for page in pages)
        total_pages = len(reader.pages)
    except PyPdfError as exc:
        raise UnsupportedFile(f"Не получилось открыть PDF «{name}»: файл повреждён.") from exc

    if len(text.strip()) >= MIN_CHARS_PER_PAGE * max(1, len(pages)):
        limited, truncated = _limit(text)
        return Attachment(
            kind="text",
            name=name,
            text=limited,
            truncated=truncated or total_pages > MAX_PDF_PAGES,
        )
    # Текстового слоя нет — скорее всего, это скан. Его прочитает модель.
    size = path.stat().st_size
    if size > MAX_NATIVE_PDF_BYTES:
        raise UnsupportedFile(
            f"PDF «{name}» — это скан на {size // (1024 * 1024)} МБ, для распознавания он "
            "слишком большой. Пришли нужные страницы фотографиями."
        )
    return Attachment(kind="pdf", name=name, data=path.read_bytes(), mime="application/pdf")


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def read_attachment(path: Path, name: str, mime: str | None = None) -> Attachment:
    """Превращает скачанный файл в вложение для модели. `UnsupportedFile`, если не умеет."""
    suffix = Path(name).suffix.lower()
    mime = (mime or "").lower()
    if suffix in IMAGE_TYPES or mime.startswith("image/"):
        image_mime = IMAGE_TYPES.get(suffix) or (mime if mime in IMAGE_TYPES.values() else None)
        if image_mime is None:
            raise UnsupportedFile(f"Картинки такого формата я не читаю. Умею: {SUPPORTED}.")
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise UnsupportedFile(
                f"Изображение «{name}» слишком большое. Пришли его как фото, а не файлом — "
                "Telegram сам уменьшит."
            )
        return Attachment(kind="image", name=name, data=path.read_bytes(), mime=image_mime)
    if suffix == ".pdf" or mime == "application/pdf":
        return _read_pdf(path, name)
    if suffix == ".docx":
        return _text_attachment(name, _read_docx(path))
    if suffix == ".doc":
        raise UnsupportedFile(
            "Старый формат Word (.doc) я не читаю. Сохрани документ как .docx или PDF."
        )
    if suffix in TEXT_SUFFIXES or mime.startswith("text/"):
        return _text_attachment(name, _decode(path.read_bytes()))
    raise UnsupportedFile(f"Файлы такого типа я пока не читаю. Умею: {SUPPORTED}.")
