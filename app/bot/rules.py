"""Правила «когда X — сделай Y» в Telegram: проверка условий, выполнение и экран со списком."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import RuleCb
from app.db.models import Rule, TodoItem, User
from app.deps import Deps
from app.errors import AssistantError
from app.services import history, lists, notes, reminders, rules
from app.services.lists import NewItem
from app.services.users import in_quiet_hours, now_for
from app.timeutils import UTC, fmt_datetime_relative, parse_hhmm, utcnow

Screen = tuple[str, InlineKeyboardMarkup | None]

EMPTY = (
    "⚡ <b>Правила</b>\n\nПравил пока нет.\n\n"
    "Скажи, например: «когда придёт письмо, что заказ готов, добавь „забрать заказ“ в дела и "
    "напомни после последней рабочей встречи» — сделаю сам, когда это случится, и сообщу."
)
BUTTON_TITLE = 28
# Сколько последних писем просматривается за одну проверку.
MAIL_BATCH = 15
REPEAT_LABELS = {rules.ONCE: "один раз", rules.ALWAYS: "каждый раз"}


def _button(label: str, action: str, rule_id: int) -> InlineKeyboardButton:
    data = RuleCb(action=action, rule_id=rule_id).pack()
    return InlineKeyboardButton(text=label, callback_data=data)


def line(rule: Rule) -> str:
    often = f" — <i>{REPEAT_LABELS[rules.ALWAYS]}</i>" if rule.repeat == rules.ALWAYS else ""
    return f"• {esc(rule.summary)}{often}"


async def rules_view(session: AsyncSession, user: User) -> Screen:
    """Экран со списком действующих правил и кнопками удаления."""
    items = await rules.list_active(session, user.id)
    if not items:
        return EMPTY, None
    text = "⚡ <b>Правила</b>\n\n" + "\n".join(line(rule) for rule in items)
    text += "\n\n<i>Когда правило сработает, я напишу, что сделал.</i>"
    rows = [[_button(f"🗑 {rule.summary[:BUTTON_TITLE]}", "screen_del", rule.id)] for rule in items]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _remind_time(
    deps: Deps, session: AsyncSession, user: User, action: dict[str, Any], now: dt.datetime
) -> tuple[dt.datetime | None, str]:
    """Когда напомнить. None — прямо сейчас; второе значение — пояснение для человека."""
    when = action.get("when") or "now"
    if when == "at_time" and action.get("time"):
        clock = parse_hhmm(str(action["time"]))
        target = now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        return (target if target > now else target + dt.timedelta(days=1)), ""
    if when == "after_delay" and action.get("delay_minutes"):
        return now + dt.timedelta(minutes=int(action["delay_minutes"])), ""
    if when in ("after_work_events", "after_all_events"):
        only_work = when == "after_work_events"
        if only_work and "work" not in user.calendars:
            return None, "рабочий календарь не подключён — напоминаю сразу"
        midnight = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            service = await deps.google.calendar(session, user, require_both=False)
            events = await service.get_events(now, midnight, ["work"] if only_work else None)
        except AssistantError:
            return None, "календарь недоступен — напоминаю сразу"
        ends = [event.end for event in events if not event.all_day and event.end > now]
        if not ends:
            return None, "встреч сегодня больше нет — напоминаю сразу"
        return max(ends), "после последней встречи"
    return None, ""


async def _run(
    deps: Deps, session: AsyncSession, user: User, action: dict[str, Any], now: dt.datetime
) -> str:
    """Выполняет одно действие правила и возвращает строку отчёта."""
    kind = action.get("kind")
    text = " ".join(str(action.get("text") or "").split())
    if kind == "add_todo":
        await lists.add_items(session, user.id, "todo", [NewItem(title=text)])
        return f"• Добавил в дела: «{esc(text)}»"
    if kind == "add_shopping":
        await lists.add_items(session, user.id, "shopping", [NewItem(title=text)])
        return f"• Добавил в покупки: «{esc(text)}»"
    if kind == "save_note":
        await notes.add(session, user.id, text)
        return f"• Сохранил заметку: «{esc(text)}»"
    fire_at, note = await _remind_time(deps, session, user, action, now)
    comment = f" <i>({esc(note)})</i>" if note else ""
    if fire_at is None:
        return f"🔔 {esc(text)}{comment}"
    await reminders.create_alarm(session, user.id, fire_at=fire_at, text=text)
    return f"• Напомню {esc(fmt_datetime_relative(fire_at, now))}: «{esc(text)}»{comment}"


async def execute(deps: Deps, session: AsyncSession, user: User, rule: Rule, reason: str) -> None:
    """Правило сработало: выполняет действия и сообщает человеку, что сделано и почему."""
    now = now_for(user)
    done = [await _run(deps, session, user, action, now) for action in rule.actions or []]
    rules.fired(rule, utcnow())
    stays = rule.status == rules.ACTIVE
    tail = "Правило остаётся: сработает и в следующий раз." if stays else "Правило выполнено."
    text = (
        f"⚡ <b>Сработало правило</b>\n<i>{esc(rule.summary)}</i>\n\n{esc(reason)}\n"
        + "\n".join(done)
        + f"\n\n<i>{tail}</i>"
    )
    keyboard = None
    if stays:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[_button("🗑 Удалить правило", "del", rule.id)]]
        )
    # Ночью действие выполняется сразу, а сообщение приходит без звука.
    await deps.bot.send_message(
        user.id, text, reply_markup=keyboard, disable_notification=in_quiet_hours(user)
    )
    await history.note_bot_message(session, user.id, text)


async def cancel_with_note(
    deps: Deps, session: AsyncSession, user: User, rule: Rule, why: str
) -> None:
    """Правило больше не может сработать: отменяет его и объясняет человеку почему."""
    rules.cancel(rule)
    text = f"⚡ <b>Правило отменено</b>\n<i>{esc(rule.summary)}</i>\n\n{esc(why)}"
    await deps.bot.send_message(user.id, text, disable_notification=in_quiet_hours(user))
    await history.note_bot_message(session, user.id, text)


async def sync_event(
    deps: Deps, session: AsyncSession, user: User, rule: Rule, now: dt.datetime
) -> bool:
    """Сверяет правило с календарём: событие перенесли — правило идёт за ним, удалили —
    отменяется. Возвращает False, если правила больше нет."""
    try:
        if (rule.calendar or "") not in user.calendars:
            raise AssistantError("календарь события больше не подключён")
        service = await deps.google.calendar(session, user, require_both=False)
        event = await service.get_event(rule.calendar or "", rule.event_id or "")
    except AssistantError:
        if rule.event_end is not None and now - rule.event_end > rules.EVENT_GRACE:
            why = "Не получилось проверить событие: календарь недоступен больше суток."
            await cancel_with_note(deps, session, user, rule, why)
            return False
        raise
    if event is None:
        why = f"Событие «{rule.event_title}» удалено из календаря."
        await cancel_with_note(deps, session, user, rule, why)
        return False
    rule.event_end = event.end.astimezone(UTC)
    rule.event_title = event.title[:255]
    return True


async def check(deps: Deps, session: AsyncSession, user: User, rule: Rule) -> bool:
    """Проверяет условие правила о деле, событии или дне. True — правило сработало или снято."""
    now = utcnow()
    if rule.trigger == rules.TODO:
        item = await session.get(TodoItem, rule.todo_id) if rule.todo_id else None
        if item is None or item.user_id != user.id:
            why = "Дело, за которым следило правило, удалено из списка."
            await cancel_with_note(deps, session, user, rule, why)
            return True
        if not item.is_done:
            return False
        await execute(deps, session, user, rule, f"Дело «{item.title}» отмечено сделанным.")
        return True
    if rule.trigger == rules.DATE:
        if rule.fire_at is None or now < rule.fire_at:
            return False
        await execute(deps, session, user, rule, "Наступил названный срок.")
        return True
    if rule.trigger == rules.EVENT:
        if rule.event_end is None or now < rule.event_end:
            return False
        # Время вышло — сверяемся с календарём: событие могли перенести или удалить.
        if not await sync_event(deps, session, user, rule, now):
            return True
        if rule.event_end is not None and now < rule.event_end:
            return False
        await execute(deps, session, user, rule, f"Событие «{rule.event_title}» закончилось.")
        return True
    return False


async def check_mail(
    deps: Deps, session: AsyncSession, user: User, mail_rules: Sequence[Rule]
) -> int:
    """Сверяет новые письма с правилами о почте. Возвращает число срабатываний."""
    if deps.matcher is None or not mail_rules:
        return 0
    now = utcnow()
    gmail = await deps.google.gmail(session, user)
    emails = await gmail.recent(limit=MAIL_BATCH)
    oldest = min(rule.mail_cursor or now for rule in mail_rules)
    fresh = [mail for mail in emails if mail.date > oldest]
    if not fresh:
        return 0
    # Модель получает отправителя, тему и начало письма — то же, что бот читает из Gmail.
    matches = await deps.matcher.match(
        [rule.condition or rule.summary for rule in mail_rules], fresh
    )
    newest = max(mail.date for mail in fresh)
    count = 0
    for index, rule in enumerate(mail_rules):
        cursor = rule.mail_cursor or now
        found = [fresh[i] for i in matches.get(index, []) if fresh[i].date > cursor]
        rule.mail_cursor = max(cursor, newest)
        for mail in sorted(found, key=lambda m: m.date)[: rules.MAX_FIRINGS_PER_CHECK]:
            if rule.status != rules.ACTIVE:
                break
            reason = f"Пришло письмо «{mail.subject}» от {mail.sender}."
            await execute(deps, session, user, rule, reason)
            count += 1
    return count
