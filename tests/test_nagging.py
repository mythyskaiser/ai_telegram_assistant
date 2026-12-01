"""Настойчивые напоминания: предупреждения, «пора», повторы, отметка и пропуск."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select

from app import features
from app.bot.handlers.nag import CLOSED, parse_reply
from app.bot.keyboards import NagCb
from app.bot.nag import span
from app.db.models import Reminder, ReminderOutcome, User
from app.deps import Deps
from app.scheduler import jobs
from app.services import nagging
from app.services.nagging import ONCE, REGULAR, NagError
from app.services.users import now_for
from app.timeutils import UTC, fmt_time, utcnow
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory

REPORT = "Сдать <отчёт>"
PILL = "Выпить лекарство"


def buttons(method: Any) -> list[Any]:
    markup = getattr(method, "reply_markup", None)
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def labels(method: Any) -> list[str]:
    return [button.text for button in buttons(method)]


def answer(telegram: FakeTelegram, text: str) -> Any:
    return next(m for m in reversed(telegram.of("SendMessage")) if m.text == text)


async def reminders_of(deps: Deps) -> list[Reminder]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(Reminder).order_by(Reminder.id))).all())


async def outcomes_of(deps: Deps) -> list[tuple[str, str]]:
    async with deps.db.session() as session:
        rows = (await session.scalars(select(ReminderOutcome).order_by(ReminderOutcome.id))).all()
    return [(row.text, row.outcome) for row in rows]


async def pass_time(deps: Deps, minutes: float) -> None:
    """«Проходит» столько минут: сроки и ближайшие сообщения напоминаний сдвигаются назад."""
    shift = dt.timedelta(minutes=minutes)
    async with deps.db.session() as session:
        for reminder in (await session.scalars(select(Reminder))).all():
            reminder.fire_at -= shift
            if reminder.due_at is not None:
                reminder.due_at -= shift
            meta = dict(reminder.meta or {})
            if meta.get("asked_at"):
                asked = dt.datetime.fromisoformat(meta["asked_at"]) - shift
                meta["asked_at"] = asked.isoformat()
                reminder.meta = meta
        await session.commit()


async def make(deps: Deps, *, in_minutes: float, text: str = REPORT, repeat: str = "none") -> int:
    """Создаёт настойчивое напоминание со сроком через `in_minutes` минут."""
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        now = utcnow()
        reminder = await nagging.create(
            session,
            user,
            due=now + dt.timedelta(minutes=in_minutes),
            text=text,
            repeat=repeat,
            plan=nagging.default_plan(user, repeating=repeat != "none"),
            now=now,
        )
        await session.commit()
        return reminder.id


# --- расписание ---


def test_timeline_of_urgent_and_regular_reminders() -> None:
    due = dt.datetime(2026, 12, 1, 18, 0, tzinfo=UTC)

    def at(hour: int, minute: int) -> dt.datetime:
        return due.replace(hour=hour, minute=minute)

    steps = nagging.timeline(due, ONCE)
    assert steps[:5] == [
        (at(16, 0), "pre"), (at(17, 30), "pre"), (at(17, 55), "pre"),
        (at(18, 0), "due"), (at(18, 5), "ask"),
    ]  # fmt: skip
    # После срока — каждые 15 минут, а через два часа напоминание сдаётся.
    asks = [moment for moment, stage in steps if stage == "ask"]
    assert asks[1] == at(18, 20) and asks[-1] == at(19, 50) and len(asks) == 8
    assert steps[-1] == (at(20, 0), "missed")
    # У регулярного предупреждений заранее нет.
    assert [stage for _, stage in nagging.timeline(due, REGULAR)][:2] == ["due", "ask"]

    # Создано за 20 минут до срока — придёт только предупреждение «за 5 минут».
    assert nagging.first_moment(due, ONCE, at(17, 40)) == at(17, 55)
    assert nagging.first_moment(due, ONCE, at(14, 0)) == at(16, 0)
    assert nagging.first_moment(due, ONCE, at(17, 58)) == due
    assert nagging.current_step(due, ONCE, at(15, 0)) is None
    assert nagging.current_step(due, ONCE, at(18, 30)) == (at(18, 20), "ask")
    assert nagging.next_step(due, ONCE, at(19, 55)) == (at(20, 0), "missed")
    assert nagging.next_step(due, ONCE, at(20, 0)) is None


def test_intervals_are_validated() -> None:
    plan = nagging.make_plan(ONCE, pre=[10, 60, 10], every=10, give_up=60)
    assert plan == nagging.Plan(pre=(60, 10), ask_after=5, every=10, give_up=60)
    assert nagging.make_plan(ONCE, pre=[]).pre == ()
    for wrong in ({"every": 1}, {"give_up": 5}, {"pre": [0]}, {"pre": [1, 2, 3, 4, 5, 6]}):
        with pytest.raises(NagError):
            nagging.make_plan(ONCE, **wrong)  # type: ignore[arg-type]
    assert [span(m) for m in (120, 30, 1, 2, 90, 60)] == [
        "2 часа", "30 минут", "1 минуту", "2 минуты", "1 ч 30 мин", "1 час",
    ]  # fmt: skip


def test_short_replies_are_recognised() -> None:
    for text in ("сделал", "Готово!", "да", "уже выпил", "всё сделала", "я сдал"):
        assert parse_reply(text) is True
    for text in ("нет", "ещё нет", "пока не сделал", "позже", "не успел ещё"):
        assert parse_reply(text) in (False, None)
    assert parse_reply("ещё нет") is False and parse_reply("позже") is False
    # Всё длиннее и сложнее разбирает ассистент.
    for text in ("сделал, и напомни завтра ещё раз", "да, добавь молоко", "привет", ""):
        assert parse_reply(text) is None


# --- путь срочного напоминания ---


async def no_quiet_hours(deps: Deps) -> None:
    """Выключает тихие часы: ночью предупреждения молчат, и тест зависел бы от времени запуска."""
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.quiet_start = stored.quiet_end = "00:00"
        await session.commit()


async def test_urgent_reminder_warns_asks_and_stops_when_marked(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await no_quiet_hours(deps)
    due_local = now_for(user) + dt.timedelta(hours=3)
    llm.call(
        ("set_alarm", {"time": due_local.isoformat(), "text": REPORT, "persistent": True})
    ).say("Поставил настойчивое напоминание.")
    await tg.text("срочно напомни через три часа сдать отчёт")
    result = llm.tool_results()[-1]
    assert result["alarm"]["persistent"] and result["alarm"]["warn_before_minutes"] == [120, 30, 5]
    assert result["alarm"]["time"] == due_local.isoformat(timespec="minutes")
    assert "first_warning_at" in result
    # Под ответом нет кнопки «Сделать настойчивым»: оно уже такое.
    assert labels(answer(telegram, "Поставил настойчивое напоминание.")) == ["⏰ Все будильники"]

    telegram.clear()
    assert await jobs.fire_due_reminders(deps) == 0  # до первого предупреждения ещё час
    await pass_time(deps, 60)
    assert await jobs.fire_due_reminders(deps) == 1
    first = telegram.of("SendMessage")[-1]
    # Срок на часах: «прошедшее» в тесте время сдвигает его, поэтому берём из самой записи.
    (stored_reminder,) = await reminders_of(deps)
    assert stored_reminder.due_at is not None
    due_time = fmt_time(stored_reminder.due_at.astimezone(due_local.tzinfo))
    assert first.text == f"🔔 <b>Через 2 часа</b>: Сдать &lt;отчёт&gt; <i>(в {due_time})</i>"
    assert buttons(first) == []
    assert await jobs.fire_due_reminders(deps) == 0

    await pass_time(deps, 90)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text.startswith("🔔 <b>Через 30 минут</b>")
    # В чате остаётся одно сообщение напоминания: прошлое убрано.
    assert len(telegram.of("DeleteMessage")) == 1
    await pass_time(deps, 25)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text.startswith("🔔 <b>Через 5 минут</b>")

    await pass_time(deps, 5)
    assert await jobs.fire_due_reminders(deps) == 1
    now_message = telegram.of("SendMessage")[-1]
    assert now_message.text == "⏰ <b>Пора: Сдать &lt;отчёт&gt;</b>"
    assert labels(now_message) == ["✅ Сделано", "Пропустить"]

    await pass_time(deps, 5)
    assert await jobs.fire_due_reminders(deps) == 1
    ask = telegram.of("SendMessage")[-1]
    (stored_reminder,) = await reminders_of(deps)
    assert stored_reminder.due_at is not None
    due_time = fmt_time(stored_reminder.due_at.astimezone(due_local.tzinfo))
    assert ask.text == (
        f"🔁 <b>Напоминаю: Сдать &lt;отчёт&gt;</b>\nСрок был в {due_time}. Уже сделано?"
    )
    assert labels(ask) == ["✅ Сделано", "⏳ Ещё нет", "Пропустить"]
    assert await jobs.fire_due_reminders(deps) == 0  # следующий вопрос — через 15 минут

    # «Ещё нет» кнопкой: вопрос повторится через тот же интервал.
    (reminder,) = await reminders_of(deps)
    await tg.click(NagCb(action="later", reminder_id=reminder.id).pack())
    assert telegram.of("AnswerCallbackQuery")[-1].text.startswith("Напомню в ")
    assert await jobs.fire_due_reminders(deps) == 0  # вопрос действительно отложен
    await pass_time(deps, 15)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text.startswith("🔁 <b>Напоминаю")
    # Каждое новое сообщение напоминания заменяет прошлое: шесть отправлено, пять убрано.
    assert len(telegram.of("DeleteMessage")) == 5

    # Отметка словом — без модели: «сделал» сразу после напоминания относится к нему.
    await tg.text("сделал")
    assert telegram.last_text == "✅ Сделано: Сдать &lt;отчёт&gt;."
    assert len(llm.requests) == 2  # модель для этого не вызывалась: запросы только от установки
    assert len(telegram.of("DeleteMessage")) == 6  # вопрос, на который ответили, тоже убран
    (reminder,) = await reminders_of(deps)
    assert reminder.status == "sent" and await outcomes_of(deps) == [(REPORT, "done")]
    await pass_time(deps, 60)
    assert await jobs.fire_due_reminders(deps) == 0

    # Ассистент знает, чем кончилось.
    llm.say("Отчёт сдан.")
    await tg.text("что с отчётом?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("настойчивое напоминание «Сдать <отчёт>»: сделано" in note for note in notes)


async def test_unanswered_reminder_is_marked_missed(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    reminder_id = await make(deps, in_minutes=1)
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 1  # «пора»
    # Бот был выключен два часа: промежуточные вопросы не приходят пачкой.
    await pass_time(deps, 125)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text == (
        "⌛ Не дождался отметки: <b>Сдать &lt;отчёт&gt;</b>. Отмечаю как пропущенное."
    )
    (reminder,) = await reminders_of(deps)
    assert reminder.status == "sent" and await outcomes_of(deps) == [(REPORT, "missed")]
    assert await jobs.fire_due_reminders(deps) == 0

    # Кнопка под старым сообщением уже ничего не меняет.
    await tg.click(NagCb(action="done", reminder_id=reminder_id).pack())
    alert = telegram.of("AnswerCallbackQuery")[-1]
    assert alert.text == CLOSED and alert.show_alert
    assert await outcomes_of(deps) == [(REPORT, "missed")]


# --- регулярное напоминание ---


async def test_regular_reminder_has_no_warnings_and_returns_next_day(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    due_local = now_for(user) + dt.timedelta(hours=3)
    llm.call(
        (
            "set_alarm",
            {"time": due_local.isoformat(), "text": PILL, "repeat": "daily", "persistent": True},
        )
    ).say("Буду напоминать каждый день.")
    await tg.text("каждый день в это время напоминай выпить лекарство, пока не отмечу")
    result = llm.tool_results()[-1]
    assert result["alarm"]["warn_before_minutes"] == [] and "first_warning_at" not in result
    (reminder,) = await reminders_of(deps)
    assert reminder.fire_at == reminder.due_at  # предупреждений заранее нет

    telegram.clear()
    await pass_time(deps, 179)
    assert await jobs.fire_due_reminders(deps) == 0
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text == "⏰ <b>Пора: Выпить лекарство</b>"

    await tg.click(NagCb(action="done", reminder_id=reminder.id).pack())
    done = telegram.of("EditMessageText")[-1]
    assert done.text.startswith("✅ Сделано: Выпить лекарство.\nСледующее — завтра в ")
    (reminder,) = await reminders_of(deps)
    # Напоминание живо и ждёт завтрашнего срока; исход сегодняшнего записан.
    assert reminder.status == "pending" and reminder.fire_at == reminder.due_at
    assert dt.timedelta(hours=23) < reminder.due_at - utcnow() < dt.timedelta(hours=24)
    assert await outcomes_of(deps) == [(PILL, "done")]

    # На следующий день: пропустить — тоже исход, и снова перенос на завтра.
    await pass_time(deps, 24 * 60)
    assert await jobs.fire_due_reminders(deps) == 1
    await tg.click(NagCb(action="skip", reminder_id=reminder.id).pack())
    assert telegram.of("EditMessageText")[-1].text.startswith("👌 Пропускаю: Выпить лекарство.")
    assert await outcomes_of(deps) == [(PILL, "done"), (PILL, "skipped")]

    # В списке будильников — срок и значок настойчивого.
    await tg.text("/alarms")
    assert "Выпить лекарство (каждый день) 🔁" in telegram.last_text
    await tg.text("/summary")
    assert "🔁 <b>Настойчивые напоминания</b>\n• Выпить лекарство — 1 из 2, пропущено: " in (
        telegram.last_text
    )


async def test_warnings_stay_silent_in_quiet_hours(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    await make(deps, in_minutes=31)
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        # Тихие часы — весь сегодняшний день кроме одной минуты.
        now = now_for(stored)
        stored.quiet_start = (now - dt.timedelta(hours=1)).strftime("%H:%M")
        stored.quiet_end = (now - dt.timedelta(hours=1, minutes=1)).strftime("%H:%M")
        await session.commit()
    await pass_time(deps, 1)  # наступило время предупреждения «за 30 минут»
    assert await jobs.fire_due_reminders(deps) == 0 and telegram.calls == []
    await pass_time(deps, 25)
    assert await jobs.fire_due_reminders(deps) == 0 and telegram.calls == []
    # Сам срок приходит и в тихие часы: о нём просили настойчиво.
    await pass_time(deps, 5)
    assert await jobs.fire_due_reminders(deps) == 1
    assert telegram.last_text == "⏰ <b>Пора: Сдать &lt;отчёт&gt;</b>"


# --- ответы ---


async def test_short_reply_counts_only_right_after_the_reminder(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await make(deps, in_minutes=1)
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 1

    # «Ещё нет» словом — вопрос вернётся через 15 минут.
    await tg.text("ещё нет")
    assert telegram.last_text.startswith("⏳ Хорошо, напомню в ")
    assert llm.requests == []

    # После напоминания поговорили о другом — теперь «да» относится уже не к нему.
    llm.say("Могу включить дневник калорий. Включить?")
    await tg.text("сколько калорий в борще?")
    llm.say("Хорошо, включаю.")
    await tg.text("да")
    assert telegram.last_text == "Хорошо, включаю." and await outcomes_of(deps) == []

    # Длинную фразу разбирает ассистент и отмечает напоминание сам.
    (reminder,) = await reminders_of(deps)
    llm.call(("cancel_alarm", {"alarm_id": reminder.id, "done": True})).say("Отметил: сдано.")
    await tg.text("отчёт я сдал ещё час назад, не напоминай")
    assert llm.tool_results()[-1]["status"] == "done"
    assert await outcomes_of(deps) == [(REPORT, "done")]

    # Отмечать напоминание, срок которого ещё не наступил, нечем.
    other = await make(deps, in_minutes=300, text="Позвонить")
    llm.call(("cancel_alarm", {"alarm_id": other, "done": True})).say("Оно ещё не наступило.")
    await tg.text("я уже позвонил")
    assert "не ждёт отметки" in llm.tool_results()[-1]["error"]
    llm.call(("cancel_alarm", {"alarm_id": other})).say("Отменил.")
    await tg.text("отмени его")
    assert llm.tool_results()[-1]["status"] == "cancelled"


async def test_short_reply_is_not_guessed_between_two_reminders(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await make(deps, in_minutes=1)
    await make(deps, in_minutes=2, text=PILL)
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 1  # «пора» по первому
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 1  # «пора» по второму
    await pass_time(deps, 4)
    assert await jobs.fire_due_reminders(deps) == 1  # первое переспрашивает — оно последнее в чате
    assert telegram.last_text.startswith("🔁 <b>Напоминаю: Сдать")
    # Ждут отметки два напоминания — к какому относится «сделал», решает ассистент.
    llm.say("Что именно ты сделал: отчёт или лекарство?")
    await tg.text("сделал")
    assert telegram.last_text == "Что именно ты сделал: отчёт или лекарство?"
    assert await outcomes_of(deps) == []


# --- интервалы ---


async def test_intervals_can_be_set_and_remembered(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    due = (now_for(user) + dt.timedelta(hours=5)).isoformat()
    llm.call(
        (
            "set_alarm",
            {
                "time": due, "text": REPORT, "persistent": True, "warn_before_minutes": [60, 10],
                "ask_again_every_minutes": 10, "give_up_after_minutes": 60,
                "remember_intervals": True,
            },
        )
    ).say("Запомнил интервалы.")  # fmt: skip
    await tg.text("срочно напомни сдать отчёт, предупреди за час и за 10 минут, всегда так делай")
    alarm = llm.tool_results()[-1]["alarm"]
    assert (alarm["warn_before_minutes"], alarm["ask_again_every_minutes"]) == ([60, 10], 10)
    assert alarm["give_up_after_minutes"] == 60
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None and stored.nag_defaults == {
            "pre": [60, 10], "every": 10, "give_up": 60,
        }  # fmt: skip

    # Следующее настойчивое берёт запомненные интервалы; у регулярного предупреждений нет.
    llm.call(
        ("set_alarm", {"time": due, "text": "Позвонить", "persistent": True}),
        ("set_alarm", {"time": due, "text": PILL, "persistent": True, "repeat": "daily"}),
    ).say("Поставил оба.")
    await tg.text("и ещё настойчиво напомни позвонить и каждый день — лекарство")
    once, daily = (r["alarm"] for r in llm.tool_results()[-2:])
    assert once["warn_before_minutes"] == [60, 10] and once["ask_again_every_minutes"] == 10
    assert daily["warn_before_minutes"] == [] and daily["give_up_after_minutes"] == 60

    # Свои интервалы для одного напоминания общих не меняют, если об этом не просили.
    llm.call(
        (
            "set_alarm",
            {"time": due, "text": "Разово", "persistent": True, "warn_before_minutes": [15]},
        )
    ).say("Предупрежу за 15 минут.")
    await tg.text("срочно напомни, предупреди за 15 минут")
    assert llm.tool_results()[-1]["alarm"]["warn_before_minutes"] == [15]
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None and stored.nag_defaults == {
            "pre": [60, 10], "every": 10, "give_up": 60,
        }  # fmt: skip

    llm.call(
        (
            "set_alarm",
            {"time": due, "text": "Тест", "persistent": True, "ask_again_every_minutes": 1},
        )
    ).say("Так часто нельзя.")
    await tg.text("переспрашивай каждую минуту")
    assert "от 5 до 240 минут" in llm.tool_results()[-1]["error"]


# --- кнопка под обычным напоминанием ---


async def test_ordinary_reminder_becomes_persistent_by_button(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    due_local = now_for(user) + dt.timedelta(hours=3)
    llm.call(("set_alarm", {"time": due_local.isoformat(), "text": "Позвонить маме"})).say(
        "Напомню позвонить маме."
    )
    await tg.text("напомни через три часа позвонить маме")
    reply = answer(telegram, "Напомню позвонить маме.")
    assert labels(reply) == ["🔁 Сделать настойчивым", "⏰ Все будильники"]

    await tg.click(buttons(reply)[0].callback_data)
    (reminder,) = await reminders_of(deps)
    assert reminder.persistent and reminder.due_at is not None
    # Срок прежний, а первое сообщение — предупреждение за два часа до него.
    assert reminder.due_at - reminder.fire_at == dt.timedelta(minutes=120)
    text = telegram.last_text
    assert text.startswith("🔁 Напоминание «Позвонить маме» (сегодня в ") or "завтра в" in text
    assert "Предупрежу заранее: за 2 часа, за 30 минут, за 5 минут" in text
    assert "буду переспрашивать каждые 15 минут" in text
    # Вторая попытка ничего не меняет.
    await tg.click(buttons(reply)[0].callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].show_alert

    # Просто будильник настойчивым не предлагается.
    llm.call(("set_alarm", {"time": due_local.isoformat()})).say("Будильник поставлен.")
    await tg.text("поставь будильник через три часа")
    assert labels(answer(telegram, "Будильник поставлен.")) == ["⏰ Все будильники"]


async def test_frozen_alarms_close_the_reminder_without_an_outcome(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    await make(deps, in_minutes=1, text=PILL, repeat="daily")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, ["alarms"])
        await session.commit()
    await pass_time(deps, 1)
    assert await jobs.fire_due_reminders(deps) == 0 and telegram.calls == []
    (reminder,) = await reminders_of(deps)
    # Срок перешёл на завтра, а пропуском он не считается: функция была выключена.
    assert reminder.status == "pending" and reminder.due_at is not None
    assert reminder.due_at > utcnow() + dt.timedelta(hours=23)
    assert await outcomes_of(deps) == []
