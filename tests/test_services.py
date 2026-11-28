"""Слой данных: списки, будильники, история диалога, работа со временем."""

from __future__ import annotations

import datetime as dt

import pytest

from app.bot.formatting import render_llm_text, split_message
from app.db.models import User
from app.deps import Deps
from app.services import history, lists, notes, reminders, users
from app.services.lists import NewItem
from app.timeutils import (
    UTC,
    day_bounds,
    fmt_datetime_relative,
    get_tz,
    localize,
    parse_hhmm,
    tz_offset,
    utcnow,
)

TOKYO = get_tz("Asia/Tokyo")


# --- время ---


def test_naive_time_is_local_and_aware_time_is_converted() -> None:
    assert localize(dt.datetime(2026, 11, 28, 15, 0), TOKYO).utcoffset() == dt.timedelta(hours=9)
    from_utc = localize(dt.datetime(2026, 11, 28, 6, 0, tzinfo=UTC), TOKYO)
    assert (from_utc.hour, from_utc.tzinfo) == (15, TOKYO)


def test_day_bounds_cover_local_day() -> None:
    start, end = day_bounds(dt.date(2026, 11, 28), TOKYO)
    assert start.astimezone(UTC) == dt.datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    assert end - start == dt.timedelta(days=1)


def test_time_helpers() -> None:
    assert tz_offset(TOKYO) == "UTC+09:00"
    assert tz_offset(get_tz("America/St_Johns"), dt.datetime(2026, 1, 1, tzinfo=UTC)) == "UTC-03:30"
    assert parse_hhmm("7:05") == dt.time(7, 5)
    with pytest.raises(ValueError):
        parse_hhmm("25:00")
    with pytest.raises(ValueError):
        get_tz("Mars/Olympus")
    now = dt.datetime(2026, 11, 27, 10, 0, tzinfo=TOKYO)
    assert fmt_datetime_relative(now + dt.timedelta(days=1, hours=5), now) == "завтра в 15:00"


# --- списки ---


async def test_shopping_list_add_dedupe_and_done(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        first = await lists.add_items(
            session, user.id, "shopping", [NewItem("молоко", "1 л"), NewItem("хлеб")]
        )
        assert [i.title for i in first.added] == ["Молоко", "Хлеб"]

        again = await lists.add_items(session, user.id, "shopping", [NewItem("МОЛОКО", "2 л")])
        assert again.added == []
        assert [(i.title, i.quantity) for i in again.existing] == [("Молоко", "2 л")]

        found = await lists.resolve(session, user.id, "shopping", names=["хлеба", "сыр"])
        assert [i.title for i in found.found] == ["Хлеб"]
        assert found.missing == ["сыр"]
        lists.set_done(found.found)

        open_items = await lists.get_items(session, user.id, "shopping")
        assert [i.title for i in open_items] == ["Молоко"]
        everything = await lists.get_items(session, user.id, "shopping", include_done=True)
        assert [(i.title, i.is_done) for i in everything] == [("Молоко", False), ("Хлеб", True)]

        assert await lists.clear_done(session, user.id, "shopping") == 1


async def test_ambiguous_name_is_not_guessed(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        await lists.add_items(
            session, user.id, "todo", [NewItem("Позвонить маме"), NewItem("Позвонить в банк")]
        )
        result = await lists.resolve(session, user.id, "todo", names=["позвонить"])
        assert result.found == []
        assert len(result.ambiguous["позвонить"]) == 2
        exact = await lists.resolve(session, user.id, "todo", names=["позвонить в банк"])
        assert [i.title for i in exact.found] == ["Позвонить в банк"]


async def test_lists_are_isolated_between_users(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        session.add(User(id=2002, first_name="Мария", timezone="Europe/Moscow"))
        await lists.add_items(session, user.id, "shopping", [NewItem("Молоко")])
        added = await lists.add_items(session, 2002, "shopping", [NewItem("Чай")])
        assert [i.title for i in await lists.get_items(session, 2002, "shopping")] == ["Чай"]
        # Чужую позицию нельзя отметить даже по id.
        assert await lists.toggle(session, user.id, "shopping", added.added[0].id) is None


# --- будильники ---


def test_next_occurrence_keeps_local_time() -> None:
    friday_7 = dt.datetime(2026, 11, 27, 7, 0, tzinfo=TOKYO)
    now = friday_7.astimezone(UTC)
    assert reminders.next_occurrence(friday_7, "none", TOKYO, now) is None
    daily = reminders.next_occurrence(friday_7, "daily", TOKYO, now)
    assert daily == dt.datetime(2026, 11, 28, 7, 0, tzinfo=TOKYO)
    weekdays = reminders.next_occurrence(friday_7, "weekdays", TOKYO, now)
    assert weekdays == dt.datetime(2026, 11, 30, 7, 0, tzinfo=TOKYO)  # понедельник
    weekly = reminders.next_occurrence(friday_7, "weekly", TOKYO, now)
    assert weekly == dt.datetime(2026, 12, 4, 7, 0, tzinfo=TOKYO)


def test_next_occurrence_survives_dst_and_downtime() -> None:
    berlin = get_tz("Europe/Berlin")
    before_dst = dt.datetime(2026, 3, 28, 7, 0, tzinfo=berlin)  # в ночь на 29-е часы переводят
    following = reminders.next_occurrence(before_dst, "daily", berlin, before_dst)
    assert following is not None
    assert following.astimezone(berlin).hour == 7
    assert following - before_dst == dt.timedelta(hours=23)
    # Бот не работал три дня: следующий раз — в будущем, а не подряд за все пропущенные.
    late = before_dst + dt.timedelta(days=3, hours=1)
    skipped = reminders.next_occurrence(before_dst, "daily", berlin, late)
    assert skipped is not None
    assert skipped.astimezone(berlin).date() == dt.date(2026, 4, 1)


async def test_alarm_lifecycle(deps: Deps, user: User) -> None:
    now = utcnow()
    async with deps.db.session() as session:
        once = await reminders.create_alarm(
            session, user.id, fire_at=now - dt.timedelta(seconds=5), text="Разовый"
        )
        daily = await reminders.create_alarm(
            session, user.id, fire_at=now - dt.timedelta(seconds=5), text="Ежедневный",
            repeat="daily",
        )  # fmt: skip
        await reminders.create_alarm(
            session, user.id, fire_at=now + dt.timedelta(hours=1), text="Позже"
        )
        assert {r.text for r in await reminders.due(session, now)} == {"Разовый", "Ежедневный"}

        reminders.mark_fired(once, TOKYO, now)
        reminders.mark_fired(daily, TOKYO, now)
        assert once.status == "sent"
        assert daily.status == "pending" and daily.fire_at > now
        assert await reminders.due(session, now) == []
        assert await reminders.cancel(session, 999, daily.id) is None  # чужой пользователь
        assert (await reminders.cancel(session, user.id, daily.id)) is daily


# --- заметки, история, настройки ---


async def test_notes_search_ignores_case(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        await notes.add(session, user.id, "Код от домофона — 1234")
        await notes.add(session, user.id, "Размер обуви Маши — 36")
        assert [n.text for n in await notes.find(session, user.id, "ДОМОФОН")] == [
            "Код от домофона — 1234"
        ]
        assert len(await notes.find(session, user.id)) == 2
        assert await notes.find(session, user.id, "пароль") == []


async def test_history_starts_with_user_message_and_expires(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        await history.append(
            session,
            user.id,
            [
                {"role": "tool", "tool_call_id": "x", "content": "обрывок старого хода"},
                {"role": "user", "content": "привет"},
                {"role": "assistant", "content": "привет!"},
            ],
        )
        loaded = await history.load(
            session, user.id, max_messages=10, max_age=dt.timedelta(hours=1)
        )
        assert [m["role"] for m in loaded] == ["user", "assistant"]
        assert await history.load(session, user.id, max_messages=10, max_age=dt.timedelta(0)) == []
        await history.append(session, user.id, [{"role": "tool", "content": "я" * 10_000}])
        tail = await history.load(session, user.id, max_messages=1, max_age=dt.timedelta(hours=1))
        assert tail == []  # одиночный результат инструмента в начало истории не попадает


def test_user_settings() -> None:
    user = User(id=1, timezone="Asia/Tokyo")
    users.set_timezone(user, "Europe/Moscow")
    assert user.timezone == "Europe/Moscow"
    with pytest.raises(ValueError):
        users.set_timezone(user, "Москва")
    users.set_digest(user, "8:30")
    assert (user.digest_enabled, user.digest_time) == (True, "08:30")
    users.set_digest(user, "off")
    assert user.digest_enabled is False
    users.set_reminder_lead(user, 0)
    assert user.event_reminders_enabled is False
    users.set_reminder_lead(user, 45)
    assert (user.event_reminders_enabled, user.reminder_lead_minutes) == (True, 45)


# --- оформление ---


def test_llm_text_is_escaped_and_markdown_is_converted() -> None:
    html = render_llm_text("**Важно**: 2 < 3 & <script>\n- пункт\n`код`")
    assert html == "<b>Важно</b>: 2 &lt; 3 &amp; &lt;script&gt;\n• пункт\n<code>код</code>"


def test_long_message_is_split_on_line_breaks() -> None:
    text = "\n".join(f"строка {i}" for i in range(1000))
    parts = split_message(text, limit=500)
    assert all(len(p) <= 500 for p in parts)
    assert "\n".join(parts) == text


def test_user_id_lists_accept_only_numbers() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    settings = Settings(_env_file=None, admin_user_ids="111; 222,", allowed_user_ids="")
    assert settings.admin_user_ids == [111, 222] and settings.allowed_user_ids == []
    # Имя вместо числа — частая ошибка: бот не стартует и объясняет, что нужно.
    for name in ("admin_user_ids", "allowed_user_ids"):
        with pytest.raises(ValidationError, match="Нужен числовой Telegram ID, а не @имя"):
            Settings(_env_file=None, **{name: "@someone"})
