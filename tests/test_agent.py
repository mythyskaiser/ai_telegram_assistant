"""LLM-ядро: агентный цикл и инструменты."""

from __future__ import annotations

import datetime as dt
import json

import httpx
import openai
import pytest
from sqlalchemy import select

from app.db.models import ChatMessage, PendingAction, Reminder, User
from app.deps import Deps
from app.errors import LLMError
from app.llm.tools import registry
from app.services import lists, notes
from app.services.users import now_for
from app.timeutils import UTC, get_tz
from tests.conftest import DEFAULT_TOOLS, FakeLLM
from tests.fake_google import FakeGoogle

TOKYO = get_tz("Asia/Tokyo")


async def ask(deps: Deps, user: User, text: str):
    async with deps.db.session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        return await deps.agent.run(session, stored, text)


def test_tool_schemas_are_plain_json_schema() -> None:
    schemas = registry.schemas()
    names = {s["function"]["name"] for s in schemas}
    # Инструменты из ТЗ на месте.
    assert {
        "get_calendar_events", "create_calendar_event", "get_unread_emails",
        "get_shopping_list", "add_to_shopping_list", "mark_shopping_done", "set_alarm",
    } <= names  # fmt: skip
    dumped = json.dumps(schemas)
    assert "$ref" not in dumped and "anyOf" not in dumped and "date-time" not in dumped
    create = next(s for s in schemas if s["function"]["name"] == "create_calendar_event")
    params = create["function"]["parameters"]
    assert params["required"] == ["calendar", "title", "start"]
    assert params["properties"]["calendar"]["enum"] == ["work", "family"]
    # Необязательные поля допускают null, иначе строгие модели выдумывают значение.
    assert params["properties"]["location"]["type"] == ["string", "null"]
    update = next(s for s in schemas if s["function"]["name"] == "update_calendar_event")
    move_to = update["function"]["parameters"]["properties"]["move_to_calendar"]
    assert move_to["enum"] == ["work", "family", None]


async def test_blank_strings_from_model_mean_no_value(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(
        ("add_to_shopping_list", {"items": [{"title": "молоко", "quantity": ""}]}),
        ("add_todo", {"items": [{"title": "оплатить интернет", "due_date": ""}]}),
        ("add_todo", {"items": [{"title": "", "due_date": None}]}),
    ).say("Готово")
    await ask(deps, user, "добавь молоко и дело оплатить интернет")
    shopping, todo, empty_title = llm.tool_results()
    assert "quantity" not in shopping["added"][0]
    assert "due_date" not in todo["added"][0]
    assert "некорректные аргументы" in empty_title["error"]


async def test_tool_call_then_answer(deps: Deps, user: User, llm: FakeLLM) -> None:
    items = [{"title": "молоко", "quantity": "2 л"}, {"title": "хлеб"}]
    llm.call(("add_to_shopping_list", {"items": items})).say("Добавил молоко и хлеб 🛒")

    reply = await ask(deps, user, "добавь молоко 2 литра и хлеб")

    assert reply.text == "Добавил молоко и хлеб 🛒"
    assert reply.tools_used == ["add_to_shopping_list"]
    async with deps.db.session() as session:
        items = await lists.get_items(session, user.id, "shopping")
        assert [(i.title, i.quantity) for i in items] == [("Молоко", "2 л"), ("Хлеб", None)]

    first, second = llm.requests
    assert first["model"] == "test-model"
    # Правила, реплика и контекст этого запроса.
    assert [m["role"] for m in first["messages"]] == ["system", "user", "system"]
    assert [t["function"]["name"] for t in first["tools"]] == DEFAULT_TOOLS
    # Во втором запросе модель видит свой вызов и результат инструмента.
    assert [m["role"] for m in second["messages"]] == [
        "system", "user", "system", "assistant", "tool",
    ]  # fmt: skip
    assert [i["title"] for i in llm.tool_results()[0]["added"]] == ["Молоко", "Хлеб"]


async def test_system_prompt_has_local_time_and_google_status(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    llm.say("ок")
    await ask(deps, user, "привет")
    system = llm.context(0)
    now = now_for(user)
    assert "Asia/Tokyo (UTC+09:00)" in system
    assert now.date().isoformat() in system
    assert "Google: не подключён" in system and "/connect" in system


async def test_history_gives_context_to_next_turn(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(("get_shopping_list", {})).say("Список пуст")
    await ask(deps, user, "что купить?")
    llm.say("Больше ничего")
    await ask(deps, user, "а ещё?")

    roles = [m["role"] for m in llm.requests[-1]["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user", "system"]
    async with deps.db.session() as session:
        stored = (await session.scalars(select(ChatMessage))).all()
        assert len(stored) == 6


async def test_tool_errors_are_returned_to_model(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(
        ("no_such_tool", {}),
        ("set_alarm", {"time": "не время"}),
        ("add_to_shopping_list", "{broken json"),
        ("get_calendar_events", {"date_from": "2026-11-28"}),
    ).say("Не вышло")
    await ask(deps, user, "сделай что-нибудь")
    errors = [r["error"] for r in llm.tool_results()]
    assert "неизвестный инструмент" in errors[0]
    assert "некорректные аргументы" in errors[1] and "time" in errors[1]
    assert "некорректные аргументы" in errors[2]
    assert "/connect" in errors[3]  # Google не подключён — модель подскажет команду


async def test_tool_round_limit_forces_final_answer(deps: Deps, user: User, llm: FakeLLM) -> None:
    for _ in range(6):
        llm.call(("get_shopping_list", {}))
    llm.say("Итог")
    reply = await ask(deps, user, "зациклись")
    assert reply.text == "Итог"
    assert llm.requests[-1]["tool_choice"] == "none"


async def test_llm_failure_becomes_readable_error(deps: Deps, user: User, llm: FakeLLM) -> None:
    request = httpx.Request("POST", "https://llm.test/chat/completions")
    llm.fail(openai.APITimeoutError(request)).fail(openai.APITimeoutError(request))
    with pytest.raises(LLMError, match="не ответила"):
        await ask(deps, user, "привет")
    assert len(llm.requests) == 2  # после таймаута была вторая попытка

    llm.fail(openai.APIConnectionError(request=request))
    with pytest.raises(LLMError, match="связаться"):
        await ask(deps, user, "привет")
    async with deps.db.session() as session:
        assert (await session.scalars(select(ChatMessage))).all() == []


async def test_hung_request_is_cut_off_and_retried(deps: Deps, user: User, llm: FakeLLM) -> None:
    deps.agent._request_timeout = 0.05
    llm.hang().say("Ответил со второй попытки")
    reply = await ask(deps, user, "привет")
    assert reply.text == "Ответил со второй попытки" and len(llm.requests) == 2

    llm.hang().hang()
    with pytest.raises(LLMError, match="не ответила"):
        await ask(deps, user, "привет")


# --- инструменты ---


async def test_alarm_without_a_named_day_goes_to_the_nearest_such_time(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    now = now_for(user)
    # Время суток, до которого три часа, и та же минута на сутки позже — так ошибалась модель:
    # ночью «на 7:00» она ставила на завтрашнее утро.
    clock = (now + dt.timedelta(hours=3)).replace(second=0, microsecond=0)
    day_later = (clock + dt.timedelta(days=1)).replace(tzinfo=None).isoformat()

    async def set_alarm(**arguments: object) -> dict:
        llm.call(("set_alarm", arguments)).say("Поставил.")
        await ask(deps, user, "поставь будильник")
        return llm.tool_results()[-1]

    # День не назван: когда сработать, решает код — ближайшее такое время.
    moved = await set_alarm(time=day_later, day_named=False)
    assert moved["alarm"]["time"] == clock.isoformat(timespec="minutes")
    assert "ближайшее такое время" in moved["note"]
    # День назван — время остаётся таким, каким его назвали.
    kept = await set_alarm(time=day_later, day_named=True)
    assert kept["alarm"]["time"] == (clock + dt.timedelta(days=1)).isoformat(timespec="minutes")
    assert "note" not in kept
    # Модель не ответила, назван ли день, — бот ничего не правит.
    assert "note" not in await set_alarm(time=day_later)
    # Время выбрано верно — править нечего.
    right = await set_alarm(time=clock.replace(tzinfo=None).isoformat(), day_named=False)
    assert right["alarm"]["time"] == clock.isoformat(timespec="minutes") and "note" not in right
    # Сегодня это время уже прошло: ближайшее — завтра, без ошибки и переспрашивания.
    passed = (now - dt.timedelta(hours=2)).replace(second=0, microsecond=0)
    later = await set_alarm(time=passed.replace(tzinfo=None).isoformat(), day_named=False)
    expected = (passed + dt.timedelta(days=1)).isoformat(timespec="minutes")
    assert later["alarm"]["time"] == expected and "error" not in later
    # С названным днём прошедшее время — по-прежнему ошибка, которую модель объяснит.
    wrong = await set_alarm(time=passed.replace(tzinfo=None).isoformat(), day_named=True)
    assert "уже прошло" in wrong["error"]

    # Модель обязана ответить, назван ли день; проверка аргументов его отсутствие допускает.
    schema = registry.schemas(["set_alarm"])[0]["function"]["parameters"]
    assert "day_named" in schema["required"]
    assert schema["properties"]["day_named"]["type"] == "boolean"


async def test_set_alarm_uses_user_timezone(deps: Deps, user: User, llm: FakeLLM) -> None:
    tomorrow_7 = (now_for(user) + dt.timedelta(days=1)).replace(
        hour=7, minute=0, second=0, microsecond=0, tzinfo=None
    )
    llm.call(
        ("set_alarm", {"time": tomorrow_7.isoformat(timespec="minutes"), "repeat": "weekdays"}),
        ("set_alarm", {"time": "2020-01-01T07:00"}),
    ).say("Поставил")
    await ask(deps, user, "будильник на 7 по будням")

    ok, past = llm.tool_results()
    assert ok["alarm"]["repeat"] == "weekdays" and ok["alarm"]["time"].endswith("07:00+09:00")
    assert "уже прошло" in past["error"]
    async with deps.db.session() as session:
        alarm = (await session.scalars(select(Reminder))).one()
        # 07:00 в Токио — это 22:00 UTC предыдущего дня.
        assert alarm.fire_at == tomorrow_7.replace(tzinfo=TOKYO).astimezone(UTC)
        assert alarm.fire_at.hour == 22


async def test_calendar_tools_create_and_reschedule(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    llm.call(
        ("create_calendar_event", {
            "calendar": "family", "title": "Встреча с врачом", "start": "2027-03-10T15:00",
        })
    ).say("Записал")  # fmt: skip
    await ask(deps, connected_user, "Запиши встречу с врачом на 10 марта в 15:00 в семейный")
    created = llm.tool_results()[0]["event"]
    assert created["calendar_title"] == "семейный"
    assert (created["start"], created["end"]) == (
        "2027-03-10T15:00+09:00", "2027-03-10T16:00+09:00",
    )  # fmt: skip
    assert len(google.events["family@group"]) == 1 and not google.events["work@group"]

    # Перенос: меняется только начало, длительность сохраняется.
    llm.call(
        ("update_calendar_event", {
            "calendar": "family", "event_id": created["id"], "start": "2027-03-11T10:30",
        })
    ).say("Перенёс")  # fmt: skip
    await ask(deps, connected_user, "перенеси на 11-е на 10:30")
    updated = llm.tool_results()[-1]["event"]
    assert (updated["start"], updated["end"]) == (
        "2027-03-11T10:30+09:00", "2027-03-11T11:30+09:00",
    )  # fmt: skip


async def test_get_events_tool_merges_calendars(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    day = dt.date(2027, 3, 10)

    def at(hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(hour, minute), TOKYO)

    google.add_event("family@group", "Ужин", at(18, 30), at(20))
    google.add_event("work@group", "Созвон", at(10), at(11))
    llm.call(("get_calendar_events", {"date_from": "2027-03-10"})).say("2 события")
    await ask(deps, connected_user, "что у меня 10 марта?")
    result = llm.tool_results()[0]
    assert [(e["title"], e["calendar"], e["calendar_title"]) for e in result["events"]] == [
        ("Созвон", "work", "рабочий"),
        ("Ужин", "family", "семейный"),
    ]


async def test_delete_event_only_asks_for_confirmation(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    start = dt.datetime(2027, 3, 10, 15, 0, tzinfo=TOKYO)
    event_id = google.add_event("work@group", "Созвон", start, start + dt.timedelta(hours=1))
    llm.call(("delete_calendar_event", {"calendar": "work", "event_id": event_id})).say(
        "Подтверди отмену кнопкой"
    )
    reply = await ask(deps, connected_user, "отмени созвон")

    assert llm.tool_results()[0]["status"] == "awaiting_user_confirmation"
    assert event_id in google.events["work@group"]  # событие на месте
    assert len(reply.confirmations) == 1 and "Созвон" in reply.confirmations[0].text
    async with deps.db.session() as session:
        action = (await session.scalars(select(PendingAction))).one()
        assert action.id == reply.confirmations[0].action_id
        assert action.payload["event_id"] == event_id


async def test_mail_tool_never_exposes_bodies(
    deps: Deps, connected_user: User, llm: FakeLLM, google: FakeGoogle
) -> None:
    google.add_message("Банк <bank@example.com>", "Выписка", "Ваша выписка готова",
                       body="СЕКРЕТНОЕ СОДЕРЖИМОЕ", important=True)  # fmt: skip
    llm.call(("get_unread_emails", {"limit": 5})).say("Одно письмо от банка")
    await ask(deps, connected_user, "есть новые письма?")

    result = llm.tool_results()[0]
    assert result["total_unread"] == 1
    assert result["emails"][0]["from"] == "Банк" and result["emails"][0]["snippet"]
    everything_sent_to_llm = json.dumps(llm.requests, ensure_ascii=False)
    assert "СЕКРЕТНОЕ" not in everything_sent_to_llm


async def test_notes_and_settings_tools(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.call(
        ("save_note", {"text": "Код от домофона — 1234"}),
        ("update_settings", {"timezone": "Europe/Moscow", "digest_time": "08:30"}),
        ("update_settings", {"timezone": "Луна"}),
    ).say("Готово")
    await ask(deps, user, "запомни код 1234, я в Москве, сводку в 8:30")
    saved, settings_ok, settings_bad = llm.tool_results()
    assert saved["status"] == "saved"
    assert settings_ok["settings"]["timezone"].startswith("Europe/Moscow (UTC+03:00)")
    assert "неизвестный часовой пояс" in settings_bad["error"]
    async with deps.db.session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        assert (stored.timezone, stored.digest_enabled, stored.digest_time) == (
            "Europe/Moscow", True, "08:30",
        )  # fmt: skip
        assert len(await notes.find(session, user.id, "домофон")) == 1
