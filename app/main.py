"""Точка входа: собирает зависимости и запускает бота, планировщик и веб-сервер OAuth."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sys

import httpx
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from pydantic import ValidationError

from app.bot.dispatcher import build_dispatcher, set_bot_commands
from app.config import Settings, get_settings
from app.db.base import Database
from app.deps import Deps
from app.google.gateway import GoogleGateway
from app.google.oauth import GoogleOAuth, TokenCipher
from app.llm.agent import Agent, create_llm_client
from app.llm.tools import registry
from app.scheduler.jobs import build_scheduler
from app.stt.transcriber import build_transcriber
from app.web.oauth_server import start_web_server

log = logging.getLogger("app")


class StartupError(Exception):
    """Бот не может начать работу; текст объясняет, что исправить."""


def build_deps(settings: Settings, bot: Bot, db: Database, http: httpx.AsyncClient) -> Deps:
    oauth = GoogleOAuth(
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret.get_secret_value(),
        redirect_uri=settings.oauth_redirect_uri,
        http=http,
        cipher=TokenCipher(settings.token_encryption_key.get_secret_value()),
    )
    google = GoogleGateway(oauth, http)
    agent = Agent(
        create_llm_client(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key.get_secret_value(),
            timeout=settings.llm_timeout,
        ),
        model=settings.llm_model,
        registry=registry,
        google=google,
        max_tool_rounds=settings.llm_max_tool_rounds,
        request_timeout=settings.llm_timeout,
        history_max_messages=settings.history_max_messages,
        history_max_age=dt.timedelta(minutes=settings.history_max_age_minutes),
    )
    return Deps(
        settings=settings,
        db=db,
        bot=bot,
        http=http,
        google=google,
        agent=agent,
        stt=build_transcriber(settings),
    )


def build_bot(settings: Settings) -> Bot:
    session = None
    if settings.telegram_api_url:
        session = AiohttpSession(api=TelegramAPIServer.from_base(settings.telegram_api_url))
    return Bot(
        settings.bot_token.get_secret_value(),
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def run(settings: Settings | None = None, *, handle_signals: bool = True) -> None:
    settings = settings or get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Библиотеки на уровне INFO пишут в журнал адреса запросов, а в адресе Telegram — токен бота.
    for noisy in ("httpx", "httpcore", "apscheduler.executors", "aiogram.event"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    db = Database(settings.database_url)
    await db.create_schema()
    bot = build_bot(settings)
    web_runner = None
    scheduler = None
    async with httpx.AsyncClient(timeout=20) as http:
        deps = build_deps(settings, bot, db, http)
        try:
            try:
                me = await bot.get_me()
            except TelegramUnauthorizedError as exc:
                raise StartupError("Telegram отклонил токен бота. Проверь BOT_TOKEN.") from exc
            except TelegramNetworkError as exc:
                raise StartupError(f"Не удалось связаться с Telegram: {exc}") from exc
            deps.bot_username = me.username
            await set_bot_commands(bot)

            if settings.google_configured:
                web_runner = await start_web_server(deps)
            else:
                log.warning("GOOGLE_CLIENT_ID не задан: календари и почта отключены")

            scheduler = build_scheduler(deps)
            scheduler.start()

            log.info("бот @%s запущен, модель %s", me.username, settings.llm_model)
            await build_dispatcher(deps).start_polling(bot, handle_signals=handle_signals)
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if web_runner is not None:
                await web_runner.cleanup()
            await bot.session.close()
            await db.dispose()


def main() -> None:
    try:
        settings = get_settings()
    except ValidationError as exc:
        print("Ошибка в настройках (.env или переменные окружения):", file=sys.stderr)
        for error in exc.errors():
            name = str(error["loc"][0]).upper() if error["loc"] else "настройки"
            reason = "не задано" if error["type"] == "missing" else error["msg"]
            print(f"  {name}: {reason}", file=sys.stderr)
        sys.exit(1)
    try:
        asyncio.run(run(settings))
    except StartupError as exc:
        print(f"Бот не запущен: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
