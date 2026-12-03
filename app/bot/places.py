"""Места из 2ГИС в Telegram: список с рейтингом, точка на карте, запрос геопозиции."""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import PlaceCb
from app.db.models import PendingAction, PlaceSearch, User
from app.deps import Deps
from app.dgis import Place
from app.errors import AssistantError
from app.services import actions, history, places
from app.services.places import PlacesError
from app.services.users import now_for
from app.timeutils import utcnow

log = logging.getLogger(__name__)

SHARE_LOCATION = "📍 Отправить геопозицию"
KEEP_LOCATION = "🚫 Не отправлять геопозицию"
ASK_LOCATION = (
    "📍 Чтобы найти места рядом, мне нужно знать, где ты. Нажми кнопку ниже — Telegram "
    "пришлёт твою геопозицию. Я использую её только для поиска и через час забуду."
)
SOURCE = "<i>Данные 2ГИС. Телефон, сайт и отзывы — в карточке по кнопке.</i>"
BUTTON_TITLE = 22


def location_keyboard() -> ReplyKeyboardMarkup:
    """Временное нижнее меню: кнопка, по которой Telegram передаёт геопозицию."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=SHARE_LOCATION, request_location=True)],
            [KeyboardButton(text=KEEP_LOCATION)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def distance_text(meters: int) -> str:
    """«350 м», «1,2 км», «14 км»."""
    if meters < 1000:
        return f"{max(10, round(meters, -1))} м"
    if meters < 10_000:
        return f"{meters / 1000:.1f} км".replace(".", ",")
    return f"{round(meters / 1000)} км"


def place_lines(number: int, place: Place, *, with_distance: bool) -> str:
    """Два ряда о месте: название с рейтингом и адрес с расстоянием и часами работы."""
    head = f"{number}. <b>{esc(place.name)}</b>"
    if place.rating:
        rating = f"{place.rating:.1f}".replace(".", ",")
        head += f" ⭐ {rating}" + (f" ({place.reviews})" if place.reviews else "")
    details = [esc(place.address)] if place.address else []
    if with_distance and place.distance is not None:
        details.append(distance_text(place.distance))
    if place.hours:
        details.append(esc(place.hours))
    return head + (f"\n   {' · '.join(details)}" if details else "")


def card_text(search: PlaceSearch) -> str:
    found = places.places_of(search)
    nearby = search.label.startswith("рядом")
    where = search.label if nearby else f"в городе {search.label}"
    lines = [f"📍 <b>{esc(search.query.capitalize())}</b> — {esc(where)}", ""]
    lines += [place_lines(n, place, with_distance=nearby) for n, place in enumerate(found, 1)]
    lines += ["", SOURCE]
    return "\n".join(lines)


def card_keyboard(search: PlaceSearch) -> InlineKeyboardMarkup:
    """На каждое место — точка на карте в чате и ссылка на его карточку в 2ГИС."""
    rows = []
    for index, place in enumerate(places.places_of(search)):
        row = []
        if place.lat is not None and place.lon is not None:
            row.append(
                InlineKeyboardButton(
                    text=f"📍 {index + 1}. {place.name[:BUTTON_TITLE]}",
                    callback_data=PlaceCb(search_id=search.id, index=index).pack(),
                )
            )
        row.append(InlineKeyboardButton(text="2ГИС ↗", url=place.url))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_card(bot: Bot, chat_id: int, search: PlaceSearch) -> None:
    await bot.send_message(
        chat_id,
        card_text(search),
        reply_markup=card_keyboard(search),
        disable_web_page_preview=True,
    )


async def send_cards(deps: Deps, session: AsyncSession, user: User, search_ids: list[str]) -> None:
    """Списки мест, найденных ассистентом в этом ходе."""
    for search_id in search_ids:
        search = await places.get(session, user.id, search_id)
        if search is not None and search.places:
            await send_card(deps.bot, user.id, search)


def summary(search: PlaceSearch) -> str:
    """Что показано человеку — для истории разговора: дальше ассистент может на это опираться."""
    parts = []
    for number, place in enumerate(places.places_of(search), 1):
        rating = f", рейтинг {place.rating}" if place.rating else ""
        hours = f", {place.hours}" if place.hours else ""
        parts.append(f"{number}. {place.name}{rating} — {place.address}{hours}")
    return f"Бот показал места из 2ГИС по запросу «{search.query}» ({search.label}): " + "; ".join(
        parts
    )


async def after_location(message: Message, deps: Deps, session: AsyncSession, user: User) -> bool:
    """Геопозиция получена: если человек ждал поиска «рядом», выполняет его без модели."""
    stmt = (
        select(PendingAction)
        .where(PendingAction.user_id == user.id, PendingAction.kind == places.DRAFT)
        .order_by(PendingAction.created_at.desc())
    )
    draft = (await session.scalars(stmt)).first()
    if draft is None or utcnow() - draft.created_at > actions.ACTION_TTL:
        return False
    request = dict(draft.payload)
    await actions.drop_kind(session, user.id, places.DRAFT)
    location = places.fresh_location(user)
    if deps.places is None or not deps.places.configured or location is None:
        return False
    try:
        search = await places.find(
            deps.places,
            session,
            user,
            query=str(request.get("query", "")),
            center=location,
            label="рядом с тобой",
            nearby=True,
            now=now_for(user),
            daily_limit=deps.settings.places_daily_limit,
            sort=request.get("sort"),
            open_now=bool(request.get("open_now")),
        )
    except (PlacesError, AssistantError) as exc:
        await message.answer(f"⚠️ Не получилось найти: {esc(exc)}.")
        return True
    if not search.places:
        text = f"📍 Рядом по запросу «{esc(search.query)}» в 2ГИС ничего не нашлось."
        await message.answer(text)
        await history.note_bot_message(session, user.id, text)
        return True
    await send_card(deps.bot, user.id, search)
    await history.note_bot_message(session, user.id, summary(search))
    return True
