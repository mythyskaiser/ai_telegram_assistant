"""Запись в салоны в Telegram: подтверждение кнопкой, телефон, код из SMS, перенос, отмена.

Порядок записи: ассистент готовит заготовку (салон, услуга, время) → человек нажимает
«Записать» → если салон просит подтвердить телефон, бот ждёт код из SMS → запись создаётся
в YCLIENTS, а в календаре появляется событие (или ставится напоминание, если календаря нет).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot.formatting import esc
from app.bot.keyboards import BookingCb, confirm_keyboard
from app.db.models import Booking, PendingAction, User
from app.deps import Deps
from app.errors import AssistantError
from app.llm.tools.booking import NOT_CONFIGURED, confirmation_text
from app.services import actions, booking, history, reminders
from app.services.users import now_for, tz_of
from app.timeutils import UTC, tz_offset, utcnow
from app.yclients import WRONG_CODE, Salon, YclientsClient, YclientsError, mask_phone

log = logging.getLogger(__name__)

Screen = tuple[str, InlineKeyboardMarkup | None]

SHARE_PHONE = "📱 Поделиться номером"
KEEP_PHONE = "🚫 Не делиться номером"
ASK_PHONE = (
    "📱 Салону нужен твой телефон — по нему тебя запишут. Нажми кнопку ниже: Telegram "
    "передаст мне твой номер, и я запомню его для следующих записей."
)
COMMENT = "Запись через Telegram-ассистента"
MENU_BACK = "⌨️ Вернул обычные кнопки."
# С такими ответами сервис отказывает в переносе как таковом (а не в выбранном времени).
DIRECT_MOVE_REFUSED = (401, 403, 404, 405)
# За сколько до визита напомнить тому, у кого не подключён календарь.
REMIND_BEFORE = dt.timedelta(hours=2)
_CODE_RE = re.compile(r"^\D{0,12}(\d{3,8})\D{0,3}$")
BUTTONS_ON_SCREEN = 6

EMPTY = (
    "💈 <b>Запись в салоны</b>\n\nЗаписей пока нет.\n\n"
    "Пришли ссылку на онлайн-запись салона (кнопка «Записаться» на его сайте или в карточке на "
    "картах, адрес вида <code>n12345.yclients.com</code>) и скажи, например: «запиши меня на "
    "стрижку в субботу в 15:00». Работают салоны, которые ведут запись через YCLIENTS."
)


def contact_keyboard() -> ReplyKeyboardMarkup:
    """Временное нижнее меню: кнопка, по которой Telegram передаёт номер телефона."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=SHARE_PHONE, request_contact=True)],
            [KeyboardButton(text=KEEP_PHONE)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def _client(deps: Deps) -> YclientsClient:
    if deps.salons is None or not deps.salons.configured:
        raise AssistantError(NOT_CONFIGURED)
    return deps.salons


def _tz(user: User, timezone: str) -> dt.tzinfo:
    return Salon(id=0, title="", timezone=timezone).tz(tz_of(user))


def _visit(item: Booking, user: User) -> str:
    start = item.starts_at.astimezone(_tz(user, item.timezone))
    return booking.visit_text(item.service_title, item.salon_title, item.salon_address, start)


async def ask_confirmation(message: Message, session: AsyncSession, user: User) -> bool:
    """Телефон появился: если запись уже подготовлена, показывает кнопки «Записать / Не надо»."""
    stmt = (
        select(PendingAction)
        .where(PendingAction.user_id == user.id, PendingAction.kind == booking.DRAFT)
        .order_by(PendingAction.created_at.desc())
    )
    draft = (await session.scalars(stmt)).first()
    if draft is None or utcnow() - draft.created_at > actions.ACTION_TTL or not user.phone:
        return False
    payload = dict(draft.payload)
    await actions.drop_kind(session, user.id, booking.DRAFT)
    action = await actions.create(session, user.id, booking.CONFIRM, payload)
    other_tz = tz_offset(tz_of(user)) != tz_offset(_tz(user, payload.get("timezone", "")))
    text = confirmation_text(payload, booking.client_name(user), user.phone, other_tz)
    await message.answer(
        f"❓ {esc(text)}", reply_markup=confirm_keyboard(action.id, "✅ Записать", "Не надо")
    )
    await history.note_bot_message(
        session, user.id, f"Пользователь поделился телефоном. Бот спросил кнопками: {text}"
    )
    return True


# --- запись ---


async def _remember_visit(deps: Deps, session: AsyncSession, user: User, item: Booking) -> str:
    """Событие в календаре, а без календаря — напоминание. Возвращает строку для ответа."""
    start = item.starts_at
    end = start + dt.timedelta(seconds=item.seconds)
    if features.is_on(user, "calendar") and user.calendars:
        key = "family" if "family" in user.calendars else next(iter(user.calendars))
        try:
            service = await deps.google.calendar(session, user, require_both=False)
            event = await service.create_event(
                key,
                title=f"{item.service_title} — {item.salon_title}",
                start=start,
                end=end,
                location=item.salon_address or None,
                description=(
                    f"Запись через ассистента. Телефон салона: {item.salon_phone}"
                    if item.salon_phone
                    else "Запись через ассистента."
                ),
            )
            item.calendar, item.event_id = key, event.id
            return "Добавил в календарь."
        except AssistantError as exc:
            log.info("запись %s: событие в календаре не создано: %s", item.id, exc)
    fire_at = start - REMIND_BEFORE
    if features.is_on(user, "alarms") and fire_at > utcnow():
        text = f"Через 2 часа — {item.service_title} в «{item.salon_title}»"
        alarm = await reminders.create_alarm(session, user.id, fire_at=fire_at, text=text)
        item.reminder_id = alarm.id
        return "Напомню за два часа."
    return ""


async def _forget_visit(deps: Deps, session: AsyncSession, user: User, item: Booking) -> None:
    """Убирает событие календаря и напоминание, которые бот завёл вместе с записью."""
    if item.calendar and item.event_id:
        try:
            service = await deps.google.calendar(session, user, require_both=False)
            await service.delete_event(item.calendar, item.event_id)
        except AssistantError as exc:
            log.info("запись %s: событие в календаре не убрано: %s", item.id, exc)
        item.calendar = item.event_id = None
    if item.reminder_id:
        await reminders.cancel(session, user.id, item.reminder_id)
        item.reminder_id = None


async def _book(
    deps: Deps, session: AsyncSession, user: User, draft: dict[str, Any], code: str | None = None
) -> tuple[str, str]:
    """Создаёт запись в салоне. Возвращает текст для человека и запись для истории."""
    client = _client(deps)
    if not user.phone:
        raise AssistantError("салону нужен телефон — поделись номером и попроси записать ещё раз")
    comment = "; ".join(part for part in (draft.get("comment"), COMMENT) if part)
    record = await client.book(
        draft["company_id"],
        phone=user.phone,
        name=booking.client_name(user),
        email=draft.get("email", ""),
        service_ids=list(draft["service_ids"]),
        staff_id=int(draft.get("staff_id") or 0),
        raw_time=draft["raw_time"],
        code=code,
        comment=comment,
    )
    item = await booking.add(
        session,
        user.id,
        company_id=draft["company_id"],
        salon_title=draft["salon_title"],
        salon_address=draft.get("salon_place", ""),
        salon_phone=draft.get("salon_phone", ""),
        timezone=draft.get("timezone", ""),
        record_id=record.record_id,
        record_hash=record.record_hash,
        service_ids=list(draft["service_ids"]),
        service_title=draft["service_title"],
        staff_id=int(draft.get("staff_id") or 0),
        staff_name=draft.get("staff_name", ""),
        starts_at=dt.datetime.fromisoformat(draft["start"]).astimezone(UTC),
        seconds=int(draft.get("seconds") or 3600),
    )
    # Запись в салоне уже есть: её нужно сохранить, даже если дальше что-то не получится.
    await session.commit()
    extra = await _remember_visit(deps, session, user, item)
    what = booking.draft_text(draft)
    phone = f"\nТелефон салона: {esc(draft['salon_phone'])}" if draft.get("salon_phone") else ""
    return (
        f"✅ <b>Записал.</b>\n{esc(what)}.{phone}\n\n{extra} Перенести или отменить — скажи "
        "словами или открой /bookings.".replace("\n\n ", "\n\n"),
        f"Пользователь нажал «Записать»: запись в салон создана (id записи {item.id}). {what}.",
    )


async def confirm(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Кнопка под вопросом «Записать?»."""
    draft = dict(action.payload)
    what = booking.draft_text(draft)
    if not ok:
        return (
            "👌 Не записываю.",
            f"Пользователь отказался от записи: {what}. Запись не создана.",
        )
    if not draft.get("sms"):
        return await _book(deps, session, user, draft)
    # Салон подтверждает телефон кодом: просим сервис отправить SMS и ждём код в чате.
    if not user.phone:
        raise AssistantError("салону нужен телефон — поделись номером и попроси записать ещё раз")
    await _client(deps).send_code(draft["company_id"], user.phone, booking.client_name(user))
    await actions.drop_kind(session, user.id, booking.CODE)
    await actions.create(session, user.id, booking.CODE, {**draft, "attempts": 0})
    return (
        f"📲 Салон отправил SMS с кодом на {mask_phone(user.phone)}. Напиши код сюда — и я "
        "закончу запись.",
        f"Пользователь нажал «Записать». Салон отправил ему SMS с кодом; бот ждёт код, запись "
        f"ещё не создана: {what}.",
    )


async def code_by_words(
    message: Message, text: str, deps: Deps, session: AsyncSession, user: User
) -> bool:
    """Код из SMS, написанный в чат, завершает запись. True — реплика обработана здесь."""
    found = _CODE_RE.match(text.strip())
    if found is None:
        return False
    stmt = (
        select(PendingAction)
        .where(PendingAction.user_id == user.id, PendingAction.kind == booking.CODE)
        .order_by(PendingAction.created_at.desc())
    )
    waiting = (await session.scalars(stmt)).first()
    if waiting is None or utcnow() - waiting.created_at > actions.ACTION_TTL:
        return False
    draft = dict(waiting.payload)
    await session.delete(waiting)
    await session.flush()
    try:
        answer, outcome = await _book(deps, session, user, draft, found.group(1))
    except YclientsError as exc:
        attempts = int(draft.get("attempts", 0)) + 1
        if exc.code == WRONG_CODE and attempts < booking.CODE_ATTEMPTS:
            await actions.create(session, user.id, booking.CODE, {**draft, "attempts": attempts})
            answer = "⚠️ Код не подошёл. Проверь SMS и напиши код ещё раз."
            outcome = "Код из SMS не подошёл; бот ждёт код снова, запись не создана."
        else:
            answer = f"⚠️ Не получилось записать: {esc(exc)}."
            outcome = f"Запись в салон не создана: {exc}."
    except AssistantError as exc:
        answer = f"⚠️ Не получилось записать: {esc(exc)}."
        outcome = f"Запись в салон не создана: {exc}."
    await message.answer(answer)
    await history.append(
        session,
        user.id,
        [
            {"role": "user", "content": "(пользователь написал код из SMS)"},
            {"role": "assistant", "content": f"({outcome})"},
        ],
    )
    return True


# --- перенос и отмена ---


async def move(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    item = await booking.get_active(session, user.id, action.payload["booking_id"])
    if item is None:
        raise AssistantError("этой записи уже нет")
    what = _visit(item, user)
    if not ok:
        return (f"👌 Оставил как есть: {esc(what)}", f"Пользователь не стал переносить: {what}.")
    start = dt.datetime.fromisoformat(action.payload["start"])
    raw_time = action.payload.get("raw_time") or start.isoformat(timespec="seconds")
    client = _client(deps)
    note = ""
    try:
        await client.move(item.company_id, item.record_id, raw_time)
    except YclientsError as exc:
        if exc.status not in DIRECT_MOVE_REFUSED or exc.code is not None:
            raise
        # Сервис не даёт переносить запись напрямую: записываем на новое время и отменяем
        # прежнюю запись. Новая создаётся первой — так человек не останется без записи.
        note = await _rebook(deps, session, user, item, raw_time, exc)
    item.starts_at = start.astimezone(UTC)
    await session.commit()
    await _forget_visit(deps, session, user, item)
    await _remember_visit(deps, session, user, item)
    moved = _visit(item, user)
    return (
        f"🔁 <b>Перенёс.</b>\n{esc(moved)}{note}",
        f"Пользователь нажал «Перенести»: запись {item.id} перенесена. Теперь: {moved}.",
    )


async def _rebook(
    deps: Deps,
    session: AsyncSession,
    user: User,
    item: Booking,
    raw_time: Any,
    refused: YclientsError,
) -> str:
    """Перенос в два шага: новая запись на новое время, затем отмена прежней.

    Возвращает приписку к ответу — если прежнюю запись отменить не удалось.
    """
    client = _client(deps)
    salon = await client.salon(item.company_id)
    if salon.phone_confirmation or not user.phone:
        # Новая запись потребовала бы кода из SMS: проще и честнее сказать, что перенос закрыт.
        raise refused
    email = user.booking_email or ""
    if salon.email_required and not email:
        account = await deps.google.account(session, user.id)
        email = account.email if account is not None else ""
    record = await client.book(
        item.company_id,
        phone=user.phone,
        name=booking.client_name(user),
        email=email,
        service_ids=list(item.service_ids),
        staff_id=item.staff_id,
        raw_time=raw_time,
        comment=COMMENT,
    )
    old_id, old_hash = item.record_id, item.record_hash
    item.record_id, item.record_hash = record.record_id, record.record_hash
    await session.commit()
    try:
        await client.cancel(old_id, old_hash)
    except YclientsError as exc:
        if exc.status == 404:
            return ""
        log.warning("запись %s: прежнее время не отменилось после переноса: %s", item.id, exc)
        phone = f" по телефону {esc(salon.phone)}" if salon.phone else ""
        return (
            "\n\n⚠️ Новая запись создана, но прежнюю отменить не получилось — отмени её "
            f"в салоне{phone}."
        )
    return ""


async def cancel(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    item = await booking.get_active(session, user.id, action.payload["booking_id"])
    if item is None:
        raise AssistantError("этой записи уже нет")
    what = _visit(item, user)
    if not ok:
        return (f"👌 Запись осталась: {esc(what)}", f"Пользователь не стал отменять: {what}.")
    try:
        await _client(deps).cancel(item.record_id, item.record_hash)
    except YclientsError as exc:
        if exc.status != 404:
            raise
        # В салоне записи уже нет — значит, её отменили там; у себя отмечаем то же.
    booking.cancel(item)
    await session.commit()
    await _forget_visit(deps, session, user, item)
    return (
        f"✖️ <b>Запись отменена.</b>\n{esc(what)}",
        f"Пользователь нажал «Отменить запись»: запись {item.id} отменена. Было: {what}.",
    )


# --- экран ---


async def bookings_view(deps: Deps, session: AsyncSession, user: User) -> Screen:
    """Экран: предстоящие записи с кнопками отмены, известные салоны и что передаётся салону."""
    if deps.salons is None or not deps.salons.configured:
        return (
            "💈 <b>Запись в салоны</b>\n\nНа этом боте запись не настроена: владельцу нужно "
            "указать ключ партнёра YCLIENTS.",
            None,
        )
    items = await booking.upcoming(session, user.id)
    salons = await booking.salons(session, user.id)
    if not items and not salons:
        return EMPTY, None
    now = now_for(user)
    lines = ["💈 <b>Запись в салоны</b>", ""]
    if items:
        lines += [f"• {esc(_visit(item, user))}" for item in items]
    else:
        lines.append("Предстоящих записей нет.")
    if salons:
        lines += ["", "<b>Известные салоны</b>"]
        lines += [
            f"• {esc(salon.title)}" + (f" — {esc(salon.address)}" if salon.address else "")
            for salon in salons
        ]
    contact = [booking.client_name(user) or "имя не задано"]
    contact.append(mask_phone(user.phone) if user.phone else "телефон не задан")
    lines += ["", f"<i>Салону передаю: {esc(', '.join(contact))}. Перенос — словами: «перенеси "
              "стрижку на субботу в 12:00».</i>"]  # fmt: skip
    rows = [
        [
            InlineKeyboardButton(
                text=f"✖️ Отменить: {item.service_title[:24]}",
                callback_data=BookingCb(action="cancel", booking_id=item.id).pack(),
            )
        ]
        for item in items[:BUTTONS_ON_SCREEN]
        if item.starts_at > now.astimezone(UTC)
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def ask_cancel(message: Message, session: AsyncSession, user: User, booking_id: int) -> bool:
    """Кнопка «Отменить» на экране: задаёт вопрос с кнопками подтверждения."""
    item = await booking.get_active(session, user.id, booking_id)
    if item is None:
        return False
    action = await actions.create(session, user.id, booking.CANCEL, {"booking_id": item.id})
    text = f"Отменить запись? {_visit(item, user)}"
    await message.answer(
        f"❓ {esc(text)}",
        reply_markup=confirm_keyboard(action.id, "✖️ Отменить запись", "Оставить"),
    )
    await history.note_bot_message(session, user.id, f"Бот спросил кнопками: {text}")
    return True
