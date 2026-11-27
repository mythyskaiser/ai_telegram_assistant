"""Готовые экраны бота: собирают данные и возвращают текст сообщения.

Ими пользуются и команды (/today, /mail …), и планировщик (утренняя сводка). LLM здесь не
участвует, поэтому экраны открываются быстро и работают, даже если модель недоступна.
"""

from __future__ import annotations

import datetime as dt
import logging

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import formatting as fmt
from app.bot.keyboards import alarms_keyboard, list_keyboard, settings_keyboard
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.google.calendar import CALENDAR_EMOJI
from app.services import lists, notes, reminders
from app.services.lists import ListKind
from app.services.users import now_for, tz_of
from app.timeutils import day_bounds, fmt_date, fmt_time, tz_offset

log = logging.getLogger(__name__)

MAIL_LIMIT = 5
DIGEST_MAIL_LIMIT = 3
OVERVIEW_TODO_LIMIT = 7

CALENDAR_LEGEND = f"{CALENDAR_EMOJI['work']} рабочий · {CALENDAR_EMOJI['family']} семейный"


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


async def day_overview(
    deps: Deps, session: AsyncSession, user: User, day: dt.date, *, heading: str
) -> str:
    """Обзор дня: события обоих календарей, будильники, дела и покупки."""
    tz = tz_of(user)
    now = now_for(user)
    parts = [f"<b>{fmt.esc(heading)} — {fmt.esc(fmt_date(day))}</b>"]
    parts.append(await _events_block(deps, session, user, day, 1))

    alarms = [
        a
        for a in await reminders.list_alarms(session, user.id)
        if a.fire_at.astimezone(tz).date() == day
    ]
    if alarms:
        lines = [f"• {fmt_time(a.fire_at.astimezone(tz))} — {fmt.esc(a.text)}" for a in alarms]
        parts.append("⏰ <b>Будильники</b>\n" + "\n".join(lines))

    todos = await lists.get_items(session, user.id, "todo")
    if todos:
        lines = []
        for item in todos[:OVERVIEW_TODO_LIMIT]:
            line = f"▫️ {fmt.esc(fmt.item_label(item))}"
            if item.due_date is not None and item.due_date < now.date():  # type: ignore[union-attr]
                line += " ⚠️"
            lines.append(line)
        if len(todos) > OVERVIEW_TODO_LIMIT:
            lines.append(f"…и ещё {len(todos) - OVERVIEW_TODO_LIMIT} — /todo")
        parts.append(f"✅ <b>Дела ({len(todos)})</b>\n" + "\n".join(lines))

    shopping = await lists.get_items(session, user.id, "shopping")
    if shopping:
        parts.append(f"🛒 В списке покупок: {len(shopping)} — /shop")
    return "\n\n".join(parts)


async def week_overview(deps: Deps, session: AsyncSession, user: User) -> str:
    today = now_for(user).date()
    last = today + dt.timedelta(days=6)
    header = f"<b>🗓 Неделя: {today.strftime('%d.%m')}–{last.strftime('%d.%m')}</b>"
    body = await _events_block(deps, session, user, today, 7)
    return f"{header}\n\n{body}\n\n<i>{CALENDAR_LEGEND}</i>"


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


async def digest(deps: Deps, session: AsyncSession, user: User) -> str:
    """Утренняя сводка: день целиком и почта."""
    name = f", {user.first_name}" if user.first_name else ""
    today = now_for(user).date()
    parts = [
        f"🌅 Доброе утро{fmt.esc(name)}!",
        await day_overview(deps, session, user, today, heading="Сегодня"),
    ]
    if deps.google.configured and await deps.google.account(session, user.id):
        parts.append(await mail_overview(deps, session, user, DIGEST_MAIL_LIMIT))
    return "\n\n".join(parts)


async def list_view(
    session: AsyncSession, user: User, kind: ListKind
) -> tuple[str, InlineKeyboardMarkup | None]:
    items = await lists.get_items(session, user.id, kind, include_done=True)
    text = fmt.format_list(kind, items, now_for(user).date())
    return text, (list_keyboard(kind, items) if items else None)


async def alarms_view(session: AsyncSession, user: User) -> tuple[str, InlineKeyboardMarkup | None]:
    alarms = await reminders.list_alarms(session, user.id)
    tz, now = tz_of(user), now_for(user)
    return fmt.format_alarms(alarms, tz, now), alarms_keyboard(alarms, tz, now)


async def notes_view(session: AsyncSession, user: User) -> str:
    return fmt.format_notes(await notes.find(session, user.id, limit=30), tz_of(user))


async def settings_view(
    deps: Deps, session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup]:
    tz, now = tz_of(user), now_for(user)
    account = await deps.google.account(session, user.id)
    digest_line = f"в {user.digest_time}" if user.digest_enabled else "выключена"
    lead_line = (
        f"за {user.reminder_lead_minutes} мин" if user.event_reminders_enabled else "выключены"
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
        f"🌍 Часовой пояс: {fmt.esc(user.timezone)} ({tz_offset(tz, now)}), "
        f"сейчас {fmt_time(now)}\n"
        f"🌅 Утренняя сводка: {digest_line}\n"
        f"🔔 Напоминания о событиях: {lead_line}\n"
        f"🔗 Google: {google_line}"
    )
    return text, settings_keyboard(user, google_connected=account is not None)
