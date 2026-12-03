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
    ReplyKeyboardRemove,
)

from app import features, menu
from app.bot.formatting import alarm_line, habit_label, item_label
from app.db.models import (
    FoodEntry,
    MailContact,
    NewsChannel,
    Reminder,
    User,
    UserFact,
    WebSubscription,
)
from app.services.dates import Upcoming
from app.services.habits import HabitState
from app.services.lists import Item, ListKind
from app.timeutils import utcnow

# Тексты стандартных кнопок меню берутся из справочника: по ним бот узнаёт нажатие.
BTN_TODAY = menu.BY_KEY["today"].label
BTN_WEEK = menu.BY_KEY["week"].label
BTN_MAIL = menu.BY_KEY["mail"].label
BTN_SHOP = menu.BY_KEY["shopping"].label
BTN_TODO = menu.BY_KEY["todo"].label
BTN_ALARMS = menu.BY_KEY["alarms"].label
BTN_HABITS = menu.BY_KEY["habits"].label
BTN_SETTINGS = menu.BY_KEY["settings"].label
BTN_NEWS = menu.BY_KEY["news"].label
BTN_IDEA = menu.BY_KEY["idea"].label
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


class NextCb(CallbackData, prefix="nx"):
    """Кнопка следующего шага под ответом ассистента."""

    # screen — открыть экран (ref — его имя); say — отправить ассистенту готовую фразу (ref —
    # её ключ); remind и undo — напомнить о только что созданном событии или отменить его
    # (ref — идентификатор отложенного действия).
    action: str
    ref: str = ""


class FriendCb(CallbackData, prefix="fr"):
    # invite — получить ссылку-приглашение; remove — убрать друга (ref — его id);
    # accept и decline — ответ на приглашение (ref — его код).
    action: str
    ref: str = ""


class MeetCb(CallbackData, prefix="mt"):
    """Ответ на предложение встречи от друга."""

    ok: bool
    proposal_id: int


class NagCb(CallbackData, prefix="ng"):
    """Ответ на настойчивое напоминание."""

    action: str  # done — сделано; later — ещё нет, напомни позже; skip — пропустить
    reminder_id: int


class WaitCb(CallbackData, prefix="wt"):
    """Ответ на напоминание «жду ответа» или кнопка на экране со списком ожиданий."""

    action: str  # got — получил; more — жду ещё, напомни завтра; drop — больше не жду
    waiting_id: int
    screen: bool = False  # нажато на экране со списком: его нужно обновить на месте


class PlaceCb(CallbackData, prefix="pl"):
    """Кнопка «На карте» под списком мест из 2ГИС."""

    search_id: str
    index: int


class BookingCb(CallbackData, prefix="bk"):
    """Кнопка на экране записей в салоны."""

    action: str  # cancel — спросить, отменить ли запись
    booking_id: int


class RuleCb(CallbackData, prefix="rl"):
    """Кнопка под сообщением о правиле или на экране со списком правил."""

    # once, always — ответ на вопрос «один раз или каждый раз?»; del — удалить правило;
    # screen_del — удалить на экране со списком и показать его заново.
    action: str
    rule_id: int


class LeisureCb(CallbackData, prefix="ls"):
    """Кнопка на экране «На свободное время»."""

    action: str  # done — сделал, убрать из списка
    item_id: int


class FoodCb(CallbackData, prefix="fd"):
    # portion — записать часть блюда (ref — отложенный вопрос, value — проценты);
    # drop — убрать запись дневника (value — её id).
    action: str
    ref: str = ""
    value: int = 0


class WeeklyCb(CallbackData, prefix="wk"):
    action: str  # on — присылать итоги недели по воскресеньям, off — не нужно


class MenuCb(CallbackData, prefix="mn"):
    # toggle — показать или убрать кнопку (value — её ключ); cols — кнопок в ряду; add — своя
    # кнопка-фраза; drop — убрать свою кнопку (value — её номер); reset — как было.
    action: str
    value: str = ""


# Какой функции принадлежит кнопка меню: у замороженной функции кнопка пропадает.
MENU_FEATURES: dict[str, str] = {
    button.label: button.feature for button in menu.BUTTONS if button.feature is not None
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
    "fd": "calories",
    "ng": "alarms",
}


def main_menu(user: User) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    """Нижнее меню этого человека: его кнопки, по сколько в ряду он выбрал."""
    rows = menu.rows(user, utcnow())
    if not rows:
        return ReplyKeyboardRemove()  # человек убрал все кнопки
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder="Спроси или попроси что-нибудь…",
    )


def menu_keyboard(user: User) -> InlineKeyboardMarkup:
    """Экран настройки меню: кнопка на каждую стандартную, число в ряду и свои фразы."""

    def button(text: str, action: str, value: str = "") -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=_short(text), callback_data=MenuCb(action=action, value=value).pack()
        )

    layout = menu.layout_of(user)
    active = features.active_keys(user, utcnow())
    toggles = []
    for item in menu.BUTTONS:
        if item.key not in layout.keys:
            mark = "▫️"
        elif item.feature is not None and item.feature not in active:
            mark = "❄️"  # выбрана, но её функция заморожена — в меню кнопки сейчас нет
        else:
            mark = "✅"
        toggles.append(button(f"{mark} {item.title}", "toggle", item.key))
    rows = [toggles[index : index + 2] for index in range(0, len(toggles), 2)]
    rows.append(
        [
            button(f"{'● ' if layout.columns == count else ''}В ряд: {count}", "cols", str(count))
            for count in menu.COLUMN_CHOICES
        ]
    )
    rows += [
        [button(f"✖ «{phrase}»", "drop", str(index))] for index, phrase in enumerate(layout.phrases)
    ]
    footer = [button("↩️ Как было", "reset")]
    if len(layout.phrases) < menu.MAX_PHRASES:
        footer.insert(0, button("➕ Своя кнопка", "add"))
    rows.append(footer)
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
            button(f"📊 Итоги недели: {'вкл' if user.weekly_enabled else 'выкл'}", "weekly"),
        ],
        [button("🌍 Город и пояс", "tz")],
    ]
    if google_connected:
        rows.append([button("🗓 Календари", "calendars"), button("🔌 Отключить Google", "google")])
    else:
        rows.append([button("🔗 Подключить Google", "google")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def weekly_offer_keyboard() -> InlineKeyboardMarkup:
    """Кнопки под предложением присылать итоги недели."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📊 Присылать", callback_data=WeeklyCb(action="on").pack()
                ),
                InlineKeyboardButton(text="Не нужно", callback_data=WeeklyCb(action="off").pack()),
            ]
        ]
    )


def weekly_subscribe_keyboard() -> InlineKeyboardMarkup:
    """Кнопка под итогами, открытыми по команде: получать их самому каждую неделю."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📊 Присылать по воскресеньям",
                    callback_data=WeeklyCb(action="on").pack(),
                )
            ]
        ]
    )


# Какую часть блюда записать: подпись кнопки и проценты.
PORTIONS = (("Четверть", 25), ("Половину", 50), ("Всё", 100))


def portion_keyboard(action_id: str) -> InlineKeyboardMarkup:
    """Кнопки под вопросом «какую часть блюда записать»."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=FoodCb(action="portion", ref=action_id, value=percent).pack(),
                )
                for label, percent in PORTIONS
            ]
        ]
    )


def food_keyboard(entries: Sequence[FoodEntry]) -> InlineKeyboardMarkup | None:
    """Кнопка на каждую запись дневника за день: нажатие убирает запись."""
    if not entries:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(f"🗑 {entry.title} — {entry.kcal} ккал"),
                    callback_data=FoodCb(action="drop", value=entry.id).pack(),
                )
            ]
            for entry in entries[:MAX_LIST_BUTTONS]
        ]
    )


def nag_keyboard(reminder_id: int, *, asking: bool) -> InlineKeyboardMarkup:
    """Кнопки под настойчивым напоминанием; «Ещё нет» появляется, когда бот переспрашивает."""

    def button(text: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=NagCb(action=action, reminder_id=reminder_id).pack()
        )

    row = [button("✅ Сделано", "done")]
    if asking:
        row.append(button("⏳ Ещё нет", "later"))
    row.append(button("Пропустить", "skip"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def friends_keyboard(friends: Sequence[User]) -> InlineKeyboardMarkup:
    """Экран друзей: приглашение и кнопка на каждого друга, чтобы убрать его."""
    rows = [
        [
            InlineKeyboardButton(
                text="➕ Пригласить друга", callback_data=FriendCb(action="invite").pack()
            )
        ]
    ]
    rows += [
        [
            InlineKeyboardButton(
                text=_short(f"✖ {friend.first_name or friend.username or friend.id}"),
                callback_data=FriendCb(action="remove", ref=str(friend.id)).pack(),
            )
        ]
        for friend in friends[:MAX_LIST_BUTTONS]
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def invite_answer_keyboard(token: str) -> InlineKeyboardMarkup:
    """Кнопки под приглашением в друзья."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Принять", callback_data=FriendCb(action="accept", ref=token).pack()
                ),
                InlineKeyboardButton(
                    text="Отклонить", callback_data=FriendCb(action="decline", ref=token).pack()
                ),
            ]
        ]
    )


def proposal_keyboard(proposal_id: int) -> InlineKeyboardMarkup:
    """Кнопки под предложением встречи. Встречного предложения нет — только да или нет."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подходит",
                    callback_data=MeetCb(ok=True, proposal_id=proposal_id).pack(),
                ),
                InlineKeyboardButton(
                    text="Не подходит",
                    callback_data=MeetCb(ok=False, proposal_id=proposal_id).pack(),
                ),
            ]
        ]
    )
