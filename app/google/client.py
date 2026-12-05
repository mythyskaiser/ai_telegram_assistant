"""HTTP-клиент Google API от имени одного пользователя."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.errors import AssistantError, GoogleApiError

TokenGetter = Callable[[bool], Awaitable[str]]


async def together[T](*requests: Awaitable[T]) -> list[T]:
    """Выполняет запросы одновременно и возвращается, только когда закончились все.

    `asyncio.gather` при первой ошибке сразу отдаёт её вызывающему, а остальные запросы
    продолжают работать сами по себе. Запросы к Google берут токен через сессию БД
    вызывающего: такой брошенный запрос писал в сессию, которую тот уже откатил или закрыл,
    и незакрытая запись блокировала базу для всех, пока её не убирал сборщик мусора.
    """
    results = await asyncio.gather(*requests, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return list(results)  # type: ignore[arg-type]


class GoogleClient:
    """Добавляет к запросам access-токен и один раз повторяет запрос после его обновления.

    `get_token(force_refresh)` ходит в БД через сессию текущего запроса. Сессию нельзя
    использовать из нескольких корутин сразу, поэтому токен берётся под блокировкой и
    запоминается: параллельные запросы (два календаря, пачка писем) к БД не обращаются.
    """

    def __init__(self, http: httpx.AsyncClient, get_token: TokenGetter) -> None:
        self._http = http
        self._get_token = get_token
        self._token: str | None = None
        self._failed: AssistantError | None = None
        self._lock = asyncio.Lock()

    async def _auth_header(self, *, stale: str | None = None) -> tuple[str, dict[str, str]]:
        async with self._lock:
            if self._failed is not None:
                # Токен получить не удалось. Соседние запросы не идут за ним снова: первый
                # отказ уже ушёл вызывающему, и сессия БД, возможно, им откатена.
                raise self._failed
            try:
                if self._token is None:
                    self._token = await self._get_token(False)
                elif stale is not None and self._token == stale:
                    self._token = await self._get_token(True)
            except AssistantError as exc:
                self._failed = exc
                raise
            return self._token, {"Authorization": f"Bearer {self._token}"}

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        token, headers = await self._auth_header()
        try:
            response = await self._http.request(
                method, url, params=params, json=json, headers=headers
            )
            if response.status_code == 401:
                _, headers = await self._auth_header(stale=token)
                response = await self._http.request(
                    method, url, params=params, json=json, headers=headers
                )
        except httpx.HTTPError as exc:
            raise AssistantError(f"Не удалось связаться с Google: {exc}") from exc
        if response.status_code >= 400:
            raise GoogleApiError(response.status_code, _error_message(response))
        return response.json() if response.content else None

    async def get(self, url: str, **kwargs: Any) -> Any:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        return await self.request("POST", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> Any:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> Any:
        return await self.request("DELETE", url, **kwargs)


def _error_message(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except ValueError:
        return response.text[:200] or response.reason_phrase
    if isinstance(error, dict):
        return str(error.get("message") or error.get("status") or response.reason_phrase)
    return str(error or response.reason_phrase)
