"""Фоновые задачи: будильники, напоминания о событиях календаря, утренняя сводка."""

from __future__ import annotations

import datetime as dt
from typing import Any

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import select

from app.db.models import ChatMessage, GoogleAccount, Reminder, User
from app.deps import Deps
from app.google.oauth import SCOPES, TokenCipher
from app.scheduler import jobs
from app.services import contacts, history, lists, reminders
from app.services.users import now_for
from app.timeutils import utcnow
from tests.conftest import USER_ID, FakeTelegram
from tests.fake_google import FakeGoogle


async def all_reminders(deps: Deps) -> list[Reminder]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(Reminder).order_by(Reminder.id))).all())


async def test_due_alarm_is_sent_once_with_snooze_buttons(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() - dt.timedelta(seconds=1), text="Подъём <7:00>"
        )
        await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() + dt.timedelta(hours=1), text="Рано"
        )
        await session.commit()

    assert await jobs.fire_due_reminders(deps) == 1
    message = telegram.of("SendMessage")[0]
    assert message.chat_id == USER_ID and "⏰ <b>Подъём &lt;7:00&gt;</b>" in message.text
    labels = [b.text for row in message.reply_markup.inline_keyboard for b in row]
    assert labels == ["💤 +10 мин", "💤 +30 мин", "💤 +1 час", "👌 Готово"]

    assert await jobs.fire_due_reminders(deps) == 0  # повторно не отправляется
    assert [r.status for r in await all_reminders(deps)] == ["sent", "pending"]


async def test_repeating_alarm_is_rescheduled(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    fire_at = utcnow() - dt.timedelta(seconds=1)
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=fire_at, text="Стендап", repeat="daily"
        )
        await session.commit()
    assert await jobs.fire_due_reminders(deps) == 1
    (alarm,) = await all_reminders(deps)
    assert alarm.status == "pending" and alarm.fire_at == fire_at + dt.timedelta(days=1)


async def test_alarm_for_user_who_blocked_bot_is_dropped(
    deps: Deps, telegram: FakeTelegram, user: User, monkeypatch: Any
) -> None:
    async def forbidden(bot: Any, method: Any, timeout: Any = None) -> Any:
        raise TelegramForbiddenError(method=method, message="bot was blocked by the user")

    monkeypatch.setattr(telegram, "make_request", forbidden)
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() - dt.timedelta(seconds=1), text="x", repeat="daily"
        )
        await session.commit()
    assert await jobs.fire_due_reminders(deps) == 0
    assert [r.status for r in await all_reminders(deps)] == ["cancelled"]


async def test_calendar_event_reminder_30_minutes_before(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    now = utcnow()
    soon = google.add_event(
        "work@group", "Созвон", now + dt.timedelta(minutes=20), now + dt.timedelta(minutes=50)
    )
    later = google.add_event(
        "family@group", "Ужин", now + dt.timedelta(minutes=35), now + dt.timedelta(minutes=95)
    )
    google.add_event(
        "family@group", "Далеко", now + dt.timedelta(hours=5), now + dt.timedelta(hours=6)
    )
    today = now_for(connected_user).date()
    google.add_event("family@group", "Весь день", today, today + dt.timedelta(days=1))

    assert await jobs.scan_calendar_events(deps) == 2
    assert await jobs.scan_calendar_events(deps) == 0  # повторный просмотр дублей не создаёт

    by_event = {r.meta["event_id"]: r for r in await all_reminders(deps)}
    assert set(by_event) == {soon, later}
    # До «Созвона» меньше получаса — напомнить нужно сразу; про «Ужин» — ровно за 30 минут.
    assert abs((by_event[soon].fire_at - now).total_seconds()) < 5
    assert abs((by_event[later].fire_at - (now + dt.timedelta(minutes=5))).total_seconds()) < 5

    assert await jobs.fire_due_reminders(deps) == 1
    text = telegram.last_text
    assert "Через 20 мин" in text and "Созвон" in text and "(рабочий)" in text


async def test_reminder_is_dropped_when_event_was_moved_or_cancelled(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    now = utcnow()
    moved = google.add_event(
        "work@group", "Перенесённое", now + dt.timedelta(minutes=10), now + dt.timedelta(minutes=40)
    )
    cancelled = google.add_event(
        "work@group", "Отменённое", now + dt.timedelta(minutes=15), now + dt.timedelta(minutes=45)
    )
    assert await jobs.scan_calendar_events(deps) == 2

    new_start = now + dt.timedelta(hours=3)
    google.events["work@group"][moved]["start"] = {"dateTime": new_start.isoformat()}
    google.events["work@group"][moved]["end"] = {
        "dateTime": (new_start + dt.timedelta(minutes=30)).isoformat()
    }
    del google.events["work@group"][cancelled]

    assert await jobs.fire_due_reminders(deps) == 0
    assert telegram.of("SendMessage") == []
    assert {r.status for r in await all_reminders(deps)} == {"cancelled"}


async def test_event_reminders_can_be_disabled(
    deps: Deps, google: FakeGoogle, connected_user: User
) -> None:
    now = utcnow()
    google.add_event(
        "work@group", "Созвон", now + dt.timedelta(minutes=20), now + dt.timedelta(minutes=50)
    )
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.event_reminders_enabled = False
        await session.commit()
    assert await jobs.scan_calendar_events(deps) == 0


async def test_morning_message_is_sent_once_a_day(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    local_now = now_for(connected_user)
    google.add_event(
        "work@group", "Планёрка", local_now.replace(hour=23, minute=0),
        local_now.replace(hour=23, minute=30),
    )  # fmt: skip
    google.add_message("Анна <anna@example.com>", "Отчёт", "Высылаю отчёт", body="СЕКРЕТ")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.digest_time = local_now.strftime("%H:%M")
        await lists.add_items(session, USER_ID, "todo", [lists.NewItem("Оплатить интернет")])
        await session.commit()

    assert await jobs.send_morning(deps) == 1
    text = telegram.last_text
    assert ", Иван!" in text and "Планёрка" in text
    assert "Оплатить интернет" in text and "Отчёт" in text and "СЕКРЕТ" not in text
    assert "в каком ты городе" in text  # город не задан — бот просит его назвать
    assert await jobs.send_morning(deps) == 0
    assert len([c for c in telegram.calls if isinstance(c, SendMessage)]) == 1


async def test_scheduled_message_is_not_sent_long_after_its_time(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    local_now = now_for(user)
    if local_now.hour < 3:  # сутки только начались: «три часа назад» было бы вчера
        return
    late = (local_now - dt.timedelta(hours=3)).strftime("%H:%M")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.digest_time = stored.evening_time = late
        await session.commit()
    assert await jobs.send_morning(deps) == 0
    assert await jobs.send_evening(deps) == 0
    assert telegram.calls == []


async def test_cleanup_removes_stale_rows(deps: Deps, user: User) -> None:
    old = utcnow() - dt.timedelta(days=60)
    async with deps.db.session() as session:
        await history.append(session, USER_ID, [{"role": "user", "content": "давно"}])
        (await session.scalars(select(ChatMessage))).one().created_at = old
        added = await lists.add_items(session, USER_ID, "shopping", [lists.NewItem("Старое")])
        lists.set_done(added.added)
        added.added[0].done_at = old
        session.add(Reminder(user_id=USER_ID, text="x", fire_at=old, status="sent"))
        await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() + dt.timedelta(days=1), text="Будущий"
        )
        await session.commit()

    await jobs.cleanup(deps)
    async with deps.db.session() as session:
        assert (await session.scalars(select(ChatMessage))).all() == []
        assert await lists.get_items(session, USER_ID, "shopping", include_done=True) == []
    assert [r.text for r in await all_reminders(deps)] == ["Будущий"]


def test_scheduler_has_all_jobs(deps: Deps) -> None:
    scheduler = jobs.build_scheduler(deps)
    assert {job.id for job in scheduler.get_jobs()} == {
        "reminders", "calendar_scan", "morning", "evening", "habits", "waitings", "rules",
        "rules_mail", "mail_alerts",
        "contact_mail", "web_subscriptions", "news_digests", "weekly_summaries", "cleanup",
    }  # fmt: skip


# --- чужой сбой не останавливает проход по людям ---

NEIGHBOUR_ID = USER_ID + 1


async def add_connected_neighbour(deps: Deps) -> None:
    """Второй человек с подключённым Google и действующим токеном."""
    cipher = TokenCipher(deps.settings.token_encryption_key.get_secret_value())
    async with deps.db.session() as session:
        session.add(
            User(
                id=NEIGHBOUR_ID,
                first_name="Мария",
                timezone="Europe/Moscow",
                work_calendar_id="work@group",
                work_calendar_name="Работа",
                family_calendar_id="family@group",
                family_calendar_name="Семья",
            )
        )
        await session.flush()
        session.add(
            GoogleAccount(
                user_id=NEIGHBOUR_ID,
                email="maria@gmail.com",
                refresh_token=cipher.encrypt("refresh-secret"),
                access_token=cipher.encrypt("access-initial"),
                access_expires_at=utcnow() + dt.timedelta(hours=1),
                scopes=" ".join(SCOPES),
            )
        )
        await session.commit()


async def expire_access(deps: Deps, user_id: int) -> None:
    """Токен доступа просрочен: при следующем обращении бот пойдёт к Google за новым."""
    async with deps.db.session() as session:
        account = await session.get(GoogleAccount, user_id)
        assert account is not None
        account.access_expires_at = utcnow() - dt.timedelta(minutes=1)
        await session.commit()


async def has_google(deps: Deps, user_id: int) -> bool:
    async with deps.db.session() as session:
        return await session.get(GoogleAccount, user_id) is not None


async def test_lost_google_access_of_one_person_does_not_stop_reminders_for_others(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_connected_neighbour(deps)
    now = utcnow()
    google.add_event(
        "work@group", "Созвон", now + dt.timedelta(minutes=20), now + dt.timedelta(minutes=50)
    )
    # У первого по списку доступ истёк: Google отказывается обновить его токен.
    await expire_access(deps, USER_ID)
    google.token_error = "invalid_grant"

    assert await jobs.scan_calendar_events(deps) == 1

    # Оба календаря спрашиваются одновременно, но за токеном бот сходил один раз, и ни один
    # запрос не остался работать с базой после задания: иначе его незакрытая запись
    # блокировала бы базу для всех остальных.
    assert google.paths("POST") == ["POST /token"]
    assert deps.db.engine.pool.checkedout() == 0
    await jobs.cleanup(deps)

    assert [r.user_id for r in await all_reminders(deps)] == [NEIGHBOUR_ID]
    # Отключение запоминается, и человек один раз узнаёт, почему календарь замолчал.
    assert not await has_google(deps, USER_ID) and await has_google(deps, NEIGHBOUR_ID)
    notices = telegram.sent_to(USER_ID)
    assert len(notices) == 1 and "/connect" in notices[0].text

    asked = len(google.paths("POST"))
    assert await jobs.scan_calendar_events(deps) == 0
    assert len(google.paths("POST")) == asked  # за токеном бот больше не ходит
    assert len(telegram.sent_to(USER_ID)) == 1


async def test_google_failure_of_one_person_does_not_stop_reminders_for_others(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_connected_neighbour(deps)
    now = utcnow()
    google.add_event(
        "work@group", "Созвон", now + dt.timedelta(minutes=20), now + dt.timedelta(minutes=50)
    )
    # Временный сбой: Google не выдаёт новый токен, но доступ не отозван.
    await expire_access(deps, USER_ID)
    google.token_error = "temporarily_unavailable"

    assert await jobs.scan_calendar_events(deps) == 1

    assert [r.user_id for r in await all_reminders(deps)] == [NEIGHBOUR_ID]
    assert await has_google(deps, USER_ID)  # подключение на месте: попробуем в следующий раз
    assert telegram.sent_to(USER_ID) == []


async def test_mail_checks_survive_lost_google_access_of_one_person(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_connected_neighbour(deps)
    async with deps.db.session() as session:
        for user_id in (USER_ID, NEIGHBOUR_ID):
            person = await session.get(User, user_id)
            assert person is not None
            person.mail_alert_cursor = utcnow() - dt.timedelta(hours=1)
            await contacts.add(session, user_id, "Начальник", "boss@example.com")
        await session.commit()
    # Время письма Gmail хранит до миллисекунды: письмо должно быть заведомо позже записи
    # об отправителе, иначе оно сочтётся пришедшим до неё.
    google.add_message(
        "Начальник <boss@example.com>",
        "Отчёт",
        "Жду к вечеру",
        important=True,
        date=utcnow() + dt.timedelta(seconds=5),
    )
    await expire_access(deps, USER_ID)
    google.token_error = "invalid_grant"

    assert await jobs.forward_contact_mail(deps) == 1
    assert await jobs.check_important_mail(deps) == 0  # письмо уже переслано отдельным сообщением

    mine = [m.text for m in telegram.sent_to(USER_ID)]
    hers = [m.text for m in telegram.sent_to(NEIGHBOUR_ID)]
    assert len(mine) == 1 and "/connect" in mine[0]
    assert len(hers) == 1 and "Отчёт" in hers[0]
