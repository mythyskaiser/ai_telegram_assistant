"""Общие зависимости приложения, которые получают обработчики бота и задачи планировщика."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections import defaultdict
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
from aiogram import Bot

from app.alerts import AdminAlerts
from app.channels import ChannelReader
from app.config import Settings
from app.db.base import Database
from app.dgis import DgisClient
from app.google.gateway import GoogleGateway
from app.llm.agent import Agent
from app.llm.digest import DigestBuilder
from app.llm.matcher import MailMatcher
from app.llm.websearch import WebSearch
from app.stt.transcriber import Transcriber
from app.telegraph import Telegraph
from app.timeutils import get_tz, utcnow
from app.weather import WeatherService
from app.yclients import YclientsClient


@dataclass
class Deps:
    settings: Settings
    db: Database
    bot: Bot
    http: httpx.AsyncClient
    google: GoogleGateway
    weather: WeatherService
    agent: Agent
    stt: Transcriber | None = None
    web: WebSearch | None = None
    # Новости из каналов: чтение постов, сборка сводки моделью и публикация статьи.
    channels: ChannelReader | None = None
    digest: DigestBuilder | None = None
    telegraph: Telegraph | None = None
    # Поиск мест в 2ГИС; без ключа клиент «не настроен».
    places: DgisClient | None = None
    # Онлайн-запись в салоны через YCLIENTS; без ключа партнёра клиент «не настроен».
    salons: YclientsClient | None = None
    # Сверка новых писем с правилами «когда придёт письмо о…»; None — правила о письмах молчат.
    matcher: MailMatcher | None = None
    # Сообщения разработчикам о сбоях; None — некому сообщать (тесты, нет разработчиков).
    alerts: AdminAlerts | None = None
    bot_username: str | None = None
    # Реплики одного пользователя обрабатываются по очереди, чтобы не перемешать историю диалога.
    user_locks: defaultdict[int, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock)
    )
    # Сообщения альбомов, которые Telegram присылает по одному и которые ждут друг друга.
    albums: dict[tuple[int, str], list[Any]] = field(default_factory=dict)
    # Кому сейчас готовится сводка новостей, и сколько сводок готовится одновременно.
    news_running: set[int] = field(default_factory=set)
    news_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    # Фоновые задачи; ссылки хранятся, чтобы сборщик мусора не оборвал их на полпути.
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def is_admin(self, user_id: int | None) -> bool:
        """Разработчик ли это: ему приходят идеи пользователей и доступны оповещения."""
        return user_id is not None and user_id in self.settings.admin_user_ids

    def stats_day(self) -> dt.date:
        """Сегодняшняя дата для статистики — в часовом поясе бота по умолчанию."""
        return utcnow().astimezone(get_tz(self.settings.default_timezone)).date()

    def service_failed(self, service: str) -> None:
        """Внешний сервис не ответил: затяжной отказ уйдёт разработчикам."""
        if self.alerts is not None:
            self.alerts.failure(service)

    def service_ok(self, service: str) -> None:
        if self.alerts is not None:
            self.alerts.recovered(service)

    def spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Запускает работу в фоне: ответ пользователю её не ждёт."""
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task
