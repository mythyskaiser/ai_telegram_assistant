"""Своё нижнее меню: экран /menu, просьбы словами, кнопки-фразы и число кнопок в ряду."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from aiogram.types import ForceReply, ReplyKeyboardMarkup, ReplyKeyboardRemove

from app import features, menu
from app.bot.handlers.menu import ASK_FOR_PHRASE
from app.bot.keyboards import BTN_HABITS, BTN_MAIL, BTN_SHOP, BTN_TODAY, MenuCb
from app.bot.screens import SCREEN_NAMES
from app.bot.sending import MENU_REMOVED, MENU_UPDATED
from app.db.models import User
from app.deps import Deps
from app.llm.tools.menu import MenuKey
from app.menu import MenuError
from app.services import notes
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory

DOLLAR = "Курс доллара"


def click(action: str, value: str = "") -> str:
    return MenuCb(action=action, value=value).pack()


def inline(method: Any) -> list[str]:
    return [b.text for row in method.reply_markup.inline_keyboard for b in row]


def menu_rows(method: Any) -> list[list[str]]:
    assert isinstance(method.reply_markup, ReplyKeyboardMarkup)
    return [[b.text for b in row] for row in method.reply_markup.keyboard]


def flat(method: Any) -> list[str]:
    return [label for row in menu_rows(method) for label in row]


def last_menu(telegram: FakeTelegram) -> Any:
    """Последнее сообщение бота, с которым пришло нижнее меню."""
    with_menu = [
        m
        for m in telegram.of("SendMessage")
        if isinstance(m.reply_markup, ReplyKeyboardMarkup | ReplyKeyboardRemove)
    ]
    return with_menu[-1]


async def stored_layout(deps: Deps) -> menu.Layout:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return menu.layout_of(user)


# --- справочник кнопок ---


def test_menu_catalog_is_consistent() -> None:
    assert list(get_args(MenuKey)) == [button.key for button in menu.BUTTONS]
    labels = [button.label for button in menu.BUTTONS]
    assert len(set(labels)) == len(labels)  # по тексту кнопки бот узнаёт нажатие
    for button in menu.BUTTONS:
        assert button.feature is None or button.feature in features.BY_KEY
        assert button.screen is None or button.screen in SCREEN_NAMES
    assert set(menu.DEFAULT_KEYS) <= set(menu.BY_KEY)


def test_layout_is_edited_and_default_is_not_stored() -> None:
    user = User(id=1, first_name="Иван", timezone="Asia/Tokyo")
    assert menu.layout_of(user).is_default and user.menu_layout is None

    menu.set_keys(user, ["mail", "today", "mail"])
    menu.set_columns(user, 1)
    assert menu.layout_of(user) == menu.Layout(("mail", "today"), 1, ())
    menu.show(user, ["notes", "today"])
    menu.hide(user, ["mail"])
    assert menu.layout_of(user).keys == ("today", "notes")

    assert menu.add_phrase(user, "  «Курс   доллара» ") == DOLLAR
    for wrong, reason in (
        ("курс доллара", "уже есть"),
        ("Почта", "есть среди стандартных"),
        ("📬 Почта", "есть среди стандартных"),
        ("я" * 41, "длиннее 40 знаков"),
        ("  ", "пустая фраза"),
    ):
        with pytest.raises(MenuError, match=reason):
            menu.add_phrase(user, wrong)
    for index in range(3):
        menu.add_phrase(user, f"Фраза {index}")
    with pytest.raises(MenuError, match="не больше 4"):
        menu.add_phrase(user, "Пятая")
    assert menu.remove_phrase(user, "КУРС ДОЛЛАРА") == DOLLAR
    assert menu.remove_phrase(user, "нет такой") is None
    with pytest.raises(MenuError, match="одна, две или три"):
        menu.set_columns(user, 4)
    with pytest.raises(MenuError, match="нет такой кнопки"):
        menu.show(user, ["teleport"])

    menu.reset(user)
    assert user.menu_layout is None and menu.layout_of(user).is_default
    # Вернули вручную то же, что по умолчанию, — хранить нечего.
    menu.set_columns(user, 3)
    menu.set_columns(user, 2)
    assert user.menu_layout is None


# --- экран /menu ---


async def test_default_menu_and_menu_screen(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/start")
    rows = menu_rows(telegram.of("SendMessage")[-1])
    assert rows[0] == [BTN_TODAY, "🗓 Неделя"] and all(len(row) == 2 for row in rows)
    assert sum(len(row) for row in rows) == len(menu.DEFAULT_KEYS)

    await tg.text("/menu")
    screen = telegram.of("SendMessage")[-1]
    assert screen.text.startswith("⌨️ <b>Кнопки меню</b>\n\nСейчас в ряду: 2\n📅 Сегодня · 🗓 Неделя")
    labels = inline(screen)
    assert labels[:2] == ["✅ Сегодня", "✅ Неделя"] and "▫️ Заметки" in labels
    assert labels[-5:] == ["В ряд: 1", "● В ряд: 2", "В ряд: 3", "➕ Своя кнопка", "↩️ Как было"]


async def test_buttons_are_added_removed_and_resized(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        await notes.add(session, USER_ID, "Код от домофона — 1234")
        await session.commit()

    await tg.click(click("toggle", "notes"))
    assert "✅ Заметки" in inline(telegram.of("EditMessageText")[-1])
    update = last_menu(telegram)
    assert update.text == MENU_UPDATED and menu_rows(update)[-1] == ["📝 Заметки"]
    # Добавленная кнопка работает: открывает экран, а не уходит ассистенту как текст.
    await tg.text("📝 Заметки")
    assert "Код от домофона" in telegram.last_text

    await tg.click(click("toggle", "mail"))
    assert BTN_MAIL not in flat(last_menu(telegram))
    assert "▫️ Почта" in inline(telegram.of("EditMessageText")[-1])

    await tg.click(click("cols", "1"))
    rows = menu_rows(last_menu(telegram))
    assert all(len(row) == 1 for row in rows) and len(rows) == len(menu.DEFAULT_KEYS)
    assert "● В ряд: 1" in inline(telegram.of("EditMessageText")[-1])
    await tg.click(click("cols", "3"))
    assert [len(row) for row in menu_rows(last_menu(telegram))] == [3, 3, 3, 1]

    # Повторное нажатие на тот же размер ничего не меняет — меню заново не присылается.
    telegram.clear()
    await tg.click(click("cols", "3"))
    assert telegram.of("SendMessage") == []

    await tg.click(click("reset"))
    assert (await stored_layout(deps)).is_default
    assert menu_rows(last_menu(telegram))[0] == [BTN_TODAY, "🗓 Неделя"]


async def test_own_phrase_buttons(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.click(click("add"))
    prompt = telegram.of("SendMessage")[-1]
    assert prompt.text == ASK_FOR_PHRASE and isinstance(prompt.reply_markup, ForceReply)

    await tg.text(DOLLAR, reply_to=1, reply_to_text=ASK_FOR_PHRASE)
    added = telegram.of("SendMessage")[-1]
    assert added.text == f"⌨️ Добавил кнопку «{DOLLAR}». Убрать её можно в /menu."
    assert menu_rows(added)[-1] == [DOLLAR]
    assert llm.requests == []  # сама фраза при добавлении ассистенту не уходит

    # Нажатие на свою кнопку — обычное сообщение ассистенту.
    llm.say("Нужен поиск в интернете.")
    await tg.text(DOLLAR)
    assert llm.said()["content"] == DOLLAR
    assert telegram.last_text == "Нужен поиск в интернете."

    await tg.text("покупки", reply_to=1, reply_to_text=ASK_FOR_PHRASE)
    assert "есть среди стандартных" in telegram.last_text
    # Передумал и нажал обычную кнопку меню — открывается её экран, фразой она не становится.
    await tg.text(BTN_SHOP, reply_to=1, reply_to_text=ASK_FOR_PHRASE)
    assert "Список покупок" in telegram.last_text
    assert (await stored_layout(deps)).phrases == (DOLLAR,)

    await tg.text("/menu")
    screen = telegram.of("SendMessage")[-1]
    assert f"Свои кнопки (1 из 4): «{DOLLAR}»" in screen.text
    assert f"✖ «{DOLLAR}»" in inline(screen)
    await tg.click(click("drop", "0"))
    assert (await stored_layout(deps)).phrases == ()
    assert DOLLAR not in flat(last_menu(telegram))

    # Когда своих кнопок уже четыре, кнопка «добавить» пропадает.
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        for index in range(menu.MAX_PHRASES):
            menu.add_phrase(stored, f"Фраза {index}")
        await session.commit()
    await tg.text("/menu")
    assert "➕ Своя кнопка" not in inline(telegram.of("SendMessage")[-1])


async def test_menu_without_buttons_is_removed(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("customize_menu", {"buttons": [], "action": "only"})).say("Убрал все кнопки.")
    await tg.text("убери все кнопки")
    removed = last_menu(telegram)
    assert removed.text == MENU_REMOVED and isinstance(removed.reply_markup, ReplyKeyboardRemove)
    assert "в меню не осталось кнопок" in llm.tool_results()[-1]["note"]
    await tg.text("/menu")
    assert "Сейчас кнопок нет" in telegram.last_text


# --- просьбы словами ---


async def test_assistant_rebuilds_the_menu_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(
        (
            "customize_menu",
            {"buttons": ["today", "mail", "shopping"], "action": "only", "per_row": 1},
        )
    ).say("Оставил три кнопки, по одной в ряд.")
    await tg.text("оставь только Сегодня, Почту и Покупки, по одной в ряд")

    (result,) = llm.tool_results()
    assert result["menu"] == {"per_row": 1, "buttons": ["Сегодня", "Почта", "Покупки"]}
    answer, update = telegram.of("SendMessage")[-2:]
    assert answer.text == "Оставил три кнопки, по одной в ряд." and update.text == MENU_UPDATED
    assert menu_rows(update) == [[BTN_TODAY], [BTN_MAIL], [BTN_SHOP]]
    assert "Меню кнопок настроено" not in llm.context(0)

    # Дальше модель знает, какое меню сейчас: от этого считается «крупнее» и «мельче».
    llm.call(
        ("customize_menu", {"buttons": ["notes"], "action": "add", "add_phrases": [DOLLAR]})
    ).say("Добавил.")
    await tg.text("добавь кнопку Заметки и сделай кнопку «Курс доллара»")
    prompt = llm.context(-2)
    assert "Меню кнопок настроено: в ряду 1; кнопки: Сегодня, Почта, Покупки." in prompt
    result = llm.tool_results()[-1]
    assert result["menu"]["buttons"][-1] == "Заметки" and result["added_own_buttons"] == [DOLLAR]
    assert menu_rows(last_menu(telegram)) == [
        [BTN_TODAY],
        [BTN_MAIL],
        [BTN_SHOP],
        ["📝 Заметки"],
        [DOLLAR],
    ]

    llm.call(("customize_menu", {"remove_phrases": ["курс доллара", "нет такой"]})).say("Убрал.")
    await tg.text("убери кнопку курс доллара")
    result = llm.tool_results()[-1]
    assert result["removed_own_buttons"] == [DOLLAR]
    assert result["own_buttons_not_found"] == ["нет такой"]

    # Ошибки возвращаются модели словами — она объяснит их человеку.
    for arguments, reason in (
        ({}, "не указано, что изменить в меню"),
        ({"buttons": ["mail"]}, "вместе с buttons нужно передать action"),
        ({"add_phrases": ["я" * 50]}, "длиннее 40 знаков"),
    ):
        llm.call(("customize_menu", arguments)).say("Не вышло.")
        await tg.text("поменяй меню")
        assert reason in llm.tool_results()[-1]["error"]

    llm.call(("customize_menu", {"reset": True})).say("Вернул как было.")
    await tg.text("верни меню как было")
    assert (await stored_layout(deps)).is_default
    assert len(menu_rows(last_menu(telegram))) == 5


async def test_menu_screen_opens_by_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("get_screen", {"screen": "menu"})).say("Вот кнопки.")
    await tg.text("какие кнопки можно добавить?")
    assert telegram.last_text.startswith("⌨️ <b>Кнопки меню</b>")


# --- меню и заморозка ---


async def test_button_of_a_frozen_feature_waits_for_it(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, ["habits"])
        await session.commit()

    await tg.text("/menu")
    screen = telegram.of("SendMessage")[-1]
    assert "❄️ Привычки" in inline(screen)
    assert "Не показаны, пока их функции заморожены: Привычки" in screen.text
    await tg.text("/start")
    assert BTN_HABITS not in flat(telegram.of("SendMessage")[-1])

    # Кнопка осталась выбранной: функцию вернули — она снова в меню на своём месте.
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.unfreeze(stored, ["habits"])
        await session.commit()
    await tg.text("/start")
    assert BTN_HABITS in flat(telegram.of("SendMessage")[-1])
