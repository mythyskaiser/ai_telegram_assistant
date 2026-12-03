"""Таблицы приложения."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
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

    # Утреннее сообщение: погода, план дня, важные даты, письма.
    digest_enabled: Mapped[bool] = mapped_column(default=True)
    digest_time: Mapped[str] = mapped_column(String(5), default="07:30")
    digest_last_sent: Mapped[dt.date | None] = mapped_column(Date)

    # Вечернее сообщение: итоги дня и планы на завтра.
    evening_enabled: Mapped[bool] = mapped_column(default=True, server_default=text("1"))
    evening_time: Mapped[str] = mapped_column(String(5), default="21:00", server_default="21:00")
    evening_last_sent: Mapped[dt.date | None] = mapped_column(Date)

    # Уведомления о важных письмах и часы, когда бот сам не пишет.
    mail_alerts_enabled: Mapped[bool] = mapped_column(default=True, server_default=text("1"))
    mail_alert_cursor: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    quiet_start: Mapped[str] = mapped_column(String(5), default="23:00", server_default="23:00")
    quiet_end: Mapped[str] = mapped_column(String(5), default="07:00", server_default="07:00")
    # Свои тихие часы для отдельных дней недели: {"5": ["02:00", "10:00"]}, 0 — понедельник.
    quiet_overrides: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Город для прогноза погоды.
    city: Mapped[str | None] = mapped_column(String(128))
    latitude: Mapped[float | None] = mapped_column()
    longitude: Mapped[float | None] = mapped_column()

    event_reminders_enabled: Mapped[bool] = mapped_column(default=True)
    reminder_lead_minutes: Mapped[int] = mapped_column(default=30)

    # Показывать после каждого ответа, из каких шагов он сложился: инструменты, токены, цена.
    debug_enabled: Mapped[bool] = mapped_column(default=False, server_default=text("0"))

    # Функции, которые человек заморозил: {"habits": null, "news": "2026-12-07T00:00:00+00:00"}.
    # Значение — до какого момента; null — пока сам не включит. Данные при этом не удаляются.
    frozen_features: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Функции «по желанию», которые человек включил: ["calories"]. Остальные работают сразу.
    enabled_features: Mapped[list[str] | None] = mapped_column(JSON)

    # Дневник калорий: норма в день, которую человек задал себе сам, и данные, по которым
    # бот может её подсказать: {"sex": "male", "height_cm": 180, "birth_year": 1995, ...}.
    calorie_goal: Mapped[int | None] = mapped_column()
    body_profile: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Свои интервалы настойчивых напоминаний: {"pre": [60, 10], "every": 10, "give_up": 90}.
    # None — обычные: за 2 часа, за 30 и за 5 минут, потом каждые 15 минут в течение 2 часов.
    nag_defaults: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Итоги недели по воскресеньям: человек включает их сам, бот один раз предлагает.
    weekly_enabled: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    weekly_offered: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    # Дата воскресенья, за которое итоги уже обработаны (отправлены или предложены).
    weekly_last_sent: Mapped[dt.date | None] = mapped_column(Date)

    # Своё нижнее меню: {"keys": ["today", "mail"], "columns": 1, "phrases": ["Курс доллара"]}.
    # None — меню по умолчанию.
    menu_layout: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Новости из каналов: время ежедневной сводки (None — только по запросу) и момент
    # последней сводки, с которого отсчитывается следующая.
    news_time: Mapped[str | None] = mapped_column(String(5))
    news_last_sent: Mapped[dt.date | None] = mapped_column(Date)
    news_last_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    work_calendar_id: Mapped[str | None] = mapped_column(String(255))
    work_calendar_name: Mapped[str | None] = mapped_column(String(255))
    family_calendar_id: Mapped[str | None] = mapped_column(String(255))
    family_calendar_name: Mapped[str | None] = mapped_column(String(255))

    # Последняя геопозиция, которой человек поделился для поиска «рядом со мной», и когда.
    geo_lat: Mapped[float | None] = mapped_column()
    geo_lon: Mapped[float | None] = mapped_column()
    geo_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    # Запись в салоны: телефон цифрами («79161502239»), имя и почта, которые бот передаёт
    # салону. Имя по умолчанию берётся из Telegram, почта — только если человек её назвал.
    phone: Mapped[str | None] = mapped_column(String(20))
    booking_name: Mapped[str | None] = mapped_column(String(128))
    booking_email: Mapped[str | None] = mapped_column(String(255))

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
    # Когда вход по этому state завершён. Запись не удаляется сразу: браузер может запросить
    # адрес возврата повторно (обновление страницы), и это не должно выглядеть как ошибка.
    completed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class ShoppingItem(Base):
    __tablename__ = "shopping_list"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[str | None] = mapped_column(String(64))
    is_done: Mapped[bool] = mapped_column(default=False)
    # Отмеченная позиция, которую человек убрал из списка кнопкой «Убрать отмеченные». Она
    # больше не показывается, но остаётся для итогов дня и недели; через месяц удаляется.
    hidden: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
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
    hidden: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    done_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Friendship(Base):
    """Два человека — друзья: каждый может искать общее свободное время с другим.

    Пара хранится один раз, меньший идентификатор — первым.
    """

    __tablename__ = "friendships"
    __table_args__ = (UniqueConstraint("user_id", "friend_id", name="uq_friendship_pair"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    friend_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class FriendInvite(Base):
    """Приглашение в друзья: ссылка, которую человек сам пересылает другу."""

    __tablename__ = "friend_invites"

    token: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class MeetingProposal(Base):
    """Предложение встречи другу: ждёт его ответа кнопкой."""

    __tablename__ = "meeting_proposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    from_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    to_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    start_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    end_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|accepted|declined
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class FoodEntry(Base):
    """Запись дневника калорий: что съедено и сколько это примерно килокалорий."""

    __tablename__ = "food_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    # День, к которому относится запись, по часам пользователя.
    day: Mapped[dt.date] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(200))
    kcal: Mapped[int] = mapped_column()
    grams: Mapped[int | None] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class WeightEntry(Base):
    """Вес человека в какой-то день. На один день — одна запись, последняя."""

    __tablename__ = "weight_log"
    __table_args__ = (UniqueConstraint("user_id", "day", name="uq_weight_user_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    day: Mapped[dt.date] = mapped_column(Date)
    kg: Mapped[float] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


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
    # Настойчивое напоминание не отстаёт, пока человек не отметит его: предупреждает заранее,
    # в срок говорит «пора» и потом переспрашивает. Для него `due_at` — сам срок, а `fire_at`
    # — момент следующего сообщения; интервалы и номер последнего сообщения лежат в `meta`.
    # Значение по умолчанию задано строкой: функцию text() здесь заслоняет поле `text`.
    persistent: Mapped[bool] = mapped_column(default=False, server_default="0")
    due_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class ReminderOutcome(Base):
    """Чем закончилось настойчивое напоминание: сделано, пропущено или отложено насовсем."""

    __tablename__ = "reminder_outcomes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    reminder_id: Mapped[int] = mapped_column()
    text: Mapped[str] = mapped_column(Text)
    due_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    outcome: Mapped[str] = mapped_column(String(16))  # done | missed | skipped
    closed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class Waiting(Base):
    """То, чего человек ждёт от кого-то к сроку: бот напомнит накануне и в день срока."""

    __tablename__ = "waitings"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    # От кого ждём: «Иван», «бухгалтерия».
    who: Mapped[str] = mapped_column(String(120))
    # Чего ждём — полным предложением без слов «сегодня» и «завтра»: «Иван должен прислать
    # информацию о приходе товаров на склад». Его составляет модель, поэтому род согласован.
    text: Mapped[str] = mapped_column(String(500))
    due_date: Mapped[dt.date] = mapped_column(Date)
    # Время, если человек его назвал: тогда напоминания приходят в это время, а не утром.
    due_time: Mapped[str | None] = mapped_column(String(5))
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    # Какие напоминания уже отправлены: накануне, в день срока и вопрос на следующий день.
    # Колонка text выше заслоняет одноимённую функцию SQLAlchemy, поэтому значение — строкой.
    sent_before: Mapped[bool] = mapped_column(default=False, server_default="0")
    sent_due: Mapped[bool] = mapped_column(default=False, server_default="0")
    sent_after: Mapped[bool] = mapped_column(default=False, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class PlaceSearch(Base):
    """Поиск мест в 2ГИС: найденное хранится недолго — по нему работают кнопки «На карте»."""

    __tablename__ = "place_searches"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    query: Mapped[str] = mapped_column(String(200))
    # Где искали, словами: «рядом с тобой», «Якутск».
    label: Mapped[str] = mapped_column(String(200), default="")
    places: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class SavedSalon(Base):
    """Салон в YCLIENTS, который человек однажды назвал: дальше его можно звать по имени."""

    __tablename__ = "saved_salons"
    __table_args__ = (UniqueConstraint("user_id", "company_id", name="uq_saved_salon"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    company_id: Mapped[int] = mapped_column()  # номер филиала в YCLIENTS
    title: Mapped[str] = mapped_column(String(255))
    address: Mapped[str] = mapped_column(String(500), default="")
    phone: Mapped[str] = mapped_column(String(64), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="")
    last_used_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class Booking(Base):
    """Запись в салон, которую бот создал от имени человека."""

    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    company_id: Mapped[int] = mapped_column()
    salon_title: Mapped[str] = mapped_column(String(255))
    salon_address: Mapped[str] = mapped_column(String(500), default="")
    salon_phone: Mapped[str] = mapped_column(String(64), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="")
    # Номер записи в YCLIENTS и её секретный хеш: по ним запись переносят и отменяют.
    record_id: Mapped[int] = mapped_column()
    record_hash: Mapped[str] = mapped_column(String(64), default="")
    service_ids: Mapped[list[int]] = mapped_column(JSON)
    service_title: Mapped[str] = mapped_column(String(300))
    # 0 — «любой свободный мастер».
    staff_id: Mapped[int] = mapped_column(default=0)
    staff_name: Mapped[str] = mapped_column(String(128), default="")
    starts_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    seconds: Mapped[int] = mapped_column(default=3600)
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    # Событие календаря или будильник, которые бот завёл вместе с записью.
    calendar: Mapped[str | None] = mapped_column(String(16))
    event_id: Mapped[str | None] = mapped_column(String(255))
    reminder_id: Mapped[int | None] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    cancelled_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Rule(Base):
    """Правило «когда X — сделай Y»: бот сам выполняет действия, когда наступает условие."""

    __tablename__ = "rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    # Правило одной фразой — так его видит человек в списке и в сообщении о срабатывании.
    summary: Mapped[str] = mapped_column(String(500))
    # mail — пришло письмо, todo — сделано дело, event — закончилось событие, date — настал день.
    trigger: Mapped[str] = mapped_column(String(16))
    # once — сработает один раз; always — каждый раз (бывает только у правил о письмах).
    repeat: Mapped[str] = mapped_column(String(8), default="once", server_default="once")
    # О чём должно быть письмо, по смыслу: «заказ готов к выдаче».
    condition: Mapped[str | None] = mapped_column(String(300))
    todo_id: Mapped[int | None] = mapped_column()
    calendar: Mapped[str | None] = mapped_column(String(16))
    event_id: Mapped[str | None] = mapped_column(String(255))
    event_title: Mapped[str | None] = mapped_column(String(255))
    # Конец события на момент последней сверки с календарём: перенесли — правило идёт следом.
    event_end: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    fire_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # Что сделать: список словарей {kind, text, when, time, delay_minutes}.
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    # Письма новее этой отметки правило ещё не видело.
    mail_cursor: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    fired_count: Mapped[int] = mapped_column(default=0, server_default="0")
    last_fired_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class LeisureItem(Base):
    """Занятие «на свободное время»: бот о нём не напоминает, а называет по вопросу."""

    __tablename__ = "leisure_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    # Чем заняться, с глаголом: «Посмотреть фильм „Дюна“».
    title: Mapped[str] = mapped_column(String(300))
    # Сколько это займёт, если известно: по этому числу выбирается, что помещается в час.
    minutes: Mapped[int | None] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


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


class UserFact(Base):
    """Устойчивый факт о пользователе. Все факты попадают в контекст каждого запроса к LLM."""

    __tablename__ = "user_facts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class ImportantDate(Base):
    """День рождения, годовщина или другая дата, которая повторяется каждый год."""

    __tablename__ = "important_dates"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    month: Mapped[int] = mapped_column()
    day: Mapped[int] = mapped_column()
    # Год события, если известен: по нему считается возраст или число лет.
    year: Mapped[int | None] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class Habit(Base):
    __tablename__ = "habits"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    # Местное время ежедневного напоминания «ЧЧ:ММ»; без него бот о привычке не напоминает.
    reminder_time: Mapped[str | None] = mapped_column(String(5))
    last_reminded: Mapped[dt.date | None] = mapped_column(Date)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class HabitLog(Base):
    """Отметка «привычка выполнена» за конкретный день."""

    __tablename__ = "habit_logs"
    __table_args__ = (UniqueConstraint("habit_id", "day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    habit_id: Mapped[int] = mapped_column(ForeignKey("habits.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"))
    day: Mapped[dt.date] = mapped_column(Date)


class Feedback(Base):
    """Идея или замечание пользователя для разработчиков."""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    # Кому и каким сообщением обращение доставлено: {"<id разработчика>": <id сообщения>}.
    # По этой связке ответ разработчика находит автора.
    deliveries: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    answered_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class WebSubscription(Base):
    """Регулярная сводка из интернета: «каждый день в 19:00 сообщай цену…»."""

    __tablename__ = "web_subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    query: Mapped[str] = mapped_column(Text)
    time: Mapped[str] = mapped_column(String(5))  # местное время «ЧЧ:ММ»
    repeat: Mapped[str] = mapped_column(String(16), default="daily")  # daily|weekdays|weekly
    weekday: Mapped[int | None] = mapped_column()  # для weekly: 0 — понедельник
    last_sent: Mapped[dt.date | None] = mapped_column(Date)
    # Прошлый ответ: по нему в следующий раз видно, что изменилось.
    last_answer: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class WebSearchLog(Base):
    """Учёт платных поисков: для суточного лимита и чтобы видеть расходы."""

    __tablename__ = "web_search_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    query: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16))  # button | subscription
    cost: Mapped[float | None] = mapped_column()  # в рублях, если провайдер сообщил
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class NewsChannel(Base):
    """Публичный Telegram-канал, из которого пользователь хочет получать новости."""

    __tablename__ = "news_channels"
    __table_args__ = (UniqueConstraint("user_id", "username"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    username: Mapped[str] = mapped_column(String(64))  # @имя без «@», как у самого канала
    title: Mapped[str] = mapped_column(String(255))
    # Номер самого свежего поста, который уже попал в сводку. Следующая сводка берёт посты
    # с большим номером: это точнее времени, которое у постов округлено до секунды, и не
    # теряет посты, появившиеся на странице канала с опозданием.
    last_post: Mapped[int | None] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class AppState(Base):
    """Служебные значения самого бота, не относящиеся к отдельному пользователю."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class MailContact(Base):
    """Важный отправитель: письма с этого адреса бот пересылает пользователю в Telegram."""

    __tablename__ = "mail_contacts"
    __table_args__ = (UniqueConstraint("user_id", "email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128), default="")
    email: Mapped[str] = mapped_column(String(255))  # в нижнем регистре
    # Письма новее этого момента ещё не пересланы. Изначально это время добавления: о письмах,
    # пришедших раньше, бот не сообщает.
    seen_until: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def title(self) -> str:
        """Как называть отправителя: записанное имя, а без него — адрес."""
        return self.name or self.email


class LlmCall(Base):
    """Одно обращение к модели: токены, стоимость, время и выбранные инструменты.

    Текстов сообщений здесь нет — только цифры и названия инструментов. По этим записям
    считаются расходы и статистика.
    """

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    model: Mapped[str] = mapped_column(String(128))
    # Номер обращения внутри одного ответа: по первым шагам считается число ответов.
    step: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    prompt_tokens: Mapped[int] = mapped_column(default=0)
    cached_tokens: Mapped[int] = mapped_column(default=0)
    completion_tokens: Mapped[int] = mapped_column(default=0)
    reasoning_tokens: Mapped[int] = mapped_column(default=0)
    cost: Mapped[float | None] = mapped_column()  # в рублях, если провайдер сообщил
    seconds: Mapped[float] = mapped_column(default=0.0)
    tools: Mapped[list[str] | None] = mapped_column(JSON)  # названия выбранных инструментов


class Activity(Base):
    """Счётчик использования: сколько раз за день человек сделал то или иное действие.

    Хранятся только вид действия и его название (команда, инструмент) — без текстов.
    """

    __tablename__ = "activity"
    __table_args__ = (UniqueConstraint("user_id", "day", "kind", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(USER_FK, ondelete="CASCADE"), index=True
    )
    day: Mapped[dt.date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # text|voice|photo|file|command|button|tool
    name: Mapped[str] = mapped_column(String(64), default="")
    count: Mapped[int] = mapped_column(default=0)


class ErrorLog(Base):
    """Неожиданная ошибка в работе бота — для счётчика в статистике разработчика."""

    __tablename__ = "error_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    source: Mapped[str] = mapped_column(String(128))  # где случилось: имя журнала
    summary: Mapped[str] = mapped_column(Text)  # что случилось, без личных данных и секретов
