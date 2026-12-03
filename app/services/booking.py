"""Запись в салоны: сохранённые салоны, записи, сделанные ботом, и данные клиента.

Сам сервис записи — в app.yclients; здесь только то, что бот помнит у себя.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Booking, SavedSalon, User
from app.services.lists import matches_title, normalize
from app.timeutils import MONTHS_GEN, WEEKDAYS_SHORT, utcnow
from app.yclients import Salon, normalize_phone

ACTIVE = "active"
CANCELLED = "cancelled"

# Виды отложенных действий (см. app.services.actions).
DRAFT = "booking_draft"  # запись собрана, ждём телефон
CONFIRM = "booking"  # ждём кнопку «Записать»
CODE = "booking_code"  # ждём код из SMS
MOVE = "booking_move"
CANCEL = "booking_cancel"

# Салонов человек называет немного; старые вытесняются теми, куда он записывается.
SALON_LIMIT = 12
# Прошедшая запись ещё немного видна в списке: вдруг визит идёт прямо сейчас.
RECENT = dt.timedelta(hours=2)
CODE_ATTEMPTS = 3
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class BookingError(ValueError):
    """Данные для записи не годятся; текст ошибки — для человека."""


def client_name(user: User) -> str:
    """Имя, которое бот передаёт салону."""
    return (user.booking_name or user.first_name or "").strip()


def set_contact(
    user: User, *, name: str | None = None, phone: str | None = None, email: str | None = None
) -> list[str]:
    """Запоминает, что передавать салону. Возвращает, что изменилось."""
    changed = []
    if name is not None:
        cleaned = " ".join(name.split())
        if len(cleaned) < 2:
            raise BookingError("имя слишком короткое")
        user.booking_name = cleaned[:128]
        changed.append("name")
    if phone is not None:
        digits = normalize_phone(phone)
        if digits is None:
            raise BookingError("это не похоже на номер телефона — нужен номер с кодом страны")
        user.phone = digits
        changed.append("phone")
    if email is not None:
        cleaned = email.strip()
        if not _EMAIL_RE.match(cleaned) or len(cleaned) > 255:
            raise BookingError("это не похоже на адрес почты")
        user.booking_email = cleaned
        changed.append("email")
    return changed


# --- салоны ---


async def salons(session: AsyncSession, user_id: int) -> list[SavedSalon]:
    """Салоны человека: сначала те, которыми он пользовался недавно."""
    stmt = (
        select(SavedSalon)
        .where(SavedSalon.user_id == user_id)
        .order_by(SavedSalon.last_used_at.desc(), SavedSalon.id.desc())
    )
    return list((await session.scalars(stmt)).all())


async def get_salon(session: AsyncSession, user_id: int, company_id: int) -> SavedSalon | None:
    stmt = select(SavedSalon).where(
        SavedSalon.user_id == user_id, SavedSalon.company_id == company_id
    )
    return (await session.scalars(stmt)).first()


async def remember_salon(session: AsyncSession, user_id: int, salon: Salon) -> SavedSalon:
    """Сохраняет салон или обновляет его данные; лишние старые салоны забываются."""
    saved = await get_salon(session, user_id, salon.id)
    if saved is None:
        saved = SavedSalon(user_id=user_id, company_id=salon.id, title=salon.title[:255])
        session.add(saved)
    saved.title = salon.title[:255]
    saved.address = salon.place[:500]
    saved.phone = salon.phone[:64]
    saved.timezone = salon.timezone[:64]
    saved.last_used_at = utcnow()
    await session.flush()
    for old in (await salons(session, user_id))[SALON_LIMIT:]:
        await session.delete(old)
    return saved


async def find_saved(session: AsyncSession, user_id: int, query: str) -> list[SavedSalon]:
    """Сохранённые салоны, в названии или адресе которых есть все слова запроса."""
    wanted = normalize(query)
    if not wanted:
        return []
    return [
        salon
        for salon in await salons(session, user_id)
        if matches_title(wanted, normalize(f"{salon.title} {salon.address}"))
    ]


# --- записи ---


async def add(session: AsyncSession, user_id: int, **fields: Any) -> Booking:
    booking = Booking(user_id=user_id, status=ACTIVE, **fields)
    session.add(booking)
    await session.flush()
    return booking


async def upcoming(
    session: AsyncSession, user_id: int, now: dt.datetime | None = None
) -> list[Booking]:
    """Действующие записи, которые ещё впереди (или только что начались)."""
    moment = (now or utcnow()) - RECENT
    stmt = (
        select(Booking)
        .where(Booking.user_id == user_id, Booking.status == ACTIVE, Booking.starts_at >= moment)
        .order_by(Booking.starts_at, Booking.id)
    )
    return list((await session.scalars(stmt)).all())


async def get_active(session: AsyncSession, user_id: int, booking_id: int) -> Booking | None:
    booking = await session.get(Booking, booking_id)
    if booking is None or booking.user_id != user_id or booking.status != ACTIVE:
        return None
    return booking


def cancel(booking: Booking) -> None:
    booking.status = CANCELLED
    booking.cancelled_at = utcnow()


# --- как запись выглядит для человека ---


def length_text(seconds: int | None) -> str:
    """Длительность услуги словами: «45 мин», «1 ч», «1 ч 30 мин»."""
    if not seconds:
        return ""
    hours, minutes = divmod(round(seconds / 60), 60)
    if hours and minutes:
        return f"{hours} ч {minutes} мин"
    return f"{hours} ч" if hours else f"{minutes} мин"


def when_text(start: dt.datetime) -> str:
    """«пт, 5 декабря, в 15:00» — по часам салона, в которых задано `start`."""
    day = f"{WEEKDAYS_SHORT[start.weekday()]}, {start.day} {MONTHS_GEN[start.month - 1]}"
    return f"{day}, в {start:%H:%M}"


def visit_text(service: str, salon: str, place: str, start: dt.datetime) -> str:
    """«Стрижка в «Топор» (Москва, ул. Ленина, 1) — пт, 5 декабря, в 15:00»."""
    where = f"«{salon}»" + (f" ({place})" if place else "")
    return f"{service} в {where} — {when_text(start)}"


def draft_text(draft: dict[str, Any]) -> str:
    """Что именно будет записано — для вопроса перед кнопкой «Записать»."""
    start = dt.datetime.fromisoformat(draft["start"])
    details = [part for part in (length_text(draft.get("seconds")), draft.get("price")) if part]
    service = draft["service_title"] + (f" ({', '.join(details)})" if details else "")
    master = draft.get("staff_name") or "любой свободный"
    return (
        f"{visit_text(service, draft['salon_title'], draft.get('salon_place', ''), start)}; "
        f"мастер — {master}"
    )
