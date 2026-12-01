"""Кнопки следующего шага под ответами ассистента."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select

from app.bot.handlers.nextsteps import OUTDATED
from app.bot.keyboards import NewsCb, NextCb
from app.bot.nextsteps import PHRASES
from app.db.models import Activity, PendingAction, Reminder, User
from app.deps import Deps
from app.services import lists
from app.services.users import now_for
from tests.conftest import ADMIN_ID, USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle
from tests.fake_telegram_web import FakeChannels


def steps(method: Any) -> list[Any]:
    """Кнопки под сообщением; пустой список, если их нет."""
    markup = getattr(method, "reply_markup", None)
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def labels(method: Any) -> list[str]:
    return [button.text for button in steps(method)]


def answer(telegram: FakeTelegram, text: str) -> Any:
    return next(m for m in reversed(telegram.of("SendMessage")) if m.text == text)


async def edit_user(deps: Deps, **changes: Any) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        for name, value in changes.items():
            setattr(user, name, value)
        await session.commit()


async def counters(deps: Deps) -> dict[tuple[str, str], int]:
    async with deps.db.session() as session:
        rows = (await session.scalars(select(Activity))).all()
    return {(r.kind, r.name): r.count for r in rows if r.kind.startswith("hint")}


def tomorrow_at(user: User, hour: int) -> dt.datetime:
    day = now_for(user).date() + dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(hour, 0), now_for(user).tzinfo)


# --- событие: напомнить за час и отменить ---


async def test_created_event_offers_a_reminder_and_undo(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    start = tomorrow_at(connected_user, 15)
    llm.call(
        (
            "create_calendar_event",
            {"calendar": "family", "title": "Врач", "start": start.isoformat()},
        )
    ).say("Записал: врач завтра в 15:00 (семейный).")
    await tg.text("запиши врача на завтра в 15:00")
    reply = answer(telegram, "Записал: врач завтра в 15:00 (семейный).")
    assert labels(reply) == ["🔔 Напомнить за час", "↩️ Отменить"]
    remind, undo = steps(reply)

    # Напоминание — обычный будильник за час до начала; кнопка после нажатия пропадает.
    await tg.click(remind.callback_data)
    async with deps.db.session() as session:
        (alarm,) = (await session.scalars(select(Reminder))).all()
    assert alarm.text == "Через час: Врач" and alarm.kind == "alarm"
    assert alarm.fire_at == (start - dt.timedelta(hours=1)).astimezone(dt.UTC)
    toast = telegram.of("AnswerCallbackQuery")[-1]
    assert toast.text.startswith("Напомню завтра в 14:00") and not toast.show_alert
    # Двойное нажатие второй будильник не ставит.
    await tg.click(remind.callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].text.startswith("Уже напомню завтра в 14:00")
    async with deps.db.session() as session:
        assert len((await session.scalars(select(Reminder))).all()) == 1

    # Отмена удаляет событие из календаря сразу: кнопка и есть подтверждение.
    assert len(google.events["family@group"]) == 1
    await tg.click(undo.callback_data)
    assert google.events["family@group"] == {}
    assert telegram.last_text == "↩️ Отменил: Врач. В календаре его больше нет."
    await tg.click(undo.callback_data)
    late = telegram.of("AnswerCallbackQuery")[-1]
    assert late.text == OUTDATED and late.show_alert
    async with deps.db.session() as session:
        assert (await session.scalars(select(PendingAction))).all() == []

    # Ассистент знает, чем всё кончилось.
    llm.say("Событие отменено.")
    await tg.text("что с врачом?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("напоминание о событии «Врач» поставлено" in note for note in notes)
    assert any("событие «Врач» удалено из календаря" in note for note in notes)

    assert await counters(deps) == {
        ("hint", "remind_hour"): 1, ("hint", "undo_event"): 1,
        ("hint_click", "remind"): 2, ("hint_click", "undo"): 2,
    }  # fmt: skip


async def test_reminder_is_not_offered_when_it_makes_no_sense(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, connected_user: User
) -> None:
    # До события меньше часа — напоминать «за час» уже поздно.
    soon = now_for(connected_user) + dt.timedelta(minutes=40)
    llm.call(
        (
            "create_calendar_event",
            {"calendar": "work", "title": "Созвон", "start": soon.isoformat()},
        )
    ).say("Записал созвон.")
    await tg.text("запиши созвон через 40 минут")
    assert labels(answer(telegram, "Записал созвон.")) == ["↩️ Отменить"]

    # Бот и так напоминает о событиях за час.
    await edit_user(deps, reminder_lead_minutes=60)
    start = tomorrow_at(connected_user, 12)
    llm.call(
        ("create_calendar_event", {"calendar": "work", "title": "Обед", "start": start.isoformat()})
    ).say("Записал обед.")
    await tg.text("запиши обед завтра в 12")
    assert labels(answer(telegram, "Записал обед.")) == ["↩️ Отменить"]

    # Два события сразу — непонятно, какое отменять: кнопок нет.
    llm.call(
        ("create_calendar_event", {"calendar": "work", "title": "А", "start": start.isoformat()}),
        ("create_calendar_event", {"calendar": "work", "title": "Б", "start": start.isoformat()}),
    ).say("Записал оба.")
    await tg.text("запиши А и Б")
    assert steps(answer(telegram, "Записал оба.")) == []

    # Инструмент вернул ошибку — предлагать нечего.
    llm.call(
        ("create_calendar_event", {"calendar": "work", "title": "В", "start": start.isoformat(),
                                   "end": (start - dt.timedelta(hours=1)).isoformat()})
    ).say("Не получилось.")  # fmt: skip
    await tg.text("запиши В")
    assert steps(answer(telegram, "Не получилось.")) == []


async def test_old_button_explains_itself(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    for data in (
        NextCb(action="remind", ref="unknown").pack(),
        NextCb(action="undo", ref="unknown").pack(),
        NextCb(action="screen", ref="nowhere").pack(),
        NextCb(action="say", ref="nothing").pack(),
    ):
        await tg.click(data)
        alert = telegram.of("AnswerCallbackQuery")[-1]
        assert alert.text == OUTDATED and alert.show_alert


# --- экраны и готовые фразы ---


async def test_list_changes_offer_the_screen(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("add_to_shopping_list", {"items": [{"title": "молоко"}]})).say("Добавил молоко.")
    await tg.text("добавь молоко")
    reply = answer(telegram, "Добавил молоко.")
    assert labels(reply) == ["🛒 Список покупок"]
    await tg.click(steps(reply)[0].callback_data)
    assert "Список покупок" in telegram.last_text and "Молоко" in telegram.last_text

    llm.call(
        ("set_alarm", {"time": tomorrow_at(user, 7).isoformat(), "text": "Подъём"}),
        ("save_note", {"text": "Код от домофона 4815"}),
        ("add_important_date", {"title": "День рождения мамы", "month": 3, "day": 5}),
        ("start_habit_tracking", {"title": "Зарядка"}),
    ).say("Всё записал.")
    await tg.text("будильник на 7, запомни код, день рождения мамы 5 марта, хочу делать зарядку")
    # Ответ сразу о четырёх вещах: кнопки разделов были бы каждая про одну из них, поэтому
    # остаётся только действие над только что поставленным напоминанием.
    assert labels(answer(telegram, "Всё записал.")) == ["🔁 Сделать настойчивым"]

    # Несколько подсказок об одном — не больше трёх, от самой уместной.
    llm.call(
        ("set_alarm", {"time": tomorrow_at(user, 8).isoformat(), "text": "Таблетки"}),
    ).say("Напомню.")
    await tg.text("напомни завтра в 8 про таблетки")
    assert labels(answer(telegram, "Напомню.")) == ["🔁 Сделать настойчивым", "⏰ Все будильники"]

    # Инструмент вернул ошибку (время уже прошло) — будильника нет, и кнопки к нему тоже.
    past = (now_for(user) - dt.timedelta(hours=1)).isoformat()
    llm.call(("set_alarm", {"time": past, "text": "Поздно"})).say("Это время уже прошло.")
    await tg.text("поставь будильник на час назад")
    assert "уже прошло" in llm.tool_results()[-1]["error"]
    assert steps(answer(telegram, "Это время уже прошло.")) == []

    # Обычный разговор и чтение списков подсказок не дают.
    llm.call(("get_shopping_list", {})).say("В списке молоко.")
    await tg.text("что купить?")
    assert steps(answer(telegram, "В списке молоко.")) == []
    llm.say("Привет!")
    await tg.text("привет")
    assert steps(answer(telegram, "Привет!")) == []


async def test_section_button_only_when_the_answer_is_about_that_section(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    # Ответ целиком о заметке — кнопка раздела на месте.
    llm.call(("save_note", {"text": "Код от домофона 4815"})).say("Записал код.")
    await tg.text("запомни код от домофона 4815")
    assert labels(answer(telegram, "Записал код.")) == ["📝 Заметки"]

    # Ответ целиком о почте — кнопка открывает тот же экран, что и в меню.
    google.add_message("Банк <bank@example.com>", "Выписка за ноябрь", "текст письма")
    llm.call(("get_unread_emails", {})).say("Одно письмо от банка.")
    await tg.text("что на почте?")
    reply = answer(telegram, "Одно письмо от банка.")
    assert labels(reply) == ["📬 Почта"]
    await tg.click(steps(reply)[0].callback_data)
    assert "Выписка за ноябрь" in telegram.last_text

    # Ответ сразу о расписании, заметке и почте: заметка и почта здесь — одно из многого.
    today = now_for(connected_user).date().isoformat()
    llm.call(
        ("get_calendar_events", {"date_from": today}),
        ("save_note", {"text": "Идея для подарка: термос"}),
        ("get_unread_emails", {}),
    ).say("Вот расписание, заметку записал, писем одно.")
    await tg.text("что по расписанию, запиши заметку и покажи почту")
    assert steps(answer(telegram, "Вот расписание, заметку записал, писем одно.")) == []

    # Чтение в том же разделе кнопке не мешает: ответ по-прежнему об одном.
    llm.call(
        ("add_to_shopping_list", {"items": [{"title": "сыр"}]}), ("get_shopping_list", {})
    ).say("Добавил сыр, в списке только он.")
    await tg.text("добавь сыр и покажи список")
    assert labels(answer(telegram, "Добавил сыр, в списке только он.")) == ["🛒 Список покупок"]

    # Действие над только что сделанным остаётся и в составном ответе, кнопка раздела — нет.
    start = tomorrow_at(connected_user, 15)
    llm.call(
        ("create_calendar_event", {"calendar": "family", "title": "Врач",
                                   "start": start.replace(tzinfo=None).isoformat()}),
        ("add_to_shopping_list", {"items": [{"title": "бахилы"}]}),
    ).say("Записал врача и добавил бахилы.")  # fmt: skip
    await tg.text("запиши врача на завтра в 15 и добавь бахилы")
    assert labels(answer(telegram, "Записал врача и добавил бахилы.")) == [
        "🔔 Напомнить за час", "↩️ Отменить",
    ]  # fmt: skip


async def test_third_todo_offers_to_plan_the_day(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, connected_user: User
) -> None:
    llm.call(("add_todo", {"items": [{"title": "Оплатить интернет"}]})).say("Добавил дело.")
    await tg.text("добавь дело: оплатить интернет")
    assert labels(answer(telegram, "Добавил дело.")) == ["✅ Список дел"]

    async with deps.db.session() as session:
        await lists.add_items(session, USER_ID, "todo", [lists.NewItem("Позвонить в банк")])
        await session.commit()
    llm.call(("add_todo", {"items": [{"title": "Сдать отчёт"}]})).say("Добавил третье дело.")
    await tg.text("добавь дело: сдать отчёт")
    reply = answer(telegram, "Добавил третье дело.")
    assert labels(reply) == ["🗓 Разложить по времени"]

    # Кнопка говорит ассистенту готовую фразу от имени человека.
    llm.say("Сначала посмотрю свободные окна.")
    await tg.click(steps(reply)[0].callback_data)
    assert llm.said()["content"] == PHRASES["plan"]
    echo, reply_to_phrase = telegram.of("SendMessage")[-2:]
    assert echo.text == f"▶️ <i>{PHRASES['plan']}</i>"
    assert reply_to_phrase.text == "Сначала посмотрю свободные окна."

    # Без подключённого Google раскладывать дела некуда — остаётся кнопка списка.
    llm.call(("add_todo", {"items": [{"title": "Дело"}]})).say("Добавил.")
    await tg.text("добавь дело", user_id=ADMIN_ID)
    assert labels(telegram.sent_to(ADMIN_ID)[-1]) == ["✅ Список дел"]


async def test_todays_plans_offer_tomorrow(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, connected_user: User
) -> None:
    today = now_for(connected_user).date().isoformat()
    llm.call(("get_calendar_events", {"date_from": today})).say("Сегодня событий нет.")
    await tg.text("какие у меня сегодня планы?")
    reply = answer(telegram, "Сегодня событий нет.")
    assert labels(reply) == ["🌅 А завтра?"]
    await tg.click(steps(reply)[0].callback_data)
    assert "Завтра" in telegram.last_text

    tomorrow = (now_for(connected_user).date() + dt.timedelta(days=1)).isoformat()
    llm.call(("get_calendar_events", {"date_from": tomorrow})).say("Завтра событий нет.")
    await tg.text("а что завтра?")
    assert steps(answer(telegram, "Завтра событий нет.")) == []


async def test_question_with_buttons_gets_no_second_row(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    start = tomorrow_at(connected_user, 10)
    event_id = google.add_event("work@group", "Созвон", start, start + dt.timedelta(hours=1))
    llm.call(
        ("add_to_shopping_list", {"items": [{"title": "хлеб"}]}),
        ("delete_calendar_event", {"calendar": "work", "event_id": event_id}),
    ).say("Хлеб добавил. Отменить созвон?")
    await tg.text("добавь хлеб и отмени созвон")
    assert steps(answer(telegram, "Хлеб добавил. Отменить созвон?")) == []


async def test_added_channels_offer_the_digest_button(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    user: User,
) -> None:  # fmt: skip
    site.add_channel("ru2ch", "Ньюсач/Двач")
    site.add_post("ru2ch", "Новость")
    llm.call(("add_news_channels", {"channels": ["@ru2ch"]})).say("Добавил канал.")
    await tg.text("хочу новости из @ru2ch")
    reply = answer(telegram, "Добавил канал.")
    assert labels(reply) == ["📰 Сводка сейчас"]
    # Это та же кнопка, что на экране /news: сводка запускается только нажатием.
    assert steps(reply)[0].callback_data == NewsCb(action="digest").pack()
    assert "кнопкой «Сводка сейчас» под твоим ответом" in llm.tool_results()[-1]["note"]
