"""Важные отправители почты: люди, письма от которых бот пересылает в Telegram."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import MailContact
from app.services.lists import normalize

# Сколько отправителей может записать один пользователь.
CONTACT_LIMIT = 20
MAX_NAME_LENGTH = 100

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_NOT_WORD_RE = re.compile(r"[^\w]+")
# Чем имя отделяют от адреса: «Иванов Виталий - ivanov@example.com», «Иванов: <ivanov@…>».
_NAME_EDGES = " \t-–—:,;<>()[]«»\"'"


class ContactLimit(Exception):
    """У пользователя уже максимальное число важных отправителей."""


@dataclass
class Removal:
    removed: list[MailContact] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def normalize_email(value: str) -> str:
    """Адрес почты в нижнем регистре. `ValueError`, если это не адрес."""
    text = value.strip().strip("<>").removeprefix("mailto:").strip().lower()
    if not _EMAIL_RE.fullmatch(text):
        raise ValueError(f"«{value.strip()}» не похоже на адрес почты")
    return text


def parse_contacts(text: str) -> list[tuple[str, str]]:
    """Пары (имя, адрес) из строк вида «Иванов Виталий - ivanov@example.com».

    Записей может быть несколько — по одной в строке или через точку с запятой. Имя
    необязательно: без него останется один адрес.
    """
    found = []
    for part in re.split(r"[\n;]+", text):
        match = _EMAIL_RE.search(part)
        if match is None:
            continue
        name = (part[: match.start()] + " " + part[match.end() :]).strip(_NAME_EDGES)
        found.append((" ".join(name.split()), match.group(0).lower()))
    return found


async def list_contacts(session: AsyncSession, user_id: int) -> list[MailContact]:
    stmt = select(MailContact).where(MailContact.user_id == user_id).order_by(MailContact.id)
    return list((await session.scalars(stmt)).all())


async def add(
    session: AsyncSession, user_id: int, name: str | None, email: str
) -> tuple[MailContact, bool]:
    """Записывает отправителя. Возвращает запись и признак «новая».

    `ValueError`, если адрес некорректен; `ContactLimit`, если отправителей уже максимум.
    Адрес, который уже записан, не дублируется: у него обновляется имя.
    """
    address = normalize_email(email)
    title = " ".join((name or "").split())[:MAX_NAME_LENGTH]
    existing = await list_contacts(session, user_id)
    for item in existing:
        if item.email == address:
            if title:
                item.name = title
            await session.flush()
            return item, False
    if len(existing) >= CONTACT_LIMIT:
        raise ContactLimit
    item = MailContact(user_id=user_id, name=title, email=address)
    session.add(item)
    await session.flush()
    return item, True


async def remove(session: AsyncSession, user_id: int, contact_id: int) -> bool:
    item = await session.get(MailContact, contact_id)
    if item is None or item.user_id != user_id:
        return False
    await session.delete(item)
    await session.flush()
    return True


def _roots(text: str) -> list[str]:
    """Слова без окончаний: «Виталия» и «Виталий» дают один корень."""
    words = _NOT_WORD_RE.sub(" ", normalize(text)).split()
    return [w[:-2] if len(w) > 5 else w[:-1] if len(w) > 3 else w for w in words]


def _find(items: list[MailContact], wanted: str) -> MailContact | None:
    """Отправитель по адресу или по имени, как его назвал пользователь."""
    address = wanted.strip().strip("<>").lower()
    for item in items:
        if item.email == address:
            return item
    query = _roots(wanted)
    matched = [
        item
        for item in items
        if query
        and all(
            any(
                word.startswith(root)
                for word in _NOT_WORD_RE.sub(" ", normalize(item.name)).split()
            )
            for root in query
        )
    ]
    # Имя подходит нескольким людям — не угадываем, кого имели в виду.
    return matched[0] if len(matched) == 1 else None


async def remove_by_names(session: AsyncSession, user_id: int, names: list[str]) -> Removal:
    result = Removal()
    items = await list_contacts(session, user_id)
    for name in names:
        item = _find(items, name)
        if item is None:
            result.missing.append(name)
            continue
        items.remove(item)
        result.removed.append(item)
        await session.delete(item)
    await session.flush()
    return result


def gmail_query(emails: list[str]) -> str:
    """Условие поиска Gmail: письма от любого из адресов."""
    return f"from:({' OR '.join(emails)})"
