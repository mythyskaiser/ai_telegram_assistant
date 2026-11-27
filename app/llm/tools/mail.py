"""Инструмент почты. В LLM уходят только метаданные писем: отправитель, тема, дата, сниппет."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.google.gmail import MAX_EMAILS, EmailMeta
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext


def email_to_dict(email: EmailMeta) -> dict[str, Any]:
    data: dict[str, Any] = {
        "from": email.sender,
        "from_email": email.sender_email,
        "subject": email.subject,
        "date": email.date.isoformat(timespec="minutes"),
        "snippet": email.snippet,
        "marked_important_by_gmail": email.important,
    }
    if email.category:
        data["category"] = email.category
    return data


class UnreadEmailsArgs(ToolArgs):
    limit: int = Field(default=5, ge=1, le=MAX_EMAILS, description="Сколько писем вернуть.")
    query: str | None = Field(
        default=None,
        description="Дополнительный фильтр в синтаксисе поиска Gmail, например "
        "«from:bank», «newer_than:2d» или «subject:счёт». Обычно не нужен.",
    )


@registry.tool(
    "get_unread_emails",
    """Возвращает непрочитанные письма из входящих Gmail: отправитель, тема, дата и короткий
    фрагмент, а также общее число непрочитанных. Полный текст писем недоступен. Используй для
    вопросов «есть новые письма?», «что на почте?», «есть что-то важное?». Важность оценивай
    по отправителю, теме, фрагменту и пометке marked_important_by_gmail.""",
)
async def get_unread_emails(ctx: ToolContext, args: UnreadEmailsArgs) -> dict[str, Any]:
    gmail = await ctx.google.gmail(ctx.session, ctx.user)
    emails = await gmail.unread(args.limit, args.query)
    result: dict[str, Any] = {"emails": [email_to_dict(e) for e in emails]}
    if args.query:
        result["query"] = args.query
    else:
        result["total_unread"] = await gmail.unread_count()
    return result
