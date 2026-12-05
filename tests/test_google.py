"""Интеграции Google: OAuth, календари, почта."""

from __future__ import annotations

import asyncio
import datetime as dt
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import text

from app.db.models import GoogleAccount, User
from app.deps import Deps
from app.errors import (
    AssistantError,
    CalendarsNotConfigured,
    GoogleAccessLost,
    GoogleNotConnected,
)
from app.google.calendar import CalendarEvent, free_slots
from app.google.client import GoogleClient, together
from app.google.oauth import parse_redirect
from app.timeutils import day_bounds, get_tz, utcnow
from tests.fake_google import FakeGoogle

TOKYO = get_tz("Asia/Tokyo")
DAY = dt.date(2026, 11, 28)


def at(hour: int, minute: int = 0, day: dt.date = DAY) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), TOKYO)


# --- OAuth ---


async def test_oauth_flow_stores_only_encrypted_tokens(
    deps: Deps, user: User, google: FakeGoogle
) -> None:
    async with deps.db.session() as session:
        url = await deps.google.oauth.begin(session, user.id)
        query = parse_qs(urlsplit(url).query)
        assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
        assert query["redirect_uri"] == [deps.settings.oauth_redirect_uri]
        assert "gmail.readonly" in query["scope"][0] and "calendar" in query["scope"][0]

        account = await deps.google.oauth.complete(
            session, state=query["state"][0], code="auth-code"
        )
        assert (account.user_id, account.email) == (user.id, "me@gmail.com")
        await session.commit()

        # Одноразовый state нельзя использовать повторно.
        with pytest.raises(AssistantError):
            await deps.google.oauth.complete(session, state=query["state"][0], code="auth-code")

        raw = (await session.execute(text("SELECT * FROM google_accounts"))).one()
        assert "refresh-secret" not in str(raw) and "access-" not in str(raw)
        assert await deps.google.oauth.access_token(session, user.id) != ""


async def test_oauth_state_is_bound_to_user(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        url = await deps.google.oauth.begin(session, user.id)
        state = parse_qs(urlsplit(url).query)["state"][0]
        with pytest.raises(AssistantError, match="другому пользователю"):
            await deps.google.oauth.complete(
                session, state=state, code="c", expected_user_id=user.id + 1
            )


async def test_expired_token_is_refreshed_and_revoked_access_disconnects(
    deps: Deps, connected_user: User, google: FakeGoogle
) -> None:
    async with deps.db.session() as session:
        account = await session.get(GoogleAccount, connected_user.id)
        assert account is not None
        account.access_expires_at = utcnow() - dt.timedelta(minutes=1)
        token = await deps.google.oauth.access_token(session, connected_user.id)
        assert token.startswith("access-") and token != "access-initial"
        assert google.paths("POST") == ["POST /token"]

        # Ошибка настройки самого бота не должна стирать токены пользователя.
        account.access_expires_at = utcnow() - dt.timedelta(minutes=1)
        google.token_error = "invalid_client"
        with pytest.raises(AssistantError):
            await deps.google.oauth.access_token(session, connected_user.id)
        assert await session.get(GoogleAccount, connected_user.id) is not None

        google.token_error = "invalid_grant"
        with pytest.raises(GoogleNotConnected):
            await deps.google.oauth.access_token(session, connected_user.id)
        assert await session.get(GoogleAccount, connected_user.id) is None


def test_parse_redirect() -> None:
    url = "http://localhost:8080/oauth/google/callback?state=abc&code=4/xyz&scope=a%20b"
    assert parse_redirect(url) == ("abc", "4/xyz")
    assert parse_redirect("посмотри http://example.com/?state=a&code=b") is None
    assert parse_redirect("http://example.com/?state=a") is None
    assert parse_redirect(None) is None


async def test_gateway_reports_exact_reason(deps: Deps, user: User, connected_user: User) -> None:
    async with deps.db.session() as session:
        stranger = User(id=3003, timezone="Asia/Tokyo")
        session.add(stranger)
        await session.flush()
        with pytest.raises(GoogleNotConnected):
            await deps.google.calendar(session, stranger)
        stored = await session.get(User, connected_user.id)
        assert stored is not None
        stored.family_calendar_id = None
        with pytest.raises(CalendarsNotConfigured):
            await deps.google.calendar(session, stored)


# --- календари ---


async def test_events_from_both_calendars_are_merged_and_sorted(
    deps: Deps, connected_user: User, google: FakeGoogle
) -> None:
    google.add_event("family@group", "Ужин с семьёй", at(18, 30), at(20))
    google.add_event("work@group", "Созвон", at(10), at(11))
    google.add_event("family@group", "День рождения мамы", DAY, DAY + dt.timedelta(days=1))
    google.add_event("work@group", "Обед с клиентом", at(13), at(14), location="Гиндза")
    google.add_event("work@group", "Завтрашнее", at(9, day=DAY + dt.timedelta(days=1)), at(10))
    google.add_event("me@gmail.com", "Не из выбранных календарей", at(12), at(13))

    async with deps.db.session() as session:
        service = await deps.google.calendar(session, connected_user)
        events = await service.get_events(*day_bounds(DAY, TOKYO))
        assert [(e.title, e.calendar) for e in events] == [
            ("День рождения мамы", "family"),
            ("Созвон", "work"),
            ("Обед с клиентом", "work"),
            ("Ужин с семьёй", "family"),
        ]
        assert events[0].all_day and events[0].last_day == DAY
        assert events[2].location == "Гиндза"

        only_work = await service.get_events(*day_bounds(DAY, TOKYO), ["work"])
        assert {e.calendar for e in only_work} == {"work"}


async def test_create_update_move_and_delete_event(
    deps: Deps, connected_user: User, google: FakeGoogle
) -> None:
    async with deps.db.session() as session:
        service = await deps.google.calendar(session, connected_user)
        event = await service.create_event(
            "family", title="Врач", start=at(15), end=at(16), location="Клиника"
        )
        raw = google.events["family@group"][event.id]
        assert raw["start"] == {"dateTime": "2026-11-28T15:00:00+09:00", "timeZone": "Asia/Tokyo"}
        assert raw["location"] == "Клиника"

        moved = await service.update_event("family", event.id, start=at(17), end=at(18))
        assert (moved.start, moved.end, moved.title) == (at(17), at(18), "Врач")

        relocated = await service.move_event("family", event.id, "work")
        assert relocated.calendar == "work" and event.id in google.events["work@group"]

        await service.delete_event("work", event.id)
        assert await service.get_event("work", event.id) is None
        await service.delete_event("work", event.id)  # повторное удаление — не ошибка

        all_day = await service.create_event(
            "family", title="Отпуск", start=at(0), end=at(0, day=DAY + dt.timedelta(days=2)),
            all_day=True,
        )  # fmt: skip
        raw = google.events["family@group"][all_day.id]
        assert (raw["start"], raw["end"]) == ({"date": "2026-11-28"}, {"date": "2026-12-01"})
        assert all_day.last_day == dt.date(2026, 11, 30)


def test_free_slots() -> None:
    def event(start: dt.datetime, end: dt.datetime, all_day: bool = False) -> CalendarEvent:
        return CalendarEvent("id", "work", "x", start, end, all_day)

    busy = [
        event(at(10), at(11)),
        event(at(10, 30), at(12)),  # пересекается с предыдущим
        event(at(15), at(15, 20)),
        event(at(0), at(0, day=DAY + dt.timedelta(days=1)), all_day=True),  # время не занимает
    ]
    slots = free_slots(busy, at(9), at(18), dt.timedelta(minutes=45))
    assert slots == [(at(9), at(10)), (at(12), at(15)), (at(15, 20), at(18))]
    assert free_slots(busy, at(10), at(12), dt.timedelta(minutes=15)) == []


# --- почта ---


async def test_unread_emails_contain_only_metadata(
    deps: Deps, connected_user: User, google: FakeGoogle
) -> None:
    now = utcnow()
    google.add_message(
        '"Анна Иванова" <anna@example.com>', "Отчёт за ноябрь", "Привет! Высылаю &quot;отчёт&quot;",
        body="СЕКРЕТНОЕ СОДЕРЖИМОЕ", date=now - dt.timedelta(hours=2), important=True,
    )  # fmt: skip
    google.add_message(
        "shop@example.com", "=?UTF-8?B?0KHQutC40LTQutC4?=", "x" * 500,
        date=now - dt.timedelta(hours=1),
    )  # fmt: skip
    google.add_message("old@example.com", "Прочитано", "уже прочитано", unread=False)

    async with deps.db.session() as session:
        gmail = await deps.google.gmail(session, connected_user)
        emails = await gmail.unread(limit=5)
        assert await gmail.unread_count() == 2

    assert [e.subject for e in emails] == ["Скидки", "Отчёт за ноябрь"]  # новые сверху
    report = emails[1]
    assert (report.sender, report.sender_email) == ("Анна Иванова", "anna@example.com")
    assert report.snippet == 'Привет! Высылаю "отчёт"' and report.important
    assert emails[0].sender == "shop@example.com" and len(emails[0].snippet) <= 201

    # Каждое письмо запрошено только в формате metadata — тело не скачивалось.
    fetched = [r for r in google.requests if "/messages/" in r.url.path]
    assert len(fetched) == 2
    assert all(r.url.params["format"] == "metadata" for r in fetched)
    assert "СЕКРЕТНОЕ" not in repr(emails)


# --- одновременные запросы ---


async def test_parallel_requests_ask_for_token_once_even_when_it_fails(google: FakeGoogle) -> None:
    asked = 0

    async def no_token(force_refresh: bool) -> str:
        nonlocal asked
        asked += 1
        await asyncio.sleep(0)
        raise GoogleAccessLost("Доступ к Google отозван или истёк.")

    async with httpx.AsyncClient(transport=google.transport()) as http:
        client = GoogleClient(http, no_token)
        url = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
        with pytest.raises(GoogleAccessLost):
            await together(client.get(url), client.get(url), client.get(url))
        # Отказ запомнен: за токеном, а значит и в сессию БД, никто не идёт второй раз.
        with pytest.raises(GoogleAccessLost):
            await client.get(url)
    assert asked == 1
    assert google.requests == []


async def test_failed_request_is_reported_only_after_the_others_finish() -> None:
    finished: list[str] = []

    async def fails() -> str:
        raise AssistantError("календарь недоступен")

    async def slow() -> str:
        await asyncio.sleep(0.05)
        finished.append("второй календарь")
        return "ok"

    with pytest.raises(AssistantError):
        await together(fails(), slow())
    # Ни один запрос не остался работать сам по себе после того, как ошибка ушла наверх.
    assert finished == ["второй календарь"]
    assert await together(slow(), slow()) == ["ok", "ok"]
