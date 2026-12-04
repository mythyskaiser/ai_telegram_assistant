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

from app.alerts import AdminAlerts
from app.bot.dispatcher import build_dispatcher, set_bot_commands
from app.channels import ChannelReader
from app.config import Settings, get_settings
from app.db.base import Database
from app.deps import Deps
from app.dgis import DgisClient
from app.google.gateway import GoogleGateway
from app.google.oauth import GoogleOAuth, TokenCipher
from app.llm.agent import Agent, create_llm_client
from app.llm.digest import DigestBuilder
from app.llm.matcher import MailMatcher
from app.llm.providers import Backup
from app.llm.tier import ServiceTier
from app.llm.tools import registry
from app.llm.tools.registry import ToolLimits
from app.llm.websearch import WebSearch
from app.scheduler.jobs import build_scheduler
from app.stt.transcriber import Transcriber, build_transcriber
from app.telegraph import Telegraph
from app.weather import WeatherService
from app.web.oauth_server import start_web_server
from app.yclients import YclientsClient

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
    weather = WeatherService(http)
    channels = ChannelReader(http) if settings.news_enabled else None
    places = DgisClient(http, settings.dgis_api_key.get_secret_value(), settings.dgis_api_url)
    salons = YclientsClient(
        http, settings.yclients_partner_token.get_secret_value(), settings.yclients_api_url
    )
    client = create_llm_client(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key.get_secret_value(),
        timeout=settings.llm_timeout,
    )
    tier = ServiceTier(settings.llm_service_tier)
    backup = None
    if settings.backup_configured:
        backup = Backup(
            create_llm_client(
                base_url=settings.llm_backup_base_url,
                api_key=settings.llm_backup_api_key.get_secret_value(),
                timeout=settings.llm_timeout,
            ),
            model=settings.llm_backup_model,
            tier=ServiceTier(settings.llm_backup_service_tier),
            memory=settings.llm_backup_retry_minutes * 60,
            probe_after=settings.llm_probe_after,
        )
    # Всё, кроме самого диалога, идёт через запасной сервис, если он задан.
    side_client = backup.client if backup else client
    side_tier = backup.tier if backup else tier
    # Сводку основной сервис пишет, только если для неё названа его же модель; при его отказе
    # её допишет запасная модель.
    news_on_main = backup is not None and settings.news_model == settings.llm_model
    agent = Agent(
        client,
        model=settings.llm_model,
        strong_model=settings.llm_strong_model,
        service_tier=tier,
        backup=backup,
        repeat_after=settings.llm_repeat_after,
        quick_replies=settings.llm_quick_replies,
        registry=registry,
        google=google,
        weather=weather,
        channels=channels,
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
        weather=weather,
        agent=agent,
        stt=build_transcriber(settings),
        web=WebSearch(side_client, model=settings.web_search_model, timeout=settings.llm_timeout)
        if settings.web_search_enabled
        else None,
        channels=channels,
        salons=salons,
        places=places,
        matcher=MailMatcher(
            side_client,
            model=backup.model if backup else settings.llm_model,
            service_tier=side_tier,
        ),
        digest=DigestBuilder(
            client if news_on_main else side_client,
            model=settings.news_model,
            timeout=settings.news_timeout,
            service_tier=tier if news_on_main else side_tier,
            posts_per_request=settings.news_posts_per_request,
            backup=backup if news_on_main else None,
        )
        if settings.news_enabled
        else None,
        telegraph=Telegraph(http, proxy=settings.telegraph_proxy)
        if settings.news_enabled
        else None,
    )


def build_bot(settings: Settings) -> Bot:
    session = None
    if settings.telegram_api_url:
        session = AiohttpSession(api=TelegramAPIServer.from_base(settings.telegram_api_url))
    return Bot(
        settings.bot_token.get_secret_value(),
        session=session,
        # Предпросмотр ссылок выключен: под ответами из интернета он занимал бы пол-экрана.
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


def _models_line(settings: Settings) -> str:
    """Чем отвечает бот — одной строкой для журнала запуска."""
    line = settings.llm_model
    strong = settings.llm_strong_model
    if strong and strong != settings.llm_model:
        line += f" (сложные просьбы — {strong})"
    if settings.llm_service_tier:
        line += f", тариф {settings.llm_service_tier}"
    if settings.backup_configured:
        line += f"; запасной сервис — {settings.llm_backup_model}"
    return line


async def _warm_up_stt(stt: Transcriber) -> None:
    try:
        await stt.warm_up()
    except Exception as exc:
        # Чаще всего это сеть; длинная трассировка здесь только мешает увидеть причину.
        log.error(
            "не удалось подготовить распознавание речи (%s: %s); "
            "попытка повторится на первом голосовом сообщении",
            type(exc).__name__,
            exc,
        )


async def run(settings: Settings | None = None, *, handle_signals: bool = True) -> None:
    settings = settings or get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # На уровне INFO библиотеки пишут в журнал адрес каждого запроса: это заглушает сообщения
    # самого бота, а в адресах встречаются токены.
    for noisy in (
        "httpx",
        "httpx2",
        "httpcore",
        "httpcore2",
        "apscheduler.executors",
        "apscheduler.scheduler",
        "aiogram.event",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # Совет завести токен Hugging Face для скачивания открытой модели не нужен.
    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)

    db = Database(settings.database_url)
    await db.create_schema()
    bot = build_bot(settings)
    web_runner = None
    scheduler = None
    warm_up = None
    alert_handler: logging.Handler | None = None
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

            if settings.admin_user_ids:
                # Ошибки из журнала дополнительно приходят разработчикам в Telegram.
                deps.alerts = AdminAlerts(
                    bot,
                    db,
                    settings.admin_user_ids,
                    secrets=[
                        settings.bot_token.get_secret_value(),
                        settings.llm_api_key.get_secret_value(),
                        settings.llm_backup_api_key.get_secret_value(),
                        settings.google_client_secret.get_secret_value(),
                        settings.token_encryption_key.get_secret_value(),
                    ],
                )
                alert_handler = deps.alerts.handler()
                logging.getLogger().addHandler(alert_handler)
            else:
                log.warning(
                    "ADMIN_USER_IDS не задан: идеи пользователей сохраняются, но никому не "
                    "пересылаются. Свой Telegram ID можно узнать командой /id"
                )

            scheduler = build_scheduler(deps)
            scheduler.start()

            if deps.stt is not None:
                # Модель речи готовится в фоне, чтобы первое голосовое не ждало её загрузки.
                warm_up = asyncio.create_task(_warm_up_stt(deps.stt))

            log.info("бот @%s запущен, модель %s", me.username, _models_line(settings))
            await build_dispatcher(deps).start_polling(bot, handle_signals=handle_signals)
        finally:
            if warm_up is not None:
                warm_up.cancel()
            for task in list(deps.tasks):
                task.cancel()  # недособранные сводки новостей при остановке не доделываются
            if alert_handler is not None:
                logging.getLogger().removeHandler(alert_handler)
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
            reason = reason.removeprefix("Value error, ")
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
