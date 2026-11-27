"""Общие зависимости приложения, которые получают обработчики бота и задачи планировщика."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

import httpx
from aiogram import Bot

from app.config import Settings
from app.db.base import Database
from app.google.gateway import GoogleGateway
from app.llm.agent import Agent
from app.stt.transcriber import Transcriber
from app.weather import WeatherService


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
    bot_username: str | None = None
    # Реплики одного пользователя обрабатываются по очереди, чтобы не перемешать историю диалога.
    user_locks: defaultdict[int, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock)
    )
