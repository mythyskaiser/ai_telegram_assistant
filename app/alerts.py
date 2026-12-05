"""Сообщения разработчикам о сбоях.

Всё, что бот пишет в журнал как ошибку, дополнительно приходит разработчикам в Telegram:
иначе о поломке у пользователя узнаёшь, только открыв окно с журналом. Одинаковые ошибки не
засыпают чат — повтор приходит не чаще раза в десять минут, со счётчиком. Текстов сообщений
пользователей в уведомлениях нет, секреты вырезаются.

Отдельно отслеживаются затяжные отказы внешних сервисов: один сбой модели не повод будить
разработчика, а пять минут без ответов — повод.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import html
import logging
import re
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiohttp.http_exceptions import BadHttpMessage

from app.db.base import Database
from app.db.models import ErrorLog

log = logging.getLogger(__name__)


def _esc(text: str) -> str:
    """Экранирует текст для сообщения Telegram: опасны только <, > и &."""
    return html.escape(text, quote=False)


# Одинаковая ошибка приходит разработчику не чаще, чем раз в столько секунд.
COOLDOWN = 600
# Сколько сервис должен не отвечать, чтобы об этом сообщили.
OUTAGE_AFTER = 300
MESSAGE_LIMIT = 500
SERVICE_TITLES = {"llm": "Модель", "google": "Google"}

_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_KEY_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|ya29\.[A-Za-z0-9._-]{16,})")


@dataclass
class _Seen:
    sent_at: float
    suppressed: int = 0


@dataclass
class _Outage:
    since: float
    failures: int = 1
    reported: bool = False


class AdminAlerts:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        admin_ids: Sequence[int] | Callable[[], Sequence[int]],
        *,
        secrets: Sequence[str] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bot = bot
        self._db = db
        self._admin_ids = admin_ids
        self._secrets = [s for s in secrets if len(s) >= 6]
        self._clock = clock
        self._seen: dict[tuple[str, str, str], _Seen] = {}
        self._outages: dict[str, _Outage] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    # --- ошибки из журнала ---

    def handler(self) -> logging.Handler:
        """Обработчик журнала, который превращает записи уровня ERROR в сообщения."""
        return _AlertHandler(self, asyncio.get_running_loop())

    def clean(self, text: str) -> str:
        """Убирает из текста секреты: токен бота встречается в адресах запросов к Telegram."""
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return _KEY_RE.sub("***", _BOT_TOKEN_RE.sub("***", text))

    def report(self, record: logging.LogRecord) -> None:
        """Решает, слать ли сообщение об этой записи журнала, и ставит отправку в очередь."""
        error = record.exc_info[1] if record.exc_info else None
        kind = type(error).__name__ if error is not None else ""
        key = (record.name, str(record.msg), kind)
        now = self._clock()
        summary = self.clean(record.getMessage())[:MESSAGE_LIMIT]
        if error is not None:
            summary += f" — {kind}: {self.clean(str(error))[:200]}"
        self._spawn(self._remember(record.name, summary))

        seen = self._seen.get(key)
        if seen is not None and now - seen.sent_at < COOLDOWN:
            seen.suppressed += 1
            return
        repeated = seen.suppressed if seen is not None else 0
        self._seen[key] = _Seen(sent_at=now)

        moment = dt.datetime.fromtimestamp(record.created).strftime("%H:%M")
        lines = [
            f"🚨 <b>Ошибка в боте</b> · {moment}",
            _esc(self.clean(record.getMessage())),
        ]
        if error is not None:
            place = _location(error)
            where = f" — {_esc(place)}" if place else ""
            reason = _esc(self.clean(str(error))[:200])
            lines.append(f"<code>{_esc(kind)}: {reason}</code>{where}")
        if repeated:
            lines.append(f"С прошлого сообщения повторилась ещё {repeated} раз.")
        self._spawn(self.send("\n".join(lines)[:3500]))

    async def _remember(self, source: str, summary: str) -> None:
        """Записывает ошибку в базу: по этим записям считается статистика."""
        with contextlib.suppress(Exception):
            async with self._db.session() as session:
                session.add(ErrorLog(source=source[:128], summary=summary))
                await session.commit()

    # --- затяжные отказы сервисов ---

    def failure(self, service: str) -> None:
        """Сервис не ответил. Сообщение уходит, если так продолжается дольше пяти минут."""
        now = self._clock()
        outage = self._outages.get(service)
        if outage is None:
            self._outages[service] = _Outage(since=now)
            return
        outage.failures += 1
        if not outage.reported and now - outage.since >= OUTAGE_AFTER:
            outage.reported = True
            title = SERVICE_TITLES.get(service, service)
            minutes = int((now - outage.since) // 60)
            self._spawn(
                self.send(
                    f"⚠️ <b>{title} не отвечает уже {minutes} мин</b>\n"
                    f"Отказов подряд: {outage.failures}. Сообщу, когда заработает."
                )
            )

    def recovered(self, service: str) -> None:
        """Сервис ответил. Если о простое сообщали — сообщаем и о восстановлении."""
        outage = self._outages.pop(service, None)
        if outage is not None and outage.reported:
            title = SERVICE_TITLES.get(service, service)
            minutes = max(1, int((self._clock() - outage.since) // 60))
            self._spawn(self.send(f"✅ <b>{title} снова отвечает</b>\nПростой: {minutes} мин."))

    # --- отправка ---

    async def send(self, text: str) -> None:
        ids = self._admin_ids() if callable(self._admin_ids) else self._admin_ids
        for admin_id in ids:
            # Сбой при отправке уведомления не должен порождать новое уведомление.
            with contextlib.suppress(TelegramAPIError):
                await self._bot.send_message(admin_id, text)

    def _spawn(self, work: object) -> None:
        task = asyncio.ensure_future(work)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Дожидается отправки всех сообщений — нужно тестам и при остановке бота."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def _location(error: BaseException) -> str:
    """Место в коде бота, где возникла ошибка: «app/bot/views.py:88»."""
    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        path = frame.filename.replace("\\", "/")
        if "/app/" in path and "/site-packages/" not in path:
            return f"app/{path.rsplit('/app/', 1)[1]}:{frame.lineno}"
    return ""


class _AlertHandler(logging.Handler):
    def __init__(self, alerts: AdminAlerts, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(level=logging.ERROR)
        self._alerts = alerts
        self._loop = loop

    def emit(self, record: logging.LogRecord) -> None:
        # Собственные сбои уведомлений не пересылаются: иначе получился бы замкнутый круг.
        if record.name == __name__ or self._loop.is_closed():
            return
        # Веб-сервер бота открыт в интернет, и сканеры портов шлют ему не HTTP, а что попало.
        # Такой запрос отклонён, как и должен быть: это не сбой бота.
        error = record.exc_info[1] if record.exc_info else None
        if isinstance(error, BadHttpMessage):
            return
        # Журнал пишут и из других потоков (распознавание речи) — передаём в поток бота.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._alerts.report, record)
