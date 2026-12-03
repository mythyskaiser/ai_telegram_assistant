"""Запись в салоны: команда /bookings, номер телефона и кнопки на экране записей."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import booking as view
from app.bot.keyboards import BookingCb, main_menu
from app.db.models import User
from app.deps import Deps
from app.services import actions, booking
from app.yclients import mask_phone, normalize_phone

router = Router(name="booking")

NOT_MINE = "Это чужой номер. Нажми кнопку «Поделиться номером» — Telegram передаст твой."
OUTDATED = "Этой записи уже нет."
NEXT_STEP = (
    "Теперь скажи, куда и на что тебя записать — например: «запиши на стрижку в субботу в 15:00»."
)


@router.message(Command("bookings"))
async def cmd_bookings(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    text, keyboard = await view.bookings_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.message(F.contact)
async def on_contact(message: Message, session: AsyncSession, user: User) -> None:
    """Человек поделился номером: запоминаем его и продолжаем подготовленную запись."""
    contact = message.contact
    assert contact is not None
    phone = normalize_phone(contact.phone_number or "")
    # Telegram подставляет user_id только к собственному номеру отправителя.
    if contact.user_id != user.id or phone is None:
        await message.answer(NOT_MINE)
        return
    user.phone = phone
    await message.answer(
        f"📱 Запомнил номер {mask_phone(phone)}. Изменить — напиши новый номер словами.",
        reply_markup=main_menu(user),
    )
    if not await view.ask_confirmation(message, session, user):
        await message.answer(NEXT_STEP)


@router.message(F.text == view.KEEP_PHONE)
async def on_keep_phone(message: Message, session: AsyncSession, user: User) -> None:
    """Человек не стал делиться номером: возвращаем обычное меню, заготовку записи убираем."""
    await actions.drop_kind(session, user.id, booking.DRAFT)
    await message.answer(
        "👌 Хорошо, номер не беру. Без телефона салон не запишет — вернёмся, когда решишь.",
        reply_markup=main_menu(user),
    )


@router.callback_query(BookingCb.filter())
async def on_booking(
    query: CallbackQuery, callback_data: BookingCb, session: AsyncSession, user: User
) -> None:
    """Кнопка «Отменить» на экране записей: спрашиваем подтверждение отдельным сообщением."""
    if not isinstance(query.message, Message) or callback_data.action != "cancel":
        await query.answer()
        return
    if await view.ask_cancel(query.message, session, user, callback_data.booking_id):
        await query.answer()
    else:
        await query.answer(OUTDATED, show_alert=True)
