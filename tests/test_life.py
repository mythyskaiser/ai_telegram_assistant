"""Память о пользователе, важные даты, привычки, погода, план дня, утро и вечер."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text

from app.bot.keyboards import DateCb, EveningCb, FactCb, HabitCb
from app.db.base import Database
from app.db.models import Habit, ImportantDate, PendingAction, TodoItem, User, UserFact
from app.deps import Deps
from app.errors import AssistantError
from app.llm.agent import AgentReply
from app.scheduler import jobs
from app.services import dates, facts, habits, lists, users
from app.services.users import now_for
from app.timeutils import get_tz, utcnow
from app.weather import WeatherService
from tests.conftest import DEFAULT_TOOLS, USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle
from tests.fake_weather import FakeWeather

TOKYO = get_tz("Asia/Tokyo")


def today() -> dt.date:
    return utcnow().astimezone(TOKYO).date()


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


def block(title: str, start: str, minutes: int, calendar: str) -> dict[str, Any]:
    """Блок плана дня в том виде, в каком его присылает модель."""
    return {"title": title, "start": start, "duration_minutes": minutes, "calendar": calendar}


async def ask(deps: Deps, text_: str) -> AgentReply:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return await deps.agent.run(session, user, text_)


async def edit_user(deps: Deps, **changes: Any) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        for name, value in changes.items():
            setattr(user, name, value)
        await session.commit()


async def set_city(deps: Deps) -> None:
    await edit_user(deps, city="Токио", latitude=35.6895, longitude=139.69171)


# --- сервисы ---


def test_next_occurrence_of_yearly_date() -> None:
    assert dates.next_occurrence(3, 5, dt.date(2026, 3, 1)) == dt.date(2026, 3, 5)
    assert dates.next_occurrence(3, 5, dt.date(2026, 3, 5)) == dt.date(2026, 3, 5)  # сегодня
    assert dates.next_occurrence(3, 5, dt.date(2026, 3, 6)) == dt.date(2027, 3, 5)
    # 29 февраля в обычный год отмечается 28-го, в високосный — в свой день.
    assert dates.next_occurrence(2, 29, dt.date(2027, 1, 10)) == dt.date(2027, 2, 28)
    assert dates.next_occurrence(2, 29, dt.date(2028, 1, 10)) == dt.date(2028, 2, 29)
    with pytest.raises(ValueError):
        dates.validate(2, 30)


async def test_date_reminders_week_three_days_day_and_same_day(deps: Deps, user: User) -> None:
    base = today()
    async with deps.db.session() as session:
        for offset in (0, 1, 2, 3, 7, 8, 40):
            day = base + dt.timedelta(days=offset)
            await dates.add(
                session, USER_ID, title=f"Через {offset}", month=day.month, day=day.day, year=1990
            )
        remind = await dates.to_remind(session, USER_ID, base)
        assert [u.days_left for u in remind] == [0, 1, 3, 7]
        assert remind[0].years == base.year - 1990
        everything = await dates.upcoming(session, USER_ID, base)
        assert [u.days_left for u in everything] == [0, 1, 2, 3, 7, 8, 40]


def test_habit_streak_counts_consecutive_days() -> None:
    now = dt.date(2026, 11, 28)

    def days(*offsets: int) -> set[dt.date]:
        return {now - dt.timedelta(days=o) for o in offsets}

    assert habits.count_streak(set(), now) == 0
    assert habits.count_streak(days(0), now) == 1
    assert habits.count_streak(days(0, 1, 2), now) == 3
    # Сегодня ещё не отмечено — серия не обрывается, считается по вчерашний день.
    assert habits.count_streak(days(1, 2, 3), now) == 3
    assert habits.count_streak(days(2, 3), now) == 0  # вчера пропущено
    assert habits.count_streak(days(0, 2, 3), now) == 1


async def test_habits_are_user_defined_and_toggle_by_day(deps: Deps, user: User) -> None:
    now = today()
    async with deps.db.session() as session:
        habit, created = await habits.add(session, USER_ID, "зарядка", "7:15")
        assert (created, habit.title, habit.reminder_time) == (True, "Зарядка", "07:15")
        _, created_again = await habits.add(session, USER_ID, "ЗАРЯДКА")
        assert created_again is False
        with pytest.raises(ValueError):
            await habits.add(session, USER_ID, "Чтение", "25:00")

        for offset in (1, 2):
            await habits.set_done(session, habit, now - dt.timedelta(days=offset))
        (state,) = await habits.states(session, USER_ID, now)
        assert (state.done_today, state.streak) == (False, 2)
        assert await habits.toggle(session, USER_ID, habit.id, now) == (habit, True)
        (state,) = await habits.states(session, USER_ID, now)
        assert (state.done_today, state.streak) == (True, 3)
        assert await habits.toggle(session, 999, habit.id, now) is None  # чужая привычка

        found = await habits.resolve(session, USER_ID, names=["зарядку", "бег"])
        assert [h.title for h in found.found] == ["Зарядка"] and found.missing == ["бег"]


async def test_facts_are_deduplicated_and_limited(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        first, created = await facts.add(session, USER_ID, "Жену зовут  Аня")
        assert created and first.text == "Жену зовут Аня"
        _, created = await facts.add(session, USER_ID, "жену зовут аня")
        assert created is False
        for index in range(facts.MAX_FACTS - 1):
            await facts.add(session, USER_ID, f"Факт номер {index}")
        with pytest.raises(facts.MemoryFull):
            await facts.add(session, USER_ID, "Лишний факт")
        assert await facts.remove(session, 999, first.id) is None
        assert await facts.remove(session, USER_ID, first.id) is first


def test_quiet_hours_and_daily_times() -> None:
    user = User(id=1, timezone="Asia/Tokyo", quiet_start="23:00", quiet_end="07:00")

    def at(hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime(2026, 11, 28, hour, minute, tzinfo=TOKYO)

    assert users.in_quiet_hours(user, at(23, 30)) and users.in_quiet_hours(user, at(6, 59))
    assert not users.in_quiet_hours(user, at(7)) and not users.in_quiet_hours(user, at(22, 59))
    users.set_quiet_hours(user, "13:00–14:30")
    assert users.in_quiet_hours(user, at(13, 30)) and not users.in_quiet_hours(user, at(15))
    users.set_quiet_hours(user, "off")
    assert not users.in_quiet_hours(user, at(3))
    with pytest.raises(ValueError):
        users.set_quiet_hours(user, "ночью")

    users.set_evening(user, "22:30")
    assert (user.evening_enabled, user.evening_time) == (True, "22:30")
    users.set_evening(user, "off")
    assert user.evening_enabled is False


def test_greeting_follows_time_of_day() -> None:
    from app.bot.views import greeting

    assert [greeting(h) for h in (4, 5, 11, 12, 13, 17, 18, 22, 23)] == [
        "🌙 Доброй ночи", "🌅 Доброе утро", "🌅 Доброе утро", "☀️ Добрый день", "☀️ Добрый день",
        "☀️ Добрый день", "🌆 Добрый вечер", "🌆 Добрый вечер", "🌙 Доброй ночи",
    ]  # fmt: skip


def test_scheduled_messages_inside_quiet_hours_are_flagged() -> None:
    user = User(
        id=1, timezone="Asia/Tokyo", digest_enabled=True, digest_time="13:00",
        evening_enabled=True, evening_time="21:00", quiet_start="03:00", quiet_end="10:00",
    )  # fmt: skip
    assert users.schedule_conflicts(user) == []  # сообщение в 13:00, тихие часы до 10:00
    user.digest_time = "07:30"
    assert users.schedule_conflicts(user) == ["утреннее сообщение в 07:30"]
    user.quiet_start, user.quiet_end = "20:00", "08:00"  # через полночь
    assert users.schedule_conflicts(user) == [
        "утреннее сообщение в 07:30", "вечерние итоги в 21:00",
    ]  # fmt: skip
    user.digest_enabled = user.evening_enabled = False
    assert users.schedule_conflicts(user) == []


def test_quiet_hours_can_differ_by_weekday() -> None:
    """«На выходных тихий час с 2 до 10», в остальные дни — основной график 23:00–07:00."""
    user = User(id=1, timezone="Asia/Tokyo", quiet_start="23:00", quiet_end="07:00")
    users.set_quiet_hours(user, "02:00-10:00", ["sat", "sun"])
    assert (user.quiet_start, user.quiet_end) == ("23:00", "07:00")  # основной график не тронут
    assert users.quiet_hours_text(user) == "23:00–07:00; сб, вс — 02:00–10:00"

    def quiet(day: int, hour: int, minute: int = 0) -> bool:
        # 23 ноября 2026 года — понедельник.
        moment = dt.datetime(2026, 11, 23 + day, hour, minute, tzinfo=TOKYO)
        assert moment.weekday() == day
        return users.in_quiet_hours(user, moment)

    mon, thu, fri, sat, sun = 0, 3, 4, 5, 6
    # Будни: с 23:00 накануне до 07:00.
    assert quiet(thu, 23, 30) and quiet(fri, 6, 59) and not quiet(fri, 7) and not quiet(fri, 12)
    # В ночь на субботу тихие часы начинаются только в 02:00 и длятся до 10:00.
    assert not quiet(fri, 23, 30) and not quiet(sat, 1, 59)
    assert quiet(sat, 2) and quiet(sat, 9, 59) and not quiet(sat, 10)
    assert not quiet(sat, 23, 30) and quiet(sun, 5) and not quiet(sun, 10)
    # В ночь на понедельник снова основной график.
    assert quiet(sun, 23, 30) and quiet(mon, 6) and not quiet(mon, 7)

    users.set_quiet_hours(user, "off", ["sun"])  # в воскресенье тихих часов нет
    assert not quiet(sun, 5) and quiet(sat, 5)
    assert users.quiet_hours_text(user) == "23:00–07:00; сб — 02:00–10:00; вс — нет"
    users.set_quiet_hours(user, "default", ["sat", "sun"])  # вернуть к основному
    assert user.quiet_overrides is None and quiet(fri, 23, 30) and quiet(sat, 6)

    with pytest.raises(ValueError):
        users.set_quiet_hours(user, "02:00-10:00", ["выходные"])
    with pytest.raises(ValueError):
        users.set_quiet_hours(user, "default")


async def test_weather_service_parses_forecast(weather: FakeWeather) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(weather.handle)) as http:
        service = WeatherService(http)
        place = await service.find_place("Москва")
        assert place is not None
        assert (place.name, place.timezone) == ("Москва", "Europe/Moscow")
        assert await service.find_place("Абракадабраград") is None

        first, second = await service.forecast(35.69, 139.69, "Asia/Tokyo", days=2)
        assert first.day == today()
        # Ветер приходит в км/ч и переводится в м/с: 18 км/ч = 5 м/с.
        assert first.summary() == "+8…+15°, переменная облачность, осадки 20%, ветер до 5 м/с"
        assert not first.rain_likely and second.rain_likely and second.description == "дождь"

        weather.fail_with = 429
        with pytest.raises(AssistantError, match="недоступен"):
            await service.forecast(35.69, 139.69, "Asia/Tokyo")


# --- инструменты ---


async def test_assistant_remembers_facts_and_uses_them(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    llm.call(("remember_fact", {"fact": "Жену зовут Аня"})).say("Запомнил!")
    reply = await ask(deps, "мою жену зовут Аня")
    assert [f.text for f in reply.saved_facts] == ["Жену зовут Аня"]
    fact_id = reply.saved_facts[0].fact_id

    # В следующем разговоре факт уже в системном сообщении, а повтор не сохраняется дважды.
    llm.call(("remember_fact", {"fact": "жену зовут аня"})).say("Я помню")
    reply = await ask(deps, "напомню: жену зовут Аня")
    assert f"[{fact_id}] Жену зовут Аня" in llm.context()
    assert reply.saved_facts == [] and llm.tool_results()[-1]["status"] == "already_known"

    llm.call(("forget_fact", {"fact_id": fact_id}), ("forget_fact", {"fact_id": 999})).say("Ок")
    await ask(deps, "забудь про жену")
    forgotten, missing = llm.tool_results()[-2:]
    assert forgotten["status"] == "forgotten" and "не найден" in missing["error"]
    async with deps.db.session() as session:
        assert await facts.list_all(session, USER_ID) == []


async def test_important_date_tools(deps: Deps, user: User, llm: FakeLLM) -> None:
    soon = today() + dt.timedelta(days=3)
    llm.call(
        ("add_important_date", {
            "title": "День рождения мамы", "month": soon.month, "day": soon.day, "year": 1966,
        }),
        ("add_important_date", {"title": "Нет такого дня", "month": 2, "day": 31}),
        ("list_important_dates", {}),
    ).say("Записал")  # fmt: skip
    await ask(deps, "день рождения мамы через три дня, она 1966 года")
    added, invalid, listed = llm.tool_results()
    assert added["date"]["days_left"] == 3 and added["reminders_days_before"] == [7, 3, 1, 0]
    assert added["date"]["turns_years"] == soon.year - 1966
    assert "нет такой даты" in invalid["error"]
    assert listed["count"] == 1


async def test_habit_tools(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(
        ("start_habit_tracking", {"title": "зарядка", "reminder_time": "07:15"}),
        ("start_habit_tracking", {"title": "читать 20 минут", "reminder_time": ""}),
    ).say("Завёл")
    await ask(deps, "хочу каждый день делать зарядку в 7:15 и читать")
    assert [r["habit"]["title"] for r in llm.tool_results()] == ["Зарядка", "Читать 20 минут"]

    llm.call(("mark_habit_done", {"names": ["зарядку", "бег"]})).say("Отметил")
    await ask(deps, "сделал зарядку и пробежку")
    result = llm.tool_results()[-1]
    assert result["marked"] == [
        {
            "id": 1,
            "title": "Зарядка",
            "done_today": True,
            "streak_days": 1,
            "reminder_time": "07:15",
        }
    ]
    assert result["not_found"] == ["бег"]

    llm.call(("remove_habit", {"names": ["читать"]}), ("list_habits", {})).say("Убрал")
    await ask(deps, "убери привычку читать")
    removed, listed = llm.tool_results()[-2:]
    assert removed["removed"] == ["Читать 20 минут"] and listed["count"] == 1


async def test_city_sets_timezone_and_weather_tool(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(("get_weather", {})).say("Не знаю город")
    await ask(deps, "какая погода?")
    assert "update_settings" in llm.tool_results()[0]["error"]

    llm.call(
        ("update_settings", {"city": "Москва"}),
        ("update_settings", {"city": "Абракадабраград"}),
    ).say("Готово")
    await ask(deps, "я в Москве")
    ok, unknown = llm.tool_results()[-2:]
    assert ok["settings"]["city"] == "Москва"
    assert ok["settings"]["timezone"].startswith("Europe/Moscow")
    assert "не нашёл город" in unknown["error"]
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        assert (stored.city, stored.timezone, round(stored.latitude or 0)) == (
            "Москва", "Europe/Moscow", 56,
        )  # fmt: skip

    llm.call(("get_weather", {"days": 2}), ("get_weather", {"days": 1, "city": "Сочи"})).say("+8")
    await ask(deps, "какая погода у меня и в Сочи?")
    mine, sochi = llm.tool_results()[-2:]
    assert mine["city"] == "Москва" and len(mine["forecast"]) == 2
    assert mine["forecast"][1]["conditions"] == "дождь"
    assert mine["forecast"][1]["precipitation_probability_percent"] == 80
    assert sochi["city"] == "Сочи" and len(sochi["forecast"]) == 1


async def test_any_time_for_morning_message_and_quiet_hours_warning(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User, llm: FakeLLM
) -> None:
    # «Утреннее сообщение в 13 дня, тихие часы с 3 ночи до 10 утра» — допустимо, без замечаний.
    llm.call(("update_settings", {"digest_time": "13:00", "quiet_hours": "03:00-10:00"})).say("Ок")
    await ask(deps, "утреннее сообщение в 13 дня, тихий час с 3 ночи до 10 утра")
    result = llm.tool_results()[-1]
    assert result["settings"]["morning_message"] == "13:00"
    assert result["settings"]["quiet_hours"] == "03:00-10:00" and "warning" not in result

    # А вот сообщение, назначенное на тихие часы, придёт всё равно — об этом предупреждаем.
    llm.call(("update_settings", {"digest_time": "07:30"})).say("Предупреждаю")
    await ask(deps, "верни утреннее сообщение на 7:30")
    warning = llm.tool_results()[-1]["warning"]
    assert "утреннее сообщение в 07:30" in warning and "03:00–10:00" in warning

    # О совпадении сказано один раз: при посторонней смене настроек оно не повторяется.
    llm.call(("update_settings", {"mail_alerts": False})).say("Выключил")
    await ask(deps, "не пиши мне про письма")
    assert "warning" not in llm.tool_results()[-1]
    # А новое совпадение — вечерние итоги тоже попали в тихие часы — называется, и только оно.
    llm.call(("update_settings", {"evening_time": "04:00"})).say("Предупреждаю")
    await ask(deps, "итоги дня присылай в 4 утра")
    warning = llm.tool_results()[-1]["warning"]
    assert "вечерние итоги в 04:00" in warning and "утреннее сообщение" not in warning
    llm.call(("update_settings", {"evening_time": "21:00"})).say("Вернул")
    await ask(deps, "верни итоги на 21:00")

    await tg.text("/settings")
    shown = telegram.last_text
    assert "Тихие часы: 03:00–10:00" in shown
    assert "⚠️ В тихие часы попадает утреннее сообщение в 07:30" in shown


async def test_quiet_hours_for_weekends_via_assistant(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User, llm: FakeLLM
) -> None:
    llm.call(
        ("update_settings", {"quiet_hours": "02:00-10:00", "quiet_hours_days": ["sat", "sun"]})
    ).say("Готово")
    await ask(deps, "на выходных хочу тихий час чуть дольше, с 2 до 10")
    settings = llm.tool_results()[-1]["settings"]
    assert settings["quiet_hours"] == "23:00-07:00"
    assert settings["quiet_hours_by_day"] == {"sat": "02:00-10:00", "sun": "02:00-10:00"}

    await tg.text("/settings")
    assert "Тихие часы: 23:00–07:00; сб, вс — 02:00–10:00" in telegram.last_text
    # Утреннее сообщение в 07:30 в выходные попадает в тихие часы — предупреждение с днями.
    assert "утреннее сообщение в 07:30 (сб, вс)" in telegram.last_text

    llm.call(
        ("update_settings", {"quiet_hours": "default", "quiet_hours_days": ["sat"]}),
        ("update_settings", {"quiet_hours_days": ["sun"]}),
    ).say("Вернул")
    await ask(deps, "в субботу верни как обычно")
    restored, incomplete = llm.tool_results()[-2:]
    assert restored["settings"]["quiet_hours_by_day"] == {"sun": "02:00-10:00"}
    assert "quiet_hours" in incomplete["error"]


async def test_recurring_events(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    llm.call(
        ("create_calendar_event", {
            "calendar": "work", "title": "Планёрка", "start": "2027-03-09T10:00",
            "repeat": "weekly",
        }),
        ("create_calendar_event", {
            "calendar": "family", "title": "Курс", "start": "2027-03-09T19:00",
            "repeat": "weekdays", "repeat_until": "2027-03-31",
        }),
    ).say("Записал")  # fmt: skip
    await ask(deps, "каждый вторник в 10 планёрка, и курс по будням до конца марта")
    weekly, weekdays = llm.tool_results()
    assert weekly["repeat"] == "weekly"
    (stored,) = google.events["work@group"].values()
    assert stored["recurrence"] == ["RRULE:FREQ=WEEKLY"]
    (course,) = google.events["family@group"].values()
    # 31 марта 23:59:59 по Токио — это 14:59:59 UTC.
    assert course["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;UNTIL=20270331T145959Z"]
    assert weekdays["status"] == "created"


async def test_overlapping_events_are_reported(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    def at(hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime(2027, 3, 10, hour, minute, tzinfo=TOKYO)

    google.add_event("work@group", "Созвон", at(10), at(11))
    llm.call(
        ("create_calendar_event", {
            "calendar": "family", "title": "Врач", "start": "2027-03-10T10:30",
        }),
        ("create_calendar_event", {
            "calendar": "family", "title": "Обед", "start": "2027-03-10T13:00",
        }),
    ).say("Записал, но есть пересечение")  # fmt: skip
    await ask(deps, "запиши врача на 10:30 и обед на 13:00")
    doctor, lunch = llm.tool_results()
    assert [c["title"] for c in doctor["conflicts"]] == ["Созвон"]
    assert doctor["conflicts"][0]["calendar_title"] == "рабочий" and "warning" in doctor
    assert "conflicts" not in lunch

    # При переносе событие не считается пересекающимся само с собой.
    llm.call(
        ("update_calendar_event", {
            "calendar": "family", "event_id": lunch["event"]["id"], "start": "2027-03-10T13:30",
        }),
        ("update_calendar_event", {
            "calendar": "family", "event_id": lunch["event"]["id"], "start": "2027-03-10T10:45",
        }),
    ).say("Перенёс")  # fmt: skip
    await ask(deps, "перенеси обед")
    free, busy = llm.tool_results()[-2:]
    assert "conflicts" not in free
    assert sorted(c["title"] for c in busy["conflicts"]) == ["Врач", "Созвон"]


async def test_day_plan_is_validated_and_waits_for_confirmation(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    tomorrow = today() + dt.timedelta(days=1)
    start = dt.datetime.combine(tomorrow, dt.time(10), TOKYO)
    google.add_event("work@group", "Созвон", start, start + dt.timedelta(hours=1))

    def plan(*blocks: tuple[str, str, int, str]) -> tuple[str, dict[str, Any]]:
        return "propose_day_plan", {
            "date": tomorrow.isoformat(),
            "blocks": [
                {"title": t, "start": s, "duration_minutes": d, "calendar": c}
                for t, s, d, c in blocks
            ],
        }

    llm.call(
        plan(("Отчёт", "10:30", 60, "work")),  # пересекается с созвоном
        plan(("Отчёт", "12:00", 60, "work"), ("Аптека", "12:30", 30, "family")),  # друг с другом
        plan(("Отчёт", "12:00", 60, "work"), ("Аптека", "13:15", 30, "family")),
    ).say("Смотри план")
    reply = await ask(deps, "разложи дела на завтра")
    with_event, with_each_other, accepted = llm.tool_results()
    assert "пересекается с событием «Созвон»" in with_event["error"]
    assert "«Отчёт» и «Аптека» пересекаются" in with_each_other["error"]
    assert accepted["status"] == "awaiting_user_confirmation"

    (confirmation,) = reply.confirmations
    assert "• 12:00–13:00 — Отчёт (рабочий)" in confirmation.text
    assert "• 13:15–13:45 — Аптека (семейный)" in confirmation.text
    assert confirmation.yes_label == "✅ Применить план"
    assert len(google.events["work@group"]) == 1  # в календарь пока ничего не добавлено


# --- бот ---


async def test_saved_fact_is_shown_and_can_be_forgotten(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("remember_fact", {"fact": "Не ест мясо"})).say("Учту!")
    await tg.text("кстати, я не ем мясо")
    assert telegram.texts[-2:] == ["Учту!", "🧠 Запомнил: <i>Не ест мясо</i>"]
    (forget,) = buttons(telegram.of("SendMessage")[-1])
    assert forget.text == "Забыть"

    await tg.text("/me")
    assert "Не ест мясо" in telegram.last_text

    await tg.click(forget.callback_data)
    assert telegram.last_text == "🧠 Забыл: <s>Не ест мясо</s>"
    async with deps.db.session() as session:
        assert (await session.scalars(select(UserFact))).all() == []
    await tg.text("/me")
    assert "ничего о тебе не запомнил" in telegram.last_text

    # Чужую память кнопкой не стереть.
    async with deps.db.session() as session:
        fact, _ = await facts.add(session, USER_ID, "Любит чай")
        await session.commit()
    await tg.click(FactCb(fact_id=fact.id, in_list=True).pack(), user_id=4242)
    async with deps.db.session() as session:
        assert len(await facts.list_all(session, USER_ID)) == 1


async def test_habits_screen_and_buttons(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/habits")
    assert "Привычек пока нет" in telegram.last_text

    async with deps.db.session() as session:
        habit, _ = await habits.add(session, USER_ID, "Зарядка", "07:15")
        await habits.set_done(session, habit, today() - dt.timedelta(days=1))
        await session.commit()
    await tg.text("/habits")
    screen = telegram.of("SendMessage")[-1]
    assert "сегодня 0 из 1" in screen.text and "напоминание в 07:15" in screen.text
    (button,) = buttons(screen)
    assert button.text == "▫️ Зарядка · 🔥 1"

    await tg.click(button.callback_data)
    edited = telegram.of("EditMessageText")[-1]
    assert "сегодня 1 из 1" in edited.text and buttons(edited)[0].text == "✅ Зарядка · 🔥 2"
    await tg.click(button.callback_data)  # повторное нажатие снимает отметку
    assert buttons(telegram.of("EditMessageText")[-1])[0].text == "▫️ Зарядка · 🔥 1"

    await tg.click(HabitCb(action="done", habit_id=habit.id).pack())  # «Сделано» под напоминанием
    assert telegram.last_text == "✅ Зарядка · 🔥 2"


async def test_dates_screen(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/dates")
    assert "Важных дат пока нет" in telegram.last_text
    soon = today() + dt.timedelta(days=3)
    async with deps.db.session() as session:
        item = await dates.add(
            session, USER_ID, title="День рождения мамы", month=soon.month, day=soon.day,
            year=soon.year - 60,
        )  # fmt: skip
        await session.commit()
    await tg.text("/dates")
    assert "День рождения мамы — через 3 дня" in telegram.last_text
    assert "(исполняется 60)" in telegram.last_text

    await tg.click(DateCb(date_id=item.id).pack())
    assert "Важных дат пока нет" in telegram.last_text
    async with deps.db.session() as session:
        assert (await session.scalars(select(ImportantDate))).all() == []


async def test_today_shows_weather_dates_and_habits(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, weather: FakeWeather, user: User
) -> None:
    await set_city(deps)
    now = today()
    async with deps.db.session() as session:
        await dates.add(
            session, USER_ID, title="Годовщина", month=now.month, day=now.day, year=None
        )
        await habits.add(session, USER_ID, "Зарядка")
        overdue = lists.NewItem("Старое", due_date=now - dt.timedelta(days=2))
        await lists.add_items(
            session, USER_ID, "todo", [lists.NewItem("Сдать отчёт", due_date=now), overdue]
        )
        await session.commit()
    await tg.text("/today")
    shown = telegram.last_text
    assert "⛅ <b>Токио</b>: +8…+15°, переменная облачность" in shown
    assert "🎂 Годовщина — сегодня" in shown
    assert "Сдать отчёт" in shown and "‼️ срок" in shown and "⚠️ просрочено" in shown
    assert shown.index("Старое") < shown.index("Сдать отчёт")  # просроченное выше
    assert "🔥 Привычки: 0 из 1" in shown

    await tg.text("/tomorrow")
    assert "🌧 <b>Токио</b>" in telegram.last_text and "☔ Возьми зонт." in telegram.last_text

    weather.fail_with = 429  # сервис погоды недоступен — остальное сообщение на месте
    await tg.text("/today")
    assert "Токио" not in telegram.last_text and "Годовщина" in telegram.last_text


async def test_start_asks_for_city_and_announces_schedule(
    tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg.text("/start")
    shown = telegram.last_text
    assert "Напиши, в каком ты городе" in shown
    assert "утром в 07:30" in shown and "вечером в 21:00" in shown and "/settings" in shown


async def test_evening_summary_and_plan_for_tomorrow(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    now = today()
    tomorrow = now + dt.timedelta(days=1)
    start = dt.datetime.combine(tomorrow, dt.time(10), TOKYO)
    google.add_event("work@group", "Созвон", start, start + dt.timedelta(hours=1))
    async with deps.db.session() as session:
        added = await lists.add_items(
            session, USER_ID, "todo",
            [lists.NewItem("Оплатить интернет"), lists.NewItem("Сдать отчёт", due_date=now),
             lists.NewItem("Купить подарок")],
        )  # fmt: skip
        lists.set_done(added.added[:1])
        habit, _ = await habits.add(session, USER_ID, "Зарядка")
        await habits.set_done(session, habit, now)
        await habits.add(session, USER_ID, "Чтение")
        await session.commit()

    await tg.text("/evening")
    summary, plan = telegram.of("SendMessage")[-2:]
    assert "Итоги дня" in summary.text
    assert "Сделано сегодня (1)" in summary.text and "Оплатить интернет" in summary.text
    assert "Осталось (2)" in summary.text and "Сдать отчёт" in summary.text
    assert "Привычки: 1 из 2" in summary.text and "✅ Зарядка · 🔥 1" in summary.text
    assert [b.text for b in buttons(summary)] == [
        "🔥 Отметить привычки", "➡️ Перенести несделанное на завтра",
    ]  # fmt: skip
    assert "Планы на завтра" in plan.text and "Созвон" in plan.text
    assert [b.text for b in buttons(plan)] == ["🧩 Разложить дела по времени"]

    # «Перенести несделанное»: срок сегодняшнего дела сдвигается на завтра.
    await tg.click(EveningCb(action="move").pack())
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Перенесено на завтра: 1"
    async with deps.db.session() as session:
        report = (
            await session.scalars(select(TodoItem).where(TodoItem.title == "Сдать отчёт"))
        ).one()
        assert report.due_date == tomorrow

    # «Разложить дела по времени» — тот же путь, что просьба словами, и план ждёт кнопки.
    llm.call(
        ("propose_day_plan", {
            "date": tomorrow.isoformat(),
            "blocks": [
                block("Сдать отчёт", "11:30", 60, "work"),
                block("Купить подарок", "18:00", 45, "family"),
            ],
        })
    ).say("Предлагаю так")  # fmt: skip
    await tg.click(EveningCb(action="plan").pack())
    assert "по свободным окнам" in llm.said(0)["content"]
    question = telegram.of("SendMessage")[-1]
    assert "11:30–12:30 — Сдать отчёт (рабочий)" in question.text
    apply, decline = buttons(question)
    assert (apply.text, decline.text) == ("✅ Применить план", "Не надо")

    await tg.click(apply.callback_data)
    assert "✅ План в календаре." in telegram.last_text
    work = {e["summary"] for e in google.events["work@group"].values()}
    family = {e["summary"] for e in google.events["family@group"].values()}
    assert work == {"Созвон", "Сдать отчёт"} and family == {"Купить подарок"}
    async with deps.db.session() as session:
        assert (await session.scalars(select(PendingAction))).all() == []


async def test_declined_day_plan_changes_nothing(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    tomorrow = today() + dt.timedelta(days=1)
    llm.call(
        ("propose_day_plan", {
            "date": tomorrow.isoformat(),
            "blocks": [block("Отчёт", "12:00", 60, "work")],
        })
    ).say("Предлагаю так")  # fmt: skip
    await tg.text("разложи дела на завтра")
    _, decline = buttons(telegram.of("SendMessage")[-1])
    await tg.click(decline.callback_data)
    assert "План не применяю" in telegram.last_text
    assert google.events["work@group"] == {}


# --- фоновые задачи ---


async def test_morning_message_has_weather_dates_and_deadlines(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    await set_city(deps)
    now = now_for(user)
    in_three_days = now.date() + dt.timedelta(days=3)
    async with deps.db.session() as session:
        await dates.add(
            session, USER_ID, title="День рождения мамы", month=in_three_days.month,
            day=in_three_days.day, year=None,
        )  # fmt: skip
        await lists.add_items(
            session, USER_ID, "todo", [lists.NewItem("Сдать отчёт", due_date=now.date())]
        )
        await session.commit()
    await edit_user(deps, digest_time=now.strftime("%H:%M"))

    assert await jobs.send_morning(deps) == 1
    shown = telegram.last_text
    assert ", Иван!" in shown and "<b>Токио</b>: +8…+15°" in shown
    assert "Скоро" in shown and "День рождения мамы — через 3 дня" in shown
    assert "Сдать отчёт" in shown and "‼️ срок" in shown
    assert "в каком ты городе" not in shown


async def test_disabled_morning_still_reminds_about_dates_and_deadlines(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    now = now_for(user)
    await edit_user(deps, digest_enabled=False, digest_time=now.strftime("%H:%M"))
    assert await jobs.send_morning(deps) == 0  # напоминать не о чем — сообщения нет
    assert telegram.calls == []

    tomorrow = now.date() + dt.timedelta(days=1)
    async with deps.db.session() as session:
        await dates.add(
            session, USER_ID, title="Годовщина", month=tomorrow.month, day=tomorrow.day, year=None
        )
        await lists.add_items(
            session, USER_ID, "todo", [lists.NewItem("Сдать отчёт", due_date=now.date())]
        )
        await session.commit()
    await edit_user(deps, digest_last_sent=None)
    assert await jobs.send_morning(deps) == 1
    shown = telegram.last_text
    assert "Напоминание" in shown and "Годовщина — завтра" in shown and "Сдать отчёт" in shown
    assert ", Иван!" not in shown  # приветствия и обзора дня нет — только напоминание


async def test_evening_messages_are_sent_once(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    await edit_user(deps, evening_time=now_for(user).strftime("%H:%M"))
    assert await jobs.send_evening(deps) == 1
    assert ["Итоги дня" in telegram.texts[0], "Планы на завтра" in telegram.texts[1]] == [
        True,
        True,
    ]
    assert await jobs.send_evening(deps) == 0

    await edit_user(deps, evening_enabled=False, evening_last_sent=None)
    assert await jobs.send_evening(deps) == 0


async def test_habit_reminder(deps: Deps, telegram: FakeTelegram, user: User) -> None:
    now = now_for(user)
    async with deps.db.session() as session:
        pending, _ = await habits.add(session, USER_ID, "Зарядка", now.strftime("%H:%M"))
        done, _ = await habits.add(session, USER_ID, "Чтение", now.strftime("%H:%M"))
        await habits.set_done(session, done, now.date())
        await habits.add(session, USER_ID, "Без напоминания")
        await session.commit()

    assert await jobs.remind_habits(deps) == 1  # уже отмеченная и без времени — не в счёт
    message = telegram.of("SendMessage")[0]
    assert "<b>Зарядка</b>" in message.text
    (button,) = buttons(message)
    assert button.callback_data == HabitCb(action="done", habit_id=pending.id).pack()
    assert await jobs.remind_habits(deps) == 0
    async with deps.db.session() as session:
        stored = await session.get(Habit, pending.id)
        assert stored is not None and stored.last_reminded == now.date()


async def test_important_mail_alerts(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00")  # без тихих часов
    google.add_message("Старое <old@example.com>", "До включения", "x", important=True)
    assert await jobs.check_important_mail(deps) == 0  # первая проверка только ставит отметку
    assert telegram.calls == []

    later = utcnow() + dt.timedelta(seconds=30)
    google.add_message(
        "Банк <bank@example.com>", "Подозрительная операция", "Списание 12 000 ₽", body="СЕКРЕТ",
        important=True, date=later,
    )  # fmt: skip
    google.add_message("Магазин <shop@example.com>", "Скидки", "Купите", date=later)
    assert await jobs.check_important_mail(deps) == 1
    shown = telegram.last_text
    assert (
        "Важное письмо" in shown and "<b>Банк</b>" in shown and "Подозрительная операция" in shown
    )
    assert "Скидки" not in shown and "До включения" not in shown and "СЕКРЕТ" not in shown
    assert await jobs.check_important_mail(deps) == 0  # об одном письме дважды не пишем


async def test_mail_alerts_respect_quiet_hours_and_setting(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    # Тихие часы — вокруг «сейчас»: «00:00–23:59» не накрывает последнюю минуту суток.
    now = now_for(connected_user)
    await edit_user(
        deps, mail_alert_cursor=utcnow() - dt.timedelta(hours=1),
        quiet_start=(now - dt.timedelta(hours=1)).strftime("%H:%M"),
        quiet_end=(now + dt.timedelta(hours=1)).strftime("%H:%M"),
    )  # fmt: skip
    google.add_message("Банк <bank@example.com>", "Важное", "x", important=True)
    assert await jobs.check_important_mail(deps) == 0  # идут тихие часы
    await edit_user(deps, quiet_start="00:00", quiet_end="00:00", mail_alerts_enabled=False)
    assert await jobs.check_important_mail(deps) == 0  # уведомления выключены
    await edit_user(deps, mail_alerts_enabled=True)
    assert await jobs.check_important_mail(deps) == 1  # письмо за тихие часы не потерялось
    assert telegram.calls and "Важное" in telegram.last_text


# --- обновление существующей базы ---


async def test_existing_database_is_upgraded_in_place(tmp_path: Any) -> None:
    """База, созданная прежней версией бота, получает новые колонки без потери данных."""
    path = tmp_path / "old.db"
    old = Database(f"sqlite+aiosqlite:///{path}")
    async with old.engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE users (id BIGINT NOT NULL PRIMARY KEY, first_name VARCHAR(128), "
                "username VARCHAR(64), timezone VARCHAR(64) NOT NULL, "
                "digest_enabled BOOLEAN NOT NULL, digest_time VARCHAR(5) NOT NULL, "
                "digest_last_sent DATE, event_reminders_enabled BOOLEAN NOT NULL, "
                "reminder_lead_minutes INTEGER NOT NULL, work_calendar_id VARCHAR(255), "
                "work_calendar_name VARCHAR(255), family_calendar_id VARCHAR(255), "
                "family_calendar_name VARCHAR(255), created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO users VALUES "
                "(1, 'Иван', NULL, 'Asia/Tokyo', 0, '08:00', NULL, 1, 30, 'w', 'Работа', 'f', "
                "'Семья', '2026-11-27 10:00:00'), "
                "(2, 'Мария', NULL, 'Europe/Moscow', 1, '09:00', NULL, 1, 30, NULL, NULL, NULL, "
                "NULL, '2026-11-27 10:00:00')"
            )
        )
    await old.dispose()

    db = Database(f"sqlite+aiosqlite:///{path}")
    added = await db.create_schema()
    assert "users.evening_enabled" in added and "users.city" in added
    assert await db.create_schema() == []  # повторный запуск ничего не меняет
    async with db.session() as session:
        ivan, maria = (await session.scalars(select(User).order_by(User.id))).all()
        assert ivan.calendars == {"work": "w", "family": "f"} and ivan.first_name == "Иван"
        assert (ivan.evening_enabled, ivan.evening_time, ivan.quiet_start) == (
            True,
            "21:00",
            "23:00",
        )
        assert ivan.mail_alerts_enabled is True and ivan.city is None
        # Выключенная утренняя сводка включается на новое время, настроенная — не трогается.
        assert (ivan.digest_enabled, ivan.digest_time) == (True, "07:30")
        assert (maria.digest_enabled, maria.digest_time) == (True, "09:00")
        session.add(Habit(user_id=1, title="Зарядка"))  # новые таблицы созданы
        await session.commit()
    await db.dispose()


def test_tool_count_and_schema_size() -> None:
    """Каждый инструмент увеличивает запрос к модели — следим, чтобы набор не разрастался."""
    from app.llm.tools import registry

    # Столько инструментов получает человек, который ничего не включал и не замораживал.
    schemas = registry.schemas(DEFAULT_TOOLS)
    assert len(schemas) == 45
    # Список открывает инструмент чтения: с изменяющим в начале модель делала лишние вызовы.
    assert schemas[0]["function"]["name"] == "get_calendar_events"
    assert len(json.dumps(schemas, ensure_ascii=False)) < 38_000
    # Режим «ответ вместе с действием» добавляет два параметра шестнадцати инструментам.
    quick = registry.schemas(DEFAULT_TOOLS, quick=True)
    assert len(json.dumps(quick, ensure_ascii=False)) < 45_000
