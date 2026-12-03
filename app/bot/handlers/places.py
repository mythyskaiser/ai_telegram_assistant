"""Места из 2ГИС: геопозиция человека и кнопка «На карте» под списком мест."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import places as view
from app.bot.keyboards import PlaceCb, main_menu
from app.db.models import User
from app.deps import Deps
from app.services import actions, places

router = Router(name="places")

OUTDATED = "Этот список устарел — спроси ещё раз."
REMEMBERED = "📍 Запомнил, где ты (на час)."
NEXT_STEP = "Спроси, что найти рядом: «кафе рядом», «ближайшая аптека»."


@router.message(F.location)
async def on_location(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Человек прислал геопозицию: запоминаем её на время и продолжаем поиск «рядом»."""
    location = message.location
    assert location is not None
    places.set_location(user, location.latitude, location.longitude)
    await message.answer(REMEMBERED, reply_markup=main_menu(user))
    if not await view.after_location(message, deps, session, user):
        await message.answer(NEXT_STEP)


@router.message(F.text == view.KEEP_LOCATION)
async def on_keep_location(message: Message, session: AsyncSession, user: User) -> None:
    """Человек не стал делиться геопозицией: возвращаем обычное меню."""
    await actions.drop_kind(session, user.id, places.DRAFT)
    await message.answer(
        "👌 Хорошо. Могу поискать по городу — просто назови, что найти.",
        reply_markup=main_menu(user),
    )


@router.callback_query(PlaceCb.filter())
async def on_place(
    query: CallbackQuery, callback_data: PlaceCb, session: AsyncSession, user: User
) -> None:
    """Кнопка «На карте»: присылает место точкой, которую можно открыть в картах."""
    search = await places.get(session, user.id, callback_data.search_id)
    found = places.places_of(search) if search is not None else []
    if not 0 <= callback_data.index < len(found) or not isinstance(query.message, Message):
        await query.answer(OUTDATED, show_alert=True)
        return
    place = found[callback_data.index]
    if place.lat is None or place.lon is None:
        await query.answer(OUTDATED, show_alert=True)
        return
    await query.answer()
    await query.message.answer_venue(
        latitude=place.lat,
        longitude=place.lon,
        title=place.name[:200],
        address=place.address[:200] or "Адрес — в карточке 2ГИС",
    )
