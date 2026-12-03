"""Справочник функций, набор инструментов по включённым функциям и учёт работы модели."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from app import features
from app.db.models import LlmCall, User
from app.deps import Deps
from app.llm.prompts import SYSTEM_RULES, build_context
from app.llm.tools import registry
from app.llm.usage import Usage, read_usage, total_cost
from app.timeutils import get_tz
from tests.conftest import (
    DEFAULT_FEATURES,
    DEFAULT_TOOLS,
    USER_ID,
    FakeLLM,
    FakeTelegram,
    UpdateFactory,
)

# Функции, которые выключены, пока человек сам их не включит.
OPTIONAL = {feature.key for feature in features.FEATURES if feature.opt_in}
NOW = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)


def user_with(frozen: dict[str, str | None] | None = None) -> User:
    return User(id=1, first_name="Иван", timezone="Asia/Tokyo", frozen_features=frozen)


def tool_names(request: dict[str, Any]) -> list[str]:
    return [tool["function"]["name"] for tool in request["tools"]]


# --- справочник ---


def test_every_tool_belongs_to_exactly_one_place() -> None:
    """Новый инструмент нужно внести в справочник, иначе его не заморозить и не посчитать."""
    in_features = [tool for feature in features.FEATURES for tool in feature.tools]
    assert len(in_features) == len(set(in_features))  # один инструмент — одна функция
    assert not set(in_features) & features.ALWAYS_ON_TOOLS
    assert set(in_features) | features.ALWAYS_ON_TOOLS == set(registry.names)
    keys = [feature.key for feature in features.FEATURES]
    assert len(keys) == len(set(keys))
    for feature in features.FEATURES:
        assert set(feature.requires) <= set(keys) and feature.key not in feature.requires
    assert features.owner_of("mark_habit_done") is features.BY_KEY["habits"]
    assert features.owner_of("update_settings") is None


def test_frozen_feature_stops_the_ones_that_need_it() -> None:
    # У нового человека работает всё, кроме функций «по желанию»: их включают сами.
    everything = DEFAULT_FEATURES
    assert features.active_keys(user_with(), NOW) == everything
    assert features.allowed_tools(user_with(), NOW) == set(DEFAULT_TOOLS)

    # Заморожен календарь: вместе с ним стоит план дня, хотя его человек не трогал.
    user = user_with({"calendar": None})
    assert features.frozen_keys(user, NOW) == {"calendar"} | OPTIONAL
    assert features.active_keys(user, NOW) == everything - {"calendar", "plan"}
    waiting = features.missing_requirements(user, NOW)
    assert list(waiting) == ["plan"] and [f.key for f in waiting["plan"]] == ["calendar"]
    assert [f.key for f in features.dependents("calendar")] == ["plan", "friends"]
    assert [f.key for f in features.dependents("mail")] == ["contacts"]
    assert features.dependents("habits") == []
    allowed = features.allowed_tools(user, NOW)
    assert "propose_day_plan" not in allowed and "get_calendar_events" not in allowed
    assert {"get_todo_list", "update_settings", "get_screen"} <= allowed

    # Вернули календарь — план дня ожил сам: его никто не замораживал.
    assert features.active_keys(user_with({}), NOW) == everything
    # Неизвестное название в базе не ломает бота.
    assert features.frozen_keys(user_with({"teleport": None}), NOW) == OPTIONAL


def test_freeze_until_a_date_ends_by_itself() -> None:
    until = (NOW + dt.timedelta(days=2)).isoformat()
    user = user_with({"habits": until})
    assert "habits" in features.frozen_keys(user, NOW)
    assert "habits" not in features.frozen_keys(user, NOW + dt.timedelta(days=3))
    assert "mark_habit_done" in features.allowed_tools(user, NOW + dt.timedelta(days=3))


def test_opt_in_feature_is_off_until_the_person_enables_it() -> None:
    user = user_with()
    assert features.not_enabled(user) == OPTIONAL == {"booking", "calories", "friends"}
    assert "log_food" not in features.allowed_tools(user, NOW)

    features.unfreeze(user, ["calories"])  # «включи дневник калорий»
    assert features.not_enabled(user) == {"booking", "friends"}
    assert features.is_on(user, "calories", NOW)
    assert "log_food" in features.allowed_tools(user, NOW)

    # Дальше она ведёт себя как любая другая: заморозили на срок — потом вернулась сама.
    features.freeze(user, ["calories"], NOW + dt.timedelta(days=2))
    assert not features.is_on(user, "calories", NOW)
    assert features.is_on(user, "calories", NOW + dt.timedelta(days=3))
    assert features.not_enabled(user) == {"booking", "friends"}
    # Инструменты таких функций стоят в конце списка: порядок остальных от них не зависит.
    optional = [name for name in registry.names if name not in DEFAULT_TOOLS]
    assert registry.names == [*DEFAULT_TOOLS, *optional] and len(optional) == 14


def test_tool_order_does_not_depend_on_the_set() -> None:
    names = DEFAULT_TOOLS
    allowed = features.allowed_tools(user_with({"habits": None, "mail": None}), NOW)
    kept = [schema["function"]["name"] for schema in registry.schemas(allowed)]
    # Порядок прежний, пропали только инструменты замороженных функций и тех, что без них стоят.
    assert kept == [name for name in names if name in allowed]
    gone = set(names) - set(kept)
    assert gone == {
        "start_habit_tracking", "list_habits", "mark_habit_done", "remove_habit",
        "get_unread_emails", "add_mail_contacts", "remove_mail_contacts",
    }  # fmt: skip
    assert kept[0] == "get_calendar_events"


# --- ассистент ---


async def test_model_gets_only_tools_of_enabled_features(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.say("Привет!")
    await tg.text("привет")
    assert tool_names(llm.requests[-1]) == DEFAULT_TOOLS

    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.frozen_features = {"habits": None}
        await session.commit()

    # Модель «вспомнила» инструмент замороженной функции — он не выполняется.
    llm.call(("start_habit_tracking", {"title": "Зарядка"})).say("Привычки сейчас выключены.")
    await tg.text("хочу каждый день делать зарядку")
    sent = tool_names(llm.requests[-2])
    assert "start_habit_tracking" not in sent and "mark_habit_done" not in sent
    assert len(sent) == len(DEFAULT_TOOLS) - 4
    assert llm.tool_results()[-1] == {"error": "эта функция сейчас выключена у пользователя"}


async def test_every_model_call_is_accounted(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    llm.usage = SimpleNamespace(
        prompt_tokens=20670,
        completion_tokens=111,
        cost=0.0899,
        prompt_tokens_details=SimpleNamespace(cached_tokens=14246),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=59),
    )
    llm.call(("add_to_shopping_list", {"items": [{"title": "молоко"}]})).say("Добавил молоко.")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        reply = await deps.agent.run(session, stored, "добавь молоко в покупки")

    # След ответа: два обращения к модели, в первом выбран инструмент, во втором — ответ.
    first, second = reply.steps
    assert (first.number, second.number) == (1, 2) and first.tools_offered == len(DEFAULT_TOOLS)
    (call,) = first.calls
    assert call.name == "add_to_shopping_list" and "молоко" in call.arguments
    assert "Молоко" in call.result and second.calls == []
    assert first.usage == Usage(20670, 14246, 111, 59, 0.0899)
    assert total_cost(reply.steps) == 0.0899 * 2

    # В базу пишутся только цифры и названия инструментов — без текста сообщений.
    async with deps.db.session() as session:
        rows = (await session.scalars(select(LlmCall).order_by(LlmCall.id))).all()
    assert [(r.prompt_tokens, r.cached_tokens, r.cost, r.tools) for r in rows] == [
        (20670, 14246, 0.0899, ["add_to_shopping_list"]),
        (20670, 14246, 0.0899, None),
    ]
    assert rows[0].model == "test-model" and rows[0].user_id == USER_ID
    assert rows[0].completion_tokens == 111 and rows[0].reasoning_tokens == 59


def test_usage_is_read_even_when_the_provider_says_little() -> None:
    assert read_usage(SimpleNamespace()) == Usage()
    assert read_usage(SimpleNamespace(usage=None)) == Usage()
    partial = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))
    assert read_usage(partial) == Usage(prompt_tokens=10, completion_tokens=2)
    assert total_cost([]) is None


# --- системный промпт ---


def test_rules_are_the_same_for_everyone_and_context_is_separate() -> None:
    """Правила неизменны, поэтому провайдер берёт их из кеша; всё личное — в контексте."""
    ivan = build_context(
        User(id=1, first_name="Иван", timezone="Asia/Tokyo"),
        dt.datetime(2026, 11, 29, 10, 7, tzinfo=get_tz("Asia/Tokyo")),
        None,
        google_configured=True,
    )
    masha = build_context(
        User(id=2, first_name="Маша", timezone="Europe/Moscow", city="Москва"),
        dt.datetime(2026, 12, 1, 23, 59, tzinfo=get_tz("Europe/Moscow")),
        None,
        google_configured=False,
    )
    assert ivan.startswith("# Контекст\n") and masha.startswith("# Контекст\n")
    assert "# Что ты знаешь о пользователе" in ivan
    # Время, имя и остальное личное есть только в контексте — в правилах их нет.
    for personal in ("Иван", "Asia/Tokyo", "10:07", "29 ноября"):
        assert personal in ivan and personal not in SYSTEM_RULES
    assert "Маша" in masha and "Москва" in masha and "Иван" not in masha
    # Правила не содержат подстановок, которые могли бы меняться от запроса к запросу.
    assert "{" not in SYSTEM_RULES and len(SYSTEM_RULES) > 10 * len(ivan)


async def test_request_keeps_rules_first_and_context_right_after_the_question(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    llm.say("Привет!")
    await tg.text("привет")
    llm.say("Всё хорошо.")
    await tg.text("как дела?")
    first, second = (request["messages"] for request in llm.requests)
    # Сразу за правилами идёт диалог, а не контекст: иначе смена минуты сбрасывала бы кеш.
    assert [m["role"] for m in first] == ["system", "user", "system"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "user", "system"]
    assert first[0]["content"] == second[0]["content"] == SYSTEM_RULES
    assert second[-1]["content"].startswith("# Контекст\n") and second[-2]["content"] == "как дела?"
    # В истории контекст не хранится: он собирается заново для каждого запроса.
    assert all("# Контекст" not in (m.get("content") or "") for m in second[1:3])
