"""Сценарии бота целиком: обновление Telegram проходит через диспетчер до ответа."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import openai
import pytest
from aiogram.exceptions import TelegramNetworkError
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.bot.keyboards import (
    BTN_SHOP,
    AlarmCb,
    CalendarPickCb,
    ConfirmCb,
    ListCb,
    SettingsCb,
)
from app.db.models import ChatMessage, GoogleAccount, PendingAction, Reminder, User
from app.deps import Deps
from app.dgis import DgisClient
from app.services import lists, reminders
from app.services.users import now_for
from app.timeutils import get_tz, utcnow
from app.web.oauth_server import create_app
from app.yclients import YclientsClient
from tests.conftest import ADMIN_ID, USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

TOKYO = get_tz("Asia/Tokyo")


def today_at(hour: int, minute: int = 0) -> dt.datetime:
    today = utcnow().astimezone(TOKYO).date()
    return dt.datetime.combine(today, dt.time(hour, minute), TOKYO)


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def get_user(deps: Deps, user_id: int = USER_ID) -> User:
    async with deps.db.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        return user


# --- знакомство и доступ ---


async def test_start_registers_user_and_shows_menu(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg.text("/start")
    user = await get_user(deps)
    assert (user.first_name, user.timezone) == ("Иван", "Asia/Tokyo")
    message = telegram.of("SendMessage")[0]
    assert "Привет, Иван" in message.text and "/connect" in message.text
    assert message.reply_markup.keyboard[0][0].text == "📅 Сегодня"


async def test_start_and_help_offer_what_this_bot_can_do(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, monkeypatch: pytest.MonkeyPatch
) -> None:
    await tg.text("/start")
    greeting = telegram.of("SendMessage")[0].text
    # В «Попробуй» есть и новые возможности: места с рейтингом, запись в салон и остальное.
    assert "места из 2ГИС с рейтингом и часами работы" in greeting
    assert "найду салон и запишу через YCLIENTS" in greeting
    assert "«Жду от Пети отчёт до пятницы»" in greeting and "«Хочу считать калории»" in greeting
    assert len(greeting) < 4096

    # Справка — два сообщения: что умею и список команд; меню кнопок — под вторым.
    telegram.clear()
    await tg.text("/help", user_id=ADMIN_ID)
    intro, commands = telegram.of("SendMessage")
    assert intro.text.startswith("<b>Что я умею</b>") and intro.reply_markup is None
    assert "<b>Места рядом</b>" in intro.text and "<b>Запись в салоны</b>" in intro.text
    assert "рейтинг и число отзывов" in intro.text and "после кнопки «Записать»" in intro.text
    assert commands.text.startswith("<b>Быстрые команды</b>") and "/bookings" in commands.text
    assert commands.reply_markup is not None and "<b>Разработчикам</b>" in commands.text
    assert max(len(intro.text), len(commands.text)) < 4096

    # Бот без ключей 2ГИС и YCLIENTS, без поиска и новостей этого не обещает.
    monkeypatch.setattr(deps, "places", DgisClient(deps.http, ""))
    monkeypatch.setattr(deps, "salons", YclientsClient(deps.http, ""))
    monkeypatch.setattr(deps, "web", None)
    monkeypatch.setattr(deps, "channels", None)
    telegram.clear()
    await tg.text("/help")
    plain = telegram.of("SendMessage")[0].text
    assert "2ГИС" not in plain and "YCLIENTS" not in plain and "Интернет" not in plain
    assert "Новости из каналов" not in plain and "«Жду от Пети отчёт до пятницы»" in plain
    telegram.clear()
    await tg.text("/start")
    assert "2ГИС" not in telegram.of("SendMessage")[0].text


async def test_access_can_be_restricted(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    deps.settings.allowed_user_ids = [777]
    await tg.text("/start")
    assert "только для приглашённых" in telegram.last_text
    async with deps.db.session() as session:
        assert await session.get(User, USER_ID) is None
    await tg.text("/start", user_id=777)
    assert "Привет" in telegram.last_text


async def test_group_chats_are_ignored(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg._feed(
        {
            "message": {
                "message_id": 1,
                "date": int(utcnow().timestamp()),
                "chat": {"id": -100500, "type": "group", "title": "Чат"},
                "from": {"id": USER_ID, "is_bot": False, "first_name": "Иван"},
                "text": "что у меня сегодня?",
            }
        }
    )
    assert telegram.calls == []


# --- свободный текст и голос ---


async def test_text_goes_to_agent_and_reply_is_safe_html(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM
) -> None:
    llm.call(("add_todo", {"items": [{"title": "позвонить в банк"}]})).say(
        "**Добавил** дело: позвонить в банк <срочно>"
    )
    await tg.text("добавь дело позвонить в банк")
    assert telegram.last_text == "<b>Добавил</b> дело: позвонить в банк &lt;срочно&gt;"
    assert llm.said(0) == {
        "role": "user",
        "content": "добавь дело позвонить в банк",
    }
    async with deps.db.session() as session:
        assert [i.title for i in await lists.get_items(session, USER_ID, "todo")] == [
            "Позвонить в банк"
        ]


async def test_llm_outage_is_explained_to_user(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM
) -> None:
    llm.fail(openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test")))
    await tg.text("привет")
    assert "Не удалось связаться с LLM" in telegram.last_text and "/today" in telegram.last_text


async def test_unexpected_error_is_reported(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM
) -> None:
    llm.fail(RuntimeError("boom"))
    await tg.text("привет")
    assert "Что-то пошло не так" in telegram.last_text


async def test_voice_is_transcribed_and_processed(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    await tg.voice()
    assert "выключено" in telegram.last_text

    class FakeTranscriber:
        ready = True

        async def transcribe(self, path: Path) -> str:
            assert path.read_bytes() == b"OggS"
            self.ready = True
            return "что мне купить"

        async def warm_up(self) -> None:
            self.ready = True

    async def fake_download(self: Any, file: Any, destination: Path, **_: Any) -> None:
        destination.write_bytes(b"OggS")

    monkeypatch.setattr("aiogram.Bot.download", fake_download)
    deps.stt = FakeTranscriber()
    llm.call(("get_shopping_list", {})).say("Список покупок пуст")
    await tg.voice()

    assert telegram.texts[-2:] == ["🎙 <i>что мне купить</i>", "Список покупок пуст"]
    assert llm.said(0)["content"] == "что мне купить"

    await tg.voice(duration=3600)
    assert "длиннее" in telegram.last_text

    # Модель ещё не загружена: пользователь сразу узнаёт, почему придётся подождать.
    deps.stt.ready = False
    llm.say("Список покупок пуст")
    telegram.clear()
    await tg.voice()
    assert "Готовлю распознавание речи" in telegram.texts[0]
    assert telegram.texts[-2:] == ["🎙 <i>что мне купить</i>", "Список покупок пуст"]


async def test_unknown_command_and_unsupported_content(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM
) -> None:
    await tg.text("/abracadabra")
    assert "/help" in telegram.last_text
    assert llm.requests == []


# --- списки ---


async def test_shop_command_adds_items_and_buttons_toggle_them(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    await tg.text("/shop молоко, хлеб; яйца")
    message = telegram.of("SendMessage")[-1]
    assert all(title in message.text for title in ("Молоко", "Хлеб", "Яйца"))
    labels = [b.text for b in buttons(message)]
    assert labels[:3] == ["▫️ Молоко", "▫️ Хлеб", "▫️ Яйца"]

    async with deps.db.session() as session:
        milk = (await lists.get_items(session, USER_ID, "shopping"))[0]
    await tg.click(ListCb(kind="shopping", action="toggle", item_id=milk.id).pack())
    edited = telegram.of("EditMessageText")[-1]
    assert "✅ <s>Молоко</s>" in edited.text and "Осталось: 2" in edited.text
    assert "🧹 Убрать отмеченные" in [b.text for b in buttons(edited)]

    await tg.click(ListCb(kind="shopping", action="clear").pack())
    assert "Молоко" not in telegram.of("EditMessageText")[-1].text
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Убрано: 1"

    await tg.text(BTN_SHOP)  # кнопка меню показывает тот же список
    assert "Хлеб" in telegram.last_text


# --- обзор дня и почта ---


async def test_today_merges_both_calendars_with_labels(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    google.add_event("family@group", "Ужин с семьёй", today_at(18, 30), today_at(20))
    google.add_event("work@group", "Созвон <команда>", today_at(10), today_at(11))
    async with deps.db.session() as session:
        await lists.add_items(session, USER_ID, "todo", [lists.NewItem("Оплатить интернет")])
        await session.commit()

    await tg.text("/today")
    text = telegram.last_text
    work = text.index("Созвон &lt;команда&gt;")
    family = text.index("Ужин с семьёй")
    assert work < family  # по времени, а не по календарям
    assert "10:00–11:00" in text and "<i>(рабочий)</i>" in text and "<i>(семейный)</i>" in text
    assert "Оплатить интернет" in text


async def test_today_without_google_still_shows_local_data(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        await reminders.create_alarm(
            session, USER_ID, fire_at=now_for(user).replace(hour=23, minute=59), text="Лечь спать"
        )
        await session.commit()
    await tg.text("/today")
    assert "/connect" in telegram.last_text and "Лечь спать" in telegram.last_text


async def test_mail_command_shows_metadata_only(
    tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    google.add_message("Анна <anna@example.com>", "Отчёт", "Высылаю отчёт", body="СЕКРЕТ",
                       important=True)  # fmt: skip
    await tg.text("/mail")
    text = telegram.last_text
    assert "Непрочитанных писем: 1" in text and "<b>Анна</b> ❗" in text and "Отчёт" in text
    assert "СЕКРЕТ" not in text

    await tg.text("/week")
    assert "Событий нет" in telegram.last_text


# --- подтверждение отмены события ---


async def test_event_is_deleted_only_after_button_confirmation(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    event_id = google.add_event("work@group", "Созвон", today_at(22), today_at(23))
    llm.call(("delete_calendar_event", {"calendar": "work", "event_id": event_id})).say(
        "Подтверди отмену кнопкой ниже"
    )
    await tg.text("отмени созвон")
    question = telegram.of("SendMessage")[-1]
    assert "Отменить событие «Созвон»" in question.text
    yes, no = buttons(question)
    assert event_id in google.events["work@group"]

    await tg.click(no.callback_data)
    assert "Оставил как есть" in telegram.last_text and event_id in google.events["work@group"]

    # Повторная просьба и согласие.
    llm.call(("delete_calendar_event", {"calendar": "work", "event_id": event_id})).say("Жду")
    await tg.text("всё-таки отмени")
    yes, _ = buttons(telegram.of("SendMessage")[-1])
    await tg.click(yes.callback_data)
    assert "🗑 Отменено" in telegram.last_text
    assert event_id not in google.events["work@group"]

    # Кнопка одноразовая, а итог попал в историю диалога.
    await tg.click(yes.callback_data)
    assert "устарел" in telegram.of("AnswerCallbackQuery")[-1].text
    async with deps.db.session() as session:
        last = (await session.scalars(select(ChatMessage).order_by(ChatMessage.id.desc()))).first()
        assert last is not None and "удалено из календаря" in last.payload["content"]
        assert (await session.scalars(select(PendingAction))).all() == []


async def test_foreign_confirmation_button_does_nothing(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    event_id = google.add_event("work@group", "Созвон", today_at(22), today_at(23))
    llm.call(("delete_calendar_event", {"calendar": "work", "event_id": event_id})).say("Жду")
    await tg.text("отмени созвон")
    yes, _ = buttons(telegram.of("SendMessage")[-1])
    await tg.click(yes.callback_data, user_id=4242)
    assert event_id in google.events["work@group"]


# --- подключение Google ---


async def test_connect_by_pasted_url_then_pick_calendars(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, user: User
) -> None:
    await tg.text("/connect")
    link = buttons(telegram.of("SendMessage")[-1])[0].url
    assert link.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    state = parse_qs(urlsplit(link).query)["state"][0]

    await tg.text(f"http://localhost:8080/oauth/google/callback?state={state}&code=4/abc&scope=x")
    assert telegram.of("DeleteMessage"), "сообщение с кодом авторизации должно быть удалено"
    assert "Google подключён: <b>me@gmail.com</b>" in telegram.texts[-2]
    step1 = telegram.of("SendMessage")[-1]
    assert "Шаг 1 из 2" in step1.text
    options = buttons(step1)
    assert [b.text for b in options] == ["⭐ Иван", "Работа", "Семья", "➕ Создать новый «Работа»"]

    await tg.click(options[1].callback_data)
    step2 = telegram.of("SendMessage")[-1]
    assert "Шаг 2 из 2" in step2.text
    options = buttons(step2)
    assert "Работа" not in [b.text for b in options]  # рабочий повторно выбрать нельзя

    await tg.click(options[-1].callback_data)  # создать новый «Семья»
    assert "Готово" in telegram.last_text
    stored = await get_user(deps)
    assert (stored.work_calendar_id, stored.work_calendar_name) == ("work@group", "Работа")
    assert stored.family_calendar_name == "Семья" and stored.family_calendar_id != "family@group"
    assert stored.family_calendar_id in google.calendars

    await tg.text("/disconnect")
    stored = await get_user(deps)
    assert stored.calendars == {} and "POST /revoke" in google.paths("POST")
    async with deps.db.session() as session:
        assert await session.get(GoogleAccount, USER_ID) is None


async def test_oauth_web_callback(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/connect")
    state = parse_qs(urlsplit(buttons(telegram.of("SendMessage")[-1])[0].url).query)["state"][0]
    async with TestClient(TestServer(create_app(deps))) as client:
        denied = await client.get("/oauth/google/callback", params={"error": "access_denied"})
        assert denied.status == 400
        bad = await client.get("/oauth/google/callback", params={"state": "wrong", "code": "c"})
        assert bad.status == 400 and "устарела" in await bad.text()

        ok = await client.get("/oauth/google/callback", params={"state": state, "code": "4/abc"})
        assert ok.status == 200 and "Google подключён" in await ok.text()
        assert (await client.get("/healthz")).status == 200
    async with deps.db.session() as session:
        assert await session.get(GoogleAccount, USER_ID) is not None
    assert "Шаг 1 из 2" in telegram.last_text


async def test_connect_without_server_configuration(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    deps.google.oauth._client_id = ""
    await tg.text("/connect")
    assert "не настроена" in telegram.last_text
    await tg.text("/today")
    assert "не настроена" in telegram.last_text


# --- настройки и будильники ---


async def test_settings_buttons_and_timezone_command(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/settings")
    text = telegram.last_text
    assert "Утреннее сообщение: в 07:30" in text and "Вечерние итоги: в 21:00" in text
    assert "Город: не задан" in text and "Тихие часы: 23:00–07:00" in text

    await tg.click(SettingsCb(action="digest", value="off").pack())
    await tg.click(SettingsCb(action="evening", value="22.00").pack())
    await tg.click(SettingsCb(action="lead", value="60").pack())
    await tg.click(SettingsCb(action="mail").pack())
    stored = await get_user(deps)
    assert (stored.digest_enabled, stored.evening_enabled, stored.evening_time) == (
        False, True, "22:00",
    )  # fmt: skip
    assert (stored.reminder_lead_minutes, stored.mail_alerts_enabled) == (60, False)
    text = telegram.last_text
    assert "Утреннее сообщение: выключено" in text and "Вечерние итоги: в 22:00" in text
    assert "Уведомления о важных письмах: выключены" in text

    await tg.text("/tz Europe/Moscow")
    assert "Europe/Moscow (UTC+03:00)" in telegram.last_text
    await tg.text("/tz Москва")
    assert "Не знаю пояса" in telegram.last_text
    assert (await get_user(deps)).timezone == "Europe/Moscow"


async def test_alarm_list_cancel_and_snooze(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        alarm = await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() + dt.timedelta(hours=2), text="Выпить воды"
        )
        await session.commit()
    await tg.text("/alarms")
    assert "Выпить воды" in telegram.last_text

    await tg.click(AlarmCb(action="snooze", alarm_id=alarm.id, minutes=10).pack())
    assert "Напомню в" in telegram.of("AnswerCallbackQuery")[-1].text
    await tg.click(AlarmCb(action="cancel", alarm_id=alarm.id).pack())
    async with deps.db.session() as session:
        rows = (await session.scalars(select(Reminder).order_by(Reminder.id))).all()
        assert [(r.text, r.status) for r in rows] == [
            ("Выпить воды", "cancelled"),
            ("Выпить воды", "pending"),  # отложенный повтор
        ]


async def test_buttons_reject_other_users_data(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        alarm = await reminders.create_alarm(
            session, USER_ID, fire_at=utcnow() + dt.timedelta(hours=2), text="Личное"
        )
        await session.commit()
    await tg.click(AlarmCb(action="cancel", alarm_id=alarm.id).pack(), user_id=4242)
    await tg.click(CalendarPickCb(action_id="nope", index=0).pack(), user_id=4242)
    await tg.click(ConfirmCb(action_id="nope", ok=True).pack(), user_id=4242)
    async with deps.db.session() as session:
        stored = await session.get(Reminder, alarm.id)
        assert stored is not None and stored.status == "pending"


# --- повторные запросы адреса возврата и подсказка про ngrok ---


async def _begin_connect(tg: UpdateFactory, telegram: FakeTelegram) -> str:
    await tg.text("/connect")
    link = buttons(telegram.of("SendMessage")[-1])[0].url
    return parse_qs(urlsplit(link).query)["state"][0]


async def test_reopened_callback_page_is_not_an_error(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, user: User
) -> None:
    state = await _begin_connect(tg, telegram)
    params = {"state": state, "code": "4/abc"}
    async with TestClient(TestServer(create_app(deps))) as client:
        first = await client.get("/oauth/google/callback", params=params)
        telegram.clear()
        again = await client.get("/oauth/google/callback", params=params)  # обновили страницу
        page = await again.text()
    assert (first.status, again.status) == (200, 200)
    assert "Google подключён" in page
    assert telegram.calls == []  # повторно пользователю ничего не пишем
    assert google.paths("POST").count("POST /token") == 1  # код обменян один раз

    # То же при повторной отправке адреса сообщением.
    await tg.text(f"http://localhost:8080/oauth/google/callback?state={state}&code=4/abc")
    assert "уже подключён" in telegram.last_text


async def test_simultaneous_callback_requests_connect_once(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, user: User
) -> None:
    state = await _begin_connect(tg, telegram)
    telegram.clear()
    params = {"state": state, "code": "4/abc"}
    async with TestClient(TestServer(create_app(deps))) as client:
        responses = await asyncio.gather(
            *(client.get("/oauth/google/callback", params=params) for _ in range(3))
        )
    assert [r.status for r in responses] == [200, 200, 200]
    assert google.paths("POST").count("POST /token") == 1
    connected = [t for t in telegram.texts if "Google подключён" in t]
    assert len(connected) == 1


async def test_failed_telegram_notice_does_not_fail_the_sign_in(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    state = await _begin_connect(tg, telegram)

    async def unreachable(bot: Any, method: Any, timeout: Any = None) -> Any:
        raise TelegramNetworkError(method=method, message="connection lost")

    monkeypatch.setattr(telegram, "make_request", unreachable)
    async with TestClient(TestServer(create_app(deps))) as client:
        response = await client.get(
            "/oauth/google/callback", params={"state": state, "code": "4/abc"}
        )
        page = await response.text()
    assert response.status == 200 and "Google подключён" in page
    async with deps.db.session() as session:
        assert await session.get(GoogleAccount, USER_ID) is not None


async def test_connect_message_explains_ngrok_warning_page(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/connect")
    assert "ngrok" not in telegram.last_text  # адрес возврата на localhost — подсказка не нужна

    deps.google.oauth.redirect_uri = "https://my-bot.ngrok-free.dev/oauth/google/callback"
    await tg.text("/connect")
    shown = telegram.last_text
    assert "ERR_NGROK_6024" in shown and "Visit Site" in shown and "не ошибка" in shown
    link = buttons(telegram.of("SendMessage")[-1])[0].url
    assert parse_qs(urlsplit(link).query)["redirect_uri"] == [deps.google.oauth.redirect_uri]


async def test_two_first_messages_at_once_do_not_break_a_new_user(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram
) -> None:
    # Telegram отдаёт сообщения пачкой, и бот обрабатывает их одновременно: новый человек,
    # написавший два сообщения подряд, не должен получить ошибку на второе.
    for new_user in range(7000, 7005):
        await asyncio.gather(tg.text("/id", user_id=new_user), tg.text("/id", user_id=new_user))
        texts = [call.text for call in telegram.sent_to(new_user)]
        assert texts == [f"Твой Telegram ID: <code>{new_user}</code>"] * 2
