"""Инструменты почты. В LLM уходят только метаданные писем: отправитель, тема, дата, сниппет."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.db.models import MailContact
from app.google.gmail import MAX_EMAILS, EmailMeta
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.services import contacts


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


# --- важные отправители ---


def contact_to_dict(item: MailContact) -> dict[str, Any]:
    return {"name": item.name, "email": item.email}


class ContactEntry(ToolArgs):
    name: str | None = Field(
        default=None,
        max_length=contacts.MAX_NAME_LENGTH,
        description="Как пользователь называет этого человека: «Иванов Виталий», «бухгалтерия».",
    )
    email: str = Field(description="Адрес почты, например ivanov@example.com.")


class AddContactsArgs(ToolArgs):
    contacts: list[ContactEntry] = Field(min_length=1, max_length=10)


@registry.tool(
    "add_mail_contacts",
    """Записывает важных отправителей почты: новые непрочитанные письма от них бот сам
    пересылает пользователю в Telegram — отправителя, тему и начало письма. Используй для
    просьб «запиши важную почту: Иванов Виталий — ivanov@example.com», «присылай мне письма
    от …», «добавь в важные отправители». Обязателен адрес почты: если пользователь его не
    назвал, не выдумывай — спроси. Это не заметка, не факт о пользователе и не важная дата.""",
)
async def add_mail_contacts(ctx: ToolContext, args: AddContactsArgs) -> dict[str, Any]:
    added: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for entry in args.contacts:
        try:
            item, created = await contacts.add(ctx.session, ctx.user.id, entry.name, entry.email)
        except ValueError as exc:
            failed.append({"email": entry.email, "reason": str(exc)})
        except contacts.ContactLimit:
            failed.append(
                {
                    "email": entry.email,
                    "reason": f"отправителей уже {contacts.CONTACT_LIMIT} — это предел. Чтобы "
                    "добавить нового, нужно убрать кого-то из записанных: список в /contacts",
                }
            )
        else:
            (added if created else already).append(contact_to_dict(item))
    result: dict[str, Any] = {"added": added, "limit": contacts.CONTACT_LIMIT}
    if already:
        result["already_added"] = already
    if failed:
        result["failed"] = failed
    if added:
        result["note"] = (
            "Скажи, кого записал, и что новые письма от этих людей будут приходить сюда: почта "
            "проверяется раз в 15 минут, в том числе ночью. О письмах, пришедших раньше, бот не "
            "сообщает."
        )
        if await ctx.google.account(ctx.session, ctx.user.id) is None:
            result["note"] += " Google не подключён: письма начнут приходить после /connect."
    return result


class RemoveContactsArgs(ToolArgs):
    contacts: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Кого убрать: имя, как его называет пользователь, или адрес почты.",
    )


@registry.tool(
    "remove_mail_contacts",
    "Убирает людей из важных отправителей почты: письма от них больше не пересылаются.",
)
async def remove_mail_contacts(ctx: ToolContext, args: RemoveContactsArgs) -> dict[str, Any]:
    removal = await contacts.remove_by_names(ctx.session, ctx.user.id, args.contacts)
    left = await contacts.list_contacts(ctx.session, ctx.user.id)
    result: dict[str, Any] = {
        "removed": [contact_to_dict(item) for item in removal.removed],
        "contacts_left": [contact_to_dict(item) for item in left],
    }
    if removal.missing:
        result["not_found"] = removal.missing
    return result
