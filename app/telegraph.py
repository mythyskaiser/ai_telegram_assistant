"""Статьи в Telegraph (telegra.ph).

Ссылку на такую статью Telegram открывает прямо в приложении, отдельным окном «Быстрый
просмотр». Сервис бесплатный и не требует регистрации: бот один раз заводит себе учётную
запись и получает токен. Страница доступна любому, у кого есть ссылка, и удалить её нельзя,
поэтому в статьи попадает только то, что и так опубликовано в открытых каналах.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.errors import AssistantError

# Основной адрес и официальное зеркало. Зеркало — тот же сервис: принимает те же токены, а
# опубликованная страница открывается на обоих доменах (проверено 28.11.2026). Оно нужно
# там, где telegra.ph закрыт провайдером: с такого компьютера основной адрес не отвечает.
API_URLS = ("https://api.telegra.ph", "https://api.graph.org")
# Недоступный адрес должен отвалиться быстро, чтобы успеть попробовать зеркало.
TIMEOUT = httpx.Timeout(20.0, connect=6.0)
# Предел размера содержимого страницы. Проверено 28.11.2026: 65 277 байт JSON в UTF-8
# принимаются, 65 871 — уже нет (CONTENT_TOO_BIG). Считается именно длина строки в байтах.
MAX_CONTENT_BYTES = 64 * 1024
MAX_TITLE_LENGTH = 256

Node = str | dict[str, Any]


class TelegraphError(AssistantError):
    """Telegraph недоступен или не принял страницу."""

    def __init__(self, code: str, *, unreachable: bool = False) -> None:
        self.code = code
        # Сервис не ответил ни по одному адресу — в отличие от отказа, это может пройти само.
        self.unreachable = unreachable
        super().__init__(f"Telegraph не принял запрос: {code}")


def node(tag: str, *children: Node, **attrs: str) -> dict[str, Any]:
    """Элемент страницы: тег, вложенные элементы и атрибуты (href у ссылок)."""
    result: dict[str, Any] = {"tag": tag}
    if attrs:
        result["attrs"] = attrs
    if children:
        result["children"] = list(children)
    return result


def serialize(content: list[Node]) -> str:
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def content_size(content: list[Node]) -> int:
    """Размер содержимого в том виде, в каком его считает Telegraph."""
    return len(serialize(content).encode("utf-8"))


class Telegraph:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_urls: Sequence[str] = API_URLS,
        proxy: str | None = None,
    ) -> None:
        """`proxy` — адрес прокси, через который ходить в Telegraph, если он закрыт в сети."""
        self._http = http
        self._api_urls = list(api_urls)
        self._proxy = proxy or None

    async def _post(self, url: str, data: dict[str, str]) -> httpx.Response:
        if self._proxy is None:
            return await self._http.post(url, data=data, timeout=TIMEOUT)
        # Через прокси идут только запросы к Telegraph, остальным сервисам он не нужен.
        async with httpx.AsyncClient(proxy=self._proxy, timeout=TIMEOUT) as client:
            return await client.post(url, data=data)

    async def _call(self, method: str, **data: str) -> dict[str, Any]:
        problems = []
        for api_url in list(self._api_urls):
            try:
                response = await self._post(f"{api_url}/{method}", data)
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                # Адрес не отвечает из этой сети либо вместо ответа пришла страница-заглушка
                # провайдера. Пробуем следующий.
                problems.append(f"{urlsplit(api_url).hostname}: {type(exc).__name__}")
                continue
            if api_url != self._api_urls[0]:
                # Следующие запросы начнутся с адреса, который сработал.
                self._api_urls.remove(api_url)
                self._api_urls.insert(0, api_url)
            if not isinstance(payload, dict) or not payload.get("ok"):
                error = payload.get("error") if isinstance(payload, dict) else None
                raise TelegraphError(str(error or f"HTTP {response.status_code}"))
            result = payload.get("result")
            return result if isinstance(result, dict) else {}
        raise TelegraphError(f"сервис не отвечает ({'; '.join(problems)})", unreachable=True)

    async def create_account(self, short_name: str, author_name: str) -> str:
        """Заводит учётную запись и возвращает её токен."""
        result = await self._call(
            "createAccount", short_name=short_name[:32], author_name=author_name[:128]
        )
        token = result.get("access_token")
        if not token:
            raise TelegraphError("сервис не выдал токен")
        return str(token)

    async def create_page(
        self, token: str, *, title: str, content: list[Node], author_name: str = ""
    ) -> str:
        """Публикует страницу и возвращает её адрес."""
        result = await self._call(
            "createPage",
            access_token=token,
            title=title[:MAX_TITLE_LENGTH],
            author_name=author_name[:128],
            content=serialize(content),
        )
        url = result.get("url")
        if not url:
            raise TelegraphError("сервис не вернул адрес страницы")
        return str(url)
