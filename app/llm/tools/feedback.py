"""Инструмент обратной связи: пожелания пользователя уходят разработчикам бота."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.services import feedback
from app.services.feedback import DAILY_LIMIT, MAX_LENGTH, FeedbackLimit


class SendFeedbackArgs(ToolArgs):
    text: str = Field(
        min_length=3,
        max_length=MAX_LENGTH,
        description="Суть идеи, пожелания или проблемы словами пользователя, без сокращений.",
    )


@registry.tool(
    "send_feedback",
    """Передаёт разработчикам бота идею, пожелание или сообщение о проблеме. Используй, когда
    пользователь просит что-то добавить или изменить в самом боте, жалуется на его работу или
    прямо говорит «передай разработчикам». Не используй для обычных просьб, которые можно
    выполнить другими инструментами.""",
)
async def send_feedback(ctx: ToolContext, args: SendFeedbackArgs) -> dict[str, Any]:
    try:
        item = await feedback.add(ctx.session, ctx.user.id, args.text)
    except FeedbackLimit as exc:
        raise AssistantError(
            f"за сутки уже отправлено {DAILY_LIMIT} обращений — это предел. "
            "Попроси написать завтра."
        ) from exc
    ctx.feedback_ids.append(item.id)
    return {
        "status": "sent",
        "note": "Обращение передано разработчикам. Поблагодари пользователя одной фразой; "
        "если разработчики ответят, бот пришлёт их ответ сюда.",
    }
