"""Нажатия на кнопки следующего шага под ответами ассистента."""

from __future__ import annotations

import contextlib
import datetime as dt

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import food, nag
from app.bot.formatting import esc
from app.bot.handlers.chat import process_text
from app.bot.keyboards import NextCb
from app.bot.nextsteps import ACTION_KIND, FOOD_ACTION, PHRASES, REMIND_BEFORE
from app.bot.screens import SCREEN_NAMES, send_screen
from app.bot.sending import send_html
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.services import actions, activity, history, nagging, nutrition, reminders
from app.services.users import now_for, tz_of
from app.timeutils import fmt_datetime_relative, utcnow

router = Router(name="nextsteps")

OUTDATED = "Кнопка устарела. Попроси меня об этом словами."
# Кнопки, привязанные к одному действию: в статистике они считаются по виду, без ссылки.
ONE_TIME = ("remind", "undo", "food_undo", "food_fix", "nag")
# По этому началу видно, что бот ждёт правку записи дневника калорий.
FIX_PROMPT = "✏️ Напиши, что исправить"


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
    key = action if action in ONE_TIME else f"{action}:{ref}"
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
    elif action == "nag":
        await _make_persistent(query, ref, session, user)
    elif action == "food_undo":
        await _food_undo(query, ref, deps, session, user)
    elif action == "food_fix":
        await _food_fix(query, ref, session, user)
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


def _entries_text(entries: list[dict[str, object]]) -> str:
    return "; ".join(f"{e['title']} — {e['kcal']} ккал (id {e['id']})" for e in entries)


async def _food_undo(
    query: CallbackQuery, ref: str, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Убирает из дневника калорий то, что ассистент только что записал."""
    action = await actions.pop(session, ref, user.id, FOOD_ACTION)
    if action is None:
        await _drop_pressed(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    entries: list[dict[str, object]] = action.payload["entries"]
    removed = await nutrition.remove_entries(session, user.id, [int(e["id"]) for e in entries])  # type: ignore[call-overload]
    await query.answer("Убрал")
    if isinstance(query.message, Message):
        with contextlib.suppress(TelegramBadRequest):
            await query.message.edit_reply_markup(reply_markup=None)
    if not removed:
        return
    day = removed[0].day
    total = await nutrition.day_total(session, user.id, day)
    names = ", ".join(esc(entry.title) for entry in removed)
    await send_html(
        deps.bot,
        user.id,
        f"🗑 Убрал из дневника: {names}.\nЗа день: {food.total_line(total, user.calorie_goal)}",
    )
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь нажал кнопку «Убрать»: из дневника калорий удалено: "
                f"{_entries_text(entries)}. За день теперь {total} ккал.)",
            }
        ],
    )


async def _food_fix(query: CallbackQuery, ref: str, session: AsyncSession, user: User) -> None:
    """Просит написать, что исправить в только что сделанной записи дневника."""
    action = await actions.get(session, ref, user.id, FOOD_ACTION)
    if action is None or not isinstance(query.message, Message):
        await _drop_pressed(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    entries: list[dict[str, object]] = action.payload["entries"]
    titles = ", ".join(f"«{esc(str(e['title']))}»" for e in entries)
    await query.answer()
    await query.message.answer(
        f"{FIX_PROMPT} в записи {titles}: например, «там было 200 г» или «это 450 ккал».",
        reply_markup=ForceReply(selective=True),
    )
    # Правку разберёт ассистент: ему нужно знать, о какой записи пойдёт речь.
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь нажал кнопку «Исправить» под записью дневника "
                f"калорий: {_entries_text(entries)}. Следующим сообщением он напишет, что "
                "исправить, — внеси правку через edit_food_entry.)",
            }
        ],
    )


async def _make_persistent(
    query: CallbackQuery, ref: str, session: AsyncSession, user: User
) -> None:
    """Делает только что поставленное напоминание настойчивым."""
    reminder = await reminders.get_owned(session, user.id, int(ref)) if ref.isdigit() else None
    now = utcnow()
    if (
        reminder is None
        or reminder.kind != "alarm"
        or reminder.status != "pending"
        or reminder.persistent
        or reminder.fire_at <= now
    ):
        await _drop_pressed(query)
        await query.answer(OUTDATED, show_alert=True)
        return
    plan = nagging.make_persistent(reminder, user, now)
    await _drop_pressed(query)
    await query.answer("Теперь не отстану, пока не отметишь")
    tz = tz_of(user)
    due = fmt_datetime_relative(reminders.when(reminder).astimezone(tz), now_for(user))
    warnings = ", ".join(f"за {nag.span(m)}" for m in plan.pre)
    lines = [f"🔁 Напоминание «{esc(reminder.text)}» ({due}) теперь настойчивое."]
    if warnings and reminder.fire_at < reminders.when(reminder):
        lines.append(f"Предупрежу заранее: {warnings} — если это время ещё не прошло.")
    lines.append(
        f"После срока буду переспрашивать каждые {nag.span(plan.every)}, пока не отметишь "
        "«сделано»."
    )
    if isinstance(query.message, Message):
        await query.message.answer("\n".join(lines))
    await history.append(
        session,
        user.id,
        [
            {
                "role": "assistant",
                "content": f"(Пользователь нажал кнопку «Сделать настойчивым»: напоминание "
                f"«{reminder.text}» (id {reminder.id}) теперь настойчивое.)",
            }
        ],
    )
