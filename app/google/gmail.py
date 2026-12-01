"""Gmail: непрочитанные письма.

Требование приватности: тела писем не должны попадать в LLM. Здесь они даже не скачиваются —
письма запрашиваются в формате `metadata`, который содержит только заголовки и сниппет.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.utils import parseaddr
from typing import Any
from zoneinfo import ZoneInfo

from app.google.client import GoogleClient
from app.timeutils import UTC

API = "https://gmail.googleapis.com/gmail/v1/users/me"

METADATA_HEADERS = ("From", "Subject", "Date")
SNIPPET_LIMIT = 200
MAX_EMAILS = 20

_CATEGORIES = {
    "CATEGORY_PERSONAL": "личное",
    "CATEGORY_SOCIAL": "соцсети",
    "CATEGORY_PROMOTIONS": "промоакции",
    "CATEGORY_UPDATES": "оповещения",
    "CATEGORY_FORUMS": "форумы",
}


@dataclass(frozen=True)
class EmailMeta:
    id: str
    sender_name: str
    sender_email: str
    subject: str
    date: dt.datetime
    snippet: str
    important: bool = False  # пометка важности, которую ставит сам Gmail
    category: str | None = None

    @property
    def sender(self) -> str:
        return self.sender_name or self.sender_email or "(неизвестный отправитель)"


def _decode(value: str) -> str:
    """Раскодирует заголовки вида =?UTF-8?B?...?=, если они пришли нераскодированными."""
    if "=?" not in value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except (ValueError, LookupError):
        return value


def parse_message(raw: dict[str, Any], tz: ZoneInfo) -> EmailMeta:
    headers = {
        h["name"].lower(): h.get("value", "") for h in raw.get("payload", {}).get("headers", [])
    }
    name, address = parseaddr(_decode(headers.get("from", "")))
    labels = set(raw.get("labelIds", []))
    snippet = " ".join(html.unescape(raw.get("snippet", "")).split())
    if len(snippet) > SNIPPET_LIMIT:
        snippet = snippet[:SNIPPET_LIMIT].rstrip() + "…"
    timestamp = int(raw.get("internalDate", 0)) / 1000
    return EmailMeta(
        id=raw["id"],
        sender_name=name,
        sender_email=address,
        subject=_decode(headers.get("subject", "")).strip() or "(без темы)",
        date=dt.datetime.fromtimestamp(timestamp, UTC).astimezone(tz),
        snippet=snippet,
        important="IMPORTANT" in labels,
        category=next((title for label, title in _CATEGORIES.items() if label in labels), None),
    )


class GmailService:
    def __init__(self, client: GoogleClient, tz: ZoneInfo) -> None:
        self._client = client
        self._tz = tz

    async def unread_count(self) -> int:
        data = await self._client.get(f"{API}/labels/INBOX")
        return int(data.get("messagesUnread", 0))

    async def unread(self, limit: int = 5, query: str | None = None) -> list[EmailMeta]:
        """Непрочитанные письма во входящих, от новых к старым.

        `query` — дополнительное условие в синтаксисе поиска Gmail, например `from:bank`.
        """
        search = "in:inbox is:unread"
        if query and query.strip():
            search = f"{search} {query.strip()}"
        return await self._search(search, limit)

    async def recent(self, limit: int = 10) -> list[EmailMeta]:
        """Последние письма во входящих за два дня, от новых к старым, — и прочитанные тоже.

        Нужны правилам «когда придёт письмо…»: человек мог открыть письмо раньше проверки.
        """
        return await self._search("in:inbox newer_than:2d", limit)

    async def _search(self, search: str, limit: int) -> list[EmailMeta]:
        limit = max(1, min(limit, MAX_EMAILS))
        listing = await self._client.get(
            f"{API}/messages", params={"q": search, "maxResults": limit}
        )
        ids = [m["id"] for m in listing.get("messages", [])]
        messages = await asyncio.gather(*(self._metadata(message_id) for message_id in ids))
        return sorted(
            (parse_message(m, self._tz) for m in messages), key=lambda m: m.date, reverse=True
        )

    async def _metadata(self, message_id: str) -> dict[str, Any]:
        params: list[tuple[str, Any]] = [("format", "metadata")]
        params += [("metadataHeaders", name) for name in METADATA_HEADERS]
        return await self._client.get(f"{API}/messages/{message_id}", params=params)
