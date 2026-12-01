"""Правила «когда X — сделай Y»: создание, четыре условия, действия, отчёты и экран."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select

from app import features
from app.bot import rules as rules_view
from app.bot import screens
from app.db.models import Note, Reminder, Rule, ShoppingItem, TodoItem, User
from app.deps import Deps
from app.errors import LLMError
from app.google.gmail import EmailMeta
from app.llm import matcher
from app.llm.routing import why_strong
from app.scheduler import jobs
from app.services import rules
from app.services.rules import RuleError
from app.services.users import now_for
from app.timeutils import UTC, utcnow
from tests.conftest import USER_ID, FakeLLM, FakeMatchLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

ORDER = (
    "Когда придёт письмо, что заказ готов, — добавить «Забрать заказ» в дела и напомнить "
    "после последней рабочей встречи"
)
ORDER_ACTIONS = [
    {"kind": "add_todo", "text": "Забрать заказ"},
    {"kind": "remind", "text": "Забрать заказ", "when": "after_work_events"},
]
SHOP = "Магазин <shop@example.com>"
HOUR = dt.timedelta(hours=1)


def labels(method: Any) -> list[str]:
    markup = getattr(method, "reply_markup", None)
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def rows(deps: Deps, model: Any) -> list[Any]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(model).order_by(model.id))).all())


async def make(deps: Deps, **fields: Any) -> int:
    """Заводит правило прямо в базе: условие и действия задаёт тест."""
    base: dict[str, Any] = dict(summary=ORDER, trigger=rules.MAIL, actions=ORDER_ACTIONS)
    async with deps.db.session() as session:
        rule = await rules.create(session, USER_ID, **{**base, **fields})
        await session.commit()
        return rule.id


async def change(deps: Deps, model: Any, row_id: int, **fields: Any) -> None:
    async with deps.db.session() as session:
        row = await session.get(model, row_id)
        assert row is not None
        for name, value in fields.items():
            setattr(row, name, value)
        await session.commit()


@pytest.fixture
def noon(monkeypatch: pytest.MonkeyPatch, user: User) -> dt.datetime:
    """Для действий правил сейчас полдень: «после последней встречи» не зависит от часа прогона."""
    moment = now_for(user).replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(rules_view, "now_for", lambda _user: moment)
    return moment


@pytest.fixture
async def awake(deps: Deps, user: User) -> None:
    """Тихих часов нет: сообщения приходят со звуком в любое время прогона."""
    await change(deps, User, USER_ID, quiet_start="00:00", quiet_end="00:00")


# --- письмо ---


async def test_mail_rule_from_request_to_report(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    match_llm: FakeMatchLLM, connected_user: User, noon: dt.datetime, awake: None,
) -> None:  # fmt: skip
    google.add_message(SHOP, "Ваш заказ готов", "Старое письмо", date=utcnow() - HOUR)
    llm.call(
        ("create_rule", {"summary": ORDER, "trigger": "mail", "mail_about": "заказ готов к выдаче",
                         "actions": ORDER_ACTIONS}),
    ).say("Записал правило. Срабатывать один раз или каждый раз?")  # fmt: skip
    await tg.text("когда придёт письмо, что заказ готов, добавь «забрать заказ» в дела и напомни")
    created = llm.tool_results()[-1]
    assert created["status"] == "created" and "Один раз" in created["ask"]
    assert created["rule"]["repeat"] == "once"  # пока человек не выбрал — один раз
    answer = telegram.of("SendMessage")[-1]
    assert labels(answer) == ["Один раз", "Каждый раз", "⚡ Правила"]
    (rule,) = await rows(deps, Rule)
    assert (rule.trigger, rule.condition, rule.status) == ("mail", "заказ готов к выдаче", "active")

    # Письмо, пришедшее до правила, его не запускает: модель даже не спрашивают.
    assert await jobs.check_slow_rules(deps) == 0 and match_llm.requests == []

    work_end = noon.replace(hour=16)
    google.add_event("work@group", "Планёрка", noon.replace(hour=15), work_end)
    google.add_event("work@group", "Стендап", noon.replace(hour=13), noon.replace(hour=14))
    google.add_event("family@group", "Ужин", noon.replace(hour=19), noon.replace(hour=20))
    google.add_message(SHOP, "Ваш заказ готов", "Заберите в пункте выдачи", date=utcnow() + HOUR)
    match_llm.matches = {1: [1]}
    assert await jobs.check_slow_rules(deps) == 1
    report = telegram.of("SendMessage")[-1]
    assert report.text == (
        f"⚡ <b>Сработало правило</b>\n<i>{ORDER}</i>\n\n"
        "Пришло письмо «Ваш заказ готов» от Магазин.\n"
        "• Добавил в дела: «Забрать заказ»\n"
        "• Напомню сегодня в 16:00: «Забрать заказ» <i>(после последней встречи)</i>\n\n"
        "<i>Правило выполнено.</i>"
    )
    assert labels(report) == [] and not report.disable_notification
    assert [t.title for t in await rows(deps, TodoItem)] == ["Забрать заказ"]
    (alarm,) = await rows(deps, Reminder)
    assert (alarm.text, alarm.fire_at) == ("Забрать заказ", work_end.astimezone(UTC))
    assert (await rows(deps, Rule))[0].status == rules.DONE
    # Модель видела отправителя, тему и начало письма — и ни слова из его текста.
    asked = match_llm.requests[-1]["messages"][1]["content"]
    assert "1. заказ готов к выдаче" in asked
    assert "[1] От: Магазин | Тема: Ваш заказ готов | Начало: Заберите в пункте выдачи" in asked
    assert "ПОЛНЫЙ ТЕКСТ" not in asked and "Старое письмо" not in asked
    # Одноразовое правило второй раз не срабатывает.
    assert await jobs.check_slow_rules(deps) == 0
    # Отчёт остаётся в разговоре: ассистент знает, что сделал сам.
    llm.say("Да, добавил.")
    await tg.text("ты что-то добавил в дела?")
    assert any("Сработало правило" in (m.get("content") or "")
               for m in llm.requests[-1]["messages"])  # fmt: skip


async def test_rule_for_every_letter_and_the_choice_buttons(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    match_llm: FakeMatchLLM, connected_user: User, awake: None,
) -> None:  # fmt: skip
    actions = [{"kind": "remind", "text": "Пришёл счёт"}]
    bill_rule = {"summary": "Когда приходит счёт — сообщить", "trigger": "mail",
                 "mail_about": "счёт на оплату", "actions": actions}  # fmt: skip
    llm.call(("create_rule", bill_rule)).say("Как?")
    await tg.text("когда приходит счёт, сообщай")
    question = telegram.of("SendMessage")[-1]
    await tg.click(buttons(question)[1].callback_data)
    assert telegram.last_text == "⚡ Хорошо, правило сработает <b>каждый раз</b>."
    (rule,) = await rows(deps, Rule)
    assert rule.repeat == rules.ALWAYS
    # Человек сам сказал «каждый раз» — спрашивать не о чем.
    bank_rule = {"summary": "Каждый раз, когда пишет банк, — заметка", "trigger": "mail",
                 "mail_about": "письмо от банка", "repeat": "always",
                 "actions": [{"kind": "save_note", "text": "Писал банк"}]}  # fmt: skip
    llm.call(("create_rule", bank_rule)).say("Ок.")
    await tg.text("каждый раз, когда пишет банк, делай заметку")
    assert "ask" not in llm.tool_results()[-1]
    assert labels(telegram.of("SendMessage")[-1]) == ["⚡ Правила"]

    later = utcnow() + HOUR
    google.add_message("Бухгалтерия <b@example.com>", "Счёт №1", "К оплате", date=later)
    google.add_message("Банк <bank@example.com>", "Выписка", "За ноябрь", date=later + HOUR)
    google.add_message("Реклама <ad@example.com>", "Скидки", "Купи", date=later + 2 * HOUR)
    # Письма идут от новых к старым: счёт — третье, банк — второе.
    match_llm.matches = {1: [3], 2: [2, 99]}
    assert await jobs.check_slow_rules(deps) == 2
    bill, bank = telegram.of("SendMessage")[-2:]
    assert "Пришло письмо «Счёт №1» от Бухгалтерия.\n🔔 Пришёл счёт" in bill.text
    assert "Правило остаётся: сработает и в следующий раз." in bill.text
    assert "• Сохранил заметку: «Писал банк»" in bank.text
    assert labels(bill) == ["🗑 Удалить правило"]
    assert [n.text for n in await rows(deps, Note)] == ["Писал банк"]
    # Те же письма второй раз правило не запускают, а новое — запускает.
    assert await jobs.check_slow_rules(deps) == 0
    google.add_message("Бухгалтерия <b@example.com>", "Счёт №2", "К оплате", date=later + 3 * HOUR)
    match_llm.matches = {1: [1]}
    assert await jobs.check_slow_rules(deps) == 1
    assert {r.fired_count for r in await rows(deps, Rule)} == {2, 1}
    # Кнопка под отчётом удаляет правило.
    await tg.click(buttons(bill)[0].callback_data)
    assert telegram.last_text.startswith("🗑 Правило удалено.")
    assert (await rows(deps, Rule))[0].status == rules.CANCELLED
    await tg.click(buttons(bill)[0].callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Этого правила уже нет."


async def test_mail_check_survives_failures(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, match_llm: FakeMatchLLM,
    connected_user: User, awake: None,
) -> None:  # fmt: skip
    rule_id = await make(deps, condition="заказ готов", actions=[ORDER_ACTIONS[0]])
    # Письмо пришло сразу после появления правила, ещё до первой проверки: оно не теряется.
    await asyncio.sleep(0.01)
    google.add_message(SHOP, "Ваш заказ готов", "Заберите")
    match_llm.matches = {1: [1]}
    # Модель не ответила: письмо не потеряно, правило сработает при следующей проверке.
    match_llm.error = LLMError("нет связи")
    assert await jobs.check_slow_rules(deps) == 0
    match_llm.error = None
    # Telegram не принял отчёт: дело не добавлено, правило не закрыто — всё повторится.
    telegram.flood_once[USER_ID] = 5
    assert await jobs.check_slow_rules(deps) == 0
    assert await rows(deps, TodoItem) == [] and (await rows(deps, Rule))[0].status == rules.ACTIVE
    assert await jobs.check_slow_rules(deps) == 1
    assert [t.title for t in await rows(deps, TodoItem)] == ["Забрать заказ"]
    # Замороженная почта или сами правила — проверки нет.
    second = await make(deps, condition="заказ готов", actions=[ORDER_ACTIONS[0]])
    google.add_message(SHOP, "Ещё заказ готов", "Заберите", date=utcnow() + 2 * HOUR)
    google.add_message(SHOP, "И ещё заказ готов", "Заберите", date=utcnow() + 2.5 * HOUR)
    match_llm.matches = {1: [1, 2]}
    for frozen in ("mail", "rules"):
        await change(deps, User, USER_ID, frozen_features={frozen: None})
        assert await jobs.check_slow_rules(deps) == 0
    await change(deps, User, USER_ID, frozen_features=None)
    # Подходят два письма, но правило одноразовое: срабатывает на первом и закрывается.
    assert await jobs.check_slow_rules(deps) == 1 and rule_id != second
    assert "Пришло письмо «Ещё заказ готов»" in telegram.last_text
    match_llm.matches = {1: [1]}
    # Человек остановил бота: правило молча остаётся, ошибок нет.
    await make(deps, condition="заказ готов", actions=[ORDER_ACTIONS[0]])
    google.add_message(SHOP, "Третий заказ готов", "Заберите", date=utcnow() + 3 * HOUR)
    telegram.blocked.add(USER_ID)
    assert await jobs.check_slow_rules(deps) == 0


def test_matcher_reads_the_answer_carefully() -> None:
    assert matcher.parse('{"matches": [{"rule": 1, "emails": [2, 1, 2]}]}', 2, 2) == {0: [0, 1]}
    # Номера, которых нет, чужие поля и мусор отбрасываются.
    raw = (
        '```json\n{"matches": [{"rule": 3, "emails": [1]}, {"rule": 2, "emails": [5, "x", 1]}, '
        '{"rule": "1", "emails": [1]}, "мусор", {"rule": 1, "emails": []}]}\n```'
    )
    assert matcher.parse(raw, 2, 2) == {1: [0]}
    assert matcher.parse('{"matches": null}', 1, 1) == {} and matcher.parse("[]", 1, 1) == {}
    with pytest.raises(LLMError):
        matcher.parse("не JSON", 1, 1)
    # Модели уходит только начало каждого поля: длинная тема или начало письма обрезаются.
    long_mail = EmailMeta(id="m", sender_name="Магазин", sender_email="s@example.com",
                          subject="Тема " * 100, date=utcnow(), snippet="слово " * 200)  # fmt: skip
    text = matcher.render(["условие " * 100], [long_mail])
    assert len(text) < 3 * matcher.MAX_FIELD + 100 and "\n\nПисьма:\n[1] От: Магазин | " in text


# --- дело, событие, день ---


async def test_todo_rule_fires_when_the_todo_is_done(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User, awake: None,
) -> None:  # fmt: skip
    llm.call(("add_todo", {"items": [{"title": "Сдать отчёт"}]})).say("Добавил.")
    await tg.text("добавь дело сдать отчёт")
    (todo,) = await rows(deps, TodoItem)
    summary = "Когда сдам отчёт — добавить в покупки торт"
    actions = [{"kind": "add_shopping", "text": "Торт"}]
    llm.call(("create_rule", {"summary": summary, "trigger": "todo_done", "todo_id": todo.id,
                              "repeat": "always", "actions": actions})).say("Записал.")  # fmt: skip
    await tg.text("когда сдам отчёт, добавь в покупки торт")
    created = llm.tool_results()[-1]
    assert created["rule"] == {"id": created["rule"]["id"], "summary": summary, "trigger": "todo"}
    assert labels(telegram.of("SendMessage")[-1]) == ["⚡ Правила"]  # о повторе не спрашивают
    assert (await rows(deps, Rule))[0].repeat == rules.ONCE  # дело делается один раз

    assert await jobs.run_rules(deps) == 0
    await change(deps, TodoItem, todo.id, is_done=True)
    assert await jobs.run_rules(deps) == 1
    report = telegram.of("SendMessage")[-1]
    assert "Дело «Сдать отчёт» отмечено сделанным.\n• Добавил в покупки: «Торт»" in report.text
    assert [i.title for i in await rows(deps, ShoppingItem)] == ["Торт"]
    assert await jobs.run_rules(deps) == 0

    # Дела с таким id нет, оно чужое или уже сделано — правило не заводится.
    for bad in (todo.id, 9999, None):
        llm.call(("create_rule", {"summary": summary, "trigger": "todo_done", "todo_id": bad,
                                  "actions": actions})).say("Не вышло.")  # fmt: skip
        await tg.text("ещё правило")
        assert "несделанного дела" in llm.tool_results()[-1]["error"]
    # Дело удалили — правило отменяется, и человек об этом узнаёт.
    async with deps.db.session() as session:
        fresh = TodoItem(user_id=USER_ID, title="Позвонить")
        session.add(fresh)
        await session.commit()
        called = [{"kind": "save_note", "text": "Звонил"}]
        await rules.create(session, USER_ID, summary="Когда позвоню — заметка", trigger=rules.TODO,
                           todo_id=fresh.id, actions=called)  # fmt: skip
        await session.delete(fresh)
        await session.commit()
    assert await jobs.run_rules(deps) == 1
    assert telegram.last_text == (
        "⚡ <b>Правило отменено</b>\n<i>Когда позвоню — заметка</i>\n\n"
        "Дело, за которым следило правило, удалено из списка."
    )
    assert await rows(deps, Note) == [] and (await rows(deps, Rule))[-1].status == rules.CANCELLED


async def test_event_rule_follows_the_event(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User, awake: None,
) -> None:  # fmt: skip
    now = now_for(connected_user)
    end = now + 2 * HOUR
    event_id = google.add_event("family@group", "Приём у врача", now + HOUR, end)
    summary = "Когда закончится приём у врача — напомнить купить лекарства"
    buy = [{"kind": "remind", "text": "Купить лекарства"}]
    args = {"summary": summary, "trigger": "event_ended", "calendar": "family",
            "event_id": event_id, "actions": buy}  # fmt: skip
    llm.call(("create_rule", args)).say("Записал.")
    await tg.text("когда закончится приём у врача, напомни купить лекарства")
    (rule,) = await rows(deps, Rule)
    assert (rule.event_title, rule.event_end) == ("Приём у врача", end.astimezone(UTC))
    # Пока событие не закончилось, ежеминутная проверка в календарь не ходит.
    asked = len(google.paths())
    assert await jobs.run_rules(deps) == 0 and len(google.paths()) == asked

    # Событие перенесли позже: правило узнаёт об этом и ждёт нового конца.
    await change(deps, Rule, rule.id, event_end=utcnow() - HOUR)
    assert await jobs.run_rules(deps) == 0
    assert (await rows(deps, Rule))[0].event_end == end.astimezone(UTC)
    # Перенесли раньше и переименовали: сверка раз в несколько минут это подхватывает.
    earlier = now + HOUR
    google.events["family@group"][event_id]["end"] = {"dateTime": earlier.isoformat()}
    google.events["family@group"][event_id]["summary"] = "Врач"
    assert await jobs.check_slow_rules(deps) == 0
    synced = (await rows(deps, Rule))[0]
    assert (synced.event_title, synced.event_end) == ("Врач", earlier.astimezone(UTC))
    # Событие закончилось.
    past = now - HOUR
    google.events["family@group"][event_id]["end"] = {"dateTime": past.isoformat()}
    await change(deps, Rule, rule.id, event_end=past.astimezone(UTC))
    assert await jobs.run_rules(deps) == 1
    assert "Событие «Врач» закончилось.\n🔔 Купить лекарства" in telegram.last_text

    # Уже закончившееся и несуществующее событие правилом не становится.
    for bad, reason in ((event_id, "уже закончилось"), ("nope", "такого события нет")):
        llm.call(("create_rule", {**args, "event_id": bad})).say("Не вышло.")
        await tg.text("ещё правило")
        assert reason in llm.tool_results()[-1]["error"]
    # Событие удалили — правило отменяется с объяснением.
    gone = google.add_event("work@group", "Созвон", now + HOUR, end)
    await make(deps, summary="После созвона — заметка", trigger=rules.EVENT, calendar="work",
               event_id=gone, event_title="Созвон", event_end=end.astimezone(UTC),
               actions=[{"kind": "save_note", "text": "Итоги"}])  # fmt: skip
    del google.events["work@group"][gone]
    assert await jobs.check_slow_rules(deps) == 0
    assert telegram.last_text.endswith("Событие «Созвон» удалено из календаря.")
    assert (await rows(deps, Rule))[-1].status == rules.CANCELLED and await rows(deps, Note) == []


async def test_date_rule_and_reminder_times(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    noon: dt.datetime, awake: None,
) -> None:  # fmt: skip
    tomorrow = now_for(user).date() + dt.timedelta(days=1)
    actions = [
        {"kind": "remind", "text": "Продлить страховку", "when": "at_time", "time": "18:00"},
        {"kind": "remind", "text": "Проверить почту", "when": "after_delay", "delay_minutes": 30},
        {"kind": "remind", "text": "Позвонить агенту", "when": "after_all_events"},
    ]
    args = {"summary": "Завтра — напомнить про страховку", "trigger": "date",
            "date": tomorrow.isoformat(), "actions": actions}  # fmt: skip
    llm.call(("create_rule", args)).say("Записал.")
    await tg.text("завтра напомни про страховку")
    (rule,) = await rows(deps, Rule)
    # Час не назван — правило сработает в девять утра по часам пользователя.
    expected = dt.datetime.combine(tomorrow, dt.time(9), now_for(user).tzinfo).astimezone(UTC)
    assert rule.fire_at == expected and rule.actions[0] == actions[0]
    assert await jobs.run_rules(deps) == 0

    await change(deps, Rule, rule.id, fire_at=utcnow() - HOUR)
    assert await jobs.run_rules(deps) == 1
    report = telegram.last_text
    assert "Наступил названный срок.\n• Напомню сегодня в 18:00: «Продлить страховку»\n" in report
    assert "• Напомню сегодня в 12:30: «Проверить почту»\n" in report
    # Календарь не подключён — напоминание не теряется, а приходит сразу.
    assert "🔔 Позвонить агенту <i>(календарь недоступен — напоминаю сразу)</i>" in report
    times = [r.fire_at for r in await rows(deps, Reminder)]
    assert times == [noon.replace(hour=18).astimezone(UTC), (noon + HOUR / 2).astimezone(UTC)]

    # Прошедший день и напоминание без времени правилом не становятся.
    past = {**args, "date": (now_for(user).date() - dt.timedelta(days=1)).isoformat()}
    no_time = {**args, "actions": [{"kind": "remind", "text": "Что-то", "when": "at_time"}]}
    no_day = {**args, "date": None}
    for bad, reason in ((past, "уже прошёл"), (no_time, "укажи time"), (no_day, "укажи date")):
        llm.call(("create_rule", bad)).say("Не вышло.")
        await tg.text("ещё правило")
        assert reason in llm.tool_results()[-1]["error"]
    assert len(await rows(deps, Rule)) == 1


# --- порядок вокруг правил ---


async def test_rules_report_quietly_at_night_and_stay_silent_when_frozen(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    real = now_for(user)
    await change(
        deps, User, USER_ID,
        quiet_start=(real - HOUR).strftime("%H:%M"), quiet_end=(real + HOUR).strftime("%H:%M"),
    )  # fmt: skip
    remind = [{"kind": "remind", "text": "Пора"}]
    await make(deps, trigger=rules.DATE, fire_at=utcnow() - HOUR, actions=remind)
    await change(deps, User, USER_ID, frozen_features={"rules": None})
    sent = len(telegram.of("SendMessage"))
    assert await jobs.run_rules(deps) == 0 and len(telegram.of("SendMessage")) == sent
    await change(deps, User, USER_ID, frozen_features=None)
    # Ночью действие выполняется сразу, а сообщение приходит без звука.
    assert await jobs.run_rules(deps) == 1
    assert telegram.of("SendMessage")[-1].disable_notification is True


async def test_rules_are_few_and_safe(deps: Deps, connected_user: User) -> None:
    async with deps.db.session() as session:
        note = [{"kind": "save_note", "text": "x"}]
        for bad, reason in (
            (dict(summary="  ", actions=note), "не описано"),
            (dict(summary="Правило", actions=[]), "что сделать"),
            (dict(summary="Правило", actions=note * 5), "не больше 4"),
        ):
            with pytest.raises(RuleError, match=reason):
                await rules.create(session, USER_ID, trigger=rules.DATE, **bad)
        for number in range(rules.LIMIT):
            await rules.create(session, USER_ID, summary=f"Правило {number}", trigger=rules.DATE,
                               repeat=rules.ALWAYS, actions=note)  # fmt: skip
        with pytest.raises(RuleError, match="уже 10"):
            await rules.create(session, USER_ID, summary="Ещё", trigger=rules.DATE, actions=note)
        mine = await rules.list_active(session, USER_ID)
        # Повторяться может только правило о письмах.
        assert len(mine) == rules.LIMIT and {rule.repeat for rule in mine} == {rules.ONCE}
        assert await rules.get_active(session, USER_ID + 1, mine[0].id) is None
    # Правило работает без присмотра: его составляет старшая модель.
    assert why_strong(["create_rule"]) is not None and why_strong(["delete_rule"]) is None
    feature = features.BY_KEY["rules"]
    assert feature.tools == ("create_rule", "list_rules", "delete_rule") and not feature.opt_in
    assert features.owner_of_command("rules") is feature


async def test_mail_rule_needs_connected_mail(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    args = {"summary": ORDER, "trigger": "mail", "mail_about": "заказ готов",
            "actions": ORDER_ACTIONS}  # fmt: skip
    for bad, reason in ((args, "почта не подключена"), ({**args, "mail_about": " "}, "mail_about"),
                        ({**args, "trigger": "event_ended"}, "calendar и event_id")):  # fmt: skip
        llm.call(("create_rule", bad)).say("Не вышло.")
        await tg.text("правило")
        assert reason in llm.tool_results()[-1]["error"]
    assert await rows(deps, Rule) == []


async def test_screen_context_and_deleting_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.text("/rules")
    assert telegram.last_text == rules_view.EMPTY
    first = await make(deps, repeat=rules.ALWAYS)
    note = [{"kind": "save_note", "text": "x"}]
    second = await make(deps, summary="В пятницу — заметка <b>", trigger=rules.DATE,
                        fire_at=utcnow() + 48 * HOUR, actions=note)  # fmt: skip
    await tg.text("/rules")
    screen = telegram.of("SendMessage")[-1]
    assert screen.text.startswith(
        f"⚡ <b>Правила</b>\n\n• {ORDER} — <i>каждый раз</i>\n• В пятницу — заметка &lt;b&gt;\n"
    )
    assert labels(screen) == [f"🗑 {ORDER[:28]}", "🗑 В пятницу — заметка <b>"]
    await tg.click(buttons(screen)[1].callback_data)
    refreshed = telegram.of("EditMessageText")[-1]
    assert "В пятницу" not in refreshed.text and len(labels(refreshed)) == 1
    await tg.click(buttons(screen)[1].callback_data)  # старая кнопка: экран просто обновится
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Этого правила уже нет."

    # Правила с id лежат в контексте: «удали правило про заказ» — один вызов.
    llm.call(("list_rules", {}), ("delete_rule", {"rule_id": first})).say("Удалил.")
    await tg.text("удали правило про заказ")
    assert f"Правила пользователя (delete_rule): [{first}] {ORDER[:160]}." in llm.context(-2)
    listed, deleted = llm.tool_results()[-2:]
    assert listed["count"] == 1 and listed["rules"][0]["repeat"] == "always"
    assert deleted["status"] == "deleted" and labels(telegram.of("SendMessage")[-1]) == [
        "⚡ Правила"
    ]
    llm.call(("delete_rule", {"rule_id": second})).say("Такого нет.")
    await tg.text("и второе")
    assert "error" in llm.tool_results()[-1] and "delete_rule" not in llm.context(-2)
    statuses = [r.status for r in await rows(deps, Rule)]
    assert statuses == [rules.CANCELLED, rules.CANCELLED]

    # У замороженной функции нет ни экрана, ни команды.
    await change(deps, User, USER_ID, frozen_features={"rules": None})
    await tg.text("/rules")
    assert "заморожен" in telegram.last_text.lower()
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        await screens.send_screen(deps, session, stored, "rules")
    assert "заморожен" in telegram.last_text.lower()
