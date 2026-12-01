"""«Жду ответа» в Telegram: напоминания с кнопками, экран со списком, строка утром."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import WaitCb
from app.db.models import User, Waiting
from app.deps import Deps
from app.services import history, waiting
from app.services.users import now_for
from app.services.waiting import Stage
from app.timeutils import fmt_day_relative

Screen = tuple[str, InlineKeyboardMarkup | None]

EMPTY = (
    "⏳ <b>Жду ответа</b>\n\nСейчас ты ни от кого ничего не ждёшь.\n\n"
    "Скажи, например: «жду от Ивана отчёт до пятницы» — напомню накануне и в день срока."
)
# Сколько ожиданий на экране получают свою кнопку «получил».
BUTTONS_ON_SCREEN = 8


def when(item: Waiting, today: dt.date) -> str:
    """Срок словами: «сегодня», «завтра к 15:00», «пт, 5 декабря»."""
    day = fmt_day_relative(item.due_date, today)
    return f"{day} к {item.due_time}" if item.due_time else day


def line(item: Waiting, today: dt.date) -> str:
    """Строка списка: срок и то, чего человек ждёт."""
    late = " — срок прошёл" if item.due_date < today else ""
    return f"• <b>{esc(when(item, today))}</b>{late}: {esc(item.text)}"


def reminder_text(item: Waiting, stage: Stage, today: dt.date) -> str:
    if stage == "after":
        day = fmt_day_relative(item.due_date, today)
        return f"⏳ <b>Срок был {esc(day)}</b>\n{esc(item.text)}\n\nУже получил?"
    return f"⏳ <b>Жду ответа — {esc(when(item, today))}</b>\n{esc(item.text)}"


def reminder_keyboard(item: Waiting, stage: Stage) -> InlineKeyboardMarkup:
    """Накануне можно только порадоваться, что уже получил; в срок и после — ещё и ждать дальше."""

    def button(label: str, action: str) -> InlineKeyboardButton:
        data = WaitCb(action=action, waiting_id=item.id).pack()
        return InlineKeyboardButton(text=label, callback_data=data)

    if stage == "before":
        return InlineKeyboardMarkup(inline_keyboard=[[button("✅ Уже получил", "got")]])
    row = [button("✅ Получил", "got"), button("⏳ Жду ещё", "more")]
    rows = [row, [button("Больше не жду", "drop")]] if stage == "after" else [row]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def remind(
    deps: Deps, session: AsyncSession, user: User, item: Waiting, stage: Stage
) -> None:
    """Присылает напоминание и запоминает его в разговоре: ответить можно и словами."""
    today = now_for(user).date()
    text = reminder_text(item, stage, today)
    await deps.bot.send_message(user.id, text, reply_markup=reminder_keyboard(item, stage))
    waiting.mark_sent(item, stage)
    await history.note_bot_message(
        session,
        user.id,
        f"Напоминание об ожидании (id {item.id}): {text} Если пользователь ответит, что "
        "получил, ждёт дальше или больше не ждёт, — отметь через update_waiting.",
    )


def morning_block(items: Sequence[Waiting], today: dt.date) -> str | None:
    """Раздел утреннего сообщения: чего человек ждёт сегодня и завтра и что уже просрочено."""
    close = waiting.near(items, today)
    if not close:
        return None
    return "⏳ <b>Жду ответа</b>\n" + "\n".join(line(item, today) for item in close)


async def waiting_view(session: AsyncSession, user: User) -> Screen:
    """Экран со списком: чего и от кого человек ждёт, с кнопками «получил»."""
    items = await waiting.list_open(session, user.id)
    if not items:
        return EMPTY, None
    today = now_for(user).date()
    text = "⏳ <b>Жду ответа</b>\n\n" + "\n".join(line(item, today) for item in items)
    text += "\n\n<i>Получил — нажми кнопку или скажи словами: «Иван прислал».</i>"
    rows = [
        [
            InlineKeyboardButton(
                text=f"✅ {item.who[:28]}",
                callback_data=WaitCb(action="got", waiting_id=item.id, screen=True).pack(),
            )
        ]
        for item in items[:BUTTONS_ON_SCREEN]
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)
