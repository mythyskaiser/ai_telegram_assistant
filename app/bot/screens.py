"""Отправка готовых экранов бота по имени.

Экран можно открыть командой, кнопкой меню или попросить словами: «пришли итоги дня»,
«открой настройки». В последнем случае модель называет экран, а бот присылает его сам —
с теми же кнопками, что и по команде.
"""

from __future__ import annotations

import datetime as dt
from typing import Literal, get_args

from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import booking as booking_view
from app.bot import food, freeze, friends, views, weekly
from app.bot import leisure as leisure_view
from app.bot import rules as rules_view
from app.bot import waiting as waiting_view
from app.bot.sending import send_html
from app.db.models import User
from app.deps import Deps
from app.services import history
from app.services.users import now_for

ScreenName = Literal[
    "today",
    "tomorrow",
    "week",
    "mail",
    "morning",
    "evening",
    "shopping",
    "todo",
    "habits",
    "dates",
    "alarms",
    "notes",
    "memory",
    "settings",
    "subscriptions",
    "news",
    "contacts",
    "features",
    "menu",
    "summary",
    "food",
    "friends",
    "waiting",
    "leisure",
    "rules",
    "bookings",
]
SCREEN_NAMES: tuple[str, ...] = get_args(ScreenName)


async def send_evening_messages(deps: Deps, session: AsyncSession, user: User) -> None:
    """Два сообщения подряд: итоги дня и планы на завтра."""
    summary, summary_keyboard = await views.evening_summary(session, user)
    await send_html(deps.bot, user.id, summary, summary_keyboard)
    plan, plan_keyboard = await views.tomorrow_plan(deps, session, user)
    await send_html(deps.bot, user.id, plan, plan_keyboard)
    await history.note_bot_message(session, user.id, f"{summary}\n\n{plan}")


# Экраны, которые целиком принадлежат одной функции: у замороженной экран не открывается.
SCREEN_FEATURES = {
    "week": "calendar",
    "mail": "mail",
    "shopping": "shopping",
    "todo": "todo",
    "habits": "habits",
    "dates": "dates",
    "alarms": "alarms",
    "notes": "notes",
    "memory": "memory",
    "subscriptions": "web",
    "news": "news",
    "contacts": "contacts",
    "food": "calories",
    "friends": "friends",
    "friend_invite": "friends",
    "waiting": "waiting",
    "leisure": "leisure",
    "rules": "rules",
    "bookings": "booking",
}


async def send_screen(deps: Deps, session: AsyncSession, user: User, name: str) -> None:
    """Присылает пользователю экран с этим именем. Неизвестное имя молча пропускается."""
    today = now_for(user).date()
    keyboard = None
    owner = SCREEN_FEATURES.get(name)
    if owner is not None and not features.is_on(user, owner):
        text, markup = freeze.refusal(features.BY_KEY[owner], user)
        await send_html(deps.bot, user.id, text, markup)
        return
    if name == "today":
        text = await views.day_overview(deps, session, user, today, heading="📅 Сегодня")
    elif name == "tomorrow":
        tomorrow = today + dt.timedelta(days=1)
        text = await views.day_overview(deps, session, user, tomorrow, heading="📅 Завтра")
    elif name == "week":
        text = await views.week_overview(deps, session, user)
    elif name == "mail":
        text = await views.mail_overview(deps, session, user)
    elif name == "morning":
        text = await views.morning(deps, session, user)
    elif name == "evening":
        await send_evening_messages(deps, session, user)
        return
    elif name in ("shopping", "todo"):
        text, keyboard = await views.list_view(session, user, name)  # type: ignore[arg-type]
    elif name == "habits":
        text, keyboard = await views.habits_view(session, user)
    elif name == "dates":
        text, keyboard = await views.dates_view(session, user)
    elif name == "alarms":
        text, keyboard = await views.alarms_view(session, user)
    elif name == "notes":
        text = await views.notes_view(session, user)
    elif name == "memory":
        text, keyboard = await views.facts_view(session, user)
    elif name == "settings":
        text, keyboard = await views.settings_view(deps, session, user)
    elif name == "subscriptions":
        text, keyboard = await views.subscriptions_view(deps, session, user)
    elif name == "news":
        text, keyboard = await views.news_view(deps, session, user)
    elif name == "contacts":
        text, keyboard = await views.contacts_view(deps, session, user)
    elif name == "features":
        text, keyboard = freeze.features_view(user)
    elif name == "menu":
        text, keyboard = views.menu_view(user)
    elif name == "summary":
        text, keyboard = await weekly.summary_view(deps, session, user)
    elif name == "food":
        text, keyboard = await food.food_view(session, user)
    elif name == "friends":
        text, keyboard = await friends.friends_view(session, user)
    elif name == "waiting":
        text, keyboard = await waiting_view.waiting_view(session, user)
    elif name == "leisure":
        text, keyboard = await leisure_view.leisure_view(session, user)
    elif name == "rules":
        text, keyboard = await rules_view.rules_view(session, user)
    elif name == "bookings":
        text, keyboard = await booking_view.bookings_view(deps, session, user)
    elif name == "friend_invite":
        # Не экран, а действие по просьбе: ссылка-приглашение отдельным сообщением.
        await friends.send_invite(deps, session, user)
        return
    else:
        return
    await send_html(deps.bot, user.id, text, keyboard)
