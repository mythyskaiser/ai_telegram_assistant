"""Заморозка функций: экран /features, просьбы словами, меню, расписание и связанные функции."""

from __future__ import annotations

import datetime as dt
from typing import Any, get_args

from sqlalchemy import select

from app import features, open_features
from app.bot.keyboards import (
    BTN_HABITS,
    BTN_NEWS,
    BTN_TODO,
    BTN_WEEK,
    ConfirmCb,
    FeatureCb,
    HabitCb,
)
from app.bot.sending import MENU_UPDATED
from app.config import Settings
from app.db.models import MailContact, NewsChannel, PendingAction, Reminder, User
from app.deps import Deps
from app.llm.prompts import MEMORY_FROZEN
from app.llm.tools.settings import FeatureKey
from app.scheduler import jobs
from app.services import contacts, facts, freezing, habits, lists, reminders
from app.services.users import now_for
from app.timeutils import MONTHS_GEN, utcnow
from tests.conftest import DEFAULT_FEATURES, USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

VITALY = "vitaly.ivanov@example.com"


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


def menu_labels(method: Any) -> list[str]:
    return [b.text for row in method.reply_markup.keyboard for b in row]


def click(key: str, action: str = "toggle") -> str:
    return FeatureCb(key=key, action=action).pack()


async def stored_user(deps: Deps) -> User:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return user


async def frozen(deps: Deps) -> set[str]:
    """Что человек заморозил сам; функции «по желанию», которые он не включал, не в счёт."""
    user = await stored_user(deps)
    return features.frozen_keys(user, utcnow()) - features.not_enabled(user)


async def set_frozen(deps: Deps, *keys: str) -> None:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        features.unfreeze(user, DEFAULT_FEATURES)
        features.freeze(user, keys)
        await session.commit()


def tool_names(llm: FakeLLM, request_index: int = -1) -> set[str]:
    return {t["function"]["name"] for t in llm.requests[request_index]["tools"]}


def system_prompt(llm: FakeLLM, request_index: int = -1) -> str:
    return llm.context(request_index)


def test_feature_keys_of_the_tool_match_the_catalog() -> None:
    assert list(get_args(FeatureKey)) == [feature.key for feature in features.FEATURES]


# --- экран /features ---


async def test_features_screen_freezes_and_returns_a_feature(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/features")
    screen = telegram.of("SendMessage")[-1]
    assert screen.text.startswith("🧩 <b>Функции</b>")
    assert screen.text.count("🟢") == len(DEFAULT_FEATURES) and "❄️ " not in screen.text
    # Дневник калорий не заморожен — его ещё не включали.
    assert "⚪ 🍽 Калории и вес — выключено, включается нажатием" in screen.text
    labels = [b.text for b in buttons(screen)]
    assert labels[:2] == ["🟢 Календарь", "🟢 Почта"] and len(labels) == len(features.FEATURES)

    telegram.clear()
    await tg.click(click("habits"))
    assert await frozen(deps) == {"habits"}
    edited = telegram.of("EditMessageText")[-1]
    assert "❄️ 🔥 Привычки — заморожено" in edited.text
    assert "❄️ Привычки" in [b.text for b in buttons(edited)]
    # Кнопка замороженной функции пропадает из нижнего меню.
    menu = telegram.of("SendMessage")[-1]
    assert menu.text == MENU_UPDATED
    assert BTN_HABITS not in menu_labels(menu) and BTN_TODO in menu_labels(menu)

    telegram.clear()
    await tg.click(click("habits"))
    assert await frozen(deps) == set()
    assert "🟢 🔥 Привычки" in telegram.of("EditMessageText")[-1].text
    assert BTN_HABITS in menu_labels(telegram.of("SendMessage")[-1])

    # У заметок кнопки в меню нет — меню заново не присылается.
    telegram.clear()
    await tg.click(click("notes"))
    assert await frozen(deps) == {"notes"}
    assert telegram.of("SendMessage") == []


async def test_freezing_a_feature_others_need_warns_first(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.click(click("calendar"))
    question = telegram.of("EditMessageText")[-1]
    assert "Вместе с функцией «Календарь» перестанут работать: «План дня»" in question.text
    assert [b.text for b in buttons(question)] == ["❄️ Заморозить", "Назад"]
    assert await frozen(deps) == set()  # пока человек не подтвердил, ничего не меняется

    await tg.click(click("calendar", "back"))
    assert telegram.last_text.startswith("🧩 <b>Функции</b>") and await frozen(deps) == set()

    await tg.click(click("calendar"))
    await tg.click(click("calendar", "freeze"))
    assert await frozen(deps) == {"calendar"}
    screen = telegram.of("EditMessageText")[-1]
    assert "❄️ 📅 Календарь — заморожено" in screen.text
    # План дня человек не замораживал: он стоит, пока нет календаря, и оживёт сам.
    assert "⏸ 🗓 План дня — не хватает: календарь" in screen.text
    assert BTN_WEEK not in menu_labels(telegram.of("SendMessage")[-1])

    await tg.click(click("plan"))
    offer = telegram.of("EditMessageText")[-1]
    assert offer.text == "⏸ «План дня» не работает: заморожено «Календарь». Включить?"
    assert [b.callback_data for b in buttons(offer)] == [
        click("plan", "need"),
        click("plan", "back"),
    ]
    await tg.click(click("plan", "need"))
    assert await frozen(deps) == set()
    assert features.is_on(await stored_user(deps), "plan")


async def test_dependent_feature_frozen_together_needs_no_warning(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.click(click("contacts"))
    await tg.click(click("mail"))  # зависимая функция уже заморожена — предупреждать не о чем
    assert await frozen(deps) == {"contacts", "mail"}
    # Почту вернули — отправители остаются замороженными: их человек выключал сам.
    await tg.click(click("mail"))
    assert await frozen(deps) == {"contacts"}


# --- обращение к замороженной функции ---


async def test_frozen_feature_answers_commands_menu_and_buttons_with_an_offer(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        habit, _ = await habits.add(session, USER_ID, "Зарядка")
        await session.commit()
    await set_frozen(deps, "habits")

    for text in ("/habits", BTN_HABITS):
        telegram.clear()
        await tg.text(text)
        refusal = telegram.of("SendMessage")[-1]
        assert refusal.text == "❄️ Функция «Привычки» заморожена. Данные на месте."
        (button,) = buttons(refusal)
        assert (button.text, button.callback_data) == ("Включить", click("habits", "on"))
    assert llm.requests == []  # кнопка меню не ушла в модель как обычный текст

    # Кнопка под старым сообщением о привычке: отметка не ставится.
    telegram.clear()
    await tg.click(HabitCb(action="done", habit_id=habit.id).pack())
    alert = telegram.of("AnswerCallbackQuery")[-1]
    assert alert.show_alert and "«Привычки» заморожена" in alert.text
    async with deps.db.session() as session:
        (state,) = await habits.states(session, USER_ID, now_for(user).date())
    assert not state.done_today

    await tg.click(click("habits", "on"))
    assert telegram.of("EditMessageText")[-1].text == "✅ «Привычки» снова работает."
    assert BTN_HABITS in menu_labels(telegram.of("SendMessage")[-1])
    await tg.text("/habits")
    assert "Зарядка" in telegram.last_text  # данные никуда не делись


async def test_feature_waiting_for_another_offers_to_enable_both(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await set_frozen(deps, "mail")
    await tg.text("/contacts")
    refusal = telegram.of("SendMessage")[-1]
    assert refusal.text == (
        "⏸ «Важные отправители» сейчас не работает: заморожено «Почта». Включить?"
    )
    (button,) = buttons(refusal)
    assert button.text == "Включить всё нужное"
    await tg.click(button.callback_data)
    assert await frozen(deps) == set()
    await tg.text("/contacts")
    assert "Важных отправителей пока нет" in telegram.last_text


async def test_freeze_until_a_day_is_shown_and_ends_by_itself(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    local_end = (now_for(user) + dt.timedelta(days=3)).replace(hour=0, minute=0, second=0)
    label = f"до {local_end.day} {MONTHS_GEN[local_end.month - 1]}"
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, ["habits"], local_end.astimezone(dt.UTC))
        features.freeze(stored, ["notes"], utcnow() - dt.timedelta(minutes=1))  # срок вышел
        await session.commit()

    await tg.text("/features")
    assert f"❄️ 🔥 Привычки — {label}" in telegram.last_text
    assert "🟢 📝 Заметки" in telegram.last_text
    await tg.text("/habits")
    assert telegram.last_text == f"❄️ Функция «Привычки» заморожена {label}. Данные на месте."
    await tg.text("/notes")
    assert "заморожен" not in telegram.last_text


# --- экраны и сообщения бота ---


async def test_frozen_sections_leave_the_day_overview(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    today = now_for(user).date()
    async with deps.db.session() as session:
        await habits.add(session, USER_ID, "Зарядка")
        await lists.add_items(session, USER_ID, "shopping", [lists.NewItem("Молоко")])
        await lists.add_items(
            session, USER_ID, "todo", [lists.NewItem("Сдать отчёт", due_date=today)]
        )
        await session.commit()

    await tg.text("/today")
    shown = telegram.last_text
    assert "Привычки: 0 из 1" in shown and "В списке покупок: 1" in shown and "Сдать отчёт" in shown

    await set_frozen(deps, "habits", "shopping")
    await tg.text("/today")
    shown = telegram.last_text
    assert "Привычки" not in shown and "покупок" not in shown and "Сдать отчёт" in shown
    await tg.text("/evening")
    assert all("Привычки" not in text for text in telegram.texts[-2:])

    # Срок дела — тоже часть функции «Дела»: с ней пропадает и утреннее напоминание о нём.
    await set_frozen(deps, "todo")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.digest_enabled = False
        stored.digest_time = now_for(stored).strftime("%H:%M")
        await session.commit()
    assert await jobs.send_morning(deps) == 0

    await set_frozen(deps, *features.BY_KEY)
    await tg.text("/today")
    assert "Всё, из чего складывается обзор дня, заморожено" in telegram.last_text


# --- расписание ---


async def test_frozen_alarms_are_skipped_and_do_not_arrive_later(
    deps: Deps, telegram: FakeTelegram, user: User
) -> None:
    due = utcnow() - dt.timedelta(seconds=1)
    async with deps.db.session() as session:
        await reminders.create_alarm(session, USER_ID, fire_at=due, text="Таблетки")
        await reminders.create_alarm(session, USER_ID, fire_at=due, text="Стендап", repeat="daily")
        await session.commit()
    await set_frozen(deps, "alarms")

    assert await jobs.fire_due_reminders(deps) == 0
    assert telegram.of("SendMessage") == []

    # Функцию вернули: пропущенное задним числом не приходит, ежедневное ждёт завтра.
    await set_frozen(deps)
    assert await jobs.fire_due_reminders(deps) == 0
    assert telegram.of("SendMessage") == []
    async with deps.db.session() as session:
        once, daily = (await session.scalars(select(Reminder).order_by(Reminder.id))).all()
    assert once.status == "sent"
    assert daily.status == "pending" and daily.fire_at == due + dt.timedelta(days=1)


async def test_frozen_habits_do_not_remind(deps: Deps, telegram: FakeTelegram, user: User) -> None:
    async with deps.db.session() as session:
        await habits.add(session, USER_ID, "Зарядка", now_for(user).strftime("%H:%M"))
        await session.commit()
    await set_frozen(deps, "habits")
    assert await jobs.remind_habits(deps) == 0
    await set_frozen(deps)
    assert await jobs.remind_habits(deps) == 1


async def test_letters_that_came_during_the_freeze_are_not_dumped_afterwards(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle,
    connected_user: User,
) -> None:  # fmt: skip
    async with deps.db.session() as session:
        item, _ = await contacts.add(session, USER_ID, "Иванов Виталий", VITALY)
        item.seen_until = utcnow() - dt.timedelta(hours=1)
        await session.commit()
    google.add_message(
        f"В. <{VITALY}>", "Пока заморожено", "Письмо", date=utcnow() - dt.timedelta(minutes=5)
    )

    # Заморожена почта — стоят и важные отправители, хотя их никто не выключал.
    await set_frozen(deps, "mail")
    assert await jobs.forward_contact_mail(deps) == 0
    assert await jobs.check_important_mail(deps) == 0
    assert telegram.of("SendMessage") == []

    await tg.click(click("mail"))
    assert await frozen(deps) == set()
    telegram.clear()
    assert await jobs.forward_contact_mail(deps) == 0  # пришедшее за время заморозки пропущено
    async with deps.db.session() as session:
        (contact,) = (await session.scalars(select(MailContact))).all()
    assert utcnow() - contact.seen_until < dt.timedelta(seconds=30)

    google.add_message(
        f"В. <{VITALY}>", "После включения", "Новое письмо",
        date=utcnow() + dt.timedelta(seconds=1),
    )  # fmt: skip
    assert await jobs.forward_contact_mail(deps) == 1
    assert "После включения" in telegram.last_text and "Пока заморожено" not in telegram.last_text


# --- просьбы словами ---


async def test_assistant_freezes_features_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        session.add(NewsChannel(user_id=USER_ID, username="durov", title="Павел Дуров"))
        await session.commit()
    llm.call(("update_settings", {"freeze": ["habits", "news"]})).say(
        "Заморозил привычки и новости."
    )
    await tg.text("мне не нужны привычки и новости")

    assert await frozen(deps) == {"habits", "news"}
    (result,) = llm.tool_results()
    assert result["frozen"] == ["Привычки", "Новости из каналов"]
    assert result["settings"]["frozen_features"] == {
        "Привычки": "пока не включит",
        "Новости из каналов": "пока не включит",
    }
    # До просьбы инструменты привычек у модели были, сразу после — уже нет.
    assert "list_habits" in tool_names(llm, 0) and "make_news_digest" in tool_names(llm, 0)
    assert not {"list_habits", "mark_habit_done", "make_news_digest"} & tool_names(llm, 1)
    assert "Замороженные функции: нет." in system_prompt(llm, 0)
    answer, menu = telegram.of("SendMessage")[-2:]
    assert answer.text == "Заморозил привычки и новости."
    assert menu.text == MENU_UPDATED
    assert not {BTN_HABITS, BTN_NEWS} & set(menu_labels(menu))

    # В следующем разговоре модель знает, что заморожено, и не видит каналов для новостей.
    llm.say("Привычки заморожены. Включить?")
    await tg.text("отметь зарядку")
    prompt = system_prompt(llm)
    assert "Замороженные функции: «Привычки», «Новости из каналов»." in prompt
    assert "Каналы для новостей" not in prompt and "list_habits" not in tool_names(llm)

    # Вернуть и сразу воспользоваться можно одной просьбой: инструменты появляются в том же ходе.
    llm.call(("update_settings", {"unfreeze": ["habits"]}))
    llm.call(("list_habits", {})).say("Привычки снова работают, трекеров пока нет.")
    await tg.text("включи привычки и покажи их")
    assert await frozen(deps) == {"news"}
    assert "list_habits" not in tool_names(llm, -3) and "list_habits" in tool_names(llm, -2)
    assert llm.tool_results(-2)[-1]["unfrozen"] == ["Привычки"]
    assert "error" not in llm.tool_results()[-1]
    assert BTN_HABITS in menu_labels(telegram.of("SendMessage")[-1])


async def test_assistant_freezes_until_a_day(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    today = now_for(user).date()
    until = today + dt.timedelta(days=4)
    label = f"до {until.day} {MONTHS_GEN[until.month - 1]}"
    llm.call(("update_settings", {"freeze": ["weather"], "freeze_until": until.isoformat()}))
    llm.say(f"Заморозил погоду {label}.")
    await tg.text("не показывай погоду до конца недели")

    stored = features.frozen_until(await stored_user(deps), utcnow())
    # Заморозка кончается в полночь названного дня по часам пользователя.
    end = stored["weather"]
    assert end is not None
    local_end = end.astimezone(now_for(user).tzinfo)
    assert (local_end.date(), local_end.hour, local_end.minute) == (until, 0, 0)
    (result,) = llm.tool_results()
    assert result["frozen"] == ["Погода"] and result["frozen_until"] == label
    # У погоды кнопки в меню нет — меню заново не присылается.
    assert telegram.last_text == f"Заморозил погоду {label}."
    llm.say("Погода заморожена.")
    await tg.text("какая погода?")
    assert f"Замороженные функции: «Погода» ({label})." in system_prompt(llm)
    assert "get_weather" not in tool_names(llm)

    # Срок без функции и срок в прошлом — ошибки, которые модель объяснит человеку.
    llm.call(("update_settings", {"freeze_until": until.isoformat()})).say(
        "Не понял, что заморозить."
    )
    await tg.text("до пятницы")
    assert llm.tool_results()[-1] == {"error": "freeze_until задаётся только вместе с freeze"}
    llm.call(("update_settings", {"freeze": ["notes"], "freeze_until": today.isoformat()}))
    llm.say("Сегодня уже идёт.")
    await tg.text("заморозь заметки до сегодня")
    assert llm.tool_results()[-1] == {"error": "заморозить можно до дня позже сегодняшнего"}
    assert await frozen(deps) == {"weather"}


async def test_assistant_asks_with_buttons_before_stopping_other_features(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("update_settings", {"freeze": ["calendar"]}))
    llm.say("Вместе с календарём перестанет работать план дня. Подтверди кнопкой.")
    await tg.text("убери календарь")

    assert await frozen(deps) == set()
    (result,) = llm.tool_results()
    assert result["freeze"] == "awaiting_confirmation" and "«План дня»" in result["freeze_note"]
    question = telegram.of("SendMessage")[-1]
    assert question.text == (
        "❓ Заморозить «Календарь»? Вместе с этим перестанут работать: «План дня». "
        "Данные сохранятся."
    )
    assert [b.text for b in buttons(question)] == ["❄️ Заморозить", "Не надо"]

    # Отказ кнопкой: ничего не меняется.
    await tg.click(buttons(question)[1].callback_data)
    assert telegram.last_text == "👌 Оставил как есть: «Календарь» работает."
    assert await frozen(deps) == set()

    # Согласие словом — как и для остальных вопросов с кнопками.
    llm.call(("update_settings", {"freeze": ["calendar"], "freeze_until": None}))
    llm.say("Подтверди, пожалуйста.")
    await tg.text("всё-таки убери календарь")
    telegram.clear()
    await tg.text("да")
    assert await frozen(deps) == {"calendar"}
    menu, done = telegram.of("SendMessage")
    assert menu.text == MENU_UPDATED and BTN_WEEK not in menu_labels(menu)
    assert done.text == (
        "❄️ Заморожено: «Календарь». Вместе с этим остановлено: «План дня». Данные на месте, "
        "вернуть — /features."
    )
    async with deps.db.session() as session:
        assert (await session.scalars(select(PendingAction))).all() == []

    # Итог записан в историю: модель знает, что календарь заморожен кнопкой.
    llm.say("Календарь заморожен. Включить?")
    await tg.text("что у меня завтра?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("функции «Календарь» заморожены" in note for note in notes)
    assert "Из-за этого не работают: «План дня» (нужно: Календарь)." in system_prompt(llm)
    assert not {"get_calendar_events", "propose_day_plan"} & tool_names(llm)

    # Включить зависимую функцию мало: модель узнаёт, чего ей не хватает.
    llm.call(("update_settings", {"unfreeze": ["plan"]})).say("Для плана дня нужен календарь.")
    await tg.text("включи план дня")
    assert llm.tool_results()[-1]["still_not_working"] == {"План дня": ["Календарь"]}


async def test_confirmed_freeze_button_applies_the_term(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    until = now_for(user).date() + dt.timedelta(days=2)
    label = f"до {until.day} {MONTHS_GEN[until.month - 1]}"
    llm.call(("update_settings", {"freeze": ["mail"], "freeze_until": until.isoformat()}))
    llm.say("Подтверди кнопкой.")
    await tg.text("отключи почту на два дня")
    question = telegram.of("SendMessage")[-1]
    assert (
        f"Заморозить «Почта» {label}?" in question.text and "«Важные отправители»" in question.text
    )
    ok = buttons(question)[0].callback_data
    assert ConfirmCb.unpack(ok).ok

    await tg.click(ok)
    assert telegram.of("EditMessageText")[-1].text.startswith(f"❄️ Заморожено {label}: «Почта».")
    assert features.frozen_until(await stored_user(deps), utcnow())["mail"] is not None
    # Повторное нажатие той же кнопки ничего не делает.
    await tg.click(ok)
    assert telegram.of("AnswerCallbackQuery")[-1].show_alert


async def test_frozen_memory_is_neither_used_nor_filled(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        await facts.add(session, USER_ID, "Не ест мясо")
        await session.commit()
    llm.say("Привет!")
    await tg.text("привет")
    assert "Не ест мясо" in system_prompt(llm) and "remember_fact" in tool_names(llm)

    await set_frozen(deps, "memory")
    llm.say("Привет!")
    await tg.text("привет ещё раз")
    assert "Не ест мясо" not in system_prompt(llm) and MEMORY_FROZEN in system_prompt(llm)
    assert not {"remember_fact", "forget_fact"} & tool_names(llm)
    # Модель могла вспомнить инструмент из истории — выполнить его всё равно нельзя.
    llm.call(("remember_fact", {"text": "Любит кофе"})).say("Память заморожена.")
    await tg.text("я люблю кофе")
    assert llm.tool_results() == [{"error": "эта функция сейчас выключена у пользователя"}]


async def test_frozen_screen_is_not_sent_by_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await set_frozen(deps, "shopping")
    llm.call(("get_screen", {"screen": "shopping"})).say("Список покупок заморожен.")
    await tg.text("покажи покупки")
    refusal = telegram.of("SendMessage")[-1]
    assert refusal.text == "❄️ Функция «Покупки» заморожена. Данные на месте."
    assert buttons(refusal)[0].callback_data == click("shopping", "on")


# --- разовое включение всех функций у тех, кто уже есть в базе ---

OPTIONAL = {feature.key for feature in features.FEATURES if feature.opt_in}
NEIGHBOUR_ID = USER_ID + 1


async def add_neighbour(deps: Deps) -> None:
    async with deps.db.session() as session:
        session.add(User(id=NEIGHBOUR_ID, first_name="Мария", timezone="Europe/Moscow"))
        await session.commit()


async def active_of(deps: Deps, user_id: int) -> set[str]:
    async with deps.db.session() as session:
        person = await session.get(User, user_id)
        assert person is not None
        return features.active_keys(person, utcnow())


async def test_everything_opens_for_people_already_in_the_base(deps: Deps, user: User) -> None:
    await add_neighbour(deps)
    await set_frozen(deps, "mail", "calories")  # человек сам отказался от почты и калорий

    async with deps.db.session() as session:
        result = await freezing.open_for_everyone(session)
        await session.commit()

    assert (result.people, result.enabled, result.left_frozen, result.unfrozen) == (2, 2, 1, 0)
    assert await active_of(deps, NEIGHBOUR_ID) == set(features.BY_KEY)
    mine = await active_of(deps, USER_ID)
    assert {"friends", "booking"} <= mine
    # Его собственный выбор не тронут: почта, зависящие от неё отправители и калории стоят.
    assert set(features.BY_KEY) - mine == {"mail", "contacts", "calories"}

    async with deps.db.session() as session:
        again = await freezing.open_for_everyone(session)
        await session.commit()
    assert (again.people, again.enabled, again.left_frozen) == (2, 0, 1)


async def test_frozen_features_open_only_when_asked_to(deps: Deps, user: User) -> None:
    await set_frozen(deps, "mail", "calories")
    before = utcnow()

    async with deps.db.session() as session:
        result = await freezing.open_for_everyone(session, unfreeze_too=True)
        await session.commit()

    assert (result.people, result.enabled, result.left_frozen, result.unfrozen) == (1, 1, 0, 1)
    assert await active_of(deps, USER_ID) == set(features.BY_KEY)
    # Письма, пришедшие за время заморозки, считаются пропущенными: бот не вывалит их разом.
    person = await stored_user(deps)
    assert person.mail_alert_cursor is not None and person.mail_alert_cursor >= before


async def test_command_for_the_server_reports_only_numbers(
    deps: Deps, user: User, settings: Settings
) -> None:
    await add_neighbour(deps)
    await set_frozen(deps, "news")

    result = await open_features.run(settings.database_url)
    text = open_features.report(result, unfreeze_too=False)

    assert await active_of(deps, NEIGHBOUR_ID) == set(features.BY_KEY)
    assert await active_of(deps, USER_ID) >= OPTIONAL
    assert "Людей в базе: 2." in text
    assert "включены: у 2." in text
    assert "Сами заморозили часть функций: 1" in text and "--unfreeze" in text
    assert "Иван" not in text and "Мария" not in text and str(USER_ID) not in text

    result = await open_features.run(settings.database_url, unfreeze_too=True)
    text = open_features.report(result, unfreeze_too=True)
    assert "Заморозки сняты: у 1." in text
    assert await active_of(deps, USER_ID) == set(features.BY_KEY)

    result = await open_features.run(settings.database_url)
    assert "теперь у всех включено всё" in open_features.report(result, unfreeze_too=False)
