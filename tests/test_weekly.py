"""Итоги недели: сборка сводки, команда /summary и отправка по воскресеньям."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app import features, menu
from app.bot import weekly
from app.bot.keyboards import ListCb, SettingsCb, WeeklyCb
from app.db.models import (
    Activity,
    Habit,
    HabitLog,
    ImportantDate,
    Note,
    Reminder,
    ShoppingItem,
    TodoItem,
    User,
    UserFact,
)
from app.deps import Deps
from app.scheduler import jobs
from app.services import lists
from app.timeutils import MONTHS_GEN, WEEKDAYS
from tests.conftest import TZ, USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

TOKYO = ZoneInfo(TZ)
# Воскресенье, 20:05 по Токио: итоги за неделю с понедельника 23-го по воскресенье 29-е.
SUNDAY = dt.datetime(2026, 11, 29, 20, 5, tzinfo=TOKYO)
MONDAY = dt.date(2026, 11, 23)

Clock = Callable[[dt.datetime], None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Ставит «сейчас» для расписания и сводки: воскресный вечер не дождаться в тесте."""

    def set_now(moment: dt.datetime) -> None:
        for module in (jobs, weekly):
            monkeypatch.setattr(module, "now_for", lambda _user: moment)

    return set_now


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


def at(day: int, hour: int = 12, minute: int = 0) -> dt.datetime:
    """Момент на неделе 23–29 ноября и вокруг неё, по времени пользователя."""
    return dt.datetime(2026, 11, 1, hour, minute, tzinfo=TOKYO) + dt.timedelta(days=day - 1)


async def stored_user(deps: Deps) -> User:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return user


async def edit_user(deps: Deps, **changes: Any) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        for name, value in changes.items():
            setattr(user, name, value)
        await session.commit()


async def seed_week(deps: Deps) -> None:
    """Неделя, за которую есть что подвести."""
    async with deps.db.session() as session:
        session.add_all(
            [
                TodoItem(
                    user_id=USER_ID, title="Оплатить <интернет>", is_done=True, done_at=at(24)
                ),
                TodoItem(user_id=USER_ID, title="Сдать отчёт", is_done=True, done_at=at(27)),
                # Сделано раньше этой недели — в итоги не входит.
                TodoItem(user_id=USER_ID, title="Старое дело", is_done=True, done_at=at(20)),
                TodoItem(user_id=USER_ID, title="Позвонить в банк", due_date=dt.date(2026, 11, 26)),
                TodoItem(user_id=USER_ID, title="Купить подарок", due_date=dt.date(2026, 12, 3)),
                TodoItem(user_id=USER_ID, title="Разобрать шкаф"),
                ShoppingItem(user_id=USER_ID, title="Молоко", is_done=True, done_at=at(25)),
                ShoppingItem(user_id=USER_ID, title="Хлеб", is_done=True, done_at=at(28)),
                ShoppingItem(user_id=USER_ID, title="Сыр", is_done=True, done_at=at(21)),
                ShoppingItem(user_id=USER_ID, title="Яйца"),
                Reminder(
                    user_id=USER_ID, text="Таблетки", fire_at=at(26), status="sent", sent_at=at(26)
                ),
                Reminder(
                    user_id=USER_ID,
                    kind="event",
                    text="Встреча",
                    fire_at=at(26),
                    status="sent",
                    sent_at=at(26),
                ),
                Note(user_id=USER_ID, text="Код от домофона", created_at=at(25)),
                UserFact(user_id=USER_ID, text="Не ест мясо", created_at=at(27)),
                UserFact(user_id=USER_ID, text="Давний факт", created_at=at(2)),
                ImportantDate(user_id=USER_ID, title="День рождения мамы", month=12, day=2),
                Activity(user_id=USER_ID, day=dt.date(2026, 11, 25), kind="text", count=12),
                Activity(user_id=USER_ID, day=dt.date(2026, 11, 27), kind="voice", count=3),
                Activity(
                    user_id=USER_ID,
                    day=dt.date(2026, 11, 27),
                    kind="command",
                    name="today",
                    count=9,
                ),
                Activity(user_id=USER_ID, day=dt.date(2026, 11, 20), kind="text", count=50),
            ]
        )
        exercise = Habit(user_id=USER_ID, title="Зарядка", created_at=at(10))
        reading = Habit(user_id=USER_ID, title="Чтение", created_at=at(28, 9))
        session.add_all([exercise, reading])
        await session.flush()
        for day in (23, 25, 27, 28, 29):
            session.add(HabitLog(habit_id=exercise.id, user_id=USER_ID, day=dt.date(2026, 11, day)))
        session.add(HabitLog(habit_id=reading.id, user_id=USER_ID, day=dt.date(2026, 11, 29)))
        await session.commit()


def seed_calendar(google: FakeGoogle) -> None:
    google.add_event("work@group", "Планёрка", at(24, 10), at(24, 11))
    google.add_event("work@group", "Созвон", at(26, 10), at(26, 11))
    google.add_event("work@group", "Демо", at(26, 15), at(26, 16, 30))
    google.add_event("family@group", "Ужин", at(26, 19), at(26, 20))
    google.add_event("family@group", "Отпуск", dt.date(2026, 11, 27), dt.date(2026, 11, 28))
    # Следующая неделя.
    google.add_event("work@group", "Отчёт директору", at(30, 9, 30), at(30, 10))
    google.add_event("family@group", "Врач", at(32, 15), at(32, 16))
    google.add_event("work@group", "Через две недели", at(40, 10), at(40, 11))


# --- когда приходят итоги ---


def test_summary_is_due_on_sunday_evening_and_a_day_after() -> None:
    assert weekly.anchor(SUNDAY) == SUNDAY.replace(minute=0)
    # За пять минут до срока «последнее воскресенье» — ещё прошлое.
    early = SUNDAY.replace(hour=19, minute=59)
    assert weekly.anchor(early) == SUNDAY.replace(minute=0) - dt.timedelta(days=7)
    assert weekly.anchor(SUNDAY + dt.timedelta(days=3)) == SUNDAY.replace(minute=0)

    user = User(id=1, timezone=TZ)
    assert weekly.is_due(user, SUNDAY)
    assert not weekly.is_due(user, early)
    # Бот был выключен в воскресенье вечером — итоги придут в течение суток, но не позже.
    assert weekly.is_due(user, SUNDAY + dt.timedelta(hours=23))
    assert not weekly.is_due(user, SUNDAY + dt.timedelta(hours=24))
    user.weekly_last_sent = SUNDAY.date()
    assert not weekly.is_due(user, SUNDAY)
    assert weekly.is_due(user, SUNDAY + dt.timedelta(days=7))


# --- содержание ---


async def test_summary_covers_the_week_section_by_section(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, clock: Clock,
    connected_user: User,
) -> None:  # fmt: skip
    await seed_week(deps)
    seed_calendar(google)
    clock(SUNDAY)

    await tg.text("/summary")
    shown = telegram.of("SendMessage")[-1]
    text = shown.text
    assert text.startswith("📊 <b>Итоги недели</b> · 23–29 ноября\n\n")
    assert (
        "✅ <b>Дела</b>\nСделано: 2\n• Оплатить &lt;интернет&gt;\n• Сдать отчёт\n"
        "Осталось: 3, из них просрочено: 1"
    ) in text
    assert "Старое дело" not in text
    # Зарядка отмечена 5 дней из 7; чтение завели только в субботу — считается с неё.
    assert "🔥 <b>Привычки</b>\n• Зарядка — 5 из 7 · серия 3 дня\n• Чтение — 1 из 2" in text
    # События на весь день времени не занимают и встречами не считаются.
    assert (
        "📅 <b>Календарь</b>\nСобытий: 4 — рабочих 3, семейных 1\nНа них ушло 4 ч 30 мин\n"
        "Самый плотный день — четверг (3)"
    ) in text
    assert "🛒 Куплено по списку: 2" in text
    assert "⏰ Сработало будильников и напоминаний: 1" in text
    assert "📝 Сохранил: заметок — 1, фактов о тебе — 1" in text
    assert (
        "🔭 <b>Впереди на неделе</b>\n🎂 День рождения мамы — через 3 дня, 2 декабря\n"
        "📅 Событий: 2, первое — пн 09:30 «Отчёт директору» (рабочий)\n✅ Дел со сроком: 1"
    ) in text
    assert text.endswith("💬 Сообщений мне за неделю: 15 (голосом 3)")
    # Итоги открыты по команде, а не приходят сами — под ними предложение получать их.
    (button,) = buttons(shown)
    assert button.callback_data == WeeklyCb(action="on").pack()
    assert WEEKDAYS[dt.date(2026, 11, 26).weekday()] == "четверг"


async def test_summary_skips_empty_and_frozen_sections(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, clock: Clock, user: User
) -> None:
    clock(SUNDAY)
    await tg.text("/summary")
    assert telegram.last_text == weekly.NOTHING

    # Одни сообщения боту — ещё не повод для итогов.
    async with deps.db.session() as session:
        session.add(Activity(user_id=USER_ID, day=dt.date(2026, 11, 24), kind="text", count=4))
        await session.commit()
    await tg.text("/summary")
    assert telegram.last_text == weekly.NOTHING

    await seed_week(deps)
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, ["habits", "todo", "dates"])
        await session.commit()
    await tg.text("/summary")
    text = telegram.last_text
    # Google не подключён — раздела календаря нет; замороженного тоже.
    for absent in ("Привычки", "Дела", "Календарь", "День рождения", "Дел со сроком"):
        assert absent not in text
    assert "🛒 Куплено по списку: 2" in text and "Впереди на неделе" not in text


async def test_done_items_cleared_from_the_list_still_count(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, clock: Clock, user: User
) -> None:
    await seed_week(deps)
    clock(SUNDAY)
    # Человек убирает отмеченное из обоих списков — кнопкой и словами.
    await tg.click(ListCb(kind="todo", action="clear").pack())
    llm.call(("remove_from_shopping_list", {"all_done": True})).say("Убрал купленное.")
    await tg.text("убери купленное из списка")
    assert llm.tool_results()[-1]["removed_done_count"] == 3

    await tg.text("/todo")
    assert "Оплатить" not in telegram.last_text and "Позвонить в банк" in telegram.last_text
    await tg.text("/shop")
    assert "Молоко" not in telegram.last_text and "Яйца" in telegram.last_text
    async with deps.db.session() as session:
        open_now = await lists.get_items(session, USER_ID, "todo", include_done=True)
        everything = await lists.get_items(
            session, USER_ID, "todo", include_done=True, include_hidden=True
        )
    assert len(open_now) == 3 and len(everything) == 6

    # Для итогов сделанное никуда не делось.
    await tg.text("/summary")
    text = telegram.last_text
    assert "Сделано: 2\n• Оплатить &lt;интернет&gt;\n• Сдать отчёт" in text
    assert "🛒 Куплено по списку: 2" in text

    # Убранная позиция не мешает добавить такую же заново.
    async with deps.db.session() as session:
        result = await lists.add_items(session, USER_ID, "shopping", [lists.NewItem("Молоко")])
        await session.commit()
    assert [item.title for item in result.added] == ["Молоко"]


async def test_period_label_across_months(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, clock: Clock, user: User
) -> None:
    async with deps.db.session() as session:
        session.add(TodoItem(user_id=USER_ID, title="Дело"))
        await session.commit()
    clock(SUNDAY + dt.timedelta(days=3))  # среда, 2 декабря
    await tg.text("/summary")
    assert telegram.last_text.startswith("📊 <b>Итоги недели</b> · 26 ноября – 2 декабря")
    assert MONTHS_GEN[11] == "декабря"


# --- отправка по воскресеньям ---


async def test_bot_offers_the_summary_once_and_sends_it_after_consent(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, clock: Clock, user: User
) -> None:
    await seed_week(deps)
    clock(SUNDAY.replace(hour=19, minute=59))
    assert await jobs.send_weekly_summaries(deps) == 0

    clock(SUNDAY)
    assert await jobs.send_weekly_summaries(deps) == 1
    offer = telegram.of("SendMessage")[-1]
    assert offer.text == weekly.OFFER
    assert [b.text for b in buttons(offer)] == ["📊 Присылать", "Не нужно"]
    stored = await stored_user(deps)
    assert (stored.weekly_enabled, stored.weekly_offered) == (False, True)
    assert stored.weekly_last_sent == SUNDAY.date()
    assert await jobs.send_weekly_summaries(deps) == 0  # предложение не повторяется

    # Согласие: подтверждение и сразу сами итоги — человек видит, на что согласился.
    telegram.clear()
    await tg._feed(
        {
            "callback_query": {
                "id": "offer",
                "from": tg._user(USER_ID),
                "chat_instance": "ci",
                "data": WeeklyCb(action="on").pack(),
                "message": tg._message(USER_ID, text=weekly.OFFER)
                | {"from": {"id": 42, "is_bot": True, "first_name": "Bot"}},
            }
        }
    )
    assert telegram.of("EditMessageText")[-1].text == weekly.OFFER_ACCEPTED
    assert telegram.of("SendMessage")[-1].text.startswith("📊 <b>Итоги недели</b> · 23–29 ноября")
    assert (await stored_user(deps)).weekly_enabled

    # Через неделю итоги приходят сами, один раз.
    telegram.clear()
    clock(SUNDAY + dt.timedelta(days=7))
    assert await jobs.send_weekly_summaries(deps) == 1
    sent = telegram.of("SendMessage")[-1]
    assert sent.text.startswith("📊 <b>Итоги недели</b> · 30 ноября – 6 декабря")
    assert sent.reply_markup is None
    assert await jobs.send_weekly_summaries(deps) == 0


async def test_sent_summary_is_part_of_the_conversation(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, clock: Clock, user: User
) -> None:
    await seed_week(deps)
    await edit_user(deps, weekly_enabled=True)
    # Бот был выключен в воскресенье — итоги приходят в понедельник, но за ту же неделю.
    clock(SUNDAY + dt.timedelta(hours=14))
    assert await jobs.send_weekly_summaries(deps) == 1
    assert telegram.last_text.startswith("📊 <b>Итоги недели</b> · 23–29 ноября")

    llm.say("Пять раз из семи.")
    await tg.text("сколько раз я делал зарядку?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("Зарядка — 5 из 7" in note for note in notes)


async def test_nothing_is_sent_or_offered_without_data_or_after_refusal(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, clock: Clock, user: User
) -> None:
    clock(SUNDAY)
    # Подводить нечего — молчим и предложение приберегаем до недели, когда будет что показать.
    assert await jobs.send_weekly_summaries(deps) == 0 and telegram.calls == []
    stored = await stored_user(deps)
    assert (stored.weekly_offered, stored.weekly_last_sent) == (False, SUNDAY.date())

    await seed_week(deps)
    async with deps.db.session() as session:
        session.add(TodoItem(user_id=USER_ID, title="Новое дело"))
        await session.commit()
    clock(SUNDAY + dt.timedelta(days=7))
    assert await jobs.send_weekly_summaries(deps) == 1
    assert telegram.last_text == weekly.OFFER

    # Предложение осталось без ответа — через неделю бот его не повторяет.
    telegram.clear()
    clock(SUNDAY + dt.timedelta(days=14))
    assert await jobs.send_weekly_summaries(deps) == 0 and telegram.calls == []

    await tg.click(WeeklyCb(action="off").pack())
    assert telegram.last_text == weekly.OFFER_DECLINED
    telegram.clear()
    clock(SUNDAY + dt.timedelta(days=21))
    assert await jobs.send_weekly_summaries(deps) == 0 and telegram.calls == []

    # Включённые итоги без данных тоже не приходят пустым сообщением.
    await edit_user(deps, weekly_enabled=True)
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, list(features.BY_KEY))
        await session.commit()
    clock(SUNDAY + dt.timedelta(days=28))
    assert await jobs.send_weekly_summaries(deps) == 0 and telegram.calls == []


# --- включение и выключение ---


async def test_summary_is_switched_in_settings_by_words_and_from_the_menu(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, clock: Clock, user: User
) -> None:
    await seed_week(deps)
    clock(SUNDAY)
    await tg.text("/settings")
    screen = telegram.of("SendMessage")[-1]
    assert "📊 Итоги недели: выключены" in screen.text
    assert "📊 Итоги недели: выкл" in [b.text for b in buttons(screen)]

    await tg.click(SettingsCb(action="weekly").pack())
    edited = telegram.of("EditMessageText")[-1]
    assert "📊 Итоги недели: по воскресеньям в 20:00" in edited.text
    stored = await stored_user(deps)
    # Человек решил сам — предлагать ему итоги бот уже не будет.
    assert (stored.weekly_enabled, stored.weekly_offered) == (True, True)

    llm.call(("update_settings", {"weekly_summary": False})).say("Отключил итоги недели.")
    await tg.text("не присылай итоги недели")
    assert llm.tool_results()[-1]["settings"]["weekly_summary"] == "off"
    assert not (await stored_user(deps)).weekly_enabled
    llm.call(("update_settings", {"weekly_summary": True})).say("Включил.")
    await tg.text("присылай итоги недели")
    assert llm.tool_results()[-1]["settings"]["weekly_summary"] == "sunday 20:00"

    # Итоги можно попросить словами и вынести кнопкой в меню.
    llm.call(("get_screen", {"screen": "summary"})).say("Вот итоги.")
    await tg.text("покажи итоги недели")
    shown = telegram.of("SendMessage")[-1]
    assert shown.text.startswith("📊 <b>Итоги недели</b>") and shown.reply_markup is None
    async with deps.db.session() as session:
        stored_now = await session.get(User, USER_ID)
        assert stored_now is not None
        menu.show(stored_now, ["summary"])
        await session.commit()
    await tg.text("📊 Итоги недели")
    assert telegram.last_text.startswith("📊 <b>Итоги недели</b>")
    assert MONDAY.weekday() == 0
