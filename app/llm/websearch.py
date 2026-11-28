"""Поиск в интернете через модель со встроенным поиском.

Каждый запрос платный, поэтому ассистент сам сюда не ходит: поиск запускается кнопкой
«Посмотреть в интернете» или подпиской, которую завёл пользователь.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import openai
from openai import AsyncOpenAI

from app.errors import AssistantError
from app.timeutils import MONTHS_GEN

log = logging.getLogger(__name__)

MAX_SOURCES = 3
# У моделей Perplexity поиск встроен; остальным его добавляет плагин провайдера.
NATIVE_SEARCH_PREFIXES = ("perplexity/",)

_SYSTEM = """\
Ты находишь в интернете свежую информацию и отвечаешь по-русски. Сегодня {date}.
Ответ — 2–5 коротких строк: конкретные цифры, даты и факты, без вступлений и общих слов. \
Если точных данных нет или источники расходятся, так и скажи. Не используй таблицы и заголовки.\
"""
_PREVIOUS = """\

В прошлый раз на этот же вопрос был такой ответ:
«{previous}»
Если с тех пор что-то заметно изменилось, отдельной строкой скажи, что именно. Если нет — \
напиши, что изменений нет.\
"""

_MARKER_RE = re.compile(r"\[(\d+)\]")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*[,·\s]*\)")
_SPACES_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([.,;:])")


@dataclass(frozen=True)
class Source:
    title: str
    url: str

    @property
    def domain(self) -> str:
        return (urlsplit(self.url).hostname or self.url).removeprefix("www.")


@dataclass(frozen=True)
class WebAnswer:
    text: str
    sources: list[Source] = field(default_factory=list)
    cost: float | None = None  # в рублях, если провайдер сообщил


def clean_answer(text: str) -> str:
    """Убирает из ответа сноски вида [3] и разметку ссылок: источники показываются отдельно."""
    text = _LINK_RE.sub("", text)
    text = _MARKER_RE.sub("", text)
    text = _EMPTY_BRACKETS_RE.sub("", text)
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    lines = [_SPACES_RE.sub(" ", line).rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def _field(item: Any, name: str) -> Any:
    """Поле ответа провайдера: он приходит то объектом, то словарём."""
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def pick_sources(text: str, annotations: list[Any]) -> list[Source]:
    """Источники, на которые ответ ссылается, в порядке упоминания; иначе — первые из списка."""
    found: list[Source] = []
    for item in annotations:
        citation = _field(item, "url_citation")
        url = _field(citation, "url")
        if url:
            found.append(Source(title=_field(citation, "title") or url, url=url))
    by_url = {s.url: s for s in found}
    cited: list[Source] = []
    for number in (int(n) for n in _MARKER_RE.findall(text)):
        if 1 <= number <= len(found):
            cited.append(found[number - 1])
    cited += [by_url[url] for _, url in _LINK_RE.findall(text) if url in by_url]
    ordered = list(dict.fromkeys(cited or found))
    # Одного домена достаточно один раз.
    unique: dict[str, Source] = {}
    for source in ordered:
        unique.setdefault(source.domain, source)
    return list(unique.values())[:MAX_SOURCES]


class WebSearch:
    def __init__(self, client: AsyncOpenAI, *, model: str, timeout: float = 45.0) -> None:
        self._client = client
        self._model = model
        self._timeout = timeout

    async def ask(
        self, question: str, *, now: dt.datetime, previous: str | None = None
    ) -> WebAnswer:
        """Ищет ответ на вопрос. `previous` — прошлый ответ, чтобы отметить изменения."""
        date = f"{now.day} {MONTHS_GEN[now.month - 1]} {now.year} года"
        system = _SYSTEM.format(date=date)
        if previous:
            system += _PREVIOUS.format(previous=previous[:1500])
        extra: dict[str, Any] | None = None
        if not self._model.startswith(NATIVE_SEARCH_PREFIXES):
            extra = {"plugins": [{"id": "web"}]}
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._client.chat.completions.create(
                    model=self._model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": question},
                    ],
                    extra_body=extra,
                )
        except (TimeoutError, openai.APITimeoutError) as exc:
            raise AssistantError("Поиск в интернете не ответил вовремя. Попробуй позже.") from exc
        except openai.APIError as exc:
            log.error("поиск в интернете завершился ошибкой: %s", exc)
            raise AssistantError("Поиск в интернете сейчас недоступен.") from exc
        if not response.choices or not response.choices[0].message.content:
            raise AssistantError("Поиск в интернете вернул пустой ответ.")
        message = response.choices[0].message
        raw = message.content or ""
        cost = getattr(response.usage, "cost", None) if response.usage else None
        return WebAnswer(
            text=clean_answer(raw),
            sources=pick_sources(raw, list(getattr(message, "annotations", None) or [])),
            cost=float(cost) if isinstance(cost, int | float) else None,
        )
