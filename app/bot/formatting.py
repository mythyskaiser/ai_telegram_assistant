"""Оформление сообщений бота в HTML-разметке Telegram."""

from __future__ import annotations

import datetime as dt
import html
import re
from collections.abc import Sequence
from zoneinfo import ZoneInfo

from app.db.models import (
    MailContact,
    Note,
    Reminder,
    ShoppingItem,
    UserFact,
    WebSubscription,
)
from app.google.calendar import CALENDAR_EMOJI, CalendarEvent
from app.google.gmail import EmailMeta
from app.llm.websearch import WebAnswer
from app.services.dates import Upcoming
from app.services.habits import HabitState
from app.services.lists import Item, ListKind
from app.services.reminders import REPEAT_LABELS, when
from app.services.web import REPEAT_LABELS as WEB_REPEAT_LABELS
from app.timeutils import (
    MONTHS_GEN,
    fmt_date,
    fmt_datetime_relative,
    fmt_day_relative,
    fmt_time,
)
from app.weather import DayForecast

TELEGRAM_LIMIT = 4096

LIST_TITLES: dict[str, str] = {"shopping": "🛒 Список покупок", "todo": "✅ Список дел"}
LIST_EMPTY: dict[str, str] = {
    "shopping": "Список покупок пуст. Напиши, например: «добавь молоко и хлеб».",
    "todo": "Список дел пуст. Напиши, например: «добавь дело — позвонить в банк».",
}

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+", re.MULTILINE)


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def render_llm_text(text: str) -> str:
    """Превращает ответ модели в безопасный HTML.

    Модель просят писать простым текстом, но Markdown иногда проскакивает. Жирный шрифт,
    код, заголовки и маркеры списков приводятся к виду, который Telegram покажет аккуратно.
    """
    text = esc(text.strip())
    text = _HEADING_RE.sub(r"<b>\1</b>", text)
    text = _BOLD_RE.sub(r"<b>\1</b>", text)
    text = _CODE_RE.sub(r"<code>\1</code>", text)
    return _BULLET_RE.sub(r"\1• ", text)


def split_message(text: str, limit: int = TELEGRAM_LIMIT - 96) -> list[str]:
    """Делит длинный текст на части по границам строк."""
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


# --- календарь ---


def event_line(event: CalendarEvent, *, now: dt.datetime | None = None) -> str:
    """Строка события с явной пометкой календаря: «💼 10:00–11:00 Созвон (рабочий)»."""
    emoji = CALENDAR_EMOJI.get(event.calendar, "📅")
    if event.all_day:
        when = "весь день"
        if event.last_day != event.start.date():
            when += f" (до {event.last_day.strftime('%d.%m')})"
    else:
        when = f"{fmt_time(event.start)}–{fmt_time(event.end)}"
        if event.end.date() != event.start.date():
            when += f" ({event.end.strftime('%d.%m')})"
    line = f"{when} {esc(event.title)}"
    if now is not None and not event.all_day and event.end <= now:
        line = f"<s>{line}</s>"
    line = f"{emoji} {line} <i>({event.calendar_title})</i>"
    if event.location:
        line += f"\n      📍 {esc(event.location)}"
    return line


def format_events(events: Sequence[CalendarEvent], *, now: dt.datetime | None = None) -> str:
    if not events:
        return "Событий нет."
    return "\n".join(event_line(e, now=now) for e in events)


def format_events_by_day(
    events: Sequence[CalendarEvent], first_day: dt.date, days: int, today: dt.date
) -> str:
    """События, сгруппированные по дням. Событие, начавшееся раньше, показывается в первом дне."""
    by_day: dict[dt.date, list[CalendarEvent]] = {}
    for event in events:
        by_day.setdefault(max(event.start.date(), first_day), []).append(event)
    blocks = []
    for offset in range(days):
        day = first_day + dt.timedelta(days=offset)
        day_events = by_day.get(day)
        if not day_events:
            continue
        label = fmt_day_relative(day, today)
        header = fmt_date(day) if label in ("сегодня", "завтра") else label
        prefix = f"{label}, " if label in ("сегодня", "завтра") else ""
        blocks.append(f"<b>{esc((prefix + header).capitalize())}</b>\n{format_events(day_events)}")
    return "\n\n".join(blocks) if blocks else "Событий нет."


# --- почта ---


def format_emails(emails: Sequence[EmailMeta], total_unread: int, now: dt.datetime) -> str:
    if not emails:
        return "📬 Непрочитанных писем нет."
    header = f"📬 <b>Непрочитанных писем: {total_unread}</b>"
    if total_unread > len(emails):
        header += f" · последние {len(emails)}:"
    blocks = [header]
    for index, email in enumerate(emails, start=1):
        mark = " ❗" if email.important else ""
        block = (
            f"{index}. <b>{esc(email.sender)}</b>{mark}\n"
            f"{esc(email.subject)}\n"
            f"<i>{fmt_datetime_relative(email.date, now)}</i>"
        )
        if email.snippet:
            block += f" · {esc(email.snippet)}"
        blocks.append(block)
    return "\n\n".join(blocks)


# --- списки ---


def item_label(item: Item) -> str:
    """Название позиции с количеством или сроком — простой текст, например для кнопки."""
    label = item.title
    if isinstance(item, ShoppingItem):
        if item.quantity:
            label += f" — {item.quantity}"
    elif item.due_date:
        label += f" (до {item.due_date.strftime('%d.%m')})"
    return label


def format_list(kind: ListKind, items: Sequence[Item], today: dt.date) -> str:
    if not items:
        return f"<b>{LIST_TITLES[kind]}</b>\n\n{LIST_EMPTY[kind]}"
    lines = [f"<b>{LIST_TITLES[kind]}</b>", ""]
    for item in items:
        label = esc(item_label(item))
        if item.is_done:
            lines.append(f"✅ <s>{label}</s>")
            continue
        overdue = (
            not isinstance(item, ShoppingItem)
            and item.due_date is not None
            and item.due_date < today
        )
        lines.append(f"▫️ {label}" + (" ⚠️ просрочено" if overdue else ""))
    open_count = sum(1 for i in items if not i.is_done)
    lines += ["", f"<i>Осталось: {open_count}. Нажми на позицию, чтобы отметить.</i>"]
    return "\n".join(lines)


# --- будильники и заметки ---


def alarm_line(alarm: Reminder, tz: ZoneInfo, now: dt.datetime) -> str:
    """Простой текст: «завтра в 07:00 — Подъём (каждый день)»."""
    line = f"{fmt_datetime_relative(when(alarm).astimezone(tz), now)} — {alarm.text}"
    if alarm.repeat != "none":
        line += f" ({REPEAT_LABELS.get(alarm.repeat, alarm.repeat)})"
    if alarm.persistent:
        line += " 🔁"  # настойчивое: переспрашивает, пока не отметишь
    return line


def format_alarms(alarms: Sequence[Reminder], tz: ZoneInfo, now: dt.datetime) -> str:
    if not alarms:
        return (
            "⏰ Активных будильников нет.\n\n"
            "Напиши, например: «поставь будильник на 7:00» или «напомни через час позвонить маме»."
        )
    lines = ["⏰ <b>Будильники и напоминания</b>", ""]
    lines += [f"• {esc(alarm_line(a, tz, now))}" for a in alarms]
    lines += ["", "<i>Нажми на кнопку, чтобы отменить.</i>"]
    return "\n".join(lines)


def format_notes(notes: Sequence[Note], tz: ZoneInfo) -> str:
    if not notes:
        return "🗒 Заметок пока нет.\n\nНапиши, например: «запомни, что код от домофона — 1234»."
    lines = ["🗒 <b>Заметки</b>", ""]
    for note in notes:
        saved = note.created_at.astimezone(tz).strftime("%d.%m")
        lines.append(f"• {esc(note.text)} <i>({saved})</i>")
    lines += ["", "<i>Спросить можно своими словами: «какой код от домофона?»</i>"]
    return "\n".join(lines)


# --- погода, важные даты, привычки, память ---


def plural(number: int, one: str, few: str, many: str) -> str:
    """Русское согласование с числом: 1 день, 3 дня, 7 дней."""
    tail = abs(number) % 100
    if 11 <= tail <= 14:
        return many
    last = tail % 10
    if last == 1:
        return one
    return few if 2 <= last <= 4 else many


def days_left_text(days: int) -> str:
    if days == 0:
        return "сегодня"
    if days == 1:
        return "завтра"
    return f"через {days} {plural(days, 'день', 'дня', 'дней')}"


def weather_line(city: str | None, forecast: DayForecast) -> str:
    """«🌤 Токио: +8…+15°, переменная облачность, осадки 20%» и совет про зонт."""
    place = f"<b>{esc(city)}</b>: " if city else ""
    line = f"{forecast.emoji} {place}{esc(forecast.summary())}"
    if forecast.rain_likely:
        line += "\n☔ Возьми зонт."
    return line


def date_line(entry: Upcoming) -> str:
    """«🎂 День рождения мамы — через 3 дня, 5 марта (исполняется 60)»."""
    when = f"{entry.when.day} {MONTHS_GEN[entry.when.month - 1]}"
    line = f"🎂 {esc(entry.item.title)} — {days_left_text(entry.days_left)}, {when}"
    if entry.years is not None:
        line += f" (исполняется {entry.years})"
    return line


def format_dates(entries: Sequence[Upcoming]) -> str:
    if not entries:
        return (
            "🎂 Важных дат пока нет.\n\n"
            "Напиши, например: «день рождения мамы 5 марта» — напомню за неделю, за три дня, "
            "за день и в сам день."
        )
    lines = ["🎂 <b>Важные даты</b>", ""]
    lines += [date_line(entry) for entry in entries]
    lines += ["", "<i>Напоминаю за неделю, за три дня, за день и в сам день.</i>"]
    return "\n".join(lines)


def habit_label(state: HabitState) -> str:
    """Простой текст для строки и кнопки: «✅ Зарядка · 🔥 5»."""
    label = ("✅ " if state.done_today else "▫️ ") + state.habit.title
    if state.streak:
        label += f" · 🔥 {state.streak}"
    return label


def format_habits(states: Sequence[HabitState]) -> str:
    if not states:
        return (
            "🔥 Привычек пока нет.\n\n"
            "Заведи свою — напиши, например: «хочу каждый день делать зарядку» или "
            "«привычка: читать 20 минут, напоминай в 21:00»."
        )
    done = sum(1 for s in states if s.done_today)
    lines = [f"🔥 <b>Привычки — сегодня {done} из {len(states)}</b>", ""]
    for state in states:
        line = esc(habit_label(state))
        if state.habit.reminder_time:
            line += f" <i>(напоминание в {state.habit.reminder_time})</i>"
        lines.append(line)
    lines += ["", "<i>Нажми на привычку, чтобы отметить. 🔥 — дней подряд.</i>"]
    return "\n".join(lines)


def format_facts(facts: Sequence[UserFact]) -> str:
    if not facts:
        return (
            "🧠 Пока я ничего о тебе не запомнил.\n\n"
            "Расскажи о себе в разговоре — например, «мою сестру зовут Маша» или «я не ем мясо». "
            "Я буду учитывать это в ответах."
        )
    lines = ["🧠 <b>Что я о тебе помню</b>", ""]
    lines += [f"• {esc(fact.text)}" for fact in facts]
    lines += ["", "<i>Нажми на кнопку, чтобы я это забыл.</i>"]
    return "\n".join(lines)


# --- поиск в интернете ---


def format_web_answer(question: str, answer: WebAnswer) -> str:
    """Ответ из интернета: вопрос, сам ответ и ссылки на источники."""
    text = f"🔎 <b>{esc(question)}</b>\n\n{render_llm_text(answer.text)}"
    if answer.sources:
        links = " · ".join(
            f'<a href="{html.escape(source.url, quote=True)}">{esc(source.domain)}</a>'
            for source in answer.sources
        )
        text += f"\n\n🔗 {links}"
    return text


def format_subscriptions(items: Sequence[WebSubscription], limit: int) -> str:
    if not items:
        return (
            "🔎 Подписок на сводки из интернета пока нет.\n\n"
            "Напиши, например: «каждый день в 19:00 сообщай цену Samsung S22 Ultra» или "
            "«по будням в 9:00 присылай курс доллара»."
        )
    lines = ["🔎 <b>Сводки из интернета</b>", ""]
    for item in items:
        repeat = WEB_REPEAT_LABELS.get(item.repeat, item.repeat)
        lines.append(f"• {item.time}, {repeat} — {esc(item.query)}")
    lines += ["", f"<i>Нажми на кнопку, чтобы удалить. Всего можно до {limit}.</i>"]
    return "\n".join(lines)


CONTACT_MAIL_LIMIT = 5


def format_contact_mail(letters: Sequence[tuple[MailContact, EmailMeta]], now: dt.datetime) -> str:
    """Письма от важных отправителей: кто, адрес, тема, когда и начало письма.

    Текст письма целиком бот не скачивает — показывается только фрагмент, который Gmail
    отдаёт вместе с заголовками.
    """
    one = len(letters) == 1
    blocks = [
        "✉️ <b>Письмо от важного отправителя</b>" if one else "✉️ <b>Письма от важных людей</b>"
    ]
    for contact, email in letters[:CONTACT_MAIL_LIMIT]:
        # Имя — как его записал пользователь; у отправителя без имени остаётся один адрес.
        who = f"<b>{esc(contact.name)}</b> · " if contact.name else ""
        block = (
            f"{who}{esc(contact.email)}\n"
            f"<b>{esc(email.subject)}</b>\n"
            f"<i>{fmt_datetime_relative(email.date, now)}</i>"
        )
        if email.snippet:
            block += f"\n{esc(email.snippet)}"
        blocks.append(block)
    if len(letters) > CONTACT_MAIL_LIMIT:
        blocks.append(f"…и ещё {len(letters) - CONTACT_MAIL_LIMIT} — /mail")
    return "\n\n".join(blocks)


def format_contacts(items: Sequence[MailContact], limit: int, google_connected: bool) -> str:
    warning = (
        ""
        if google_connected
        else "\n\n⚠️ Google не подключён — письма начнут приходить после /connect."
    )
    if not items:
        return (
            "✉️ Важных отправителей пока нет.\n\n"
            "Запиши людей, письма от которых нельзя пропустить, — например: «запиши важную "
            "почту: Иванов Виталий — ivanov@example.com». Новые письма от них я буду присылать "
            f"сюда: отправителя, тему и начало письма.{warning}"
        )
    lines = ["✉️ <b>Важные отправители</b>", ""]
    for item in items:
        name = f"{esc(item.name)} — " if item.name else ""
        lines.append(f"• {name}{esc(item.email)}")
    lines += [
        "",
        "<i>Новые непрочитанные письма от этих людей я пересылаю сюда: отправителя, тему и "
        "начало письма. Почту проверяю раз в 15 минут, в том числе ночью. Нажми на кнопку, "
        f"чтобы убрать человека. Всего можно до {limit}.</i>{warning}",
    ]
    return "\n".join(lines)
