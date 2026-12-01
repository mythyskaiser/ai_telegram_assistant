"""Инструменты заметок: долговременная память ассистента о пользователе."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.db.models import Note
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext, plain_if
from app.services import notes


def note_to_dict(note: Note, ctx: ToolContext) -> dict[str, Any]:
    return {
        "id": note.id,
        "text": note.text,
        "saved_at": note.created_at.astimezone(ctx.tz).isoformat(timespec="minutes"),
    }


class SaveNoteArgs(ToolArgs):
    text: str = Field(
        min_length=1,
        max_length=2000,
        description="Что запомнить, полной самодостаточной фразой: «Код от домофона — 1234».",
    )


@registry.tool(
    "save_note",
    """Сохраняет заметку: факт, который пользователь просит запомнить («запомни, что…»,
    «запиши номер брони…»). Не используй для дел и покупок — для них есть свои списки.""",
    plain=plain_if({"status", "note"}, status="saved"),
)
async def save_note(ctx: ToolContext, args: SaveNoteArgs) -> dict[str, Any]:
    note = await notes.add(ctx.session, ctx.user.id, args.text)
    return {"status": "saved", "note": note_to_dict(note, ctx)}


class FindNotesArgs(ToolArgs):
    query: str | None = Field(
        default=None,
        description="Одно-два ключевых слова для поиска, например «домофон». Без запроса "
        "возвращаются последние заметки.",
    )


@registry.tool(
    "find_notes",
    """Ищет в сохранённых заметках. Вызывай, когда пользователь спрашивает о том, что мог
    просить запомнить («какой код от домофона?», «что я записывал про отпуск?»). Если по
    запросу пусто — повтори без query и посмотри последние заметки.""",
)
async def find_notes(ctx: ToolContext, args: FindNotesArgs) -> dict[str, Any]:
    found = await notes.find(ctx.session, ctx.user.id, args.query)
    return {"count": len(found), "notes": [note_to_dict(n, ctx) for n in found]}


class DeleteNoteArgs(ToolArgs):
    note_id: int = Field(description="id заметки из find_notes.")


@registry.tool(
    "delete_note", "Удаляет заметку по id.", plain=plain_if({"status", "note"}, status="deleted")
)
async def delete_note(ctx: ToolContext, args: DeleteNoteArgs) -> dict[str, Any]:
    note = await notes.remove(ctx.session, ctx.user.id, args.note_id)
    if note is None:
        raise AssistantError("заметка с таким id не найдена")
    return {"status": "deleted", "note": note_to_dict(note, ctx)}
