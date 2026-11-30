"""Клавиатуры и данные кнопок."""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection, Sequence
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.bot.formatting import alarm_line, habit_label, item_label
from app.db.models import MailContact, NewsChannel, Reminder, User, UserFact, WebSubscription
from app.services.dates import Upcoming
from app.services.habits import HabitState
from app.services.lists import Item, ListKind

BTN_TODAY = "📅 Сегодня"
BTN_WEEK = "🗓 Неделя"
BTN_MAIL = "📬 Почта"
BTN_SHOP = "🛒 Покупки"
BTN_TODO = "✅ Дела"
BTN_ALARMS = "⏰ Будильники"
BTN_HABITS = "🔥 Привычки"
BTN_SETTINGS = "⚙️ Настройки"
BTN_NEWS = "📰 Новости"
BTN_IDEA = "💡 Идея"
# Прежняя подпись кнопки: она остаётся на клавиатурах, которые бот показал раньше.
BTN_IDEA_OLD = "💡 Идея для разработчиков"

MAX_LIST_BUTTONS = 40
MAX_BUTTON_TEXT = 40


class ListCb(CallbackData, prefix="ls"):
    kind: str  # shopping | todo
    action: str  # toggle | clear | refresh
    item_id: int = 0


class AlarmCb(CallbackData, prefix="al"):
    action: str  # cancel | snooze | done
    alarm_id: int
    minutes: int = 0


class ConfirmCb(CallbackData, prefix="cf"):
    action_id: str
    ok: bool


class BroadcastCb(CallbackData, prefix="bc"):
    action_id: str
    send: bool  # True — отправить всем, False — отмена


class CalendarPickCb(CallbackData, prefix="cal"):
    action_id: str
    index: int  # -1 — создать новый календарь


class SettingsCb(CallbackData, prefix="st"):
    action: str
    value: str = ""


class HabitCb(CallbackData, prefix="hb"):
    action: str  # toggle — в списке привычек, done — под напоминанием
    habit_id: int


class FactCb(CallbackData, prefix="fa"):
    fact_id: int
    in_list: bool = False  # кнопка из списка /me, а не под сообщением «Запомнил»


class DateCb(CallbackData, prefix="dt"):
    date_id: int


class SubscriptionCb(CallbackData, prefix="ws"):
    subscription_id: int


class NewsCb(CallbackData, prefix="nw"):
    action: str  # digest — собрать сводку сейчас, remove — убрать канал
    channel_id: int = 0


class ContactCb(CallbackData, prefix="mc"):
    contact_id: int


class EveningCb(CallbackData, prefix="ev"):
    action: str  # habits | move | plan


class FeatureCb(CallbackData, prefix="ft"):
    key: str
    # toggle — нажали в списке; freeze — подтвердили заморозку; need — включить вместе с тем,
    # без чего функция не работает; on — включить из сообщения «функция заморожена»; back.
    action: str


# Какой функции принадлежит кнопка меню: у замороженной функции кнопка пропадает.
MENU_FEATURES: dict[str, str] = {
    BTN_WEEK: "calendar",
    BTN_MAIL: "mail",
    BTN_SHOP: "shopping",
    BTN_TODO: "todo",
    BTN_ALARMS: "alarms",
    BTN_HABITS: "habits",
    BTN_NEWS: "news",
}
# Какой функции принадлежат кнопки под сообщениями — по началу их данных.
CALLBACK_FEATURES: dict[str, str] = {
    "al": "alarms",
    "hb": "habits",
    "dt": "dates",
    "fa": "memory",
    "ws": "web",
    "nw": "news",
    "mc": "contacts",
}


MENU_BUTTONS = (
    BTN_TODAY, BTN_WEEK, BTN_MAIL, BTN_SHOP, BTN_TODO, BTN_ALARMS, BTN_HABITS, BTN_NEWS,
    BTN_SETTINGS, BTN_IDEA,
)  # fmt: skip


def main_menu(active: Collection[str] | None = None) -> ReplyKeyboardMarkup:
    """Нижнее меню. `active` — включённые функции: кнопки замороженных в меню не попадают."""
    labels = [
        label
        for label in MENU_BUTTONS
        if active is None or MENU_FEATURES.get(label, "") in ("", *active)
    ]
    rows = [labels[index : index + 2] for index in range(0, len(labels), 2)]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder="Спроси или попроси что-нибудь…",
    )


def features_keyboard(states: Sequence[tuple[str, str, str]]) -> InlineKeyboardMarkup:
    """Кнопка на каждую функцию. `states` — (ключ, значок состояния, название)."""
    buttons = [
        InlineKeyboardButton(
            text=_short(f"{mark} {title}"), callback_data=FeatureCb(key=key, action="toggle").pack()
        )
        for key, mark, title in states
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    )


def feature_choice_keyboard(key: str, action: str, yes: str) -> InlineKeyboardMarkup:
    """Две кнопки под вопросом о функции: действие и «Назад»."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=yes, callback_data=FeatureCb(key=key, action=action).pack()
                ),
                InlineKeyboardButton(
                    text="Назад", callback_data=FeatureCb(key=key, action="back").pack()
                ),
            ]
        ]
    )


def feature_on_keyboard(key: str, label: str) -> InlineKeyboardMarkup:
    """Кнопка «Включить» под сообщением о том, что функция заморожена."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=FeatureCb(key=key, action="on").pack())]
        ]
    )


def _short(text: str) -> str:
    return text if len(text) <= MAX_BUTTON_TEXT else text[: MAX_BUTTON_TEXT - 1] + "…"


def list_keyboard(kind: ListKind, items: Sequence[Item]) -> InlineKeyboardMarkup:
    """Кнопка на каждую позицию: нажатие отмечает её или снимает отметку."""
    columns = 2 if kind == "shopping" else 1
    buttons = [
        InlineKeyboardButton(
            text=_short(("✅ " if item.is_done else "▫️ ") + item_label(item)),
            callback_data=ListCb(kind=kind, action="toggle", item_id=item.id).pack(),
        )
        for item in items[:MAX_LIST_BUTTONS]
    ]
    rows = [buttons[i : i + columns] for i in range(0, len(buttons), columns)]
    footer = [
        InlineKeyboardButton(
            text="🔄 Обновить", callback_data=ListCb(kind=kind, action="refresh").pack()
        )
    ]
    if any(item.is_done for item in items):
        footer.insert(
            0,
            InlineKeyboardButton(
                text="🧹 Убрать отмеченные",
                callback_data=ListCb(kind=kind, action="clear").pack(),
            ),
        )
    return InlineKeyboardMarkup(inline_keyboard=[*rows, footer])


def alarms_keyboard(
    alarms: Sequence[Reminder], tz: ZoneInfo, now: dt.datetime
) -> InlineKeyboardMarkup | None:
    if not alarms:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short("❌ " + alarm_line(alarm, tz, now)),
                    callback_data=AlarmCb(action="cancel", alarm_id=alarm.id).pack(),
                )
            ]
            for alarm in alarms[:MAX_LIST_BUTTONS]
        ]
    )


def fired_alarm_keyboard(alarm_id: int) -> InlineKeyboardMarkup:
    """Кнопки под сработавшим будильником: отложить или закрыть."""

    def snooze(minutes: int, label: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=label,
            callback_data=AlarmCb(action="snooze", alarm_id=alarm_id, minutes=minutes).pack(),
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [snooze(10, "💤 +10 мин"), snooze(30, "💤 +30 мин"), snooze(60, "💤 +1 час")],
            [
                InlineKeyboardButton(
                    text="👌 Готово",
                    callback_data=AlarmCb(action="done", alarm_id=alarm_id).pack(),
                )
            ],
        ]
    )


def confirm_keyboard(action_id: str, yes: str, no: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=yes, callback_data=ConfirmCb(action_id=action_id, ok=True).pack()
                ),
                InlineKeyboardButton(
                    text=no, callback_data=ConfirmCb(action_id=action_id, ok=False).pack()
                ),
            ]
        ]
    )


def broadcast_keyboard(action_id: str, recipients: int) -> InlineKeyboardMarkup:
    """Кнопки под предпросмотром оповещения; на кнопке отправки — число получателей."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"📣 Отправить всем ({recipients})",
                    callback_data=BroadcastCb(action_id=action_id, send=True).pack(),
                ),
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data=BroadcastCb(action_id=action_id, send=False).pack(),
                ),
            ]
        ]
    )


def habits_keyboard(states: Sequence[HabitState]) -> InlineKeyboardMarkup | None:
    """Кнопка на каждую привычку: нажатие ставит или снимает отметку за сегодня."""
    if not states:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(habit_label(state)),
                    callback_data=HabitCb(action="toggle", habit_id=state.habit.id).pack(),
                )
            ]
            for state in states[:MAX_LIST_BUTTONS]
        ]
    )


def habit_reminder_keyboard(habit_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Сделано",
                    callback_data=HabitCb(action="done", habit_id=habit_id).pack(),
                )
            ]
        ]
    )


def saved_fact_keyboard(fact_id: int) -> InlineKeyboardMarkup:
    """Кнопка под сообщением «Запомнил: …»."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Забыть", callback_data=FactCb(fact_id=fact_id).pack())]
        ]
    )


def facts_keyboard(facts: Sequence[UserFact]) -> InlineKeyboardMarkup | None:
    if not facts:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short("❌ " + fact.text),
                    callback_data=FactCb(fact_id=fact.id, in_list=True).pack(),
                )
            ]
            for fact in facts[:MAX_LIST_BUTTONS]
        ]
    )


def dates_keyboard(entries: Sequence[Upcoming]) -> InlineKeyboardMarkup | None:
    if not entries:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short("❌ " + entry.item.title),
                    callback_data=DateCb(date_id=entry.item.id).pack(),
                )
            ]
            for entry in entries[:MAX_LIST_BUTTONS]
        ]
    )


def subscriptions_keyboard(items: Sequence[WebSubscription]) -> InlineKeyboardMarkup | None:
    if not items:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(f"❌ {item.time} {item.query}"),
                    callback_data=SubscriptionCb(subscription_id=item.id).pack(),
                )
            ]
            for item in items[:MAX_LIST_BUTTONS]
        ]
    )


def news_keyboard(channels: Sequence[NewsChannel]) -> InlineKeyboardMarkup | None:
    if not channels:
        return None
    rows = [
        [
            InlineKeyboardButton(
                text="📰 Сводка сейчас", callback_data=NewsCb(action="digest").pack()
            )
        ]
    ]
    rows += [
        [
            InlineKeyboardButton(
                text=_short(f"❌ {item.title}"),
                callback_data=NewsCb(action="remove", channel_id=item.id).pack(),
            )
        ]
        for item in channels
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def contacts_keyboard(items: Sequence[MailContact]) -> InlineKeyboardMarkup | None:
    if not items:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(f"❌ {item.title}"),
                    callback_data=ContactCb(contact_id=item.id).pack(),
                )
            ]
            for item in items
        ]
    )


def evening_keyboard(*, habits_left: bool, can_move: bool) -> InlineKeyboardMarkup | None:
    """Кнопки под вечерними итогами."""
    rows = []
    if habits_left:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔥 Отметить привычки", callback_data=EveningCb(action="habits").pack()
                )
            ]
        )
    if can_move:
        rows.append(
            [
                InlineKeyboardButton(
                    text="➡️ Перенести несделанное на завтра",
                    callback_data=EveningCb(action="move").pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def tomorrow_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧩 Разложить дела по времени",
                    callback_data=EveningCb(action="plan").pack(),
                )
            ]
        ]
    )


def connect_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔗 Войти через Google", url=url)]]
    )


def calendar_pick_keyboard(
    action_id: str, calendars: Sequence[dict[str, Any]], new_name: str
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=_short(("⭐ " if calendar.get("primary") else "") + calendar["name"]),
                callback_data=CalendarPickCb(action_id=action_id, index=index).pack(),
            )
        ]
        for index, calendar in enumerate(calendars)
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=f"➕ Создать новый «{new_name}»",
                callback_data=CalendarPickCb(action_id=action_id, index=-1).pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_keyboard(user: User, *, google_connected: bool) -> InlineKeyboardMarkup:
    def button(text: str, action: str, value: str = "") -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=SettingsCb(action=action, value=value).pack()
        )

    def mark(active: bool) -> str:
        return "● " if active else ""

    # В данных кнопки двоеточие занято под разделитель, поэтому время пишется через точку.
    morning = user.digest_time.replace(":", ".") if user.digest_enabled else "off"
    evening = user.evening_time.replace(":", ".") if user.evening_enabled else "off"
    lead = user.reminder_lead_minutes if user.event_reminders_enabled else 0
    rows = [
        [
            button(f"{mark(morning == value)}🌅 {label}", "digest", value)
            for value, label in (
                ("07.00", "7:00"),
                ("07.30", "7:30"),
                ("08.00", "8:00"),
                ("off", "выкл"),
            )
        ],
        [
            button(f"{mark(evening == value)}🌙 {label}", "evening", value)
            for value, label in (("20.00", "20"), ("21.00", "21"), ("22.00", "22"), ("off", "выкл"))
        ],
        [
            button(f"{mark(lead == value)}🔔 {label}", "lead", str(value))
            for value, label in ((10, "10м"), (30, "30м"), (60, "1ч"), (0, "выкл"))
        ],
        [
            button(f"📬 Письма: {'вкл' if user.mail_alerts_enabled else 'выкл'}", "mail"),
            button("🌍 Город и пояс", "tz"),
        ],
    ]
    if google_connected:
        rows.append([button("🗓 Календари", "calendars"), button("🔌 Отключить Google", "google")])
    else:
        rows.append([button("🔗 Подключить Google", "google")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
