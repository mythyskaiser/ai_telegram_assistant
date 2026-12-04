"""Общие фикстуры: временная БД, поддельные Telegram, Google и LLM.

Внешние сервисы подменяются на уровне HTTP-транспорта, поэтому код интеграций
(адреса, параметры запросов, разбор ответов) в тестах выполняется настоящий.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import itertools
import json
import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.types import Chat, Message
from aiogram.types import File as TgFile
from aiogram.types import User as TgUser

from app import features
from app.bot.dispatcher import build_dispatcher
from app.channels import ChannelReader
from app.config import Settings
from app.db.base import Database
from app.db.models import GoogleAccount, User
from app.deps import Deps
from app.dgis import DgisClient
from app.google.gateway import GoogleGateway
from app.google.oauth import SCOPES, GoogleOAuth, TokenCipher
from app.llm.agent import Agent
from app.llm.digest import DigestBuilder
from app.llm.matcher import MailMatcher
from app.llm.tools import registry
from app.llm.tools.registry import ToolLimits
from app.llm.websearch import WebSearch
from app.telegraph import Telegraph
from app.timeutils import utcnow
from app.weather import WeatherService
from app.yclients import YclientsClient
from tests.fake_dgis import FakeDgis
from tests.fake_google import FakeGoogle
from tests.fake_telegram_web import FakeChannels, FakeTelegraph
from tests.fake_weather import FakeWeather, fake_internet
from tests.fake_yclients import FakeYclients

# Функции и инструменты нового пользователя: всё, кроме функций «по желанию» (калории).
DEFAULT_FEATURES = {feature.key for feature in features.FEATURES if not feature.opt_in}
DEFAULT_TOOLS = [
    name
    for name in registry.names
    if (owner := features.owner_of(name)) is None or not owner.opt_in
]

USER_ID = 1001
ADMIN_ID = 9001  # разработчик, которому приходят идеи пользователей
TZ = "Asia/Tokyo"


# --- Telegram ---


class FakeTelegram(BaseSession):
    """Сессия aiogram, которая никуда не ходит и запоминает вызовы Bot API."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self.files: dict[str, bytes] = {}  # содержимое файлов по file_id — для скачивания
        self.blocked: set[int] = set()  # кто заблокировал бота: им сообщения не доходят
        self.flood_once: dict[int, int] = {}  # кому Telegram один раз велит подождать N секунд
        self._ids = itertools.count(5000)

    async def close(self) -> None:
        pass

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: Any = None) -> Any:
        name = type(method).__name__
        chat_id = getattr(method, "chat_id", None)
        if name == "SendMessage" and chat_id in self.blocked:
            raise TelegramForbiddenError(method, "Forbidden: bot was blocked by the user")
        if name == "SendMessage" and chat_id in self.flood_once:
            wait = self.flood_once.pop(chat_id)
            raise TelegramRetryAfter(method, "Flood control exceeded", retry_after=wait)
        self.calls.append(method)
        if name in ("SendMessage", "EditMessageText", "EditMessageReplyMarkup"):
            return Message(
                message_id=next(self._ids),
                date=utcnow(),
                chat=Chat(id=getattr(method, "chat_id", None) or USER_ID, type="private"),
                text=getattr(method, "text", None),
            )
        if name == "GetMe":
            return TgUser(id=42, is_bot=True, first_name="Bot", username="test_bot")
        if name == "GetFile":
            file_id = method.file_id  # type: ignore[attr-defined]
            return TgFile(file_id=file_id, file_unique_id=file_id, file_path=file_id)
        return True

    async def stream_content(self, url: str, *args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
        yield self.files.get(url.rsplit("/", 1)[-1], b"")

    def sent_to(self, chat_id: int) -> list[Any]:
        return [c for c in self.of("SendMessage") if c.chat_id == chat_id]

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
        # Имена в Telegram для людей, которых в тесте несколько: id → (имя, @имя).
        self.names: dict[int, tuple[str, str]] = {}

    def _user(self, user_id: int) -> dict[str, Any]:
        first_name, username = self.names.get(user_id, ("Иван", "ivan"))
        return {"id": user_id, "is_bot": False, "first_name": first_name, "username": username}

    def _message(self, user_id: int, **extra: Any) -> dict[str, Any]:
        return {
            "message_id": next(self._ids),
            "date": int(utcnow().timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": self._user(user_id),
            **extra,
        }

    async def text(
        self,
        text: str,
        user_id: int = USER_ID,
        *,
        reply_to: int | None = None,
        reply_to_text: str = "…",
        forwarded_from: tuple[str | None, str] | None = None,
        entities: list[dict[str, Any]] | None = None,
    ) -> None:
        """Текстовое сообщение; `reply_to` — id сообщения бота, на которое это ответ.

        `forwarded_from` — (@имя, название) канала, из которого пост переслан.
        """
        extra: dict[str, Any] = {"text": text}
        if entities:
            extra["entities"] = entities  # оформление: жирный, ссылки, сама команда
        if forwarded_from is not None:
            username, title = forwarded_from
            chat = {"id": -1001234567890, "type": "channel", "title": title}
            extra["forward_origin"] = {
                "type": "channel",
                "date": int(utcnow().timestamp()),
                "chat": chat | ({"username": username} if username else {}),
                "message_id": 77,
            }
        if reply_to is not None:
            extra["reply_to_message"] = {
                "message_id": reply_to,
                "date": int(utcnow().timestamp()),
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": 42, "is_bot": True, "first_name": "Bot"},
                "text": reply_to_text,
            }
        await self._feed({"message": self._message(user_id, **extra)})

    async def photo(
        self, file_id: str = "photo1", caption: str | None = None, *, album: str | None = None
    ) -> None:
        sizes = [
            {"file_id": f"{file_id}-small", "file_unique_id": "s", "width": 90, "height": 90},
            {"file_id": file_id, "file_unique_id": "b", "width": 1280, "height": 960},
        ]
        extra: dict[str, Any] = {"photo": sizes}
        if caption:
            extra["caption"] = caption
        if album:
            extra["media_group_id"] = album
        await self._feed({"message": self._message(USER_ID, **extra)})

    async def document(
        self,
        file_id: str,
        name: str,
        caption: str | None = None,
        *,
        mime: str | None = None,
        size: int = 1000,
    ) -> None:
        document = {"file_id": file_id, "file_unique_id": file_id, "file_name": name}
        document |= {"file_size": size} | ({"mime_type": mime} if mime else {})
        extra: dict[str, Any] = {"document": document}
        if caption:
            extra["caption"] = caption
        await self._feed({"message": self._message(USER_ID, **extra)})

    async def contact(self, phone: str, *, owner: int | None = USER_ID) -> None:
        """Сообщение «Поделиться номером». `owner` — чей это номер: свой Telegram подписывает
        id отправителя, чужой контакт из записной книжки приходит без него или с другим."""
        contact: dict[str, Any] = {"phone_number": phone, "first_name": "Иван"}
        if owner is not None:
            contact["user_id"] = owner
        await self._feed({"message": self._message(USER_ID, contact=contact)})

    async def location(self, latitude: float, longitude: float) -> None:
        """Геопозиция, которой человек делится кнопкой Telegram."""
        point = {"latitude": latitude, "longitude": longitude}
        await self._feed({"message": self._message(USER_ID, location=point)})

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


HANG = object()
REFUSE = object()


class FakeLLM:
    """Подменяет клиента OpenAI: отвечает по заранее заданному сценарию."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        # Учёт, который провайдер прикладывает к ответу: токены и стоимость. None — не сообщает.
        self.usage: Any = None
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

    def hang(self) -> FakeLLM:
        """Запрос, на который модель не отвечает."""
        self.script.append(HANG)
        return self

    def refuse(self) -> FakeLLM:
        """Модель отказалась отвечать: сработал её фильтр содержания, текста нет."""
        self.script.append(REFUSE)
        return self

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        assert self.script, "сценарий LLM исчерпан: модель вызвали больше раз, чем ожидалось"
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if step is HANG:
            await asyncio.sleep(3600)
        if step is REFUSE:
            message = SimpleNamespace(content="", tool_calls=None)
            choice = SimpleNamespace(message=message, finish_reason="content_filter")
            return SimpleNamespace(choices=[choice], usage=self.usage)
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
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=self.usage)

    def said(self, request_index: int = -1) -> Any:
        """Реплика пользователя, на которую модель отвечает в указанном запросе.

        Последним в запросе стоит сообщение «Контекст», поэтому реплика — перед ним.
        """
        messages = self.requests[request_index]["messages"]
        return next(m for m in reversed(messages) if m["role"] == "user")

    def context(self, request_index: int = -1) -> str:
        """Сообщение «Контекст» из указанного запроса: время, настройки и факты о человеке."""
        system = [m for m in self.requests[request_index]["messages"] if m["role"] == "system"]
        assert len(system) == 2, "в запросе должны быть правила и контекст"
        return system[1]["content"]

    def rules(self, request_index: int = -1) -> str:
        """Неизменные правила — первое сообщение запроса."""
        return self.requests[request_index]["messages"][0]["content"]

    def tool_results(self, request_index: int = -1) -> list[dict[str, Any]]:
        """Результаты инструментов, которые модель увидела в указанном запросе."""
        return [
            json.loads(m["content"])
            for m in self.requests[request_index]["messages"]
            if m["role"] == "tool"
        ]


class FakeMatchLLM:
    """Подменяет модель, которая сверяет письма с правилами: отвечает заданными совпадениями."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        # {номер условия: номера писем}, считая с единицы, — как их называет модель.
        self.matches: dict[int, list[int]] = {}
        self.error: Exception | None = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        if self.error is not None:
            raise self.error
        found = [{"rule": rule, "emails": emails} for rule, emails in self.matches.items()]
        content = json.dumps({"matches": found})
        message = SimpleNamespace(content=content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


class FakeSearch:
    """Подменяет модель с поиском в интернете: отвечает заданным текстом с источниками."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.answer = "Новый Samsung Galaxy S22 Ultra стоит от 57 990 ₽ [1], б/у — от 26 990 ₽ [2]."
        self.sources = [
            ("DNS", "https://www.dns-shop.ru/product/s22-ultra/"),
            ("Авито", "https://www.avito.ru/s22-ultra"),
        ]
        self.cost: float | None = 0.19
        self.error: Exception | None = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        if self.error is not None:
            raise self.error
        annotations = [
            SimpleNamespace(type="url_citation", url_citation=SimpleNamespace(title=title, url=url))
            for title, url in self.sources
        ]
        message = SimpleNamespace(content=self.answer, annotations=annotations)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(cost=self.cost)
        )


class FakeDigestLLM:
    """Подменяет модель, которая пишет сводку новостей.

    По умолчанию делает из каждого поста отдельный сюжет; `reply` задаёт ответ целиком.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply: str | None = None
        self.cost: float | None = 0.57
        self.error: Exception | None = None
        # Модель отказалась читать посты: сработал её фильтр содержания.
        self.refuses = False
        # Фильтр срабатывает только на запрос, где есть это слово.
        self.refuse_word: str | None = None
        # Ответ на запрос, где постов больше стольких, не помещается и обрывается.
        self.cut_over: int | None = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def posts(self, request_index: int = -1) -> list[str]:
        """Посты, которые модель получила в запросе, по порядку номеров."""
        body = self.requests[request_index]["messages"][1]["content"]
        return [line.split("] ", 1)[1] for line in body.split("\n\n")]

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append(copy.deepcopy(kwargs))
        if self.error is not None:
            raise self.error
        if kwargs.get("max_tokens") == 1:  # проверочный запрос, а не сводка
            choice = SimpleNamespace(message=SimpleNamespace(content=""), finish_reason="length")
            return SimpleNamespace(choices=[choice], usage=None)
        body = kwargs["messages"][1]["content"]
        if self.refuses or (self.refuse_word and self.refuse_word in body):
            choice = SimpleNamespace(
                message=SimpleNamespace(content=""), finish_reason="content_filter"
            )
            return SimpleNamespace(choices=[choice], usage=SimpleNamespace(cost=0.0))
        if self.cut_over is not None and len(self.posts()) > self.cut_over:
            choice = SimpleNamespace(
                message=SimpleNamespace(content='{"stories": [{"title": "Начало'),
                finish_reason="length",
            )
            return SimpleNamespace(choices=[choice], usage=SimpleNamespace(cost=self.cost))
        content = self.reply
        if content is None:
            stories = [
                {
                    "title": text.split(") ", 1)[1][:60],
                    "summary": f"Суть: {text.split(') ', 1)[1][:80]}",
                    "section": "Общество",
                    "posts": [number],
                }
                for number, text in enumerate(self.posts(), start=1)
            ]
            content = json.dumps({"stories": stories}, ensure_ascii=False)
        message = SimpleNamespace(content=content)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(cost=self.cost)
        )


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
        admin_user_ids=[ADMIN_ID],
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
def weather() -> FakeWeather:
    return FakeWeather()


@pytest.fixture
def search() -> FakeSearch:
    return FakeSearch()


@pytest.fixture
def site() -> FakeChannels:
    """Открытые страницы Telegram-каналов."""
    return FakeChannels()


@pytest.fixture
def telegraph() -> FakeTelegraph:
    return FakeTelegraph()


@pytest.fixture
def digest_llm() -> FakeDigestLLM:
    return FakeDigestLLM()


@pytest.fixture
def match_llm() -> FakeMatchLLM:
    return FakeMatchLLM()


@pytest.fixture
def dgis() -> FakeDgis:
    """Подставной справочник 2ГИС."""
    return FakeDgis()


@pytest.fixture
def yclients() -> FakeYclients:
    """Подставной сервис записи в салоны."""
    return FakeYclients()


@pytest.fixture
async def deps(
    settings: Settings,
    telegram: FakeTelegram,
    llm: FakeLLM,
    google: FakeGoogle,
    weather: FakeWeather,
    search: FakeSearch,
    site: FakeChannels,
    telegraph: FakeTelegraph,
    digest_llm: FakeDigestLLM,
    match_llm: FakeMatchLLM,
    yclients: FakeYclients,
    dgis: FakeDgis,
) -> AsyncIterator[Deps]:
    """Зависимости приложения с подменёнными внешними сервисами.

    Маршрутизаторы aiogram можно подключить к диспетчеру только один раз, поэтому диспетчер
    и объект Deps общие на все тесты, а содержимое Deps обновляется перед каждым.
    """
    global _SHARED_DEPS, _DISPATCHER
    db = Database(settings.database_url)
    await db.create_schema()
    http = httpx.AsyncClient(
        transport=fake_internet(google, weather, site, telegraph, yclients, dgis)
    )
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
    weather_service = WeatherService(http)
    reader = ChannelReader(http, page_delay=0)
    salons = YclientsClient(http, yclients.token)
    places = DgisClient(http, dgis.key)
    agent = Agent(  # type: ignore[arg-type]
        llm,
        model="test-model",
        registry=registry,
        google=gateway,
        weather=weather_service,
        channels=reader,
        salons=salons,
        places=places,
        limits=ToolLimits(
            web_search_enabled=settings.web_search_enabled,
            web_search_daily_limit=settings.web_search_daily_limit,
            web_subscription_limit=settings.web_subscription_limit,
            news_enabled=settings.news_enabled,
            news_channel_limit=settings.news_channel_limit,
            news_daily_limit=settings.news_daily_limit,
            places_daily_limit=settings.places_daily_limit,
        ),
    )
    fresh = Deps(
        settings=settings, db=db, bot=bot, http=http, google=gateway, weather=weather_service,
        agent=agent, bot_username="test_bot",
        web=WebSearch(search, model="perplexity/sonar"),  # type: ignore[arg-type]
        channels=reader,
        salons=salons,
        places=places,
        digest=DigestBuilder(digest_llm, model="news-model"),  # type: ignore[arg-type]
        matcher=MailMatcher(match_llm, model="match-model"),  # type: ignore[arg-type]
        telegraph=Telegraph(http),
    )  # fmt: skip
    if _SHARED_DEPS is None:
        _SHARED_DEPS = fresh
        _DISPATCHER = build_dispatcher(_SHARED_DEPS)
    else:
        for name in vars(fresh):
            setattr(_SHARED_DEPS, name, getattr(fresh, name))
    yield _SHARED_DEPS
    for task in list(_SHARED_DEPS.tasks):
        task.cancel()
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
