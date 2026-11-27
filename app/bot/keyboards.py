"""Клавиатуры и данные кнопок."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.bot.formatting import alarm_line, item_label
from app.db.models import Reminder, User
from app.services.lists import Item, ListKind

BTN_TODAY = "📅 Сегодня"
BTN_WEEK = "🗓 Неделя"
BTN_MAIL = "📬 Почта"
BTN_SHOP = "🛒 Покупки"
BTN_TODO = "✅ Дела"
BTN_ALARMS = "⏰ Будильники"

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


class CalendarPickCb(CallbackData, prefix="cal"):
    action_id: str
    index: int  # -1 — создать новый календарь


class SettingsCb(CallbackData, prefix="st"):
    action: str
    value: str = ""


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_TODAY), KeyboardButton(text=BTN_WEEK)],
            [KeyboardButton(text=BTN_MAIL), KeyboardButton(text=BTN_SHOP)],
            [KeyboardButton(text=BTN_TODO), KeyboardButton(text=BTN_ALARMS)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Спроси или попроси что-нибудь…",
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


def confirm_keyboard(action_id: str, yes: str = "Да, отменить") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🗑 {yes}", callback_data=ConfirmCb(action_id=action_id, ok=True).pack()
                ),
                InlineKeyboardButton(
                    text="Нет, оставить",
                    callback_data=ConfirmCb(action_id=action_id, ok=False).pack(),
                ),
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
    digest = user.digest_time.replace(":", ".") if user.digest_enabled else "off"
    lead = user.reminder_lead_minutes if user.event_reminders_enabled else 0
    rows = [
        [
            button(f"{mark(digest == value)}🌅 {label}", "digest", value)
            for value, label in (("07.00", "07"), ("08.00", "08"), ("09.00", "09"), ("off", "выкл"))
        ],
        [
            button(f"{mark(lead == value)}🔔 {label}", "lead", str(value))
            for value, label in ((10, "10м"), (30, "30м"), (60, "1ч"), (0, "выкл"))
        ],
        [button("🌍 Часовой пояс", "tz")],
    ]
    if google_connected:
        rows.append([button("🗓 Календари", "calendars"), button("🔌 Отключить Google", "google")])
    else:
        rows.append([button("🔗 Подключить Google", "google")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
