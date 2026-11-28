"""Оповещения от разработчиков: предпросмотр, подтверждение кнопкой и рассылка всем."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select

from app.bot.handlers import broadcast
from app.bot.handlers.broadcast import ADMINS_ONLY, BROADCAST_PROMPT, HEADER
from app.bot.keyboards import BroadcastCb
from app.db.models import PendingAction, User
from app.deps import Deps
from tests.conftest import ADMIN_ID, TZ, USER_ID, FakeLLM, FakeTelegram, UpdateFactory

NOTICE = "Сегодня с 22:00 до 23:00 ведутся технические работы"


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def drain(deps: Deps) -> None:
    while deps.tasks:
        await asyncio.gather(*list(deps.tasks))


async def add_users(deps: Deps, *ids: int) -> None:
    async with deps.db.session() as session:
        for user_id in ids:
            session.add(User(id=user_id, first_name=f"Гость {user_id}", timezone=TZ))
        await session.commit()


async def preview(tg: UpdateFactory, telegram: FakeTelegram, text: str = NOTICE) -> list[Any]:
    """Разработчик пишет оповещение; возвращает кнопки под предпросмотром."""
    await tg.text(f"/broadcast {text}", user_id=ADMIN_ID)
    return buttons(telegram.of("SendMessage")[-1])


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broadcast, "SEND_INTERVAL", 0)


async def test_preview_shows_the_message_and_how_many_people_get_it(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await add_users(deps, 2001, 2002)
    send, cancel = await preview(tg, telegram, "Сегодня ведутся <технические> работы")

    shown, question = telegram.of("SendMessage")[-2:]
    # Первое сообщение — ровно то, что получат люди; текст разработчика экранирован.
    assert shown.chat_id == ADMIN_ID
    assert shown.text == f"{HEADER}\n\nСегодня ведутся &lt;технические&gt; работы"
    # Получатели — все, кто пользовался ботом, кроме самого отправителя.
    assert "Получателей: <b>3</b>" in question.text
    assert (send.text, cancel.text) == ("📣 Отправить всем (3)", "Отмена")
    # До нажатия кнопки никому ничего не ушло.
    assert {c.chat_id for c in telegram.of("SendMessage")} == {ADMIN_ID}


async def test_send_reaches_everyone_and_reports_the_result(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await add_users(deps, 2001, 2002)
    telegram.blocked = {2002}  # этот человек заблокировал бота
    send, _ = await preview(tg, telegram)
    shown = telegram.of("SendMessage")[-2].text
    telegram.clear()

    await tg.click(send.callback_data, user_id=ADMIN_ID)
    await drain(deps)

    assert telegram.of("EditMessageText")[0].text == "📣 Отправляю оповещение: 3 человека…"
    # Каждый получил ровно то, что было в предпросмотре, и по одному разу.
    for recipient in (USER_ID, 2001):
        assert [c.text for c in telegram.sent_to(recipient)] == [shown]
    assert shown == f"{HEADER}\n\n{NOTICE}"
    (report,) = telegram.sent_to(ADMIN_ID)
    assert report.text == (
        "✅ Оповещение отправлено: 2 из 3.\n"
        "Не получили 1 человек: заблокировали бота или удалили аккаунт."
    )

    # Повторное нажатие той же кнопки ничего не рассылает.
    telegram.clear()
    await tg.click(send.callback_data, user_id=ADMIN_ID)
    await drain(deps)
    assert telegram.of("SendMessage") == []

    # Оповещение — часть разговора: ассистент знает, о чём спрашивает человек.
    llm.say("Работы закончатся в 23:00.")
    await tg.text("а когда закончатся?")
    seen = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("Сообщение от разработчиков" in text and "22:00 до 23:00" in text for text in seen)


async def test_double_click_sends_only_once(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await add_users(deps, 2001)
    send, _ = await preview(tg, telegram)
    telegram.clear()
    await asyncio.gather(
        tg.click(send.callback_data, user_id=ADMIN_ID),
        tg.click(send.callback_data, user_id=ADMIN_ID),
    )
    await drain(deps)
    assert len(telegram.sent_to(USER_ID)) == 1 and len(telegram.sent_to(2001)) == 1
    assert len(telegram.sent_to(ADMIN_ID)) == 1  # один отчёт


async def test_cancel_sends_nothing(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    send, cancel = await preview(tg, telegram)
    telegram.clear()
    await tg.click(cancel.callback_data, user_id=ADMIN_ID)
    assert telegram.last_text == "Отменено. Оповещение никому не отправлено."
    # После отмены кнопка «Отправить» уже не действует.
    await tg.click(send.callback_data, user_id=ADMIN_ID)
    await drain(deps)
    assert telegram.of("SendMessage") == []


async def test_only_developers_can_broadcast(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await add_users(deps, 2001)
    await tg.text(f"/broadcast {NOTICE}")
    assert telegram.last_text == ADMINS_ONLY
    await tg.text(NOTICE, reply_to=5, reply_to_text=f"{BROADCAST_PROMPT} ответом на это сообщение.")
    assert telegram.last_text == ADMINS_ONLY

    # Чужую кнопку нажать нельзя: оповещение привязано к разработчику, который его написал.
    send, _ = await preview(tg, telegram)
    telegram.clear()
    await tg.click(send.callback_data)
    await tg.click(BroadcastCb(action_id="подделка", send=True).pack())
    await drain(deps)
    assert telegram.of("SendMessage") == []

    # Того, кого убрали из разработчиков, старая кнопка тоже не слушается.
    deps.settings.admin_user_ids = []
    await tg.click(send.callback_data, user_id=ADMIN_ID)
    await drain(deps)
    assert telegram.of("SendMessage") == []


async def test_text_can_be_sent_as_a_reply_and_keeps_formatting(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/broadcast", user_id=ADMIN_ID)
    prompt = telegram.of("SendMessage")[-1]
    assert prompt.text.startswith(BROADCAST_PROMPT) and prompt.reply_markup.force_reply is True

    bold = [{"type": "bold", "offset": 10, "length": 5}]
    await tg.text(
        "Работы до 23:00", user_id=ADMIN_ID, reply_to=7, reply_to_text=prompt.text, entities=bold
    )
    assert telegram.of("SendMessage")[-2].text == f"{HEADER}\n\nРаботы до <b>23:00</b>"

    # В команде оформление тоже сохраняется, а сама команда в текст не попадает.
    entities = [{"type": "bot_command", "offset": 0, "length": 10}, bold[0] | {"offset": 21}]
    await tg.text("/broadcast Работы до 23:00", user_id=ADMIN_ID, entities=entities)
    assert telegram.of("SendMessage")[-2].text == f"{HEADER}\n\nРаботы до <b>23:00</b>"


async def test_nothing_to_confirm_without_recipients_or_with_a_huge_text(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg.text(f"/broadcast {NOTICE}", user_id=ADMIN_ID)
    last = telegram.of("SendMessage")[-1]
    assert "Отправлять его пока некому" in last.text and last.reply_markup is None

    await add_users(deps, 2001)
    telegram.clear()
    await tg.text("/broadcast " + "я" * (broadcast.MAX_TEXT + 1), user_id=ADMIN_ID)
    assert "Текст слишком длинный: 3501" in telegram.last_text
    assert len(telegram.of("SendMessage")) == 1
    async with deps.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(PendingAction)) == 0


async def test_typed_yes_does_not_send_a_broadcast(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await preview(tg, telegram)
    telegram.clear()
    # Рассылка всем подтверждается только кнопкой: слово «да» — обычная реплика ассистенту.
    llm.say("Чем помочь?")
    await tg.text("да", user_id=ADMIN_ID)
    await drain(deps)
    assert telegram.sent_to(USER_ID) == [] and telegram.last_text == "Чем помочь?"


async def test_telegram_flood_limit_is_waited_out(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    await add_users(deps, 2001)
    send, _ = await preview(tg, telegram)
    telegram.flood_once = {2001: 7}  # Telegram просит подождать 7 секунд
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(broadcast.asyncio, "sleep", fake_sleep)
    telegram.clear()
    await tg.click(send.callback_data, user_id=ADMIN_ID)
    while deps.tasks:
        await asyncio.wait(list(deps.tasks))
    assert 7 in waits and len(telegram.sent_to(2001)) == 1
    assert "отправлено: 2 из 2" in telegram.sent_to(ADMIN_ID)[-1].text
