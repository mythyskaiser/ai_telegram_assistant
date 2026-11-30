"""Ответы на настойчивые напоминания: кнопками и коротким словом."""

from __future__ import annotations

import datetime as dt
import re

from aiogram import Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import nag
from app.bot.keyboards import NagCb
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.services import history, nagging, reminders
from app.services.users import tz_of
from app.timeutils import fmt_time, utcnow

router = Router(name="nag")

CLOSED = "Это напоминание уже закрыто."
MAX_REPLY_WORDS = 4
_WORD_RE = re.compile(r"[a-zа-я]+")
# Слова, которыми отвечают на «уже сделано?». Разбор намеренно строгий: всё, что длиннее и
# сложнее, уходит ассистенту — он отметит напоминание через cancel_alarm.
_DONE_FIRST = {
    "сделал", "сделала", "сделано", "готово", "выполнил", "выполнила", "выпил", "выпила",
    "принял", "приняла", "сдал", "сдала", "отправил", "отправила", "позвонил", "позвонила",
    "оплатил", "оплатила", "да", "ага", "угу",
}  # fmt: skip
_DONE_WORDS = _DONE_FIRST | {"уже", "все", "я", "давно"}
_LATER_FIRST = {"нет", "неа", "не", "еще", "позже", "потом", "пока"}
_LATER_WORDS = _LATER_FIRST | {"сделал", "сделала", "успел", "успела", "чуть"}


def parse_reply(text: str) -> bool | None:
    """True — «сделал», False — «ещё нет», None — это не ответ на напоминание."""
    words = _WORD_RE.findall(text.lower().replace("ё", "е"))
    if not words or len(words) > MAX_REPLY_WORDS:
        return None
    # «Уже выпил», «я сдал»: слово-отметка может стоять не первым, но лишних слов быть не должно.
    if any(word in _DONE_FIRST for word in words) and all(word in _DONE_WORDS for word in words):
        return True
    if words[0] in _LATER_FIRST and all(word in _LATER_WORDS for word in words):
        return False
    return None


async def answer_by_words(message: Message, text: str, session: AsyncSession, user: User) -> bool:
    """Отмечает настойчивое напоминание, если человек ответил на него коротким словом.

    Возвращает True, если ответ обработан здесь и модели он не нужен. Срабатывает, только
    когда напоминание — последнее, что было в чате, и оно одно: иначе «да» могло бы
    относиться к чему-то другому.
    """
    decision = parse_reply(text)
    if decision is None:
        return False
    now = utcnow()
    waiting = await nagging.waiting(session, user.id, now)
    if len(waiting) != 1:
        return False
    reminder = waiting[0]
    asked_raw = (reminder.meta or {}).get("asked_at")
    if not asked_raw:
        return False
    last = await history.last_message_at(session, user.id)
    if last is not None and last > dt.datetime.fromisoformat(asked_raw):
        return False  # после напоминания в чате уже говорили о другом
    if decision:
        await nag.forget_previous(message.bot, user, reminder)
        await message.answer(await nag.finish(session, user, reminder, "done", now))
        return True
    moment = nagging.postpone(reminder, nagging.plan_of(reminder, user), now)
    until = fmt_time(moment.astimezone(tz_of(user)))
    await message.answer(f"⏳ Хорошо, напомню в {until}.")
    # Ответ записан: следующее «да» в разговоре к этому напоминанию уже не относится.
    await history.append(
        session,
        user.id,
        [
            {"role": "user", "content": text},
            {
                "role": "assistant",
                "content": f"(Напоминание «{reminder.text}» ещё не выполнено; бот переспросит "
                f"в {until}.)",
            },
        ],
    )
    return True


@router.callback_query(NagCb.filter())
async def on_nag_button(
    query: CallbackQuery, callback_data: NagCb, session: AsyncSession, user: User
) -> None:
    reminder = await reminders.get_owned(session, user.id, callback_data.reminder_id)
    now = utcnow()
    if reminder is None or not nagging.is_waiting(reminder, now):
        await drop_keyboard(query)
        await query.answer(CLOSED, show_alert=True)
        return
    action = callback_data.action
    if action == "later":
        moment = nagging.postpone(reminder, nagging.plan_of(reminder, user), now)
        await query.answer(f"Напомню в {fmt_time(moment.astimezone(tz_of(user)))}")
        return
    outcome = "done" if action == "done" else "skipped"
    await edit_or_ignore(query, await nag.finish(session, user, reminder, outcome, now))
    await query.answer()
