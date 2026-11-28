"""Фото и документы: содержимое вместе с подписью уходит в LLM-ядро."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any

from aiogram import F, Router
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.handlers.chat import MAX_FILE_BYTES, process_text, with_forward_note
from app.db.models import User
from app.deps import Deps
from app.files import SUPPORTED, Attachment, UnsupportedFile, read_attachment

log = logging.getLogger(__name__)
router = Router(name="files")

# Несколько фото одним сообщением Telegram присылает по отдельности; столько секунд бот
# ждёт остальные, чтобы обработать альбом целиком.
ALBUM_WAIT = 1.2
MAX_ATTACHMENTS = 5


def _describe(message: Message) -> tuple[Any, str, str | None, int]:
    """Что скачивать: объект файла, имя, тип и размер."""
    if message.photo:
        photo = message.photo[-1]  # самый большой размер — на нём читается мелкий текст
        return photo, "фото.jpg", "image/jpeg", photo.file_size or 0
    document = message.document
    assert document is not None
    name = document.file_name or "файл"
    return document, name, document.mime_type, document.file_size or 0


async def _collect_album(message: Message, deps: Deps, user: User) -> list[Message] | None:
    """Собирает сообщения одного альбома. None — альбом обрабатывает другой вызов."""
    if not message.media_group_id:
        return [message]
    key = (user.id, message.media_group_id)
    bucket = deps.albums.setdefault(key, [])
    bucket.append(message)
    if len(bucket) > 1:
        return None
    await asyncio.sleep(ALBUM_WAIT)
    return deps.albums.pop(key, [message])


@router.message(F.photo | F.document)
async def on_file(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    assert message.bot is not None
    messages = await _collect_album(message, deps, user)
    if messages is None:
        return
    caption = with_forward_note(message, next((m.caption for m in messages if m.caption), ""))
    skipped = max(0, len(messages) - MAX_ATTACHMENTS)

    attachments: list[Attachment] = []
    with tempfile.TemporaryDirectory(prefix="file-") as tmp:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            for index, item in enumerate(messages[:MAX_ATTACHMENTS]):
                media, name, mime, size = _describe(item)
                if size > MAX_FILE_BYTES:
                    await message.answer(
                        f"Файл «{esc(name)}» больше 20 МБ — Telegram не даёт боту его скачать."
                    )
                    return
                path = Path(tmp) / str(index)
                await message.bot.download(media, destination=path)
                try:
                    # Разбор PDF может занять секунды — не в основном потоке.
                    attachments.append(await asyncio.to_thread(read_attachment, path, name, mime))
                except UnsupportedFile as exc:
                    await message.answer(esc(exc))
                    return
                except Exception:
                    log.exception("не удалось разобрать файл %s", name)
                    await message.answer(
                        f"Не получилось прочитать «{esc(name)}». Я понимаю: {SUPPORTED}."
                    )
                    return
    if skipped:
        await message.answer(f"Файлов слишком много — взял первые {MAX_ATTACHMENTS}.")
    await process_text(message, caption, deps, session, user, attachments=attachments)
