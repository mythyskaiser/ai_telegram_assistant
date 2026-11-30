"""Друзья: приглашение по ссылке, общее свободное время и предложение встречи."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select

from app import features
from app.bot import friends as view
from app.bot.handlers.friends import PROPOSAL_CLOSED
from app.bot.keyboards import FriendCb, MeetCb
from app.db.models import FriendInvite, Friendship, GoogleAccount, MeetingProposal, User
from app.deps import Deps
from app.google.calendar import CalendarEvent
from app.google.oauth import SCOPES, TokenCipher
from app.services import friends
from app.services.friends import INVITE_PREFIX, FriendError, Person
from app.services.users import now_for
from app.timeutils import UTC, get_tz, utcnow
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

MASHA_ID = 2002
TOKYO = get_tz("Asia/Tokyo")


def buttons(method: Any) -> list[Any]:
    markup = getattr(method, "reply_markup", None)
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def tool_names(llm: FakeLLM, request_index: int = -1) -> set[str]:
    return {t["function"]["name"] for t in llm.requests[request_index]["tools"]}


async def add_masha(
    deps: Deps,
    google: FakeGoogle,
    tg: UpdateFactory,
    *,
    connected: bool = True,
    tz: str = "Asia/Tokyo",
) -> User:
    """Второй человек со своим Google-аккаунтом и своими календарями."""
    tg.names[MASHA_ID] = ("Маша", "masha")
    for calendar_id, title in (("masha-work@group", "Работа"), ("masha-family@group", "Семья")):
        google.calendars[calendar_id] = {"summary": title}
        google.events[calendar_id] = {}
    async with deps.db.session() as session:
        masha = User(id=MASHA_ID, first_name="Маша", username="masha", timezone=tz)
        if connected:
            masha.work_calendar_id, masha.work_calendar_name = "masha-work@group", "Работа"
            masha.family_calendar_id, masha.family_calendar_name = "masha-family@group", "Семья"
        session.add(masha)
        await session.flush()
        if connected:
            cipher = TokenCipher(deps.settings.token_encryption_key.get_secret_value())
            session.add(
                GoogleAccount(
                    user_id=MASHA_ID,
                    email="masha@gmail.com",
                    refresh_token=cipher.encrypt("refresh-masha"),
                    access_token=cipher.encrypt("access-masha"),
                    access_expires_at=utcnow() + dt.timedelta(hours=1),
                    scopes=" ".join(SCOPES),
                )
            )
        await session.commit()
        return masha


async def befriend(deps: Deps) -> None:
    """Делает Ивана и Машу друзьями и включает обоим функцию — как после принятого приглашения."""
    async with deps.db.session() as session:
        session.add(Friendship(user_id=USER_ID, friend_id=MASHA_ID))
        for user_id in (USER_ID, MASHA_ID):
            user = await session.get(User, user_id)
            assert user is not None
            features.unfreeze(user, ["friends"])
        await session.commit()


def at(days: int, hour: int, minute: int = 0) -> dt.datetime:
    """Момент через `days` дней в это время по Токио."""
    day = utcnow().astimezone(TOKYO).date() + dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(hour, minute), TOKYO)


def event(start: dt.datetime, end: dt.datetime, *, all_day: bool = False) -> CalendarEvent:
    return CalendarEvent(
        id="e", calendar="work", title="Занят", start=start, end=end, all_day=all_day
    )


# --- расчёт общего времени ---


def test_common_free_time_excludes_events_and_nights() -> None:
    ivan = User(id=1, first_name="Иван", timezone="Asia/Tokyo")  # тихие часы 23:00–07:00
    masha = User(
        id=2, first_name="Маша", timezone="Asia/Tokyo", quiet_start="00:00", quiet_end="10:00"
    )
    day = dt.datetime(2026, 12, 5, tzinfo=TOKYO)  # суббота

    def moment(hour: int, minute: int = 0) -> dt.datetime:
        return day.replace(hour=hour, minute=minute)

    people = [
        Person(
            ivan, [event(moment(12), moment(13)), event(moment(0), moment(23, 59), all_day=True)]
        ),
        Person(masha, [event(moment(15), moment(16, 30))]),
    ]
    slots = friends.common_free_time(
        people, moment(0), moment(0) + dt.timedelta(days=1), dt.timedelta(hours=1)
    )
    local = [
        (a.astimezone(TOKYO).strftime("%H:%M"), b.astimezone(TOKYO).strftime("%H:%M"))
        for a, b in slots
    ]
    # Утро до 10:00 — ночь Маши; после 23:00 — ночь Ивана; событие на весь день не мешает.
    assert local == [("10:00", "12:00"), ("13:00", "15:00"), ("16:30", "23:00")]

    # У кого тихие часы выключены, ночью считается 23:00–07:00.
    ivan.quiet_start = ivan.quiet_end = "00:00"
    masha.quiet_start = masha.quiet_end = "00:00"
    slots = friends.common_free_time(
        [Person(ivan, []), Person(masha, [])],
        moment(0), moment(0) + dt.timedelta(days=1), dt.timedelta(hours=1),
    )  # fmt: skip
    assert [(a.astimezone(TOKYO).hour, b.astimezone(TOKYO).hour) for a, b in slots] == [(7, 23)]

    # Разные часовые пояса: ночь каждого считается по его часам.
    masha.timezone = "Europe/Moscow"  # 07:00 в Москве — это 13:00 в Токио
    slots = friends.common_free_time(
        [Person(ivan, []), Person(masha, [])],
        moment(0), moment(0) + dt.timedelta(days=1), dt.timedelta(hours=1),
    )  # fmt: skip
    assert [(a.astimezone(TOKYO).hour, b.astimezone(TOKYO).hour) for a, b in slots] == [(13, 23)]


# --- приглашение ---


async def test_friendship_needs_a_link_and_the_other_persons_consent(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    user: User,
) -> None:  # fmt: skip
    await add_masha(deps, google, tg)
    # Функция выключена, пока человек о ней не попросит.
    await tg.text("/friends")
    assert telegram.last_text == "🤝 Функция «Друзья и общее время» пока выключена. Включить?"
    llm.call(("update_settings", {"unfreeze": ["friends"]}))
    llm.call(("invite_friend", {})).say("Перешли ссылку другу.")
    await tg.text("хочу добавить Машу в друзья")
    assert "invite_friend" not in tool_names(llm, 0) and "invite_friend" in tool_names(llm, 1)
    link_message = telegram.last_text
    assert link_message.startswith(
        "🤝 Перешли это приглашение другу:\nhttps://t.me/test_bot?start="
    )
    assert "названий и времени твоих событий он не узнает" in link_message
    async with deps.db.session() as session:
        (invite,) = (await session.scalars(select(FriendInvite))).all()
    assert f"start={INVITE_PREFIX}{invite.token}" in link_message

    # Своё приглашение принять нельзя.
    await tg.text(f"/start {INVITE_PREFIX}{invite.token}")
    assert telegram.last_text == "Это твоё собственное приглашение — перешли ссылку другу."

    # Маша открывает ссылку: бот спрашивает согласия, дружбы пока нет.
    await tg.text(f"/start {INVITE_PREFIX}{invite.token}", user_id=MASHA_ID)
    question = telegram.sent_to(MASHA_ID)[-1]
    assert question.text.startswith("🤝 <b>Иван</b> приглашает тебя в друзья.")
    assert [b.text for b in buttons(question)] == ["✅ Принять", "Отклонить"]
    async with deps.db.session() as session:
        assert (await session.scalars(select(Friendship))).all() == []

    await tg.click(buttons(question)[0].callback_data, user_id=MASHA_ID)
    assert telegram.of("EditMessageText")[-1].text.startswith("🤝 Вы с <b>Иван</b> теперь друзья.")
    assert telegram.sent_to(USER_ID)[-1].text.startswith("🤝 <b>Маша</b> принял приглашение")
    async with deps.db.session() as session:
        assert await friends.are_friends(session, USER_ID, MASHA_ID)
        masha = await session.get(User, MASHA_ID)
        assert masha is not None and features.is_on(masha, "friends")
        # Приглашение одноразовое.
        assert (await session.scalars(select(FriendInvite))).all() == []
    await tg.click(buttons(question)[0].callback_data, user_id=MASHA_ID)
    assert telegram.of("EditMessageText")[-1].text == view.INVITE_OUTDATED

    await tg.text("/friends")
    screen = telegram.sent_to(USER_ID)[-1]
    assert "• Маша (@masha)" in screen.text
    assert [b.text for b in buttons(screen)] == ["➕ Пригласить друга", "✖ Маша"]
    llm.say("У тебя в друзьях Маша.")
    await tg.text("кто у меня в друзьях?")
    assert "Друзья: Маша (@masha)." in llm.context()

    # Убрать друга может любой из двоих.
    await tg.click(FriendCb(action="remove", ref=str(USER_ID)).pack(), user_id=MASHA_ID)
    async with deps.db.session() as session:
        assert not await friends.are_friends(session, USER_ID, MASHA_ID)


async def test_invite_can_be_declined_or_expire(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, user: User
) -> None:
    await add_masha(deps, google, tg)
    async with deps.db.session() as session:
        declined = await friends.create_invite(session, USER_ID)
        old = await friends.create_invite(session, USER_ID)
        old.created_at = utcnow() - dt.timedelta(days=8)
        await session.commit()

    # Сам приглашающий принять своё приглашение не может, даже добравшись до кнопки.
    await tg.click(FriendCb(action="accept", ref=declined.token).pack())
    assert "твоё собственное приглашение" in telegram.of("EditMessageText")[-1].text

    await tg.click(FriendCb(action="decline", ref=declined.token).pack(), user_id=MASHA_ID)
    assert telegram.of("EditMessageText")[-1].text == "👌 Приглашение отклонено."
    await tg.text(f"/start {INVITE_PREFIX}{old.token}", user_id=MASHA_ID)
    assert telegram.sent_to(MASHA_ID)[-1].text == view.INVITE_OUTDATED
    await tg.text(f"/start {INVITE_PREFIX}nothing", user_id=MASHA_ID)
    assert telegram.sent_to(MASHA_ID)[-1].text == view.INVITE_OUTDATED
    async with deps.db.session() as session:
        assert (await session.scalars(select(Friendship))).all() == []
        # Обычный /start приглашением не считается.
        with_error = None
        try:
            await friends.find(session, USER_ID, "Маша")
        except FriendError as exc:
            with_error = str(exc)
    assert with_error is not None and "друзей пока нет" in with_error


# --- общее свободное время ---


async def test_assistant_finds_time_when_both_are_free(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    await add_masha(deps, google, tg)
    await befriend(deps)
    google.add_event("work@group", "Созвон", at(2, 10), at(2, 12))
    google.add_event("masha-family@group", "Секретный врач", at(2, 14), at(2, 16))
    google.add_event("masha-work@group", "Отпуск", at(2, 0).date(), at(3, 0).date())

    day = at(2, 0).date().isoformat()
    llm.call(
        ("find_time_with_friend", {"friend": "Маше", "date_from": day, "duration_minutes": 90})
    ).say("Вы оба свободны с 7 до 10, с 12 до 14 и после 16.")
    await tg.text("когда мы с Машей можем встретиться послезавтра на полтора часа?")
    result = llm.tool_results()[-1]
    assert result["friend"] == "Маша"
    assert [(slot["from"], slot["to"]) for slot in result["both_free"]] == [
        ("07:00", "10:00"), ("12:00", "14:00"), ("16:00", "23:00"),
    ]  # fmt: skip
    assert result["both_free"][0]["date"] == day
    # Модель получает только общие окна: событий друга и их названий в ответе нет.
    assert "Секретный врач" not in str(result) and "busy" not in result

    # У Маши другой часовой пояс — об этом сказано.
    async with deps.db.session() as session:
        masha = await session.get(User, MASHA_ID)
        assert masha is not None
        masha.timezone = "Europe/Moscow"
        await session.commit()
    llm.call(("find_time_with_friend", {"friend": "@masha", "date_from": day})).say("Нашёл.")
    await tg.text("а если учесть, что она в Москве?")
    assert "другой часовой пояс (UTC+03:00)" in llm.tool_results()[-1]["friend_timezone"]

    # Ошибки — словами: незнакомое имя, слишком длинный период.
    for arguments, reason in (
        ({"friend": "Виталий", "date_from": day}, "среди друзей нет «Виталий». Друзья: Маша"),
        (
            {"friend": "Маша", "date_from": day, "date_to": at(30, 0).date().isoformat()},
            "не больше чем в 14 днях",
        ),
    ):
        llm.call(("find_time_with_friend", arguments)).say("Не получилось.")
        await tg.text("найди время")
        assert reason in llm.tool_results()[-1]["error"]


async def test_friend_without_calendar_is_named_in_the_error(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, google: FakeGoogle, connected_user: User
) -> None:
    await add_masha(deps, google, tg, connected=False)
    await befriend(deps)
    llm.call(
        ("find_time_with_friend", {"friend": "Маша", "date_from": at(1, 0).date().isoformat()})
    ).say("У Маши не подключён календарь.")
    await tg.text("когда мы с Машей свободны завтра?")
    error = llm.tool_results()[-1]["error"]
    assert "у друга (Маша) сейчас недоступен календарь" in error and "/connect" in error


# --- предложение встречи ---


async def test_meeting_is_proposed_after_confirmation_and_lands_in_both_calendars(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    await add_masha(deps, google, tg, tz="Europe/Moscow")
    await befriend(deps)
    start = at(2, 15)
    llm.call(
        (
            "propose_meeting",
            {"friend": "Маше", "start": start.replace(tzinfo=None).isoformat(), "title": "Кофе"},
        )
    ).say("Отправить Маше предложение?")
    await tg.text("предложи Маше кофе послезавтра в 15:00")
    assert llm.tool_results()[-1]["status"] == "awaiting_confirmation"
    question = telegram.sent_to(USER_ID)[-1]
    assert question.text.startswith("❓ Отправить Маша предложение встречи: «Кофе», ")
    assert "15:00–16:00?" in question.text
    assert [b.text for b in buttons(question)] == ["📨 Отправить", "Не надо"]
    # Пока человек не подтвердил, Маше ничего не ушло.
    assert telegram.sent_to(MASHA_ID) == []

    await tg.text("да")
    sent = telegram.sent_to(USER_ID)[-1].text
    assert (
        sent.startswith("📨 Отправил Маша предложение: «Кофе», ")
        and "Сообщу, когда ответит" in sent
    )
    proposal_message = telegram.sent_to(MASHA_ID)[-1]
    # Маша видит время по своим часам: 15:00 в Токио — это 09:00 в Москве.
    assert proposal_message.text.startswith("📅 <b>Иван</b> предлагает встречу: «Кофе»\n")
    assert "09:00–10:00" in proposal_message.text
    assert [b.text for b in buttons(proposal_message)] == ["✅ Подходит", "Не подходит"]
    async with deps.db.session() as session:
        (proposal,) = (await session.scalars(select(MeetingProposal))).all()
    assert proposal.status == "pending"

    await tg.click(MeetCb(ok=True, proposal_id=proposal.id).pack(), user_id=MASHA_ID)
    agreed = telegram.of("EditMessageText")[-1].text
    assert agreed.startswith("✅ Договорились: «Кофе» с Иван, ") and "09:00–10:00" in agreed
    told = telegram.sent_to(USER_ID)[-1].text
    assert told.startswith("✅ <b>Маша</b> согласен: «Кофе», ") and "15:00–16:00" in told
    assert "Записал в твой семейный календарь." in told
    # Событие появилось в семейных календарях обоих — и только там.
    (mine,) = google.events["family@group"].values()
    (hers,) = google.events["masha-family@group"].values()
    assert mine["summary"] == "Кофе — с Маша" and hers["summary"] == "Кофе — с Иван"
    assert dt.datetime.fromisoformat(mine["start"]["dateTime"]).astimezone(UTC) == start.astimezone(
        UTC
    )
    assert google.events["work@group"] == {} and google.events["masha-work@group"] == {}

    # Повторное нажатие ничего не добавляет.
    await tg.click(MeetCb(ok=True, proposal_id=proposal.id).pack(), user_id=MASHA_ID)
    assert telegram.of("AnswerCallbackQuery")[-1].text == PROPOSAL_CLOSED
    assert len(google.events["family@group"]) == 1

    llm.say("Маша согласилась, встреча в календаре.")
    await tg.text("что с кофе?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("Маша согласился на встречу «Кофе»" in note for note in notes)


async def test_declined_and_outdated_proposals(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    await add_masha(deps, google, tg)
    await befriend(deps)
    start = at(1, 18)
    arguments = {"friend": "Маша", "start": start.replace(tzinfo=None).isoformat(), "title": "Ужин"}

    # Отправитель передумал — никому ничего не уходит.
    llm.call(("propose_meeting", arguments)).say("Отправить?")
    await tg.text("предложи Маше ужин завтра в 18")
    await tg.click(buttons(telegram.sent_to(USER_ID)[-1])[1].callback_data)
    assert telegram.last_text == "👌 Никому ничего не отправил."
    assert telegram.sent_to(MASHA_ID) == []

    # Маше не подходит: Иван узнаёт об отказе, в календарях пусто, встречного предложения нет.
    llm.call(("propose_meeting", arguments)).say("Отправить?")
    await tg.text("всё-таки предложи")
    await tg.click(buttons(telegram.sent_to(USER_ID)[-1])[0].callback_data)
    async with deps.db.session() as session:
        (proposal,) = (await session.scalars(select(MeetingProposal))).all()
    await tg.click(MeetCb(ok=False, proposal_id=proposal.id).pack(), user_id=MASHA_ID)
    assert telegram.of("EditMessageText")[-1].text.startswith("👌 Отказ отправлен: «Ужин» с Иван")
    assert telegram.sent_to(USER_ID)[-1].text.startswith("🙅 <b>Маша</b>: не подходит — «Ужин»")
    assert google.events["family@group"] == {} and google.events["masha-family@group"] == {}

    # Чужое и устаревшее предложение принять нельзя.
    async with deps.db.session() as session:
        me, masha = await session.get(User, USER_ID), await session.get(User, MASHA_ID)
        assert me is not None and masha is not None
        fresh = await friends.create_proposal(
            session, me, masha, title="Кино", start=start, end=start + dt.timedelta(hours=2)
        )
        stale = await friends.create_proposal(
            session, me, masha, title="Давно", start=start, end=start + dt.timedelta(hours=1)
        )
        stale.created_at = utcnow() - dt.timedelta(hours=49)
        await session.commit()
    await tg.click(MeetCb(ok=True, proposal_id=fresh.id).pack())  # нажал сам отправитель
    assert telegram.of("AnswerCallbackQuery")[-1].text == PROPOSAL_CLOSED
    await tg.click(MeetCb(ok=True, proposal_id=stale.id).pack(), user_id=MASHA_ID)
    assert telegram.of("AnswerCallbackQuery")[-1].text == PROPOSAL_CLOSED
    assert google.events["masha-family@group"] == {}

    # Время в прошлом и незнакомый человек — ошибки ещё до вопроса с кнопками.
    past = (now_for(connected_user) - dt.timedelta(hours=1)).replace(tzinfo=None).isoformat()
    for bad, reason in (
        ({"friend": "Маша", "start": past}, "это время уже прошло"),
        ({**arguments, "friend": "Виталий"}, "среди друзей нет «Виталий»"),
    ):
        llm.call(("propose_meeting", bad)).say("Не получилось.")
        await tg.text("предложи встречу")
        assert reason in llm.tool_results()[-1]["error"]
