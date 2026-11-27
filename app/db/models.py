"""Таблицы приложения."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import JSON, BigInteger, Date, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime
from app.timeutils import utcnow

USER_FK = "users.id"


class User(Base):
    """Пользователь Telegram и его настройки."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    first_name: Mapped[str | None] = mapped_column(String(128))
    username: Mapped[str | None] = mapped_column(String(64))
    timezone: Mapped[str] = mapped_column(String(64))

    digest_enabled: Mapped[bool] = mapped_column(default=False)
    digest_time: Mapped[str] = mapped_column(String(5), default="08:00")
    digest_last_sent: Mapped[dt.date | None] = mapped_column(Date)

    event_reminders_enabled: Mapped[bool] = mapped_column(default=True)
    reminder_lead_minutes: Mapped[int] = mapped_column(default=30)

    work_calendar_id: Mapped[str | None] = mapped_column(String(255))
    work_calendar_name: Mapped[str | None] = mapped_column(String(255))
    family_calendar_id: Mapped[str | None] = mapped_column(String(255))
    family_calendar_name: Mapped[str | None] = mapped_column(String(255))

    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def calendars(self) -> dict[str, str]:
        """Ключ календаря («work», «family») → идентификатор в Google."""
        result = {}
        if self.work_calendar_id:
            result["work"] = self.work_calendar_id
        if self.family_calendar_id:
            result["family"] = self.family_calendar_id
        return result


class GoogleAccount(Base):
    """OAuth-токены Google. Токены лежат зашифрованными (Fernet)."""

    __tablename__ = "google_accounts"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), primary_key=True
    )
    email: Mapped[str | None] = mapped_column(String(255))
    refresh_token: Mapped[str] = mapped_column(Text)
    access_token: Mapped[str | None] = mapped_column(Text)
    access_expires_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    scopes: Mapped[str] = mapped_column(Text, default="")
    connected_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class OAuthState(Base):
    """Одноразовый параметр state для привязки OAuth-ответа к пользователю."""

    __tablename__ = "oauth_states"

    state: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"))
    code_verifier: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class ShoppingItem(Base):
    __tablename__ = "shopping_list"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[str | None] = mapped_column(String(64))
    is_done: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    done_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class TodoItem(Base):
    __tablename__ = "todo_list"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    due_date: Mapped[dt.date | None] = mapped_column(Date)
    is_done: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    done_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Reminder(Base):
    """Отложенное сообщение: будильник пользователя или напоминание о событии календаря."""

    __tablename__ = "reminders"
    __table_args__ = (Index("ix_reminders_status_fire_at", "status", "fire_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), default="alarm")  # alarm | event
    text: Mapped[str] = mapped_column(Text)
    fire_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    repeat: Mapped[str] = mapped_column(String(16), default="none")  # none|daily|weekdays|weekly
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|sent|cancelled
    # Защита от повторной отправки напоминания об одном и том же событии.
    dedupe_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class ChatMessage(Base):
    """Сообщение диалога в формате Chat Completions — контекст для LLM."""

    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_messages_user_id_id", "user_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class PendingAction(Base):
    """Действие, ожидающее нажатия кнопки: подтверждение удаления, выбор календаря."""

    __tablename__ = "pending_actions"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
