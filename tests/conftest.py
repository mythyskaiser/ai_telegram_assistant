"""Общие фикстуры: временная БД, поддельные Telegram, Google и LLM.

Внешние сервисы подменяются на уровне HTTP-транспорта, поэтому код интеграций
(адреса, параметры запросов, разбор ответов) в тестах выполняется настоящий.
"""

from __future__ import annotations

import copy
import datetime as dt
import itertools
import json
import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import Chat, Message
from aiogram.types import User as TgUser

from app.bot.dispatcher import build_dispatcher
from app.config import Settings
from app.db.base import Database
from app.db.models import GoogleAccount, User
from app.deps import Deps
from app.google.gateway import GoogleGateway
from app.google.oauth import SCOPES, GoogleOAuth, TokenCipher
from app.llm.agent import Agent
from app.llm.tools import registry
from app.timeutils import UTC, utcnow

USER_ID = 1001
TZ = "Asia/Tokyo"


# --- Telegram ---


class FakeTelegram(BaseSession):
    """Сессия aiogram, которая никуда не ходит и запоминает вызовы Bot API."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self._ids = itertools.count(5000)

    async def close(self) -> None:
        pass

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: Any = None) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        if name in ("SendMessage", "EditMessageText", "EditMessageReplyMarkup"):
            return Message(
                message_id=next(self._ids),
                date=utcnow(),
                chat=Chat(id=getattr(method, "chat_id", None) or USER_ID, type="private"),
                text=getattr(method, "text", None),
            )
        if name == "GetMe":
            return TgUser(id=42, is_bot=True, first_name="Bot", username="test_bot")
        return True

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
        yield b""

    def of(self, name: str) -> list[Any]:
        return [call for call in self.calls if type(call).__name__ == name]

    @property
    def texts(self) -> list[str]:
        """Тексты отправленных и отредактированных сообщений по порядку."""
        return [
            c.text for c in self.calls if type(c).__name__ in ("SendMessage", "EditMessageText")
        ]

    @property
    def last_text(self) -> str:
        return self.texts[-1]

    def clear(self) -> None:
        self.calls.clear()


class UpdateFactory:
    """Собирает сырые обновления Telegram и скармливает их диспетчеру."""

    def __init__(self, dispatcher: Any, bot: Bot) -> None:
        self._dispatcher = dispatcher
        self._bot = bot
        self._ids = itertools.count(1)

    @staticmethod
    def _user(user_id: int) -> dict[str, Any]:
        return {"id": user_id, "is_bot": False, "first_name": "Иван", "username": "ivan"}

    def _message(self, user_id: int, **extra: Any) -> dict[str, Any]:
        return {
            "message_id": next(self._ids),
            "date": int(utcnow().timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": self._user(user_id),
            **extra,
        }

    async def text(self, text: str, user_id: int = USER_ID) -> None:
        await self._feed({"message": self._message(user_id, text=text)})

    async def voice(self, duration: int = 3, user_id: int = USER_ID) -> None:
        voice = {"file_id": "f1", "file_unique_id": "u1", "duration": duration, "file_size": 1000}
        await self._feed({"message": self._message(user_id, voice=voice)})

    async def click(self, data: str, user_id: int = USER_ID) -> None:
        bot_message = self._message(user_id, text="…")
        bot_message["from"] = {"id": 42, "is_bot": True, "first_name": "Bot"}
        await self._feed(
            {
                "callback_query": {
                    "id": f"cb{next(self._ids)}",
                    "from": self._user(user_id),
                    "chat_instance": "ci",
                    "data": data,
                    "message": bot_message,
                }
            }
        )

    async def _feed(self, payload: dict[str, Any]) -> None:
        await self._dispatcher.feed_raw_update(self._bot, {"update_id": next(self._ids), **payload})


# --- LLM ---


class FakeLLM:
    """Подменяет клиента OpenAI: отвечает по заранее заданному сценарию."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def say(self, text: str | None) -> FakeLLM:
        self.script.append(text)
        return self

    def call(self, *calls: tuple[str, dict[str, Any]]) -> FakeLLM:
        self.script.append(list(calls))
        return self

    def fail(self, error: Exception) -> FakeLLM:
        self.script.append(error)
        return self

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        assert self.script, "сценарий LLM исчерпан: модель вызвали больше раз, чем ожидалось"
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, list):
            tool_calls = [
                SimpleNamespace(
                    id=f"call_{next(self._ids)}",
                    type="function",
                    function=SimpleNamespace(
                        name=name,
                        arguments=args if isinstance(args, str) else json.dumps(args),
                    ),
                )
                for name, args in step
            ]
            message = SimpleNamespace(content=None, tool_calls=tool_calls)
        else:
            message = SimpleNamespace(content=step, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    def tool_results(self, request_index: int = -1) -> list[dict[str, Any]]:
        """Результаты инструментов, которые модель увидела в указанном запросе."""
        return [
            json.loads(m["content"])
            for m in self.requests[request_index]["messages"]
            if m["role"] == "tool"
        ]


# --- Google ---


class FakeGoogle:
    """Имитация Google OAuth, Calendar и Gmail поверх httpx.MockTransport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.calendars: dict[str, dict[str, Any]] = {
            "me@gmail.com": {"summary": "Иван", "primary": True},
            "work@group": {"summary": "Работа"},
            "family@group": {"summary": "Семья"},
        }
        self.events: dict[str, dict[str, dict[str, Any]]] = {cid: {} for cid in self.calendars}
        self.messages: dict[str, dict[str, Any]] = {}
        self.token_error: str | None = None
        self.grant_refresh_token = True
        self._ids = itertools.count(1)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # наполнение

    def add_event(
        self,
        calendar_id: str,
        title: str,
        start: dt.datetime | dt.date,
        end: dt.datetime | dt.date,
        **extra: Any,
    ) -> str:
        event_id = f"ev{next(self._ids)}"
        key = "dateTime" if isinstance(start, dt.datetime) else "date"
        self.events[calendar_id][event_id] = {
            "id": event_id,
            "status": "confirmed",
            "summary": title,
            "start": {key: start.isoformat()},
            "end": {key: end.isoformat()},
            **extra,
        }
        return event_id

    def add_message(
        self,
        sender: str,
        subject: str,
        snippet: str,
        *,
        body: str = "ПОЛНЫЙ ТЕКСТ ПИСЬМА",
        date: dt.datetime | None = None,
        important: bool = False,
        unread: bool = True,
    ) -> str:
        message_id = f"m{next(self._ids)}"
        labels = ["INBOX"] + (["UNREAD"] if unread else []) + (["IMPORTANT"] if important else [])
        self.messages[message_id] = {
            "id": message_id,
            "labelIds": labels,
            "snippet": snippet,
            "internalDate": str(int((date or utcnow()).timestamp() * 1000)),
            "headers": {"From": sender, "Subject": subject, "Date": "ignored"},
            "body": body,
        }
        return message_id

    def paths(self, method: str | None = None) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests if method in (None, r.method)]

    # маршрутизация

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "oauth2.googleapis.com":
            return self._oauth(request, path)
        if request.headers.get("authorization", "").removeprefix("Bearer ") == "":
            return httpx.Response(401, json={"error": {"message": "no token"}})
        if host == "gmail.googleapis.com":
            return self._gmail(request, path.removeprefix("/gmail/v1/users/me"))
        if host == "www.googleapis.com" and path.startswith("/calendar/v3"):
            return self._calendar(request, path.removeprefix("/calendar/v3"))
        return httpx.Response(404, json={"error": {"message": f"unexpected {host}{path}"}})

    def _oauth(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/revoke":
            return httpx.Response(200, json={})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if self.token_error:
            return httpx.Response(400, json={"error": self.token_error})
        payload: dict[str, Any] = {
            "access_token": f"access-{next(self._ids)}",
            "expires_in": 3600,
            "scope": " ".join(SCOPES),
            "token_type": "Bearer",
        }
        if form["grant_type"] == "authorization_code" and self.grant_refresh_token:
            payload["refresh_token"] = "refresh-secret"
        return httpx.Response(200, json=payload)

    def _gmail(self, request: httpx.Request, path: str) -> httpx.Response:
        params = request.url.params
        unread = sorted(
            (m for m in self.messages.values() if "UNREAD" in m["labelIds"]),
            key=lambda m: int(m["internalDate"]),
            reverse=True,
        )
        if path == "/profile":
            return httpx.Response(200, json={"emailAddress": "me@gmail.com"})
        if path == "/labels/INBOX":
            return httpx.Response(200, json={"id": "INBOX", "messagesUnread": len(unread)})
        if path == "/messages":
            limit = int(params.get("maxResults", 100))
            return httpx.Response(200, json={"messages": [{"id": m["id"]} for m in unread[:limit]]})
        message = self.messages.get(path.removeprefix("/messages/"))
        if message is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        result: dict[str, Any] = {
            "id": message["id"],
            "labelIds": message["labelIds"],
            "snippet": message["snippet"],
            "internalDate": message["internalDate"],
            "payload": {
                "headers": [{"name": k, "value": v} for k, v in message["headers"].items()]
            },
        }
        if params.get("format") != "metadata":
            # Настоящий Gmail в остальных форматах отдаёт тело письма.
            result["payload"]["body"] = {"data": message["body"]}
        return httpx.Response(200, json=result)

    def _calendar(self, request: httpx.Request, path: str) -> httpx.Response:
        method = request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/users/me/calendarList":
            items = [
                {"id": cid, "summary": c["summary"], "primary": c.get("primary", False)}
                for cid, c in self.calendars.items()
            ]
            return httpx.Response(200, json={"items": items})
        if path == "/calendars" and method == "POST":
            calendar_id = f"new{next(self._ids)}@group"
            self.calendars[calendar_id] = {"summary": body["summary"]}
            self.events[calendar_id] = {}
            return httpx.Response(200, json={"id": calendar_id, "summary": body["summary"]})

        parts = path.strip("/").split("/")  # calendars/{id}/events[/{event_id}[/move]]
        if len(parts) < 3 or parts[0] != "calendars" or parts[2] != "events":
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        events = self.events.get(parts[1])
        if events is None:
            return httpx.Response(404, json={"error": {"message": "Calendar not found"}})

        if len(parts) == 3:
            if method == "POST":
                event_id = f"ev{next(self._ids)}"
                events[event_id] = {"id": event_id, "status": "confirmed", **body}
                return httpx.Response(200, json=events[event_id])
            time_min = dt.datetime.fromisoformat(request.url.params["timeMin"])
            time_max = dt.datetime.fromisoformat(request.url.params["timeMax"])
            items = [e for e in events.values() if _overlaps(e, time_min, time_max)]
            return httpx.Response(200, json={"items": sorted(items, key=_start)})

        event = events.get(parts[3])
        if event is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if len(parts) == 5 and parts[4] == "move":
            destination = request.url.params["destination"]
            self.events[destination][event["id"]] = events.pop(event["id"])
            return httpx.Response(200, json=event)
        if method == "PATCH":
            event.update(body)
        elif method == "DELETE":
            del events[event["id"]]
            return httpx.Response(204)
        return httpx.Response(200, json=event)


def _start(event: dict[str, Any]) -> dt.datetime:
    raw = event["start"]
    if "dateTime" in raw:
        return dt.datetime.fromisoformat(raw["dateTime"]).astimezone(UTC)
    return dt.datetime.combine(dt.date.fromisoformat(raw["date"]), dt.time.min, UTC)


def _overlaps(event: dict[str, Any], time_min: dt.datetime, time_max: dt.datetime) -> bool:
    raw = event["end"]
    if "dateTime" in raw:
        end = dt.datetime.fromisoformat(raw["dateTime"]).astimezone(UTC)
    else:
        end = dt.datetime.combine(dt.date.fromisoformat(raw["date"]), dt.time.min, UTC)
    return _start(event) < time_max and end > time_min


# --- фикстуры ---

_SHARED_DEPS: Deps | None = None
_DISPATCHER: Any = None


@pytest.fixture
def settings(tmp_path: Any) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        default_timezone=TZ,
        google_client_id="client-id",
        google_client_secret="client-secret",
        stt_backend="none",
    )


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
async def deps(
    settings: Settings, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle
) -> AsyncIterator[Deps]:
    """Зависимости приложения с подменёнными внешними сервисами.

    Маршрутизаторы aiogram можно подключить к диспетчеру только один раз, поэтому диспетчер
    и объект Deps общие на все тесты, а содержимое Deps обновляется перед каждым.
    """
    global _SHARED_DEPS, _DISPATCHER
    db = Database(settings.database_url)
    await db.create_schema()
    http = httpx.AsyncClient(transport=google.transport())
    oauth = GoogleOAuth(
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret.get_secret_value(),
        redirect_uri=settings.oauth_redirect_uri,
        http=http,
        cipher=TokenCipher(settings.token_encryption_key.get_secret_value()),
    )
    gateway = GoogleGateway(oauth, http)
    bot = Bot(
        settings.bot_token.get_secret_value(),
        session=telegram,
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    agent = Agent(llm, model="test-model", registry=registry, google=gateway)  # type: ignore[arg-type]
    fresh = Deps(
        settings=settings, db=db, bot=bot, http=http, google=gateway, agent=agent,
        bot_username="test_bot",
    )  # fmt: skip
    if _SHARED_DEPS is None:
        _SHARED_DEPS = fresh
        _DISPATCHER = build_dispatcher(_SHARED_DEPS)
    else:
        for name in vars(fresh):
            setattr(_SHARED_DEPS, name, getattr(fresh, name))
    yield _SHARED_DEPS
    await http.aclose()
    await db.dispose()


@pytest.fixture
def tg(deps: Deps) -> UpdateFactory:
    return UpdateFactory(_DISPATCHER, deps.bot)


@pytest.fixture
async def user(deps: Deps) -> User:
    """Пользователь без подключённого Google."""
    async with deps.db.session() as session:
        user = User(id=USER_ID, first_name="Иван", username="ivan", timezone=TZ)
        session.add(user)
        await session.commit()
        return user


@pytest.fixture
async def connected_user(deps: Deps, user: User) -> User:
    """Пользователь с подключённым Google и выбранными календарями."""
    async with deps.db.session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        stored.work_calendar_id, stored.work_calendar_name = "work@group", "Работа"
        stored.family_calendar_id, stored.family_calendar_name = "family@group", "Семья"
        cipher = TokenCipher(deps.settings.token_encryption_key.get_secret_value())
        session.add(
            GoogleAccount(
                user_id=user.id,
                email="me@gmail.com",
                refresh_token=cipher.encrypt("refresh-secret"),
                access_token=cipher.encrypt("access-initial"),
                access_expires_at=utcnow() + dt.timedelta(hours=1),
                scopes=" ".join(SCOPES),
            )
        )
        await session.commit()
        return stored
