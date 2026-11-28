"""Управление словами и голосом: всё, для чего раньше требовалась кнопка или команда."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select

from app.bot.handlers.confirm import parse_yes_no
from app.db.models import ChatMessage, Habit, HabitLog, PendingAction, User
from app.deps import Deps
from app.scheduler import jobs
from app.services import habits, history, lists, reminders
from app.timeutils import get_tz, utcnow
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

TOKYO = get_tz("Asia/Tokyo")


def today() -> dt.date:
    return utcnow().astimezone(TOKYO).date()


def today_at(hour: int) -> dt.datetime:
    return dt.datetime.combine(today(), dt.time(hour), TOKYO)


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def stored_messages(deps: Deps) -> list[dict[str, Any]]:
    async with deps.db.session() as session:
        return list(
            (await session.scalars(select(ChatMessage.payload).order_by(ChatMessage.id))).all()
        )


# --- подтверждение словами ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("да", True), ("Да.", True), ("Да, отменяй!", True), ("ок", True), ("Давай", True),
        ("Да, применяй", True), ("подтверждаю", True), ("Ага", True),
        ("нет", False), ("Нет, не надо.", False), ("Не надо", False), ("отмена", False),
        ("оставь как есть", False),
        ("да, и ещё добавь молоко", None), ("может быть", None), ("отмени созвон", None),
        ("да нет наверное", None), ("", None), ("что у меня сегодня?", None),
    ],
)  # fmt: skip
def test_parse_yes_no(text: str, expected: bool | None) -> None:
    assert parse_yes_no(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("посмотри", True), ("Да, посмотри", True), ("давай, поищи", True), ("найди", True),
        ("да", True), ("не надо", False), ("нет", False),
        # «Отмени» — не согласие искать, а «найди рецепт» — уже новая просьба.
        ("да, отмени", None), ("найди рецепт борща", None),
    ],
)  # fmt: skip
def test_parse_reply_to_a_search_offer(text: str, expected: bool | None) -> None:
    assert parse_yes_no(text, searching=True) is expected
    if expected is True and "да" not in text.lower():
        # Вне разговора о поиске «посмотри» согласием не считается.
        assert parse_yes_no(text) is None


async def ask_to_cancel(tg: UpdateFactory, llm: FakeLLM, event_id: str) -> None:
    llm.call(("delete_calendar_event", {"calendar": "work", "event_id": event_id})).say(
        "Подтверди кнопкой или ответь «да»"
    )
    await tg.text("отмени созвон")


async def test_spoken_yes_confirms_the_pending_question(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    event_id = google.add_event("work@group", "Созвон", today_at(22), today_at(23))
    await ask_to_cancel(tg, llm, event_id)
    requests_before = len(llm.requests)

    await tg.text("Да, отменяй.")
    assert event_id not in google.events["work@group"]
    assert "🗑 Отменено" in telegram.last_text
    assert len(llm.requests) == requests_before  # модель в подтверждении не участвует
    last_two = (await stored_messages(deps))[-2:]
    assert last_two[0] == {"role": "user", "content": "Да, отменяй."}
    assert "удалено из календаря" in last_two[1]["content"]
    async with deps.db.session() as session:
        assert (await session.scalars(select(PendingAction))).all() == []


async def test_spoken_no_keeps_the_event(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    event_id = google.add_event("work@group", "Созвон", today_at(22), today_at(23))
    await ask_to_cancel(tg, llm, event_id)
    await tg.text("нет, не надо")
    assert event_id in google.events["work@group"] and "Оставил как есть" in telegram.last_text
    # Старая кнопка после ответа словами уже ничего не делает.
    yes, _ = buttons(telegram.of("SendMessage")[-2])
    await tg.click(yes.callback_data)
    assert event_id in google.events["work@group"]


async def test_yes_is_not_a_confirmation_when_the_question_is_not_the_last_thing(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    event_id = google.add_event("work@group", "Созвон", today_at(22), today_at(23))
    await ask_to_cancel(tg, llm, event_id)

    # После вопроса разговор ушёл в другую сторону — «да» относится уже не к отмене.
    llm.say("Перенести утреннее сообщение на 10:00?")
    await tg.text("сделай тихие часы до 10")
    llm.say("Перенёс")
    await tg.text("да")
    assert event_id in google.events["work@group"]
    assert llm.requests[-1]["messages"][-1] == {"role": "user", "content": "да"}

    # «Да» без какого-либо вопроса и чужое «да» тоже ничего не подтверждают.
    llm.say("О чём речь?")
    await tg.text("да", user_id=4242)
    assert event_id in google.events["work@group"]


async def test_yes_does_not_guess_between_two_questions(
    tg: UpdateFactory, llm: FakeLLM, google: FakeGoogle, connected_user: User
) -> None:
    first = google.add_event("work@group", "Созвон", today_at(21), today_at(22))
    second = google.add_event("work@group", "Планёрка", today_at(22), today_at(23))
    llm.call(
        ("delete_calendar_event", {"calendar": "work", "event_id": first}),
        ("delete_calendar_event", {"calendar": "work", "event_id": second}),
    ).say("Подтверди каждую отмену")
    await tg.text("отмени созвон и планёрку")
    llm.say("Нажми кнопки под каждым вопросом")
    await tg.text("да")
    assert set(google.events["work@group"]) == {first, second}


async def test_day_plan_can_be_applied_by_voice(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    tomorrow = today() + dt.timedelta(days=1)
    block = {"title": "Отчёт", "start": "12:00", "duration_minutes": 60, "calendar": "work"}
    llm.call(("propose_day_plan", {"date": tomorrow.isoformat(), "blocks": [block]})).say("План")
    await tg.text("разложи дела на завтра")
    await tg.text("Да, применяй")
    assert "✅ План в календаре." in telegram.last_text
    assert [e["summary"] for e in google.events["work@group"].values()] == ["Отчёт"]


# --- бот помнит, что сам присылал ---


async def test_fired_alarm_is_part_of_the_conversation(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() - dt.timedelta(seconds=1), text="Выпить <таблетку>"
        )
        await session.commit()
    assert await jobs.fire_due_reminders(deps) == 1

    llm.call(("set_alarm", {"time": "2099-01-01T07:10", "text": "Выпить <таблетку>"})).say("Ок")
    await tg.text("отложи на 10 минут")
    context = llm.requests[0]["messages"]
    # История начинается с записи о сработавшем будильнике, хотя до неё не было реплик.
    assert context[1]["role"] == "assistant"
    assert "Сработал будильник с текстом «Выпить <таблетку>»" in context[1]["content"]
    assert context[2] == {"role": "user", "content": "отложи на 10 минут"}


async def test_bot_messages_are_noted_as_plain_text(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        await history.note_bot_message(session, USER_ID, "🔔 <b>Через 30 мин</b>\n10:00 A &amp; B")
        await history.note_bot_message(session, USER_ID, "я" * 5000)
        await session.commit()
        loaded = await history.load(
            session, USER_ID, max_messages=10, max_age=dt.timedelta(hours=1)
        )
    assert loaded[0]["content"] == (
        "(Бот сам прислал пользователю сообщение:\n🔔 Через 30 мин\n10:00 A & B)"
    )
    assert len(loaded[1]["content"]) < 1300


async def test_scheduled_messages_are_noted(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        local = utcnow().astimezone(TOKYO).strftime("%H:%M")
        stored.digest_time = stored.evening_time = local
        stored.mail_alert_cursor = utcnow() - dt.timedelta(hours=1)
        stored.quiet_start = stored.quiet_end = "00:00"
        await habits.add(session, USER_ID, "Зарядка", local)
        await session.commit()
    google.add_message("Банк <bank@example.com>", "Подозрительная операция", "x", important=True)

    assert await jobs.send_morning(deps) == 1
    assert await jobs.send_evening(deps) == 1
    assert await jobs.remind_habits(deps) == 1
    assert await jobs.check_important_mail(deps) == 1
    notes = [m["content"] for m in await stored_messages(deps)]
    assert len(notes) == 4 and all(n.startswith(history.BOT_NOTE_PREFIX) for n in notes)
    assert "Итоги дня" in notes[1] and "Планы на завтра" in notes[1]
    assert "привычке «Зарядка»" in notes[2] and "Подозрительная операция" in notes[3]
    assert "<b>" not in "".join(notes)


# --- экраны и забывание разговора по просьбе ---


async def test_screen_is_sent_on_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        await lists.add_items(session, USER_ID, "todo", [lists.NewItem("Оплатить интернет")])
        await session.commit()
    llm.call(("get_screen", {"screen": "evening"}), ("get_screen", {"screen": "evening"})).say(
        "Вот итоги"
    )
    await tg.text("пришли итоги дня")
    texts = telegram.texts
    assert texts[0] == "Вот итоги"
    assert "Итоги дня" in texts[1] and "Оплатить интернет" in texts[1]
    assert "Планы на завтра" in texts[2] and len(texts) == 3  # экран не дублируется

    llm.call(("get_screen", {"screen": "settings"}), ("get_screen", {"screen": "todo"})).say("Вот")
    telegram.clear()
    await tg.text("открой настройки и список дел")
    settings, todo = telegram.of("SendMessage")[-2:]
    assert "⚙️ <b>Настройки</b>" in settings.text and buttons(settings)
    assert "Список дел" in todo.text and buttons(todo)[0].text == "▫️ Оплатить интернет"


async def test_conversation_can_be_forgotten_by_request(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    llm.say("Привет!")
    await tg.text("привет, меня интересует отпуск")
    assert len(await stored_messages(deps)) == 2

    llm.call(("forget_conversation", {})).say("Забыл")
    await tg.text("забудь всё, о чём мы говорили")
    assert await stored_messages(deps) == []
    llm.say("О чём?")
    await tg.text("так что там с отпуском?")
    assert [m["role"] for m in llm.requests[-1]["messages"]] == ["system", "user"]


# --- привычки: напоминание и отметка за другой день ---


async def test_habit_reminder_can_be_removed_and_past_day_marked(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    yesterday = today() - dt.timedelta(days=1)
    async with deps.db.session() as session:
        await habits.add(session, USER_ID, "Зарядка", "07:15")
        await session.commit()

    llm.call(
        ("start_habit_tracking", {"title": "Зарядка", "reminder_time": "off"}),
        ("mark_habit_done", {"names": ["зарядка"], "date": yesterday.isoformat()}),
        ("mark_habit_done", {"names": ["зарядка"], "date": "2099-01-01"}),
        ("mark_habit_done", {"names": ["зарядка"], "date": "2020-01-01"}),
    ).say("Готово")
    await tg.text("не напоминай про зарядку, и отметь её за вчера")
    removed, marked, future, ancient = llm.tool_results()
    assert removed["status"] == "already_exists" and "reminder_time" not in removed["habit"]
    assert marked["date"] == yesterday.isoformat()
    assert marked["marked"][0]["done_today"] is False and marked["marked"][0]["streak_days"] == 1
    assert "будущий день" in future["error"] and "дней назад" in ancient["error"]
    async with deps.db.session() as session:
        habit = (await session.scalars(select(Habit))).one()
        assert habit.reminder_time is None
        assert [log.day for log in (await session.scalars(select(HabitLog))).all()] == [yesterday]
