"""Готовые экраны бота: собирают данные и возвращают текст сообщения.

Ими пользуются и команды (/today, /mail …), и планировщик (утро, вечер). LLM здесь не
участвует, поэтому экраны открываются быстро и работают, даже если модель недоступна.
"""

from __future__ import annotations

import datetime as dt
import logging

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app import features, menu
from app.bot import food, observations, weekly
from app.bot import formatting as fmt
from app.bot import waiting as waiting_view
from app.bot.keyboards import (
    alarms_keyboard,
    contacts_keyboard,
    dates_keyboard,
    evening_keyboard,
    facts_keyboard,
    habits_keyboard,
    list_keyboard,
    menu_keyboard,
    news_keyboard,
    settings_keyboard,
    subscriptions_keyboard,
    tomorrow_keyboard,
)
from app.db.models import TodoItem, User
from app.deps import Deps
from app.errors import AssistantError
from app.google.calendar import CALENDAR_EMOJI
from app.services import (
    contacts,
    dates,
    facts,
    habits,
    lists,
    news,
    notes,
    reminders,
    waiting,
    web,
)
from app.services.lists import ListKind
from app.services.users import now_for, quiet_hours_text, schedule_conflicts, tz_of
from app.timeutils import day_bounds, fmt_date, fmt_time, tz_offset, utcnow

log = logging.getLogger(__name__)

MAIL_LIMIT = 5
DIGEST_MAIL_LIMIT = 3
OVERVIEW_TODO_LIMIT = 7
# Open-Meteo даёт прогноз на неделю вперёд.
WEATHER_HORIZON_DAYS = 6

CALENDAR_LEGEND = f"{CALENDAR_EMOJI['work']} рабочий · {CALENDAR_EMOJI['family']} семейный"
NO_CITY_HINT = "🌤 Напиши, в каком ты городе, — буду присылать погоду."

Screen = tuple[str, InlineKeyboardMarkup | None]


# --- составные части ---


async def _events_block(
    deps: Deps, session: AsyncSession, user: User, first_day: dt.date, days: int
) -> str:
    """Блок событий за период или понятное объяснение, почему его нет."""
    tz = tz_of(user)
    start, _ = day_bounds(first_day, tz)
    _, end = day_bounds(first_day + dt.timedelta(days=days - 1), tz)
    try:
        service = await deps.google.calendar(session, user)
        events = await service.get_events(start, end)
    except AssistantError as exc:
        return f"📅 {fmt.esc(exc)}"
    now = now_for(user)
    if days == 1:
        if not events:
            return "📅 Событий в календарях нет."
        current = now if first_day == now.date() else None
        return fmt.format_events(events, now=current)
    return fmt.format_events_by_day(events, first_day, days, now.date())


async def weather_block(deps: Deps, user: User, day: dt.date) -> str | None:
    """Строка прогноза на день. None, если город не задан, день далеко или сервис молчит."""
    if user.latitude is None or user.longitude is None:
        return None
    offset = (day - now_for(user).date()).days
    if not 0 <= offset <= WEATHER_HORIZON_DAYS:
        return None
    try:
        forecast = await deps.weather.forecast(
            user.latitude, user.longitude, user.timezone, days=offset + 1
        )
    except AssistantError as exc:
        # Погода — дополнение: из-за неё не должно пропасть всё сообщение.
        log.info("погода для пользователя %s недоступна: %s", user.id, exc)
        return None
    for entry in forecast:
        if entry.day == day:
            return fmt.weather_line(user.city, entry)
    return None


def _todo_line(item: TodoItem, day: dt.date) -> str:
    line = f"▫️ {fmt.esc(fmt.item_label(item))}"
    if item.due_date is not None:
        if item.due_date < day:
            line += " ⚠️ просрочено"
        elif item.due_date == day:
            line += " ‼️ срок"
    return line


def _todos_block(todos: list[TodoItem], day: dt.date) -> str | None:
    """Дела: сначала со сроком до этого дня включительно, потом остальные."""
    if not todos:
        return None
    urgent = [t for t in todos if t.due_date is not None and t.due_date <= day]
    rest = [t for t in todos if t not in urgent]
    ordered = sorted(urgent, key=lambda t: t.due_date or day) + rest
    lines = [_todo_line(item, day) for item in ordered[:OVERVIEW_TODO_LIMIT]]
    if len(ordered) > OVERVIEW_TODO_LIMIT:
        lines.append(f"…и ещё {len(ordered) - OVERVIEW_TODO_LIMIT} — /todo")
    return f"✅ <b>Дела ({len(todos)})</b>\n" + "\n".join(lines)


async def _open_todos(session: AsyncSession, user: User) -> list[TodoItem]:
    return await lists.get_items(session, user.id, "todo")  # type: ignore[return-value]


# --- день, неделя, почта ---


async def day_overview(
    deps: Deps, session: AsyncSession, user: User, day: dt.date, *, heading: str
) -> str:
    """Обзор дня: погода, события обоих календарей, важные даты, будильники, дела, привычки."""
    tz = tz_of(user)
    today = now_for(user).date()
    # Разделы замороженных функций в обзор не попадают.
    on = features.active_keys(user, utcnow())
    parts = [f"<b>{fmt.esc(heading)} — {fmt.esc(fmt_date(day))}</b>"]

    weather = await weather_block(deps, user, day) if "weather" in on else None
    if weather:
        parts.append(weather)
    if "calendar" in on:
        parts.append(await _events_block(deps, session, user, day, 1))

    if "dates" in on:
        upcoming = await dates.upcoming(session, user.id, today)
        on_this_day = [entry for entry in upcoming if entry.when == day]
        if on_this_day:
            parts.append("\n".join(fmt.date_line(entry) for entry in on_this_day))

    if "alarms" in on:
        alarms = [
            a
            for a in await reminders.list_alarms(session, user.id)
            if reminders.when(a).astimezone(tz).date() == day
        ]
        if alarms:
            lines = [
                f"• {fmt_time(reminders.when(a).astimezone(tz))} — {fmt.esc(a.text)}"
                f"{' 🔁' if a.persistent else ''}"
                for a in alarms
            ]
            parts.append("⏰ <b>Будильники</b>\n" + "\n".join(lines))

    todos = _todos_block(await _open_todos(session, user), day) if "todo" in on else None
    if todos:
        parts.append(todos)

    if day == today and "habits" in on:
        states = await habits.states(session, user.id, today)
        if states:
            done = sum(1 for s in states if s.done_today)
            parts.append(f"🔥 Привычки: {done} из {len(states)} — /habits")

    shopping = await lists.get_items(session, user.id, "shopping") if "shopping" in on else []
    if shopping:
        parts.append(f"🛒 В списке покупок: {len(shopping)} — /shop")
    if len(parts) == 1:
        parts.append("Всё, из чего складывается обзор дня, заморожено. Включить — /features.")
    return "\n\n".join(parts)


async def week_overview(deps: Deps, session: AsyncSession, user: User) -> str:
    today = now_for(user).date()
    last = today + dt.timedelta(days=6)
    header = f"<b>🗓 Неделя: {today.strftime('%d.%m')}–{last.strftime('%d.%m')}</b>"
    parts = [header, await _events_block(deps, session, user, today, 7)]
    if features.is_on(user, "dates"):
        soon = await dates.upcoming(session, user.id, today, within_days=6)
        if soon:
            parts.append("\n".join(fmt.date_line(entry) for entry in soon))
    parts.append(f"<i>{CALENDAR_LEGEND}</i>")
    return "\n\n".join(parts)


async def mail_overview(
    deps: Deps, session: AsyncSession, user: User, limit: int = MAIL_LIMIT
) -> str:
    """Непрочитанные письма: только отправитель, тема, дата и сниппет."""
    try:
        gmail = await deps.google.gmail(session, user)
        emails = await gmail.unread(limit)
        total = await gmail.unread_count() if emails else 0
    except AssistantError as exc:
        return f"📬 {fmt.esc(exc)}"
    return fmt.format_emails(emails, max(total, len(emails)), now_for(user))


# --- утро ---


async def _dates_ahead(session: AsyncSession, user: User, today: dt.date) -> str | None:
    """Напоминания о датах, до которых неделя, три дня или день. Сегодняшние — в обзоре дня."""
    ahead = [e for e in await dates.to_remind(session, user.id, today) if e.days_left > 0]
    if not ahead:
        return None
    return "<b>Скоро</b>\n" + "\n".join(fmt.date_line(entry) for entry in ahead)


def greeting(hour: int) -> str:
    """Приветствие по времени суток: «утреннее» сообщение можно назначить на любой час."""
    if 5 <= hour < 12:
        return "🌅 Доброе утро"
    if 12 <= hour < 18:
        return "☀️ Добрый день"
    if 18 <= hour < 23:
        return "🌆 Добрый вечер"
    return "🌙 Доброй ночи"


async def morning(deps: Deps, session: AsyncSession, user: User) -> str:
    """Утреннее сообщение: погода, план дня, близкие даты и почта."""
    name = f", {user.first_name}" if user.first_name else ""
    now = now_for(user)
    today = now.date()
    parts = [
        f"{greeting(now.hour)}{fmt.esc(name)}!",
        await day_overview(deps, session, user, today, heading="Сегодня"),
    ]
    on = features.active_keys(user, utcnow())
    if user.latitude is None and "weather" in on:
        parts.append(NO_CITY_HINT)
    ahead = await _dates_ahead(session, user, today) if "dates" in on else None
    if ahead:
        parts.append(ahead)
    if "waiting" in on:
        # Чего человек ждёт сегодня и завтра. Отдельное напоминание придёт часом позже.
        awaited = waiting_view.morning_block(await waiting.list_open(session, user.id), today)
        if awaited:
            parts.append(awaited)
    connected = deps.google.configured and await deps.google.account(session, user.id)
    if connected and "mail" in on:
        parts.append(await mail_overview(deps, session, user, DIGEST_MAIL_LIMIT))
    noticed = await observations.for_morning(deps, session, user)
    if noticed:
        parts.append(noticed)
    return "\n\n".join(parts)


async def morning_reminders(session: AsyncSession, user: User) -> str | None:
    """То, о чём нельзя промолчать, даже если утреннее сообщение выключено: даты и сроки дел.

    Возвращает None, когда напоминать не о чем.
    """
    today = now_for(user).date()
    on = features.active_keys(user, utcnow())
    parts = []
    remind = await dates.to_remind(session, user.id, today) if "dates" in on else []
    if remind:
        parts.append("\n".join(fmt.date_line(entry) for entry in remind))
    todos = await _open_todos(session, user) if "todo" in on else []
    due = [t for t in todos if t.due_date and t.due_date <= today]
    if due:
        parts.append("✅ <b>Сроки дел</b>\n" + "\n".join(_todo_line(t, today) for t in due))
    return "\n\n".join(["🔔 <b>Напоминание</b>", *parts]) if parts else None


# --- вечер ---


async def evening_summary(session: AsyncSession, user: User) -> Screen:
    """Итоги дня: что сделано, что осталось, как с привычками."""
    tz = tz_of(user)
    today = now_for(user).date()
    parts = [f"🌙 <b>Итоги дня — {fmt.esc(fmt_date(today))}</b>"]
    on = features.active_keys(user, utcnow())

    # Вместе с делами, которые человек отметил и уже убрал из списка: они тоже сделаны сегодня.
    todos = (
        await lists.get_items(session, user.id, "todo", include_done=True, include_hidden=True)
        if "todo" in on
        else []
    )
    done_today = [
        t for t in todos if t.is_done and t.done_at and t.done_at.astimezone(tz).date() == today
    ]
    open_todos: list[TodoItem] = [t for t in todos if not t.is_done]  # type: ignore[misc]
    if done_today:
        lines = [f"• {fmt.esc(t.title)}" for t in done_today[:OVERVIEW_TODO_LIMIT]]
        parts.append(f"✅ <b>Сделано сегодня ({len(done_today)})</b>\n" + "\n".join(lines))
    remaining = _todos_block(open_todos, today)
    if remaining:
        parts.append(remaining.replace("✅ <b>Дела", "▫️ <b>Осталось", 1))

    states = await habits.states(session, user.id, today) if "habits" in on else []
    if states:
        done = sum(1 for s in states if s.done_today)
        lines = [fmt.esc(fmt.habit_label(s)) for s in states]
        parts.append(f"🔥 <b>Привычки: {done} из {len(states)}</b>\n" + "\n".join(lines))

    eaten = await food.today_line(session, user) if "calories" in on else None
    if eaten:
        parts.append(eaten)

    if len(parts) == 1:
        parts.append("Сегодня без дел и привычек. Хорошего вечера!")
    overdue = any(t.due_date is not None and t.due_date <= today for t in open_todos)
    keyboard = evening_keyboard(habits_left=any(not s.done_today for s in states), can_move=overdue)
    return "\n\n".join(parts), keyboard


async def tomorrow_plan(deps: Deps, session: AsyncSession, user: User) -> Screen:
    """Планы на завтра и кнопка, которая раскладывает дела по свободным окнам."""
    tomorrow = now_for(user).date() + dt.timedelta(days=1)
    text = await day_overview(deps, session, user, tomorrow, heading="📋 Планы на завтра")
    # Вечером ещё можно что-то поменять: поставить будильник, развести встречи.
    noticed = await observations.for_evening(deps, session, user)
    if noticed:
        text += f"\n\n{noticed}"
    can_plan = (
        features.is_on(user, "plan")
        and bool(await _open_todos(session, user))
        and deps.google.configured
        and await deps.google.account(session, user.id) is not None
        and len(user.calendars) == 2
    )
    return text, (tomorrow_keyboard() if can_plan else None)


async def move_overdue_to_tomorrow(session: AsyncSession, user: User) -> int:
    """Переносит на завтра срок у дел, которые нужно было сделать сегодня или раньше."""
    today = now_for(user).date()
    moved = 0
    for todo in await _open_todos(session, user):
        if todo.due_date is not None and todo.due_date <= today:
            todo.due_date = today + dt.timedelta(days=1)
            moved += 1
    await session.flush()
    return moved


# --- списки и справочные экраны ---


async def list_view(session: AsyncSession, user: User, kind: ListKind) -> Screen:
    items = await lists.get_items(session, user.id, kind, include_done=True)
    text = fmt.format_list(kind, items, now_for(user).date())
    return text, (list_keyboard(kind, items) if items else None)


async def alarms_view(session: AsyncSession, user: User) -> Screen:
    alarms = await reminders.list_alarms(session, user.id)
    tz, now = tz_of(user), now_for(user)
    return fmt.format_alarms(alarms, tz, now), alarms_keyboard(alarms, tz, now)


async def notes_view(session: AsyncSession, user: User) -> str:
    return fmt.format_notes(await notes.find(session, user.id, limit=30), tz_of(user))


async def habits_view(session: AsyncSession, user: User) -> Screen:
    states = await habits.states(session, user.id, now_for(user).date())
    return fmt.format_habits(states), habits_keyboard(states)


async def dates_view(session: AsyncSession, user: User) -> Screen:
    entries = await dates.upcoming(session, user.id, now_for(user).date())
    return fmt.format_dates(entries), dates_keyboard(entries)


async def facts_view(session: AsyncSession, user: User) -> Screen:
    known = await facts.list_all(session, user.id)
    return fmt.format_facts(known), facts_keyboard(known)


async def subscriptions_view(deps: Deps, session: AsyncSession, user: User) -> Screen:
    items = await web.list_subscriptions(session, user.id)
    text = fmt.format_subscriptions(items, deps.settings.web_subscription_limit)
    return text, subscriptions_keyboard(items)


async def contacts_view(deps: Deps, session: AsyncSession, user: User) -> Screen:
    items = await contacts.list_contacts(session, user.id)
    connected = await deps.google.account(session, user.id) is not None
    text = fmt.format_contacts(items, contacts.CONTACT_LIMIT, connected)
    return text, contacts_keyboard(items)


async def news_view(deps: Deps, session: AsyncSession, user: User) -> Screen:
    settings = deps.settings
    channels = await news.list_channels(session, user.id)
    if not channels:
        return (
            "📰 Каналы для новостей пока не выбраны.\n\n"
            "Напиши, например: «хочу видеть новости из @durov и @telegram» — подойдёт @имя "
            "канала или ссылка на него. Можно и командой: <code>/news @durov @telegram</code>.\n\n"
            "<i>Читать можно только публичные каналы: у закрытых, куда попадают по "
            "ссылке-приглашению, открытой ленты нет.</i>",
            None,
        )
    lines = ["📰 <b>Новости из каналов</b>", ""]
    lines += [f"• {fmt.esc(item.title)} — @{fmt.esc(item.username)}" for item in channels]
    used = await news.digests_last_day(session, user.id)
    left = max(0, settings.news_daily_limit - used)
    schedule = f"каждый день в {user.news_time}" if user.news_time else "только по запросу"
    lines += [
        "",
        f"🕗 Сводка: {schedule}",
        f"Сводок по запросу сегодня осталось: {left} из {settings.news_daily_limit}",
        "",
        "<i>Сводка — статья с новостями за время с прошлой сводки, но не больше суток. "
        "Одинаковые новости из разных каналов склеены в одну. Добавить канал — пришли его "
        f"@имя или ссылку; всего можно до {settings.news_channel_limit}. Расписание: "
        "«присылай новости каждый день в 20:00».</i>",
    ]
    return "\n".join(lines), news_keyboard(channels)


async def settings_view(
    deps: Deps, session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup]:
    tz, now = tz_of(user), now_for(user)
    account = await deps.google.account(session, user.id)
    morning_line = f"в {user.digest_time}" if user.digest_enabled else "выключено"
    evening_line = f"в {user.evening_time}" if user.evening_enabled else "выключены"
    lead_line = (
        f"за {user.reminder_lead_minutes} мин" if user.event_reminders_enabled else "выключены"
    )
    important_senders = len(await contacts.list_contacts(session, user.id)) or "не заданы"
    quiet_line = quiet_hours_text(user)
    conflicts = schedule_conflicts(user)
    conflict_line = (
        f"⚠️ В тихие часы попадает {' и '.join(conflicts)} — придёт всё равно. "
        "Перенеси время или тихие часы.\n"
        if conflicts
        else ""
    )
    if not deps.google.configured:
        google_line = "не настроен на сервере бота"
    elif account is None:
        google_line = "не подключён"
    else:
        google_line = fmt.esc(account.email or "подключён")
        if len(user.calendars) == 2:
            google_line += (
                f"\n   {CALENDAR_EMOJI['work']} рабочий: «{fmt.esc(user.work_calendar_name)}»"
                f"\n   {CALENDAR_EMOJI['family']} семейный: «{fmt.esc(user.family_calendar_name)}»"
            )
        else:
            google_line += "\n   календари не выбраны — нажми «Календари»"
    text = (
        "⚙️ <b>Настройки</b>\n\n"
        f"📍 Город: {fmt.esc(user.city or 'не задан')}\n"
        f"🌍 Часовой пояс: {fmt.esc(user.timezone)} ({tz_offset(tz, now)}), "
        f"сейчас {fmt_time(now)}\n"
        f"🌅 Утреннее сообщение: {morning_line}\n"
        f"🌙 Вечерние итоги: {evening_line}\n"
        f"📊 Итоги недели: {weekly.SCHEDULE_TEXT if user.weekly_enabled else 'выключены'}\n"
        f"🔔 Напоминания о событиях: {lead_line}\n"
        f"📬 Уведомления о важных письмах: "
        f"{'включены' if user.mail_alerts_enabled else 'выключены'}\n"
        f"✉️ Важные отправители: {important_senders} — /contacts\n"
        f"🤫 Тихие часы: {quiet_line} <i>(без уведомлений о письмах)</i>\n"
        f"{conflict_line}"
        f"🔗 Google: {google_line}"
    )
    return text, settings_keyboard(user, google_connected=account is not None)


# --- меню кнопок ---

MENU_HINT = (
    "<i>Нажми на кнопку ниже, чтобы добавить её в меню или убрать. Размер кнопок зависит от "
    "того, сколько их в ряду: одна — крупные, три — мелкие. Можно и словами: «оставь только "
    "Сегодня, Почту и Покупки», «сделай кнопки крупнее», «сделай кнопку „Курс доллара“».</i>"
)


def menu_view(user: User) -> Screen:
    """Экран настройки нижнего меню: что в нём сейчас и чем его можно дополнить."""
    layout = menu.layout_of(user)
    rows = menu.rows(user, utcnow())
    lines = ["⌨️ <b>Кнопки меню</b>", ""]
    if rows:
        lines.append(f"Сейчас в ряду: {layout.columns}")
        lines += [" · ".join(fmt.esc(label) for label in row) for row in rows]
    else:
        lines.append("Сейчас кнопок нет — выбери нужные ниже.")
    active = features.active_keys(user, utcnow())
    frozen = [
        menu.BY_KEY[key].title
        for key in layout.keys
        if menu.BY_KEY[key].feature is not None and menu.BY_KEY[key].feature not in active
    ]
    if frozen:
        hidden = ", ".join(fmt.esc(title) for title in frozen)
        lines += ["", f"❄️ Не показаны, пока их функции заморожены: {hidden} — /features"]
    if layout.phrases:
        own = ", ".join(f"«{fmt.esc(phrase)}»" for phrase in layout.phrases)
        lines += ["", f"Свои кнопки ({len(layout.phrases)} из {menu.MAX_PHRASES}): {own}"]
    lines += ["", MENU_HINT]
    return "\n".join(lines), menu_keyboard(user)
