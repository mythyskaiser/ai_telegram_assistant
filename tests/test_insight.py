"""След ответа (/debug), статистика для разработчиков (/stats) и сообщения о сбоях."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from aiohttp.http_exceptions import BadHttpMethod
from sqlalchemy import select

from app.alerts import COOLDOWN, OUTAGE_AFTER, AdminAlerts
from app.bot import views
from app.bot.dispatcher import COMMANDS
from app.bot.handlers.insight import ADMINS_ONLY, DEBUG_OFF, DEBUG_ON
from app.bot.trace import format_trace
from app.db.models import Activity, ErrorLog, User
from app.deps import Deps
from app.llm.usage import Step, ToolTrace, Usage
from tests.conftest import ADMIN_ID, USER_ID, FakeLLM, FakeTelegram, UpdateFactory

USAGE = SimpleNamespace(
    prompt_tokens=20670,
    completion_tokens=111,
    cost=0.0899,
    prompt_tokens_details=SimpleNamespace(cached_tokens=14246),
    completion_tokens_details=SimpleNamespace(reasoning_tokens=59),
)


class Clock:
    """Часы, которые идут только по команде теста."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def alerts(deps: Deps, clock: Clock) -> AsyncIterator[AdminAlerts]:
    """Уведомления разработчикам, подключённые к журналу так же, как при запуске бота."""
    token = deps.settings.bot_token.get_secret_value()
    service = AdminAlerts(
        deps.bot, deps.db, lambda: deps.settings.admin_user_ids, secrets=[token], clock=clock
    )
    handler = service.handler()
    logging.getLogger().addHandler(handler)
    deps.alerts = service
    yield service
    logging.getLogger().removeHandler(handler)
    await service.drain()


async def settle(alerts: AdminAlerts) -> None:
    """Даёт записи журнала дойти до уведомлений и дожидается отправки."""
    await asyncio.sleep(0)
    await alerts.drain()


# --- след ответа ---


async def test_debug_shows_the_steps_of_an_answer(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.usage = USAGE
    await tg.text("/debug", user_id=ADMIN_ID)
    assert telegram.last_text == DEBUG_ON

    llm.call(("add_to_shopping_list", {"items": [{"title": "молоко"}]})).say("Добавил молоко.")
    await tg.text("добавь молоко в покупки", user_id=ADMIN_ID)
    answer, trace = telegram.texts[-2:]
    assert answer == "Добавил молоко."
    assert trace.startswith("🔍 <b>Как я отвечал</b> · ") and "0.18 ₽" in trace
    assert "<b>Шаг 1</b>" in trace and "запрос 20 670 ток. (из кеша 14 246), ответ 111" in trace
    assert "(размышления 59)" in trace and "0.090 ₽" in trace
    assert f"Выбрал из {len(llm.requests[-1]['tools'])} инструментов:" in trace
    # Аргументы показаны по-русски, а не кодами символов.
    assert '<code>add_to_shopping_list({"items": [{"title": "молоко"}]})</code>' in trace
    assert "получил: {&quot;added&quot;" in trace or 'получил: {"added"' in trace
    assert "<b>Шаг 2</b>" in trace and "Инструменты не понадобились" in trace

    # Обычному человеку команда недоступна, и след ему не приходит — даже если режим у него
    # остался включённым с тех пор, когда команда была общей.
    await tg.text("/debug")
    assert telegram.last_text == ADMINS_ONLY
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None and stored.debug_enabled is False
        stored.debug_enabled = True
        await session.commit()
    llm.say("Привет!")
    await tg.text("привет")
    assert telegram.last_text == "Привет!"
    # В меню команд её тоже нет.
    assert "debug" not in {command.command for command in COMMANDS}

    await tg.text("/debug", user_id=ADMIN_ID)
    assert telegram.last_text == DEBUG_OFF
    llm.say("Список пуст.")
    await tg.text("что купить?", user_id=ADMIN_ID)
    assert telegram.last_text == "Список пуст."


def test_trace_is_safe_and_short() -> None:
    long_result = '{"text": "<b>жирный</b> ' + "я" * 400 + '"}'
    steps = [
        Step(1, 1.5, Usage(), 44, [ToolTrace("find_notes", '{"query": "<код>"}', long_result)]),
        Step(2, 0.5, Usage(prompt_tokens=10, completion_tokens=2), 44),
    ]
    text = format_trace(steps)
    # Провайдер не сообщил токены и цену — строка обходится без них.
    assert "<b>Шаг 1</b> · 1.5 с\n" in text and "₽" not in text
    assert "&lt;код&gt;" in text and "&lt;b&gt;жирный" in text and "<b>жирный" not in text
    assert len(text) < 700 and "…" in text
    assert "<b>Шаг 2</b> · 0.5 с · запрос 10 ток., ответ 2" in text


# --- статистика ---


async def test_usage_is_counted_without_texts_and_shown_to_developers(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.usage = USAGE
    llm.call(("add_to_shopping_list", {"items": [{"title": "секретный подарок"}]})).say("Готово")
    await tg.text("добавь секретный подарок в покупки")
    llm.say("Привет!")
    await tg.text("привет")
    await tg.voice()  # распознавание в тестах выключено, но само действие учитывается
    telegram.files["photo1"] = b"jpeg"
    llm.say("На фото кот.")
    await tg.photo("photo1")
    await tg.text("/shop")
    await tg.text("/today")
    await tg.text("🛒 Покупки")  # кнопка меню — не сообщение, а открытый экран
    await tg.click("ls:shopping:refresh:0")

    async with deps.db.session() as session:
        rows = (await session.scalars(select(Activity))).all()
    counted = {(r.kind, r.name): r.count for r in rows if r.user_id == USER_ID}
    assert counted == {
        ("text", ""): 2, ("voice", ""): 1, ("photo", ""): 1,
        ("command", "shop"): 1, ("command", "today"): 1,
        ("button", "ls"): 1, ("tool", "add_to_shopping_list"): 1, ("menu", "shopping"): 1,
        # Под ответом о покупках была кнопка следующего шага — её показ тоже посчитан.
        ("hint", "screen:shopping"): 1,
    }  # fmt: skip
    # В счётчиках нет ни слова из сообщений.
    assert all("подарок" not in row.name for row in rows)

    await tg.text("/stats")
    assert telegram.last_text == ADMINS_ONLY

    await tg.text("/stats", user_id=ADMIN_ID)
    text = telegram.last_text
    assert "Пользователей: 2 (новых за 7 дней: 2)" in text
    assert "Активных: сегодня 2 · за 7 дней 2" in text
    assert "Сообщений: сегодня 4 · за 7 дней 4 (текст 50%, голос 25%, фото 25%, файлы 0%)" in text
    # Функции названы так же, как в справочнике; покупки: инструмент, команда и кнопка меню.
    assert "1. 🛒 Покупки — 3" in text and "2. 📅 Календарь — 1" in text
    assert "3 ответа: в среднем" in text and "0.120 ₽" in text
    assert "Всего на модель: 0.36 ₽ за 4 обращений" in text
    assert "Запрос в среднем 20 670 токенов, из кеша 69%" in text
    assert "Без инструментов: 67% ответов" in text and "Ошибок: 0" in text
    assert "Кнопки следующего шага: показано 1, нажато 0 (0%)" in text
    assert "подарок" not in text and "Иван" not in text


async def test_stats_with_no_activity(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg.text("/stats", user_id=ADMIN_ID)
    text = telegram.last_text
    assert "Пользователей: 1" in text and "Ответов пока не было." in text
    assert "Чаще всего" not in text


# --- сообщения о сбоях ---


async def test_unexpected_error_reaches_developers_once(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User, alerts: AdminAlerts,
    clock: Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    async def broken(*args: Any, **kwargs: Any) -> str:
        raise KeyError("start")

    monkeypatch.setattr(views, "day_overview", broken)
    await tg.text("/today")
    await settle(alerts)

    assert "Что-то пошло не так" in telegram.sent_to(USER_ID)[-1].text
    (alert,) = telegram.sent_to(ADMIN_ID)
    assert alert.text.startswith("🚨 <b>Ошибка в боте</b>")
    # Видно, у кого и на каком действии сломалось, тип ошибки и место в коде бота.
    assert f"пользователь {USER_ID}, команда /today" in alert.text
    assert "<code>KeyError: 'start'</code> — app/bot/handlers/agenda.py:" in alert.text
    async with deps.db.session() as session:
        (logged,) = (await session.scalars(select(ErrorLog))).all()
    assert logged.source == "app.bot.dispatcher" and "KeyError" in logged.summary

    # Та же ошибка ещё дважды: разработчика не засыпает, но в статистике учтены все три.
    for _ in range(2):
        await tg.text("/today")
    await settle(alerts)
    assert len(telegram.sent_to(ADMIN_ID)) == 1
    clock.now += COOLDOWN + 1
    await tg.text("/today")
    await settle(alerts)
    again = telegram.sent_to(ADMIN_ID)[-1].text
    assert len(telegram.sent_to(ADMIN_ID)) == 2 and "повторилась ещё 2 раз" in again
    await tg.text("/stats", user_id=ADMIN_ID)
    assert "Ошибок: 4" in telegram.last_text


async def test_alert_carries_no_secrets_and_no_message_text(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    alerts: AdminAlerts,
) -> None:  # fmt: skip
    token = deps.settings.bot_token.get_secret_value()
    llm.fail(RuntimeError(f"POST https://api.telegram.org/bot{token}/sendMessage упал <b>"))
    await tg.text("мой пароль от банка 1234")
    await settle(alerts)
    alert = telegram.sent_to(ADMIN_ID)[-1].text
    assert token not in alert and "bot***/sendMessage" in alert
    assert "пароль" not in alert and "текстовое сообщение" in alert
    assert "&lt;b&gt;" in alert  # текст ошибки экранирован и не ломает разметку
    # Журнал пишут и другие потоки (распознавание речи) — запись доходит и оттуда.
    await asyncio.to_thread(logging.getLogger("app.stt").error, "модель речи не загрузилась")
    await settle(alerts)
    assert "модель речи не загрузилась" in telegram.sent_to(ADMIN_ID)[-1].text


async def test_garbage_sent_to_the_web_server_is_not_an_alert(
    deps: Deps, telegram: FakeTelegram, alerts: AdminAlerts
) -> None:
    # Сканер портов прислал веб-серверу бота не HTTP: запрос отклонён, чинить нечего.
    try:
        raise BadHttpMethod("GET\x00")
    except BadHttpMethod:
        logging.getLogger("aiohttp.server").exception("Error handling request from 192.0.2.7")
    await settle(alerts)
    assert telegram.sent_to(ADMIN_ID) == []
    # Настоящая ошибка того же веб-сервера по-прежнему доходит.
    logging.getLogger("aiohttp.server").error("Error handling request")
    await settle(alerts)
    assert len(telegram.sent_to(ADMIN_ID)) == 1


async def test_long_model_outage_is_reported_and_short_one_is_not(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    alerts: AdminAlerts, clock: Clock,
) -> None:  # fmt: skip
    def down() -> None:
        llm.fail(openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test")))

    # Один сбой и быстрое восстановление — разработчика не беспокоим.
    down()
    await tg.text("привет")
    llm.say("Привет!")
    await tg.text("привет")
    await settle(alerts)
    assert telegram.sent_to(ADMIN_ID) == []

    # Модель не отвечает дольше пяти минут — одно сообщение, а не по одному на каждый отказ.
    for minutes in (0, 2, 6, 8):
        clock.now = 5000 + minutes * 60
        down()
        await tg.text("привет")
    await settle(alerts)
    (outage,) = telegram.sent_to(ADMIN_ID)
    assert outage.text.startswith("⚠️ <b>Модель не отвечает уже 6 мин</b>")
    assert "Отказов подряд: 3" in outage.text and OUTAGE_AFTER == 300

    clock.now += 4 * 60
    llm.say("Снова тут.")
    await tg.text("привет")
    await settle(alerts)
    recovered = telegram.sent_to(ADMIN_ID)[-1].text
    assert (
        recovered.startswith("✅ <b>Модель снова отвечает</b>") and "Простой: 12 мин" in recovered
    )


async def test_help_lists_developer_commands_only_for_developers(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/help")
    assert "/features" in telegram.last_text and "/debug" not in telegram.last_text
    assert "/stats" not in telegram.last_text and "/broadcast" not in telegram.last_text
    await tg.text("/help", user_id=ADMIN_ID)
    shown = telegram.sent_to(ADMIN_ID)[-1].text
    assert "<b>Разработчикам</b>" in shown and "/stats" in shown and "/broadcast" in shown
    assert "/debug" in shown


async def test_costs_include_ordinary_answers(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.usage = USAGE
    llm.call(("add_to_shopping_list", {"items": [{"title": "молоко"}]})).say("Добавил молоко.")
    await tg.text("добавь молоко в покупки")
    await tg.text("/costs", user_id=ADMIN_ID)
    shown = telegram.sent_to(ADMIN_ID)[-1].text
    assert "<b>Ответы ассистента</b>\nЗа сутки: 2 обращения к модели на 0.18 ₽" in shown
    assert "За 30 дней: 2 обращения к модели на 0.18 ₽" in shown
    assert "<b>Всего за 30 дней: 0.18 ₽</b>" in shown
