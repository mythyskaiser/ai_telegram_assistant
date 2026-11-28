"""Привычки, важные даты, память о пользователе и вечерние итоги: команды и кнопки."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import views
from app.bot.formatting import esc, habit_label
from app.bot.handlers.chat import process_text
from app.bot.keyboards import (
    BTN_HABITS,
    ContactCb,
    DateCb,
    EveningCb,
    FactCb,
    HabitCb,
    SubscriptionCb,
)
from app.bot.screens import send_evening_messages
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import User
from app.deps import Deps
from app.services import contacts, dates, facts, habits, web
from app.services.users import now_for

router = Router(name="life")

PLAN_TOMORROW_REQUEST = "Разложи мои дела на завтра по свободным окнам в календаре."


# --- привычки ---


@router.message(Command("habits"))
@router.message(F.text == BTN_HABITS)
async def cmd_habits(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.habits_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(HabitCb.filter(F.action == "toggle"))
async def on_habit_toggle(
    query: CallbackQuery, callback_data: HabitCb, session: AsyncSession, user: User
) -> None:
    result = await habits.toggle(session, user.id, callback_data.habit_id, now_for(user).date())
    text, keyboard = await views.habits_view(session, user)
    await edit_or_ignore(query, text, keyboard)
    if result is None:
        await query.answer("Этой привычки уже нет")
    else:
        habit, done = result
        await query.answer(("✅ " if done else "↩️ ") + habit.title[:150])


@router.callback_query(HabitCb.filter(F.action == "done"))
async def on_habit_done(
    query: CallbackQuery, callback_data: HabitCb, session: AsyncSession, user: User
) -> None:
    """Кнопка «Сделано» под напоминанием о привычке."""
    habit = await habits.get_owned(session, user.id, callback_data.habit_id)
    if habit is None:
        await drop_keyboard(query)
        await query.answer("Этой привычки уже нет", show_alert=True)
        return
    today = now_for(user).date()
    await habits.set_done(session, habit, today)
    state = next(s for s in await habits.states(session, user.id, today) if s.habit.id == habit.id)
    await edit_or_ignore(query, esc(habit_label(state)))
    await query.answer("Отмечено 👍")


# --- важные даты ---


@router.message(Command("dates"))
async def cmd_dates(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.dates_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(DateCb.filter())
async def on_date_delete(
    query: CallbackQuery, callback_data: DateCb, session: AsyncSession, user: User
) -> None:
    removed = await dates.remove(session, user.id, callback_data.date_id)
    text, keyboard = await views.dates_view(session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer(f"Удалено: {removed.title[:150]}" if removed else "Этой даты уже нет")


# --- память о пользователе ---


@router.message(Command("me"))
async def cmd_me(message: Message, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.facts_view(session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(FactCb.filter())
async def on_fact_forget(
    query: CallbackQuery, callback_data: FactCb, session: AsyncSession, user: User
) -> None:
    removed = await facts.remove(session, user.id, callback_data.fact_id)
    if callback_data.in_list:
        text, keyboard = await views.facts_view(session, user)
        await edit_or_ignore(query, text, keyboard)
    elif removed is not None:
        await edit_or_ignore(query, f"🧠 Забыл: <s>{esc(removed.text)}</s>")
    else:
        await drop_keyboard(query)
    await query.answer("Забыл" if removed else "Этого я уже не помню")


# --- сводки из интернета ---


@router.message(Command("subs"))
async def cmd_subs(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.subscriptions_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(SubscriptionCb.filter())
async def on_subscription_delete(
    query: CallbackQuery,
    callback_data: SubscriptionCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    removed = await web.unsubscribe(session, user.id, callback_data.subscription_id)
    text, keyboard = await views.subscriptions_view(deps, session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer("Подписка удалена" if removed else "Этой подписки уже нет")


# --- важные отправители почты ---


@router.message(Command("contacts"))
async def cmd_contacts(
    message: Message, command: CommandObject, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Экран важных отправителей; «/contacts Иванов Виталий - ivanov@example.com» добавляет."""
    if command.args and command.args.strip():
        pairs = contacts.parse_contacts(command.args)
        if not pairs:
            await message.answer(
                "Не вижу адреса почты. Напиши так: "
                "<code>/contacts Иванов Виталий - ivanov@example.com</code>"
            )
            return
        lines = []
        for name, email in pairs:
            try:
                item, created = await contacts.add(session, user.id, name, email)
            except contacts.ContactLimit:
                lines.append(
                    f"⚠️ {esc(email)}: отправителей уже {contacts.CONTACT_LIMIT} — это предел. "
                    "Убери лишнего кнопкой ниже."
                )
            else:
                mark = "✅ Записал" if created else "Уже есть"
                lines.append(f"{mark}: {esc(item.title)} — {esc(item.email)}")
        await message.answer("\n".join(lines))
    text, keyboard = await views.contacts_view(deps, session, user)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(ContactCb.filter())
async def on_contact_delete(
    query: CallbackQuery,
    callback_data: ContactCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    removed = await contacts.remove(session, user.id, callback_data.contact_id)
    text, keyboard = await views.contacts_view(deps, session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer("Отправитель убран" if removed else "Этого человека уже нет в списке")


# --- вечер ---


@router.message(Command("evening"))
async def cmd_evening(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Вечерние итоги и планы на завтра прямо сейчас."""
    await send_evening_messages(deps, session, user)
    if not user.evening_enabled:
        await message.answer("<i>Присылать итоги каждый вечер — /settings</i>")


@router.callback_query(EveningCb.filter(F.action == "habits"))
async def on_evening_habits(query: CallbackQuery, session: AsyncSession, user: User) -> None:
    text, keyboard = await views.habits_view(session, user)
    if isinstance(query.message, Message):
        await query.message.answer(text, reply_markup=keyboard)
    await query.answer()


@router.callback_query(EveningCb.filter(F.action == "move"))
async def on_evening_move(query: CallbackQuery, session: AsyncSession, user: User) -> None:
    moved = await views.move_overdue_to_tomorrow(session, user)
    text, keyboard = await views.evening_summary(session, user)
    await edit_or_ignore(query, text, keyboard)
    await query.answer(f"Перенесено на завтра: {moved}" if moved else "Переносить нечего")


@router.callback_query(EveningCb.filter(F.action == "plan"))
async def on_evening_plan(
    query: CallbackQuery, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Кнопка «Разложить дела по времени»: то же, что попросить об этом словами."""
    await drop_keyboard(query)
    await query.answer("Подбираю время…")
    if isinstance(query.message, Message):
        await process_text(query.message, PLAN_TOMORROW_REQUEST, deps, session, user)
