"""Скорость ответа: две модели, тариф, страховка от зависаний, ответ за одно обращение."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app import main
from app.bot.trace import format_trace
from app.config import Settings
from app.db.models import ChatMessage, LlmCall, Reminder, User
from app.deps import Deps
from app.errors import LLMError
from app.files import Attachment
from app.llm import providers, routing
from app.llm.agent import REFUSED_REPLY
from app.llm.digest import DigestBuilder
from app.llm.providers import Backup
from app.llm.tier import ServiceTier
from app.llm.tools import registry
from app.llm.tools.registry import FINISHED, REPLY
from app.llm.usage import Step, ToolTrace, Usage, refused
from app.services import lists, notes
from app.services.users import now_for
from tests.conftest import USER_ID, FakeDigestLLM, FakeLLM, FakeTelegram, UpdateFactory

MAIN = "test-model"
STRONG = "strong-model"
SPARE = "spare-model"
REQUEST = httpx.Request("POST", "https://llm.test/chat/completions")


def refusal(status: int = 400) -> openai.APIStatusError:
    """Ответ провайдера с ошибкой: 400 — отклонён сам запрос, 500 — поломка у него."""
    kind = openai.BadRequestError if status == 400 else openai.InternalServerError
    return kind("отказ", response=httpx.Response(status, request=REQUEST), body=None)


async def ask(deps: Deps, user: User, text: str, attachments: Any = ()) -> Any:
    async with deps.db.session() as session:
        stored = await session.get(User, user.id)
        assert stored is not None
        return await deps.agent.run(session, stored, text, attachments)


def models(llm: FakeLLM) -> list[str]:
    return [request["model"] for request in llm.requests]


async def shopping(deps: Deps) -> list[str]:
    async with deps.db.session() as session:
        return [item.title for item in await lists.get_items(session, USER_ID, "shopping")]


def milk(**marks: Any) -> tuple[str, dict[str, Any]]:
    return ("add_to_shopping_list", {"items": [{"title": "молоко"}], **marks})


def alarm_in(user: User, hours: int, **marks: Any) -> tuple[str, dict[str, Any]]:
    when = (now_for(user) + dt.timedelta(hours=hours)).replace(tzinfo=None)
    return ("set_alarm", {"time": when.isoformat(timespec="minutes"), "text": "Паспорт", **marks})


@pytest.fixture
def strong(deps: Deps) -> None:
    """У бота есть старшая модель для сложных просьб."""
    deps.agent._strong_model = STRONG


@pytest.fixture
def spare(deps: Deps) -> FakeLLM:
    """У бота есть запасной сервис моделей: отдельный клиент и своя модель."""
    service = FakeLLM()
    deps.agent._backup = Backup(service, model=SPARE)  # type: ignore[arg-type]
    return service


@pytest.fixture
def quick(deps: Deps) -> None:
    """Включён «ответ вместе с действием»."""
    deps.agent._quick_replies = True


# --- какой модели доверить шаг ---


def test_what_counts_as_a_complex_step() -> None:
    # Чтение и обычные действия в одной области основная модель делает сама.
    assert routing.why_strong(["get_calendar_events", "get_todo_list"]) is None
    assert routing.why_strong(["add_to_shopping_list", "mark_shopping_done"]) is None
    assert routing.why_strong(["get_shopping_list", "add_todo"]) is None
    assert routing.why_strong([]) is None
    # Действие, где ошибка дорого стоит, — старшей, даже если оно одно.
    careful = routing.why_strong(["get_calendar_events", "delete_calendar_event"])
    assert careful == "действие, где ошибка дорого стоит (delete_calendar_event)"
    # Действия в разных областях — в одном шаге или вслед за уже сделанным.
    assert routing.why_strong(["add_to_shopping_list", "set_alarm"]) == (
        "действия сразу в нескольких областях"
    )
    assert routing.why_strong(["set_alarm"], {"shopping"}) is not None
    assert routing.why_strong(["get_weather"], {"shopping"}) is None  # чтение не в счёт
    assert routing.why_strong(["mark_shopping_done"], {"shopping"}) is None
    # Общие инструменты — каждый своя область.
    assert routing.why_strong(["update_settings", "remember_fact"]) is not None
    assert routing.action_areas(["update_settings", "get_screen"]) == {"update_settings"}
    # Списки не устарели: все названные инструменты существуют.
    assert set(registry.names) >= routing.CAREFUL_TOOLS | routing.READ_TOOLS
    assert not routing.CAREFUL_TOOLS & routing.READ_TOOLS


async def test_simple_request_stays_on_the_main_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    llm.call(milk()).say("Добавил молоко.")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко." and models(llm) == [MAIN, MAIN]
    assert [step.model for step in reply.steps] == [MAIN, MAIN]
    assert all(step.handed_over is None for step in reply.steps)


async def test_filter_refusal_is_answered_by_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    # У основной модели сработал фильтр содержания: тот же вопрос получает старшая.
    llm.refuse().say("Вот что известно.")
    reply = await ask(deps, user, "что там с выборами?")
    assert reply.text == "Вот что известно." and models(llm) == [MAIN, STRONG]
    first, second = reply.steps
    assert first.refused and first.handed_over == routing.REFUSED and first.proposed == []
    assert not second.refused and second.handed_over is None
    assert llm.said(0) == llm.said(1)
    assert "отказалась отвечать: сработал её фильтр" in format_trace(reply.steps)

    # Отказала и старшая — человек узнаёт причину, а бот не ходит по кругу.
    llm.refuse().refuse()
    reply = await ask(deps, user, "а подробнее?")
    assert reply.text == REFUSED_REPLY and models(llm)[2:] == [MAIN, STRONG]
    assert [step.handed_over for step in reply.steps] == [routing.REFUSED, None]


async def test_filter_refusal_is_explained_when_there_is_one_model(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    llm.refuse()
    reply = await ask(deps, user, "что там с выборами?")
    assert reply.text == REFUSED_REPLY and "/reset" in reply.text and len(llm.requests) == 1
    assert reply.steps[0].refused and reply.steps[0].handed_over is None
    assert "Модель отказалась отвечать: сработал её фильтр содержания." in format_trace(reply.steps)
    # Фильтр, который не помешал модели ответить, отказом не считается.
    message = SimpleNamespace(content="Коротко: пока ничего.", tool_calls=None)
    cut = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="content_filter")], usage=None
    )
    assert not refused(cut)


async def test_careful_action_is_decided_by_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    # Основная модель предложила стереть разговор; старшая решила иначе — переспросить.
    llm.call(("forget_conversation", {})).say("Что именно забыть?")
    reply = await ask(deps, user, "забудь это")
    assert reply.text == "Что именно забыть?" and models(llm) == [MAIN, STRONG]
    first, second = reply.steps
    assert first.proposed == ["forget_conversation"] and first.calls == []
    assert first.handed_over is not None and "дорого стоит" in first.handed_over
    assert second.model == STRONG and second.handed_over is None
    # Предложенное основной моделью не выполнено: разговор на месте, в след оно не попало.
    assert reply.tools_used == [] and reply.calls == []
    async with deps.db.session() as session:
        assert len((await session.scalars(select(ChatMessage))).all()) == 2
        logged = (await session.scalars(select(LlmCall).order_by(LlmCall.id))).all()
    assert [(call.model, call.step, call.tools) for call in logged] == [
        (MAIN, 1, None), (STRONG, 2, None),
    ]  # fmt: skip


async def test_actions_in_several_areas_go_to_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    both = [milk(), alarm_in(user, 3)]
    # Обе модели предложили одно и то же — выполняется только ответ старшей, один раз.
    llm.call(*both).call(*both).say("Добавил и напомню.")
    reply = await ask(deps, user, "добавь молоко и напомни про паспорт")
    assert models(llm) == [MAIN, STRONG, STRONG] and reply.text == "Добавил и напомню."
    assert reply.tools_used == ["add_to_shopping_list", "set_alarm"]
    assert await shopping(deps) == ["Молоко"]
    async with deps.db.session() as session:
        assert len((await session.scalars(select(Reminder))).all()) == 1
    assert reply.steps[0].handed_over == "действия сразу в нескольких областях"
    # Старшая модель получила тот же запрос, что и основная: чужого предложения в нём нет.
    assert llm.requests[1]["messages"] == llm.requests[0]["messages"]


async def test_second_area_in_a_later_step_also_goes_to_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    llm.call(milk()).call(alarm_in(user, 3)).call(alarm_in(user, 3)).say("Готово.")
    reply = await ask(deps, user, "добавь молоко, потом напомни про паспорт")
    # Молоко добавила основная; будильник — уже вторая область, его решает старшая.
    assert models(llm) == [MAIN, MAIN, STRONG, STRONG] and reply.text == "Готово."
    assert [step.handed_over is not None for step in reply.steps] == [False, True, False, False]
    assert reply.tools_used == ["add_to_shopping_list", "set_alarm"]
    # Старшая видит результат уже сделанного шага.
    assert llm.requests[2]["messages"][-1]["role"] == "tool"


async def test_request_with_a_photo_goes_straight_to_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, strong: None
) -> None:
    photo = Attachment(kind="image", name="фото.jpg", data=b"12345", mime="image/jpeg")
    llm.say("На фото чек.")
    reply = await ask(deps, user, "что тут?", [photo])
    assert reply.text == "На фото чек." and models(llm) == [STRONG]


async def test_without_a_strong_model_everything_is_done_by_the_main_one(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    llm.call(milk(), alarm_in(user, 3)).say("Готово.")
    reply = await ask(deps, user, "добавь молоко и напомни про паспорт")
    assert models(llm) == [MAIN, MAIN] and reply.steps[0].handed_over is None
    # Та же модель в обеих настройках — тоже «старшей нет».
    assert main.Agent(llm, model="a", strong_model="a", registry=registry, google=deps.google,
                      weather=deps.weather)._strong_model == ""  # fmt: skip


def test_startup_line_names_both_models(settings: Settings) -> None:
    assert Settings.model_fields["llm_model"].default == "openai/gpt-6-luna"
    line = main._models_line(settings.model_copy(update={"llm_model": "a/fast"}))
    assert line == "a/fast (сложные просьбы — openai/gpt-6-luna-pro), тариф priority"
    plain = settings.model_copy(
        update={"llm_model": "a/fast", "llm_strong_model": "", "llm_service_tier": ""}
    )
    assert main._models_line(plain) == "a/fast"


# --- запасной сервис моделей ---


async def test_main_service_talks_and_the_backup_one_serves_the_strong_model(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM, strong: None
) -> None:
    # Обычная просьба целиком остаётся на основном сервисе.
    llm.call(milk()).say("Добавил молоко.")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко." and models(llm) == [MAIN, MAIN]
    assert spare.requests == [] and all(step.fallback is None for step in reply.steps)

    # Сложный шаг решает старшая модель — она живёт на запасном сервисе.
    llm.call(("forget_conversation", {}))
    spare.say("Что именно забыть?")
    reply = await ask(deps, user, "забудь это")
    assert reply.text == "Что именно забыть?"
    assert models(llm) == [MAIN, MAIN, MAIN] and models(spare) == [STRONG]
    assert reply.steps[1].fallback is None

    # Фото основной сервис не видит вовсе: с ним сразу работает старшая модель.
    photo = Attachment(kind="image", name="фото.jpg", data=b"12345", mime="image/jpeg")
    spare.say("На фото кот.")
    reply = await ask(deps, user, "что на фото?", [photo])
    assert reply.text == "На фото кот." and len(llm.requests) == 3
    assert models(spare) == [STRONG, STRONG]


async def test_backup_model_answers_when_the_main_service_fails(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM, caplog: pytest.LogCaptureFixture
) -> None:
    def said_about_failure(level: int) -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno == level and "основной сервис моделей отказал" in record.getMessage()
        ]

    # У основного сервиса кончилась квота: тот же шаг выполняет запасная модель.
    llm.fail(refusal(429))
    spare.call(milk()).say("Добавил молоко.")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко." and await shopping(deps) == ["Молоко"]
    assert models(llm) == [MAIN] and models(spare) == [SPARE, SPARE]
    first, second = reply.steps
    assert first.model == SPARE and first.fallback == "LLM вернула ошибку 429"
    # Второй шаг основной сервис уже не спрашивает: он только что отказал.
    assert second.model == SPARE and second.fallback == providers.RESTING
    assert (
        "Основной сервис моделей не сработал (LLM вернула ошибку 429): шаг выполнила запасная "
        "модель." in format_trace(reply.steps)
    )
    # Разработчик узнаёт об отказе: это ошибка в журнале, а не тихая замена.
    assert len(said_about_failure(40)) == 1 and SPARE in said_about_failure(40)[0]

    # Пока отказ свеж, диалог ведёт запасная модель, а основной сервис не трогают.
    spare.say("Привет!")
    assert (await ask(deps, user, "привет")).text == "Привет!" and len(llm.requests) == 1

    # Время прошло: основной сервис пробуют снова. Он всё ещё молчит — это уже не новость.
    backup = deps.agent._backup
    assert backup is not None
    backup._down_until = 0.0
    llm.fail(refusal(429))
    spare.say("Снова я.")
    assert (await ask(deps, user, "ау")).text == "Снова я." and len(llm.requests) == 2
    assert len(said_about_failure(40)) == 1 and len(said_about_failure(30)) == 1

    # Сервис вернулся: отвечает опять он, и следующий отказ снова будет новостью.
    backup._down_until = 0.0
    llm.say("Я на месте.")
    reply = await ask(deps, user, "ты тут?")
    assert reply.text == "Я на месте." and reply.steps[0].model == MAIN
    assert reply.steps[0].fallback is None and not backup.main_down
    assert backup.main_failed() is True


async def test_silent_main_service_is_waited_for_only_once(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM
) -> None:
    deps.agent._request_timeout = 0.2
    llm.hang()
    spare.say("Привет!")
    reply = await ask(deps, user, "привет")
    # Без запасного сервиса бот ждал бы основной дважды; с ним — один раз.
    assert reply.text == "Привет!" and len(llm.requests) == 1
    assert reply.steps[0].fallback == "LLM не ответила вовремя" and reply.steps[0].seconds >= 0.2


async def test_idle_main_service_is_checked_with_a_tiny_request_first(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM
) -> None:
    backup = deps.agent._backup
    assert backup is not None
    backup.probe_after = 60.0

    # Сервис давно не отвечал: сначала крошечный запрос, и только потом настоящий.
    llm.say("ок").say("Привет!")
    assert (await ask(deps, user, "привет")).text == "Привет!"
    probe, real = llm.requests
    assert probe["max_tokens"] == 1 and "tools" not in probe and len(probe["messages"]) == 1
    assert len(str(probe)) < 200 and len(real["tools"]) > 40
    # Он только что ответил: следующий запрос идёт без проверки.
    llm.say("Слушаю.")
    assert (await ask(deps, user, "ау")).text == "Слушаю." and len(llm.requests) == 3

    # Простой: первый проверочный запрос не прошёл, второй прошёл — отвечает основной сервис.
    backup._answered_at -= 120
    llm.fail(refusal(502)).say("ок").say("Я тут.")
    reply = await ask(deps, user, "ты тут?")
    assert reply.text == "Я тут." and reply.steps[0].fallback is None and spare.requests == []
    assert [r.get("max_tokens") for r in llm.requests[3:]] == [1, 1, None]

    # Простой, и сервис не отвечает совсем: настоящий большой запрос ему не отправляют.
    backup._answered_at -= 120
    llm.fail(refusal(502)).fail(refusal(502))
    spare.say("Отвечаю за него.")
    reply = await ask(deps, user, "а теперь?")
    assert reply.text == "Отвечаю за него." and reply.steps[0].fallback == providers.PROBE_FAILED
    assert [r.get("max_tokens") for r in llm.requests[6:]] == [1, 1] and backup.main_down


async def test_main_service_can_be_left_alone_until_restart(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM, caplog: pytest.LogCaptureFixture
) -> None:
    backup = deps.agent._backup
    assert backup is not None
    backup.memory = 0.0
    llm.fail(refusal(502))
    spare.say("Привет!").say("И снова привет.")
    assert (await ask(deps, user, "привет")).text == "Привет!"
    assert "до перезапуска бота диалог ведёт запасная модель" in caplog.text
    # Сколько бы ни прошло времени, основной сервис больше не спрашивают.
    backup._down_until -= 10**9
    assert backup.main_down
    assert (await ask(deps, user, "ещё раз")).text == "И снова привет." and len(llm.requests) == 1


async def test_both_services_failing_is_reported_to_the_person(
    deps: Deps, user: User, llm: FakeLLM, spare: FakeLLM
) -> None:
    llm.fail(refusal(500))
    spare.fail(refusal(500))
    with pytest.raises(LLMError, match="500"):
        await ask(deps, user, "привет")
    assert len(llm.requests) == 1 and len(spare.requests) == 1


async def test_backup_settings_reach_every_part_of_the_bot(deps: Deps, settings: Settings) -> None:
    plain = main.build_deps(settings, deps.bot, deps.db, deps.http)
    assert plain.agent._backup is None and plain.matcher is not None and plain.web is not None
    assert plain.matcher._client is plain.agent._client is plain.web._client

    both = settings.model_copy(
        update={
            "llm_base_url": "https://giga.test/v1",
            "llm_model": "giga/main",
            "llm_service_tier": "",
            "llm_backup_base_url": "https://spare.test/v1",
            "llm_backup_api_key": SecretStr("spare-key-123"),
            "llm_backup_model": "spare/model",
            "llm_backup_service_tier": "priority",
            "llm_backup_retry_minutes": 30.0,
            "llm_probe_after": 60.0,
        }
    )
    built = main.build_deps(both, deps.bot, deps.db, deps.http)
    backup = built.agent._backup
    assert backup is not None and backup.model == "spare/model" and backup.tier.name == "priority"
    assert backup.memory == 1800.0 and backup.probe_after == 60.0 and backup.probe_due
    assert plain.settings.llm_probe_after == 0.0 and plain.settings.llm_backup_retry_minutes == 10
    assert str(built.agent._client.base_url).startswith("https://giga.test")
    assert str(backup.client.base_url).startswith("https://spare.test")
    assert built.agent._tier.name == ""
    # Сводка, поиск и разбор писем основной сервис не трогают: его квота — для диалога.
    assert built.matcher is not None and built.web is not None and built.digest is not None
    assert built.matcher._client is backup.client and built.matcher._model == "spare/model"
    assert built.web._client is backup.client and built.digest._client is backup.client
    assert main._models_line(both) == (
        "giga/main (сложные просьбы — openai/gpt-6-luna-pro); запасной сервис — spare/model"
    )

    # Сводку основной сервис пишет, только если для неё названа его же модель; запасной
    # тогда остаётся подстраховкой.
    assert built.digest._backup is None and built.digest._per_request == 0
    giga_news = both.model_copy(update={"news_model": "giga/main", "news_posts_per_request": 40})
    rebuilt = main.build_deps(giga_news, deps.bot, deps.db, deps.http)
    assert rebuilt.digest is not None and rebuilt.digest._client is rebuilt.agent._client
    assert rebuilt.digest._backup is rebuilt.agent._backup and rebuilt.digest._per_request == 40

    # Запасной сервис задаётся целиком: адрес без ключа и модели — ошибка в настройках.
    base = {name: getattr(settings, name) for name in Settings.model_fields}
    with pytest.raises(ValueError, match="задан не полностью"):
        Settings(_env_file=None, **{**base, "llm_backup_base_url": "https://spare.test/v1"})
    assert not settings.backup_configured and both.backup_configured


# --- ускоренный тариф ---


async def test_fast_tier_is_requested_and_dropped_when_refused(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    tier = ServiceTier("priority")
    deps.agent._tier = tier
    llm.say("Привет!")
    await ask(deps, user, "привет")
    assert llm.requests[-1]["service_tier"] == "priority"

    # Провайдер отклонил запрос с тарифом: тот же запрос уходит без него, и ответ получен.
    llm.fail(refusal()).say("Отвечаю на обычном тарифе")
    reply = await ask(deps, user, "привет")
    assert reply.text == "Отвечаю на обычном тарифе" and len(llm.requests) == 3
    assert "service_tier" in llm.requests[1] and "service_tier" not in llm.requests[2]
    # Отказ запомнен: следующая реплика не платит лишним обращением.
    llm.say("И дальше на обычном")
    await ask(deps, user, "привет")
    assert len(llm.requests) == 4 and "service_tier" not in llm.requests[3]
    # Память об отказе недолгая: потом тариф пробуется снова.
    tier._refused_until.clear()
    llm.say("Снова быстро")
    await ask(deps, user, "привет")
    assert llm.requests[-1]["service_tier"] == "priority"


async def test_refusal_that_is_not_about_the_tier_is_still_an_error(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    deps.agent._tier = ServiceTier("priority")
    # Запрос отклонён и без тарифа — значит, дело не в нём, и тариф остаётся в силе.
    llm.fail(refusal()).fail(refusal())
    with pytest.raises(LLMError, match="400"):
        await ask(deps, user, "привет")
    llm.say("Привет!")
    await ask(deps, user, "привет")
    assert llm.requests[-1]["service_tier"] == "priority"
    # Поломка у провайдера — не отказ: второй запрос «без тарифа» не делается.
    llm.fail(refusal(500))
    with pytest.raises(LLMError, match="500"):
        await ask(deps, user, "привет")
    assert len(llm.requests) == 4


async def test_no_tier_means_no_parameter(deps: Deps, user: User, llm: FakeLLM) -> None:
    llm.say("Привет!")
    await ask(deps, user, "привет")
    assert "service_tier" not in llm.requests[-1]
    assert ServiceTier("  ").name == ""


async def test_digest_request_uses_the_tier_and_survives_one_failure(
    digest_llm: FakeDigestLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.channels import Post
    from app.llm import digest as digest_module

    monkeypatch.setattr(digest_module, "RETRY_PAUSE", 0.0)
    builder = DigestBuilder(digest_llm, model="news-model", service_tier=ServiceTier("priority"))  # type: ignore[arg-type]
    posts = [Post("ru2ch", 1, dt.datetime.now(dt.UTC), "Новость дня", "https://t.me/ru2ch/1")]
    made = await builder.build(posts, {"ru2ch": "Ньюсач"})
    assert len(made.stories) == 1 and digest_llm.requests[-1]["service_tier"] == "priority"

    # Разовый сбой связи или провайдера не лишает человека сводки: запрос повторяется.
    calls = {"left": 1}
    original = digest_llm.chat.completions.create

    async def flaky(**kwargs: Any) -> Any:
        if calls["left"]:
            calls["left"] -= 1
            raise openai.APIConnectionError(request=REQUEST)
        return await original(**kwargs)

    digest_llm.chat.completions.create = flaky
    assert len((await builder.build(posts, {"ru2ch": "Ньюсач"})).stories) == 1
    # Два сбоя подряд — уже отказ с понятной причиной.
    calls["left"] = 2
    with pytest.raises(LLMError, match="недоступна"):
        await builder.build(posts, {"ru2ch": "Ньюсач"})


# --- страховка от зависаний ---


async def test_silent_request_is_repeated_and_the_first_answer_wins(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    deps.agent._repeat_after = 0.05
    llm.hang().say("Ответ пришёл со второго запроса")
    reply = await ask(deps, user, "привет")
    assert reply.text == "Ответ пришёл со второго запроса"
    assert len(llm.requests) == 2 and reply.steps[0].repeated is True
    # Оба запроса одинаковые.
    assert llm.requests[0] == llm.requests[1]

    # Когда модель отвечает вовремя, второго запроса нет.
    llm.say("Сразу")
    reply = await ask(deps, user, "привет")
    assert len(llm.requests) == 3 and reply.steps[0].repeated is False


async def test_action_is_done_once_even_if_the_request_was_repeated(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    deps.agent._repeat_after = 0.05
    llm.hang().call(milk()).say("Добавил молоко.")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко." and await shopping(deps) == ["Молоко"]


async def test_quick_failure_is_not_repeated_and_total_wait_is_still_limited(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    deps.agent._repeat_after = 0.05
    # Ошибка пришла раньше срока страховки: это ответ, а не молчание.
    llm.fail(refusal(500))
    with pytest.raises(LLMError, match="500"):
        await ask(deps, user, "привет")
    assert len(llm.requests) == 1

    # Молчат оба запроса: попытка обрывается общим пределом и повторяется, как раньше.
    deps.agent._request_timeout = 0.2
    llm.hang().hang().hang().hang()
    with pytest.raises(LLMError, match="не ответила"):
        await ask(deps, user, "привет")
    assert len(llm.requests) == 5 and llm.script == []


# --- ответ вместе с действием ---


def test_only_simple_actions_get_the_extra_parameters() -> None:
    plain = {s["function"]["name"]: s["function"]["parameters"] for s in registry.schemas()}
    fast = {
        s["function"]["name"]: s["function"]["parameters"] for s in registry.schemas(quick=True)
    }
    marked = {name for name, params in fast.items() if FINISHED in params["properties"]}
    assert marked == {
        "add_to_shopping_list", "mark_shopping_done", "remove_from_shopping_list",
        "add_todo", "mark_todo_done", "remove_todo", "set_alarm", "cancel_alarm",
        "remember_fact", "forget_fact", "save_note", "delete_note",
        "create_calendar_event", "update_calendar_event", "get_screen", "make_news_digest",
        "search_web", "add_waiting", "update_waiting", "add_leisure", "close_leisure",
        "delete_rule", "set_booking_contact", "find_places",
    }  # fmt: skip
    for name in marked:
        assert fast[name]["required"] == [*plain[name].get("required", []), FINISHED]
        assert fast[name]["properties"][REPLY]["type"] == "string"
        assert FINISHED not in plain[name]["properties"]
    # Остальные инструменты в обоих режимах одинаковы, порядок тот же.
    assert all(fast[name] == plain[name] for name in fast if name not in marked)
    assert list(fast) == list(plain)
    # Действия, после которых модель должна что-то сообщить по результату, сюда не входят.
    assert not marked & {"mark_habit_done", "log_food", "update_settings", "delete_calendar_event"}


async def test_simple_action_is_answered_without_a_second_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User, quick: None
) -> None:
    llm.call(milk(finished=True, reply="Добавил молоко в покупки."))
    await tg.text("добавь молоко в покупки")
    assert telegram.last_text == "Добавил молоко в покупки." and len(llm.requests) == 1
    assert await shopping(deps) == ["Молоко"]
    # Модели были предложены параметры «ответа вместе с действием».
    offered = {t["function"]["name"]: t["function"]["parameters"] for t in llm.requests[0]["tools"]}
    assert FINISHED in offered["add_to_shopping_list"]["required"]
    assert REPLY not in offered["get_shopping_list"]["properties"]

    # Ответ попал в историю разговора как обычная реплика ассистента.
    llm.say("Пожалуйста!")
    await tg.text("спасибо")
    past = [(m["role"], m.get("content")) for m in llm.requests[-1]["messages"]]
    assert ("assistant", "Добавил молоко в покупки.") in past


async def test_second_request_is_made_whenever_there_is_something_to_add(
    deps: Deps, user: User, llm: FakeLLM, quick: None
) -> None:
    done = {"finished": True, "reply": "Добавил молоко."}
    # Обычный успех — одно обращение.
    llm.call(milk(**done))
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко." and reply.steps[-1].answered_with_action
    assert len(llm.requests) == 1

    # Молоко уже в списке: об этом нужно сказать, и ответ пишет модель, видя результат.
    llm.call(milk(**done)).say("Молоко уже было в списке.")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Молоко уже было в списке." and len(llm.requests) == 3
    assert not any(step.answered_with_action for step in reply.steps)
    assert "already_in_list" in llm.tool_results()[-1]

    # Модель сама пометила, что шаг не последний, — текст при этом не в счёт.
    llm.call(("add_todo", {"items": [{"title": "подарок"}], "finished": False, "reply": "Ок."}))
    llm.say("Добавил. Отметить выполненным?")
    reply = await ask(deps, user, "добавь дело и отметь")
    assert reply.text == "Добавил. Отметить выполненным?" and len(llm.requests) == 5

    # Инструмент вернул ошибку: время будильника уже прошло.
    llm.call(alarm_in(user, -2, finished=True, reply="Поставил будильник.")).say("Это уже прошло.")
    reply = await ask(deps, user, "поставь будильник")
    assert reply.text == "Это уже прошло." and "error" in llm.tool_results()[-1]

    # В шаге есть чтение: ответ зависит от прочитанного.
    llm.call(("save_note", {"text": "код 1234", "finished": True, "reply": "Записал."}),
             ("get_todo_list", {})).say("Записал. Дел нет.")  # fmt: skip
    reply = await ask(deps, user, "запиши код и покажи дела")
    assert reply.text == "Записал. Дел нет."

    # Пометка «конец» без текста ответа — тоже не ответ.
    llm.call(("save_note", {"text": "ещё код", "finished": True, "reply": "  "})).say("Записал.")
    reply = await ask(deps, user, "запиши ещё")
    assert reply.text == "Записал." and not reply.steps[0].answered_with_action


async def test_request_done_in_several_steps_is_summed_up_by_the_model(
    deps: Deps, user: User, llm: FakeLLM, quick: None
) -> None:
    # Два действия подряд: последнее помечено как конец и несёт свой ответ. Он описывает
    # только последний шаг, поэтому итог всей просьбы пишет модель, видя всё сделанное.
    llm.call(("add_todo", {"items": [{"title": "подарок"}], "finished": False, "reply": ""}))
    llm.call(("mark_todo_done", {"names": ["подарок"], "finished": True, "reply": "Отметил."}))
    llm.say("Добавил дело «Подарок» и отметил его выполненным.")
    reply = await ask(deps, user, "добавь дело и сразу отметь")
    assert reply.text == "Добавил дело «Подарок» и отметил его выполненным."
    assert len(llm.requests) == 3 and not any(s.answered_with_action for s in reply.steps)

    # Сначала чтение, потом действие: о прочитанном человек тоже мог спрашивать.
    llm.call(("get_shopping_list", {})).call(milk(finished=True, reply="Добавил молоко."))
    llm.say("Список был пуст, добавил молоко.")
    reply = await ask(deps, user, "что в списке? и добавь молоко")
    assert reply.text == "Список был пуст, добавил молоко." and len(llm.requests) == 6


async def test_handed_over_step_still_counts_as_the_first_one(
    deps: Deps, user: User, llm: FakeLLM, quick: None, strong: None
) -> None:
    # Предложение основной модели не выполнялось, так что шаг старшей — первый в ходе.
    both = [milk(finished=True, reply="Добавил молоко."),
            alarm_in(user, 3, finished=True, reply="Напомню про паспорт.")]  # fmt: skip
    llm.call(*both).call(*both)
    reply = await ask(deps, user, "добавь молоко и напомни про паспорт")
    assert reply.text == "Добавил молоко.\nНапомню про паспорт." and models(llm) == [MAIN, STRONG]
    assert reply.steps[0].handed_over is not None and reply.steps[1].answered_with_action


def test_answer_is_left_to_the_model_when_the_step_changed_more_than_it_knew(deps: Deps) -> None:
    agent = deps.agent
    agent._quick_replies = True
    done = [("save_note", {"finished": True, "reply": "Записал."}, {"status": "saved", "note": {}})]

    def state(**changes: Any) -> Any:
        base = dict(features_changed=False, forget_conversation=False, confirmations=[],
                    portion_questions=[])  # fmt: skip
        return SimpleNamespace(**{**base, **changes})

    assert agent._answer_with_action(done, state(), 0) == "Записал."
    # В шаге появились кнопки с вопросом, сменился набор функций или попросили забыть разговор.
    assert agent._answer_with_action(done, state(confirmations=[object()]), 0) is None
    assert agent._answer_with_action(done, state(portion_questions=[object()]), 0) is None
    assert agent._answer_with_action(done, state(features_changed=True), 0) is None
    assert agent._answer_with_action(done, state(forget_conversation=True), 0) is None
    # Кнопка, показанная шагом раньше, ответу не мешает.
    assert agent._answer_with_action(done, state(confirmations=[object()]), 1) == "Записал."
    # Пустой шаг и выключенный режим ответа не дают.
    assert agent._answer_with_action([], state(), 0) is None
    agent._quick_replies = False
    assert agent._answer_with_action(done, state(), 0) is None


async def test_alarm_moved_by_the_bot_is_reported_by_the_model(
    deps: Deps, user: User, llm: FakeLLM, quick: None
) -> None:
    # Модель поставила «на завтра» и заранее написала об этом, а бот перенёс будильник на
    # ближайшее такое время: готовый ответ уже неверен, и его пишет модель, видя результат.
    clock = (now_for(user) + dt.timedelta(hours=3)).replace(second=0, microsecond=0)
    day_later = (clock + dt.timedelta(days=1)).replace(tzinfo=None).isoformat()
    llm.call(
        ("set_alarm", {"time": day_later, "day_named": False, "finished": True,
                       "reply": "Поставил на завтра."})
    ).say("Поставил на сегодня.")  # fmt: skip
    reply = await ask(deps, user, "поставь будильник на семь")
    assert reply.text == "Поставил на сегодня." and len(llm.requests) == 2
    assert not reply.steps[0].answered_with_action


async def test_several_actions_give_one_answer(
    deps: Deps, user: User, llm: FakeLLM, quick: None
) -> None:
    same = "Добавил молоко."
    llm.call(
        milk(finished=True, reply=same),
        ("save_note", {"text": "код 1234", "finished": True, "reply": "Записал код."}),
        ("add_todo", {"items": [{"title": "подарок"}], "finished": True, "reply": same}),
    )  # fmt: skip
    reply = await ask(deps, user, "добавь молоко, запиши код, добавь дело")
    # Ответы склеены по порядку, одинаковые не повторяются.
    assert reply.text == "Добавил молоко.\nЗаписал код." and len(llm.requests) == 1
    # В сведениях о вызовах — только аргументы самих инструментов.
    assert reply.calls[0].arguments == {"items": [{"title": "молоко"}]}
    assert reply.calls[1].arguments == {"text": "код 1234"}
    async with deps.db.session() as session:
        assert len(await notes.find(session, USER_ID, "код")) == 1


async def test_marks_are_harmless_where_they_do_not_apply(
    deps: Deps, user: User, llm: FakeLLM
) -> None:
    # Режим выключен, а модель по памяти прислала пометки: инструмент работает, ответ — обычный.
    llm.call(milk(finished=True, reply="Добавил молоко.")).say("Добавил молоко!")
    reply = await ask(deps, user, "добавь молоко")
    assert reply.text == "Добавил молоко!" and await shopping(deps) == ["Молоко"]
    assert FINISHED not in json.dumps(llm.requests[0]["tools"])

    # Режим включён, но у этого инструмента одного обращения не бывает: ответ зависит от итога.
    deps.agent._quick_replies = True
    llm.call(("update_settings", {"city": "Москва", "finished": True, "reply": "Готово."}))
    llm.say("Город для погоды — Москва.")
    reply = await ask(deps, user, "я в Москве")
    assert reply.text == "Город для погоды — Москва." and "error" not in llm.tool_results()[-1]


async def test_one_request_answers_keep_their_side_messages(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User, quick: None
) -> None:
    # Запомненный факт по-прежнему показан с кнопкой «Забыть».
    llm.call(("remember_fact", {"fact": "Не ест мясо", "finished": True, "reply": "Запомнил."}))
    await tg.text("запомни, что я не ем мясо")
    answer, fact = telegram.of("SendMessage")[-2:]
    assert answer.text == "Запомнил." and fact.text == "🧠 Запомнил: <i>Не ест мясо</i>"
    assert fact.reply_markup is not None and len(llm.requests) == 1

    # Экран приходит следом за короткой фразой, без второго обращения к модели.
    telegram.clear()
    llm.call(("get_screen", {"screen": "shopping", "finished": True, "reply": "Вот список."}))
    await tg.text("покажи список покупок с кнопками")
    texts = telegram.texts
    assert texts[0] == "Вот список." and len(texts) == 2 and len(llm.requests) == 2


# --- след ответа ---


def test_trace_shows_models_handover_and_one_request_answers() -> None:
    call = ToolTrace("add_to_shopping_list", '{"items": [{"title": "молоко"}]}', '{"added": []}')
    steps = [
        Step(1, 2.0, Usage(), 45, model="openai/gpt-6-luna",
             proposed=["add_to_shopping_list", "set_alarm"],
             handed_over="действия сразу в нескольких областях"),
        Step(2, 4.5, Usage(), 45, [call], model="openai/gpt-6-luna-pro", repeated=True,
             answered_with_action=True),
    ]  # fmt: skip
    text = format_trace(steps)
    first, second = text.split("\n\n")[1:]
    assert first == (
        "<b>Шаг 1</b> · gpt-6-luna · 2.0 с\n"
        "Предложил: <code>add_to_shopping_list, set_alarm</code> — не выполнено. "
        "Решение передано старшей модели: действия сразу в нескольких областях."
    )
    assert second.startswith("<b>Шаг 2</b> · gpt-6-luna-pro · 4.5 с\n")
    assert "Ответа долго не было: запрос отправлен ещё раз" in second
    assert second.endswith("Ответ написан сразу, вместе с действием: второго обращения не было.")
    # Шаг, о котором ничего особенного сказать нельзя, выглядит как раньше.
    assert format_trace([Step(1, 1.0, Usage(), 45)]).endswith(
        "<b>Шаг 1</b> · 1.0 с\nИнструменты не понадобились — ответил пользователю."
    )
