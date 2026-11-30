"""Настойчивые напоминания в боте: тексты, отправка и закрытие."""

from __future__ import annotations

import contextlib
import datetime as dt

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import formatting as fmt
from app.bot.keyboards import nag_keyboard
from app.db.models import Reminder, User
from app.deps import Deps
from app.services import history, nagging
from app.services.nagging import Outcome, Stage
from app.services.users import in_quiet_hours, tz_of
from app.timeutils import fmt_datetime_relative, fmt_time, utcnow


def span(minutes: int) -> str:
    """Промежуток словами для фразы «через …»: «2 часа», «30 минут», «1 ч 30 мин»."""
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} ч {rest} мин"
    if hours:
        return f"{hours} {fmt.plural(hours, 'час', 'часа', 'часов')}"
    return f"{rest} {fmt.plural(rest, 'минуту', 'минуты', 'минут')}"


def text_for(reminder: Reminder, stage: Stage, user: User, now: dt.datetime) -> str:
    """Текст сообщения для очередного шага напоминания."""
    assert reminder.due_at is not None
    due = reminder.due_at.astimezone(tz_of(user))
    title = fmt.esc(reminder.text)
    if stage == "pre":
        left = max(1, round((reminder.due_at - now).total_seconds() / 60))
        return f"🔔 <b>Через {span(left)}</b>: {title} <i>(в {fmt_time(due)})</i>"
    if stage == "due":
        return f"⏰ <b>Пора: {title}</b>"
    if stage == "ask":
        return f"🔁 <b>Напоминаю: {title}</b>\nСрок был в {fmt_time(due)}. Уже сделано?"
    return f"⌛ Не дождался отметки: <b>{title}</b>. Отмечаю как пропущенное."


def _next_line(following: dt.datetime | None, user: User, now: dt.datetime) -> str:
    if following is None:
        return ""
    local = following.astimezone(tz_of(user))
    return f"\nСледующее — {fmt_datetime_relative(local, now.astimezone(tz_of(user)))}."


async def forget_previous(bot: Bot | None, user: User, reminder: Reminder) -> None:
    """Убирает прошлое сообщение этого напоминания: в чате остаётся одно, а не лента."""
    message_id = (reminder.meta or {}).get("message_id")
    if message_id and bot is not None:
        with contextlib.suppress(TelegramBadRequest):
            await bot.delete_message(user.id, message_id)


async def step(
    deps: Deps, session: AsyncSession, user: User, reminder: Reminder, now: dt.datetime
) -> bool:
    """Делает очередной шаг напоминания. Возвращает True, если сообщение отправлено."""
    assert reminder.due_at is not None
    plan = nagging.plan_of(reminder, user)
    current = nagging.current_step(reminder.due_at, plan, now)
    if current is None:
        # Ещё рано: время следующего сообщения стояло неверно — исправляем и ждём.
        reminder.fire_at = nagging.first_moment(reminder.due_at, plan, now)
        return False
    _, stage = current
    if stage == "pre" and in_quiet_hours(user):
        # Предупреждение заранее не стоит того, чтобы будить; сам срок придёт вовремя.
        following = nagging.next_step(reminder.due_at, plan, now)
        assert following is not None
        reminder.fire_at = following[0]
        return False
    await forget_previous(deps.bot, user, reminder)
    text = text_for(reminder, stage, user, now)
    if stage == "missed":
        title = reminder.text
        following_due = nagging.close(session, reminder, user, tz_of(user), now, "missed")
        await deps.bot.send_message(user.id, text + _next_line(following_due, user, now))
        await history.note_bot_message(
            session,
            user.id,
            f"Настойчивое напоминание «{title}» осталось без отметки и записано как пропущенное.",
        )
        return True
    keyboard = None if stage == "pre" else nag_keyboard(reminder.id, asking=stage == "ask")
    sent = await deps.bot.send_message(user.id, text, reply_markup=keyboard)
    if stage == "due":
        await history.note_bot_message(
            session,
            user.id,
            f"Сработало настойчивое напоминание «{reminder.text}» (id {reminder.id}): бот "
            "переспрашивает, пока пользователь не отметит, что сделал.",
        )
    following = nagging.next_step(reminder.due_at, plan, now)
    assert following is not None  # последним всегда идёт шаг «пропущено»
    reminder.fire_at = following[0]
    # Номер сообщения нужен, чтобы убрать его перед следующим; время — чтобы понять, что
    # короткий ответ человека («сделал») относится именно к этому напоминанию.
    reminder.meta = {
        **(reminder.meta or {}),
        "message_id": sent.message_id,
        "asked_at": utcnow().isoformat(),
    }
    return True


async def finish(
    session: AsyncSession, user: User, reminder: Reminder, outcome: Outcome, now: dt.datetime
) -> str:
    """Закрывает напоминание по решению человека и возвращает текст для него."""
    title = fmt.esc(reminder.text)
    raw_title = reminder.text
    following = nagging.close(session, reminder, user, tz_of(user), now, outcome)
    done = outcome == "done"
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь отметил настойчивое напоминание «{raw_title}»: "
                f"{'сделано' if done else 'пропущено'}.)",
            }
        ],
    )
    head = f"✅ Сделано: {title}." if done else f"👌 Пропускаю: {title}."
    return head + _next_line(following, user, now)
