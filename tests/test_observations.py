"""Наблюдения в утреннем и вечернем сообщениях."""

from __future__ import annotations

import datetime as dt

from app import features
from app.bot import observations
from app.db.models import Habit, HabitLog, ReminderOutcome, ShoppingItem, TodoItem, User
from app.deps import Deps
from app.google.calendar import CalendarEvent
from app.services import reminders
from app.services.users import now_for
from app.timeutils import UTC, utcnow
from tests.conftest import USER_ID, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle


def event(title: str, start: tuple[int, int], end: tuple[int, int]) -> CalendarEvent:
    day = dt.datetime(2026, 12, 1, tzinfo=UTC)
    return CalendarEvent(
        id=title,
        calendar="work",
        title=title,
        start=day.replace(hour=start[0], minute=start[1]),
        end=day.replace(hour=end[0], minute=end[1]),
        all_day=False,
    )


def at(user: User, days: int, hour: int, minute: int = 0) -> dt.datetime:
    """Момент через `days` дней в это время по часам пользователя."""
    day = now_for(user).date() + dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(hour, minute), now_for(user).tzinfo)


async def freeze(deps: Deps, *keys: str) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        features.freeze(user, keys)
        await session.commit()


def test_chains_and_overlaps_are_found() -> None:
    events = [
        event("А", (9, 0), (9, 30)),
        event("Б", (10, 0), (11, 0)),
        event("В", (11, 5), (12, 0)),
        event("Г", (12, 0), (13, 30)),
        event("Д", (15, 0), (16, 0)),
    ]
    # Между Б, В и Г перерывов нет (пять минут не в счёт); А и Д стоят отдельно.
    assert [e.title for e in observations.back_to_back(events)] == ["Б", "В", "Г"]
    assert observations.overlapping(events) is None
    clash = observations.overlapping([*events, event("Е", (15, 30), (16, 30))])
    assert clash is not None and [e.title for e in clash] == ["Д", "Е"]
    assert observations.back_to_back([]) == []


async def test_morning_notices_the_two_most_important_things(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    await tg.text("/morning")
    assert "Заметил" not in telegram.last_text  # замечать нечего — блока нет

    for title, start, end in (("Планёрка", 10, 11), ("Созвон", 11, 12), ("Демо", 12, 13)):
        google.add_event(
            "work@group", title, at(connected_user, 0, start), at(connected_user, 0, end)
        )
    google.add_event("family@group", "Ужин", at(connected_user, 0, 19), at(connected_user, 0, 20))
    now = utcnow()
    six_days_ago = now - dt.timedelta(days=6)
    async with deps.db.session() as session:
        session.add_all(
            [
                ShoppingItem(user_id=USER_ID, title="Молоко", created_at=six_days_ago),
                ShoppingItem(user_id=USER_ID, title="Хлеб", created_at=now - dt.timedelta(days=1)),
                TodoItem(
                    user_id=USER_ID, title="Сдать <отчёт>",
                    due_date=now_for(connected_user).date() - dt.timedelta(days=9),
                ),
                ReminderOutcome(
                    user_id=USER_ID, reminder_id=1, text="Выпить лекарство", outcome="missed",
                    due_at=now - dt.timedelta(days=1),
                ),
                ReminderOutcome(
                    user_id=USER_ID, reminder_id=1, text="Выпить лекарство", outcome="skipped",
                    due_at=now - dt.timedelta(days=2),
                ),
                ReminderOutcome(
                    user_id=USER_ID, reminder_id=1, text="Выпить лекарство", outcome="done",
                    due_at=now - dt.timedelta(days=3),
                ),
            ]
        )  # fmt: skip
        await session.commit()

    await tg.text("/morning")
    text = telegram.last_text
    # Наблюдений не больше двух, от самого важного.
    assert text.endswith(
        "💡 <b>Заметил</b>\n• Сегодня 3 встречи подряд, с 10:00 до 13:00 — без перерывов.\n"
        "• Напоминание «Выпить лекарство» за неделю пропущено 2 раза."
    )

    # Замороженные функции в наблюдениях не участвуют — очередь доходит до следующих.
    await freeze(deps, "calendar", "alarms")
    await tg.text("/morning")
    assert telegram.last_text.endswith(
        "💡 <b>Заметил</b>\n• Дело «Сдать &lt;отчёт&gt;» просрочено на 9 дней — перенести срок "
        "или убрать?\n• «Молоко» в списке покупок уже 6 дней."
    )


async def test_single_miss_is_not_worth_a_remark(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        session.add(
            ReminderOutcome(
                user_id=USER_ID, reminder_id=1, text="Выпить лекарство", outcome="missed",
                due_at=utcnow() - dt.timedelta(days=1),
            )
        )  # fmt: skip
        await session.commit()
        stored = await session.get(User, USER_ID)
        assert stored is not None
        assert await observations.for_morning(deps, session, stored) is None


async def test_several_stale_items_are_summed_up(deps: Deps, user: User) -> None:
    now = utcnow()
    today = now_for(user).date()
    async with deps.db.session() as session:
        for title, days in (("Молоко", 9), ("Соль", 6), ("Сыр", 7)):
            session.add(
                ShoppingItem(user_id=USER_ID, title=title, created_at=now - dt.timedelta(days=days))
            )
        for title, days in (("Отчёт", 8), ("Налоги", 30)):
            session.add(
                TodoItem(user_id=USER_ID, title=title, due_date=today - dt.timedelta(days=days))
            )
        await session.commit()
        stored = await session.get(User, USER_ID)
        assert stored is not None
        text = await observations.for_morning(deps, session, stored)
    assert text == (
        "💡 <b>Заметил</b>\n• 2 дела просрочены больше недели — может, перенести сроки или "
        "убрать лишнее?\n• В списке покупок 3 позиции лежат дольше 5 дней; дольше всех — "
        "«Молоко» (9 дней)."
    )


async def test_evening_notices_tomorrow_while_it_can_be_changed(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    await tg.text("/evening")
    assert all("Заметил" not in text for text in telegram.texts[-2:])

    google.add_event("work@group", "Планёрка", at(connected_user, 1, 9), at(connected_user, 1, 10))
    await tg.text("/evening")
    plan = telegram.last_text
    assert plan.startswith("<b>📋 Планы на завтра")
    assert plan.endswith(
        "💡 <b>Заметил</b>\n• Завтра в 09:00 «Планёрка», а будильника на утро нет."
    )

    # Вечерний будильник на завтра утром не разбудит — наблюдение остаётся.
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=at(connected_user, 1, 20), text="Таблетки"
        )
        await session.commit()
    await tg.text("/evening")
    assert "будильника на утро нет" in telegram.last_text

    # Будильник на утро есть — замечать нечего.
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=at(connected_user, 1, 8), text="Подъём"
        )
        await session.commit()
    await tg.text("/evening")
    assert "Заметил" not in telegram.last_text

    # Насыщенный день с накладкой и привычка с серией, которую жалко потерять.
    google.add_event("work@group", "Созвон", at(connected_user, 1, 11), at(connected_user, 1, 12))
    google.add_event(
        "family@group", "Врач", at(connected_user, 1, 11, 30), at(connected_user, 1, 12, 30)
    )
    google.add_event("work@group", "Демо", at(connected_user, 1, 15), at(connected_user, 1, 16))
    today = now_for(connected_user).date()
    async with deps.db.session() as session:
        habit = Habit(user_id=USER_ID, title="Зарядка", created_at=utcnow() - dt.timedelta(days=9))
        session.add(habit)
        await session.flush()
        for back in range(1, 7):
            session.add(
                HabitLog(habit_id=habit.id, user_id=USER_ID, day=today - dt.timedelta(days=back))
            )
        await session.commit()
    await tg.text("/evening")
    assert telegram.last_text.endswith(
        "💡 <b>Заметил</b>\n• Завтра пересекаются «Созвон» (11:00) и «Врач» (11:30).\n"
        "• Привычка «Зарядка»: серия 6 дней, а сегодня она ещё не отмечена."
    )
    # Привычку отметили — серии ничего не грозит, наблюдение о ней пропадает.
    async with deps.db.session() as session:
        session.add(HabitLog(habit_id=habit.id, user_id=USER_ID, day=today))
        await session.commit()
    await tg.text("/evening")
    assert "Привычка «Зарядка»" not in telegram.last_text
    assert telegram.last_text.endswith("• Завтра 4 события, первое — в 09:00.")
    # Без привычек очередь доходит до «насыщенного дня».
    await freeze(deps, "habits")
    await tg.text("/evening")
    assert telegram.last_text.endswith("• Завтра 4 события, первое — в 09:00.")
