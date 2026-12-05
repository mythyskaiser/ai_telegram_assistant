"""Подключение к БД и общие типы колонок."""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

from sqlalchemy import DateTime, event, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateColumn
from sqlalchemy.types import TypeDecorator

from app.timeutils import UTC

log = logging.getLogger(__name__)

# Секунды ожидания чужой записи в SQLite, прежде чем считать базу занятой.
WRITE_WAIT = 60


class UTCDateTime(TypeDecorator[dt.datetime]):
    """Хранит момент времени в UTC и всегда возвращает осведомлённый datetime.

    SQLite не хранит смещение, поэтому наивные значения в БД считаются UTC.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: dt.datetime | None, dialect: object) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("в БД можно записывать только datetime с часовым поясом")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(
        self, value: dt.datetime | None, dialect: object
    ) -> dt.datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Database:
    def __init__(self, url: str) -> None:
        parsed = make_url(url)
        self.is_sqlite = parsed.get_backend_name() == "sqlite"
        connect_args: dict[str, object] = {}
        if self.is_sqlite:
            # Сколько ждать, пока другое соединение закончит запись. Запись бывает долгой:
            # задание обновило токен Google и, не закрыв транзакцию, ждёт ответа сервиса.
            # С запасом на такой случай соседнее задание дождётся, а не упадёт с
            # «database is locked».
            connect_args["timeout"] = WRITE_WAIT
            if parsed.database and parsed.database != ":memory:":
                Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        self.engine: AsyncEngine = create_async_engine(url, connect_args=connect_args)
        if self.is_sqlite:
            event.listen(self.engine.sync_engine, "connect", _configure_sqlite)
        # expire_on_commit=False: объекты остаются пригодными после промежуточных коммитов,
        # которые нужны, чтобы не держать блокировку записи на время запроса к LLM.
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> AsyncSession:
        return self.session_factory()

    async def create_schema(self) -> list[str]:
        """Создаёт недостающие таблицы и колонки. Возвращает список добавленных колонок.

        Полноценных миграций в проекте нет, поэтому новые колонки добавляются в существующую
        базу прямо при старте: данные пользователей при обновлении бота сохраняются.
        """
        from app.db import models  # noqa: F401  (регистрация таблиц)

        async with self.engine.begin() as conn:
            added = await conn.run_sync(_add_missing_columns)
            await conn.run_sync(Base.metadata.create_all)
            if "users.evening_enabled" in added:
                # Обновление с версии без утренних и вечерних сообщений по умолчанию: тем, у кого
                # утренняя сводка была выключена, она включается на новое стандартное время.
                await conn.execute(
                    text(
                        "UPDATE users SET digest_enabled = 1, digest_time = '07:30' "
                        "WHERE digest_enabled = 0"
                    )
                )
        if added:
            log.info("схема БД обновлена, добавлены колонки: %s", ", ".join(added))
        return added

    async def dispose(self) -> None:
        await self.engine.dispose()


def _add_missing_columns(connection: Connection) -> list[str]:
    """Добавляет в существующие таблицы колонки, которые появились в моделях."""
    inspector = inspect(connection)
    added: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue  # новую таблицу целиком создаст create_all
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            if not column.nullable and column.server_default is None:
                raise RuntimeError(
                    f"колонке {table.name}.{column.name} нужен server_default: без него её "
                    "нельзя добавить в таблицу, где уже есть строки"
                )
            ddl = CreateColumn(column).compile(dialect=connection.dialect)
            connection.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {ddl}"))
            added.append(f"{table.name}.{column.name}")
    return added


def _configure_sqlite(dbapi_connection: object, _record: object) -> None:
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()
