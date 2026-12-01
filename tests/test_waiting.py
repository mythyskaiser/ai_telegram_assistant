"""«Жду ответа»: сроки напоминаний, сами напоминания с кнопками, экран и утреннее сообщение."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select

from app import features
from app.bot import screens, views
from app.bot import waiting as waiting_view
from app.bot.keyboards import WaitCb
from app.db.models import User, Waiting
from app.deps import Deps
from app.scheduler import jobs
from app.services import waiting
from app.services.users import now_for
from app.services.waiting import WaitingError
from app.timeutils import get_tz
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory

TOKYO = get_tz("Asia/Tokyo")
REPORT = "Иван должен прислать отчёт о приходе товаров"
# Среда: от неё удобно считать «накануне», «в срок» и «на следующий день».
WEDNESDAY = dt.date(2026, 12, 2)
DAY = dt.timedelta(days=1)


def at(day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), TOKYO)


def person(**settings: Any) -> User:
    base: dict[str, Any] = dict(
        id=1, first_name="Иван", timezone="Asia/Tokyo", digest_enabled=True, digest_time="07:30",
        quiet_start="23:00", quiet_end="07:00",
    )  # fmt: skip
    return User(**{**base, **settings})


def item(due: dt.date, due_time: str | None = None, **flags: Any) -> Waiting:
    base: dict[str, Any] = dict(
        id=1, user_id=1, who="Иван", text=REPORT, due_date=due, due_time=due_time,
        status=waiting.OPEN, sent_before=False, sent_due=False, sent_after=False,
    )  # fmt: skip
    return Waiting(**{**base, **flags})


def labels(method: Any) -> list[str]:
    markup = getattr(method, "reply_markup", None)
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def stored(deps: Deps) -> list[Waiting]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(Waiting).order_by(Waiting.id))).all())


async def add(deps: Deps, due: dt.date, due_time: str | None = None, **flags: Any) -> int:
    """Заводит ожидание прямо в базе: какие напоминания уже отправлены, задаёт тест."""
    async with deps.db.session() as session:
        row = Waiting(
            user_id=USER_ID, who="Иван", text=REPORT, due_date=due, due_time=due_time,
            status=waiting.OPEN, **flags,
        )  # fmt: skip
        session.add(row)
        await session.commit()
        return row.id


async def edit_user(deps: Deps, **changes: Any) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        for name, value in changes.items():
            setattr(user, name, value)
        await session.commit()


@pytest.fixture
def noon(monkeypatch: pytest.MonkeyPatch, user: User) -> dt.datetime:
    """Для планировщика сейчас полдень сегодняшнего дня: утреннее время уже прошло."""
    moment = now_for(user).replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(jobs, "now_for", lambda _user: moment)
    return moment


# --- когда приходит напоминание ---


def test_reminder_comes_an_hour_after_the_morning_message() -> None:
    assert waiting.slot(person(), WEDNESDAY) == at(WEDNESDAY, 8, 30)
    assert waiting.slot(person(digest_time="09:15"), WEDNESDAY) == at(WEDNESDAY, 10, 15)
    # Человек назвал время — напоминание приходит в это время, а не утром.
    assert waiting.slot(person(), WEDNESDAY, "15:00") == at(WEDNESDAY, 15)
    # Утреннее сообщение выключено — сразу после тихих часов, с учётом своего графика по дням.
    silent = person(digest_enabled=False)
    assert waiting.slot(silent, WEDNESDAY) == at(WEDNESDAY, 7)
    weekend = person(digest_enabled=False, quiet_overrides={"5": ["02:00", "10:00"]})
    saturday = WEDNESDAY + 3 * DAY
    assert waiting.slot(weekend, saturday) == at(saturday, 10)
    # Нет ни утреннего сообщения, ни тихих часов — в девять.
    awake = person(digest_enabled=False, quiet_start="00:00", quiet_end="00:00")
    assert waiting.slot(awake, WEDNESDAY) == at(WEDNESDAY, 9)
    # Утреннее сообщение почти в полночь: напоминание остаётся в своём дне.
    assert waiting.slot(person(digest_time="23:30"), WEDNESDAY) == at(WEDNESDAY, 23, 59)


def test_three_reminders_each_on_its_day_and_only_once() -> None:
    user, friday = person(), WEDNESDAY + 2 * DAY
    wait = item(friday)
    # За два дня до срока и раньше времени — тишина.
    assert waiting.pending(wait, user, at(WEDNESDAY, 12)) is None
    assert waiting.pending(wait, user, at(friday - DAY, 8, 29)) is None
    # Накануне, в срок и на следующий день — по одному напоминанию.
    assert waiting.pending(wait, user, at(friday - DAY, 8, 30)) == "before"
    waiting.mark_sent(wait, "before")
    assert waiting.pending(wait, user, at(friday - DAY, 20)) is None
    assert waiting.pending(wait, user, at(friday, 9)) == "due"
    waiting.mark_sent(wait, "due")
    assert waiting.pending(wait, user, at(friday, 23)) is None
    assert waiting.pending(wait, user, at(friday + DAY, 8, 29)) is None
    assert waiting.pending(wait, user, at(friday + DAY, 8, 30)) == "after"
    waiting.mark_sent(wait, "after")
    # Вопрос «получил?» задаётся один раз: дальше бот молчит, сколько бы дней ни прошло.
    assert waiting.pending(wait, user, at(friday + 5 * DAY, 12)) is None

    # С названным временем первые два приходят в это время, вопрос на следующий день — утром.
    timed = item(friday, "15:00")
    assert waiting.pending(timed, user, at(friday, 14, 59)) is None
    assert waiting.pending(timed, user, at(friday, 15)) == "due"
    assert waiting.pending(timed, user, at(friday + DAY, 8, 30)) == "after"
    # Бот был выключен в день после срока — спросит, когда включится.
    assert waiting.pending(item(friday), user, at(friday + 3 * DAY, 12)) == "after"
    # Закрытое ожидание не напоминает о себе.
    assert waiting.pending(item(friday, status=waiting.RECEIVED), user, at(friday, 12)) is None


async def test_new_waiting_does_not_remind_about_what_has_passed(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        noon = at(WEDNESDAY, 12)

        async def new(due: dt.date, due_time: str | None = None) -> Waiting:
            return await waiting.add(
                session, stored_user, who=" Иван ", text=f"  {REPORT}  ", due_date=due,
                due_time=due_time, now=noon,
            )  # fmt: skip

        # Срок сегодня, а утро уже прошло: сегодня бот промолчит, спросит только завтра.
        today = await new(WEDNESDAY)
        assert (today.sent_before, today.sent_due, today.sent_after) == (True, True, False)
        assert (today.who, today.text) == ("Иван", REPORT)
        # Срок завтра: «накануне» уже позади, «в срок» — впереди.
        tomorrow = await new(WEDNESDAY + DAY)
        assert (tomorrow.sent_before, tomorrow.sent_due) == (True, False)
        # Срок сегодня в 15:00, сейчас полдень: напоминание ещё придёт.
        timed = await new(WEDNESDAY, "15:00")
        assert (timed.sent_before, timed.sent_due, timed.due_time) == (True, False, "15:00")
        # Срок через три дня: впереди оба.
        later = await new(WEDNESDAY + 3 * DAY, "9:05")
        assert (later.sent_before, later.sent_due, later.due_time) == (False, False, "09:05")

        with pytest.raises(WaitingError, match="уже прошёл"):
            await new(WEDNESDAY - DAY)
        with pytest.raises(WaitingError, match="от кого"):
            await waiting.add(
                session, stored_user, who="  ", text=REPORT, due_date=WEDNESDAY, due_time=None,
                now=noon,
            )  # fmt: skip

        # Перенос срока считает напоминания заново, «жду ещё» — переносит на завтра.
        waiting.move(today, stored_user, WEDNESDAY + 4 * DAY, None, noon)
        assert (today.sent_before, today.sent_due) == (False, False)
        # «Жду ещё» нажимают и после срока, когда все три напоминания уже были: завтра бот
        # напомнит снова, а если ответа опять не будет — ещё раз спросит.
        today.sent_before = today.sent_due = today.sent_after = True
        waiting.wait_more(today, noon)
        assert today.due_date == WEDNESDAY + DAY
        assert waiting.pending(today, stored_user, at(WEDNESDAY + DAY, 12)) == "due"
        assert (today.sent_before, today.sent_due, today.sent_after) == (True, False, False)
        # В списке сначала то, у чего срок ближе.
        ids = [w.id for w in await waiting.list_open(session, USER_ID)]
        assert ids == [timed.id, today.id, tomorrow.id, later.id]


# --- ассистент ---


async def test_assistant_records_closes_and_moves_a_waiting(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    friday = now_for(user).date() + 3 * DAY
    llm.call(("add_waiting", {"who": "Иван", "what": REPORT, "due_date": friday.isoformat()})).say(
        "Записал: жду от Ивана отчёт. Напомню накануне и в день срока."
    )
    await tg.text("жду от Ивана отчёт о приходе товаров до пятницы")
    saved = llm.tool_results()[-1]
    assert saved["status"] == "saved" and saved["waiting"]["what"] == REPORT
    # Модель знает, когда придут напоминания: накануне и в срок, через час после утреннего.
    assert [moment[:16] for moment in saved["reminders"]] == [
        f"{(friday - DAY).isoformat()}T08:30", f"{friday.isoformat()}T08:30",
    ]  # fmt: skip
    answer = telegram.of("SendMessage")[-1]
    assert labels(answer) == ["⏳ Жду ответа"]  # кнопка следующего шага открывает список
    (row,) = await stored(deps)

    # Ожидание с id попадает в контекст: «Иван прислал» закрывается одним вызовом.
    llm.call(("update_waiting", {"waiting_id": row.id, "outcome": "received"})).say("Отметил.")
    await tg.text("Иван прислал отчёт")
    assert f"[{row.id}] до {friday.isoformat()} — {REPORT}" in llm.context(-2)
    assert llm.tool_results()[-1]["status"] == "received"
    assert (await stored(deps))[0].status == waiting.RECEIVED
    # Закрытого в контексте уже нет, и второй раз его не закрыть.
    llm.call(("update_waiting", {"waiting_id": row.id, "outcome": "dropped"})).say("Такого нет.")
    await tg.text("не жду")
    assert "ждёт ответа" not in llm.context(-2) and "error" in llm.tool_results()[-1]

    # Перенос срока и список.
    llm.call(
        ("add_waiting", {"who": "Маша", "what": "Маша должна прислать договор",
                         "due_date": friday.isoformat(), "due_time": "15:00"}),
    ).say("Записал.")  # fmt: skip
    await tg.text("Маша пришлёт договор к пятнице, к трём")
    masha = (await stored(deps))[-1]
    monday = friday + 3 * DAY
    llm.call(
        ("update_waiting", {"waiting_id": masha.id, "due_date": monday.isoformat()}),
        ("list_waiting", {}),
    ).say("Перенёс на понедельник.")
    await tg.text("перенеси на понедельник и покажи, чего я жду")
    moved, listed = llm.tool_results()[-2:]
    assert moved["status"] == "moved" and moved["waiting"]["due_date"] == monday.isoformat()
    assert listed["count"] == 1 and listed["waiting"][0]["who"] == "Маша"
    # Ни закрыть, ни перенести — просить нечего.
    llm.call(("update_waiting", {"waiting_id": masha.id})).say("Что сделать?")
    await tg.text("ожидание")
    assert "укажи outcome" in llm.tool_results()[-1]["error"]
    # Срок в прошлом модель не запишет.
    past = (now_for(user).date() - DAY).isoformat()
    llm.call(("add_waiting", {"who": "Пётр", "what": "Пётр должен ответить",
                              "due_date": past})).say("Срок уже прошёл.")  # fmt: skip
    await tg.text("жду Петра со вчера")
    assert "уже прошёл" in llm.tool_results()[-1]["error"]


async def test_waiting_is_recorded_in_one_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    deps.agent._quick_replies = True
    friday = (now_for(user).date() + 3 * DAY).isoformat()
    llm.call(("add_waiting", {"who": "Иван", "what": REPORT, "due_date": friday,
                              "finished": True, "reply": "Записал, напомню."}))  # fmt: skip
    await tg.text("жду от Ивана отчёт до пятницы")
    assert telegram.last_text == "Записал, напомню." and len(llm.requests) == 1
    assert len(await stored(deps)) == 1


# --- напоминания ---


async def test_reminders_come_with_buttons_and_answers_work(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    noon: dt.datetime,
) -> None:  # fmt: skip
    today = noon.date()
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00")  # тихих часов нет
    first = await add(deps, today + DAY)  # срок завтра: сегодня — «накануне»
    second = await add(deps, today, "11:00")  # срок сегодня в одиннадцать
    await add(deps, today + 5 * DAY)  # до этого ещё далеко
    assert await jobs.remind_waitings(deps) == 2
    before, due = telegram.of("SendMessage")[-2:]
    assert before.text == f"⏳ <b>Жду ответа — завтра</b>\n{REPORT}"
    assert labels(before) == ["✅ Уже получил"]
    assert due.text == f"⏳ <b>Жду ответа — сегодня к 11:00</b>\n{REPORT}"
    assert labels(due) == ["✅ Получил", "⏳ Жду ещё"]
    # Каждое напоминание — один раз.
    assert await jobs.remind_waitings(deps) == 0

    # «Жду ещё»: срок переезжает на завтра, сегодня бот больше не напоминает.
    await tg.click(buttons(due)[1].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("⏳ Жду дальше, напомню завтра.")
    moved = next(w for w in await stored(deps) if w.id == second)
    assert moved.due_date == today + DAY and moved.status == waiting.OPEN
    assert await jobs.remind_waitings(deps) == 0

    # «Получил» закрывает ожидание; повторное нажатие сообщает, что оно уже закрыто.
    await tg.click(buttons(before)[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("✅ Получено.")
    assert next(w for w in await stored(deps) if w.id == first).status == waiting.RECEIVED
    await tg.click(buttons(before)[0].callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Это ожидание уже закрыто."

    # Напоминание и ответ на него остаются в разговоре: ответить можно и словами.
    llm.say("Хорошо.")
    await tg.text("спасибо")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any(f"Напоминание об ожидании (id {first})" in note for note in notes)
    assert any("отметил, что получил" in note for note in notes)


async def test_overdue_waiting_is_asked_about_once(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User, noon: dt.datetime
) -> None:
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00")
    yesterday = noon.date() - DAY
    overdue = await add(deps, yesterday, sent_before=True, sent_due=True)
    assert await jobs.remind_waitings(deps) == 1
    question = telegram.of("SendMessage")[-1]
    assert question.text == f"⏳ <b>Срок был вчера</b>\n{REPORT}\n\nУже получил?"
    assert labels(question) == ["✅ Получил", "⏳ Жду ещё", "Больше не жду"]
    # Спрашивает один раз: дальше ожидание просто остаётся в списке.
    assert await jobs.remind_waitings(deps) == 0
    await tg.click(buttons(question)[2].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("👌 Больше не жду.")
    assert next(w for w in await stored(deps) if w.id == overdue).status == waiting.DROPPED


async def test_reminders_respect_quiet_hours_freezing_and_morning_time(
    deps: Deps, telegram: FakeTelegram, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = now_for(user)
    await add(deps, real.date())  # срок сегодня
    # Утро ещё не наступило: до «через час после утреннего сообщения» бот молчит.
    early = real.replace(hour=8, minute=29, second=0, microsecond=0)
    monkeypatch.setattr(jobs, "now_for", lambda _user: early)
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00")
    assert await jobs.remind_waitings(deps) == 0
    monkeypatch.setattr(jobs, "now_for", lambda _user: early + dt.timedelta(minutes=1))

    # Время пришло, но идут тихие часы — напоминание ждёт их конца.
    await edit_user(
        deps,
        quiet_start=(real - dt.timedelta(hours=1)).strftime("%H:%M"),
        quiet_end=(real + dt.timedelta(hours=1)).strftime("%H:%M"),
    )
    assert await jobs.remind_waitings(deps) == 0
    # Функция заморожена — тоже молчит, но данные на месте.
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00", frozen_features={"waiting": None})
    assert await jobs.remind_waitings(deps) == 0 and len(await stored(deps)) == 1
    await edit_user(deps, frozen_features=None)
    assert await jobs.remind_waitings(deps) == 1
    assert telegram.last_text.startswith("⏳ <b>Жду ответа — сегодня</b>")


# --- экран, утро, справочник ---


async def test_screen_lists_waitings_and_closes_them_in_place(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/waiting")
    assert telegram.last_text == waiting_view.EMPTY
    today = now_for(user).date()
    await add(deps, today + DAY, "15:00")
    await add(deps, today - DAY, sent_before=True, sent_due=True, sent_after=True)
    await tg.text("/waiting")
    screen = telegram.of("SendMessage")[-1]
    # Сначала то, у чего срок раньше; просроченное помечено.
    assert screen.text.startswith(
        f"⏳ <b>Жду ответа</b>\n\n• <b>вчера</b> — срок прошёл: {REPORT}\n"
        f"• <b>завтра к 15:00</b>: {REPORT}"
    )
    assert labels(screen) == ["✅ Иван", "✅ Иван"]
    await tg.click(buttons(screen)[0].callback_data)
    refreshed = telegram.of("EditMessageText")[-1]
    assert "срок прошёл" not in refreshed.text and labels(refreshed) == ["✅ Иван"]

    # Кнопка меню открывает тот же экран, а замороженная функция — отказ.
    assert WaitCb(action="got", waiting_id=7, screen=True).pack().startswith("wt:")
    await edit_user(deps, frozen_features={"waiting": None})
    await tg.text("/waiting")
    assert "заморожен" in telegram.last_text.lower()
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        await screens.send_screen(deps, session, stored_user, "waiting")
    assert "заморожен" in telegram.last_text.lower() and REPORT not in telegram.last_text


async def test_morning_message_names_what_is_awaited_today_and_tomorrow(
    deps: Deps, user: User
) -> None:
    today = now_for(user).date()
    await add(deps, today)
    await add(deps, today + DAY, "15:00")
    await add(deps, today + 6 * DAY)  # далеко — в утреннее сообщение не попадает
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        text = await views.morning(deps, session, stored_user)
        assert (
            f"⏳ <b>Жду ответа</b>\n• <b>сегодня</b>: {REPORT}\n• <b>завтра к 15:00</b>: {REPORT}"
        ) in text
        assert text.count(REPORT) == 2
        # У замороженной функции раздела нет.
        stored_user.frozen_features = {"waiting": None}
        assert "Жду ответа" not in await views.morning(deps, session, stored_user)


def test_waiting_is_a_regular_feature() -> None:
    feature = features.BY_KEY["waiting"]
    assert (feature.title, feature.opt_in) == ("Жду ответа", False)
    assert feature.tools == ("add_waiting", "list_waiting", "update_waiting")
    assert features.owner_of_command("waiting") is feature
    assert waiting_view.morning_block([], WEDNESDAY) is None
