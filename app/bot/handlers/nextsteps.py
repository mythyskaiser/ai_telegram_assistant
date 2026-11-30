"""Нажатия на кнопки следующего шага под ответами ассистента."""

from __future__ import annotations

import contextlib
import datetime as dt

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.handlers.chat import process_text
from app.bot.keyboards import NextCb
from app.bot.nextsteps import ACTION_KIND, PHRASES, REMIND_BEFORE
from app.bot.screens import SCREEN_NAMES, send_screen
from app.bot.sending import send_html
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.services import actions, activity, history, reminders
from app.services.users import now_for, tz_of
from app.timeutils import fmt_datetime_relative

router = Router(name="nextsteps")

OUTDATED = "Кнопка устарела. Попроси меня об этом словами."


async def _drop_pressed(query: CallbackQuery) -> None:
    """Убирает нажатую кнопку, остальные оставляет: один шаг не делают дважды."""
    message = query.message
    if not isinstance(message, Message) or message.reply_markup is None:
        return
    rows = [
        [button for button in row if button.callback_data != query.data]
        for row in message.reply_markup.inline_keyboard
    ]
    rows = [row for row in rows if row]
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    with contextlib.suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=markup)


@router.callback_query(NextCb.filter())
async def on_next_step(
    query: CallbackQuery, callback_data: NextCb, deps: Deps, session: AsyncSession, user: User
) -> None:
    action, ref = callback_data.action, callback_data.ref
    key = action if action in ("remind", "undo") else f"{action}:{ref}"
    await activity.record(session, user.id, deps.stats_day(), "hint_click", key[:64])

    if action == "screen" and ref in SCREEN_NAMES:
        await query.answer()
        await send_screen(deps, session, user, ref)
    elif action == "say" and ref in PHRASES and isinstance(query.message, Message):
        await query.answer()
        await _drop_pressed(query)
        # Фраза уходит ассистенту от имени человека — показываем её, чтобы ответ был понятен.
        await query.message.answer(f"▶️ <i>{esc(PHRASES[ref])}</i>")
        await process_text(query.message, PHRASES[ref], deps, session, user)
    elif action == "remind":
        await _remind(query, ref, session, user)
    elif action == "undo":
        await _undo(query, ref, deps, session, user)
    else:
        await query.answer(OUTDATED, show_alert=True)


async def _remind(query: CallbackQuery, ref: str, session: AsyncSession, user: User) -> None:
    """Ставит напоминание за час до события, которое ассистент только что записал."""
    action = await actions.get(session, ref, user.id, ACTION_KIND)
    start = dt.datetime.fromisoformat(action.payload["start"]) if action else None
    now = now_for(user)
    if action is None or start is None or start - REMIND_BEFORE <= now:
        await _drop_pressed(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    title: str = action.payload["title"]
    fire_at = start - REMIND_BEFORE
    when = fmt_datetime_relative(fire_at.astimezone(tz_of(user)), now)
    if action.payload.get("reminded"):
        # Двойное нажатие: кнопка ещё не успела пропасть. Второе напоминание не нужно.
        await _drop_pressed(query)
        await query.answer(f"Уже напомню {when}")
        return
    await reminders.create_alarm(session, user.id, fire_at=fire_at, text=f"Через час: {title}")
    # Отметка хранится в самом действии: кнопка «Отменить» под тем же ответом ещё нужна.
    action.payload = {**action.payload, "reminded": True}
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь нажал кнопку «Напомнить за час»: напоминание о "
                f"событии «{title}» поставлено на {when}.)",
            }
        ],
    )
    await _drop_pressed(query)
    await query.answer(f"Напомню {when}")


async def _undo(
    query: CallbackQuery, ref: str, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Отменяет событие, которое ассистент только что записал."""
    action = await actions.pop(session, ref, user.id, ACTION_KIND)
    if action is None:
        await _drop_pressed(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    title: str = action.payload["title"]
    try:
        service = await deps.google.calendar(session, user)
        await service.delete_event(action.payload["calendar"], action.payload["id"])
    except AssistantError as exc:
        await query.answer(f"Не получилось отменить: {exc}"[:190], show_alert=True)
        return
    await query.answer("Отменил")
    if isinstance(query.message, Message):
        with contextlib.suppress(TelegramBadRequest):
            await query.message.edit_reply_markup(reply_markup=None)
    await send_html(deps.bot, user.id, f"↩️ Отменил: {esc(title)}. В календаре его больше нет.")
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь нажал кнопку «Отменить»: только что созданное "
                f"событие «{title}» удалено из календаря.)",
            }
        ],
    )
