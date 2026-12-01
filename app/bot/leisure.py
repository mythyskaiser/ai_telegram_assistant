"""«На свободное время» в Telegram: экран со списком занятий и кнопками «сделано»."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import LeisureCb
from app.db.models import LeisureItem, User
from app.services import leisure

Screen = tuple[str, InlineKeyboardMarkup | None]

EMPTY = (
    "🛋 <b>На свободное время</b>\n\nСписок пуст.\n\n"
    "Скажи, например: «напомни посмотреть „Дюну“, когда будет пара свободных часов» — "
    "сам напоминать не буду, а назову по вопросу «чем заняться?»."
)
# Сколько занятий на экране получают свою кнопку «сделано».
BUTTONS_ON_SCREEN = 10
BUTTON_TITLE = 28


def duration(minutes: int) -> str:
    """Длительность словами: «45 мин», «2 ч», «1 ч 30 мин»."""
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} ч {rest} мин"
    return f"{hours} ч" if hours else f"{rest} мин"


def line(item: LeisureItem) -> str:
    took = f" — {duration(item.minutes)}" if item.minutes else ""
    return f"• {esc(item.title)}{took}"


async def leisure_view(session: AsyncSession, user: User) -> Screen:
    """Экран со списком: чем заняться, когда появится время."""
    items = await leisure.list_open(session, user.id)
    if not items:
        return EMPTY, None
    text = "🛋 <b>На свободное время</b>\n\n" + "\n".join(line(item) for item in items)
    text += (
        "\n\n<i>Скажи, сколько у тебя времени: «есть час, чем заняться?» — начну с того, что "
        "в него помещается. Сделал — нажми кнопку или скажи словами.</i>"
    )
    rows = [
        [
            InlineKeyboardButton(
                text=f"✅ {item.title[:BUTTON_TITLE]}",
                callback_data=LeisureCb(action="done", item_id=item.id).pack(),
            )
        ]
        for item in items[:BUTTONS_ON_SCREEN]
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)
