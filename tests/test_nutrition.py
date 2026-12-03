"""Дневник калорий и веса: включение по просьбе, запись, правки, норма и итоги."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from aiogram.types import ForceReply
from sqlalchemy import select

from app import features
from app.bot import food
from app.bot.handlers.food import OUTDATED
from app.bot.keyboards import FoodCb
from app.db.models import FoodEntry, PendingAction, User, WeightEntry
from app.deps import Deps
from app.llm.agent import NO_CAPTION, NO_CAPTION_FOOD
from app.scheduler import jobs
from app.services import nutrition
from app.services.nutrition import NewFood, NutritionError
from app.services.users import now_for
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory

BUCKWHEAT = {"title": "Гречка с курицей", "kcal": 520, "grams": 350}
COFFEE = {"title": "Капучино", "kcal": 120}
PIZZA = {"title": "Пицца «Маргарита»", "kcal": 1700, "grams": 800}


def buttons(method: Any) -> list[Any]:
    markup = getattr(method, "reply_markup", None)
    return [b for row in markup.inline_keyboard for b in row] if markup else []


def answer(telegram: FakeTelegram, text: str) -> Any:
    return next(m for m in reversed(telegram.of("SendMessage")) if m.text == text)


def tool_names(llm: FakeLLM, request_index: int = -1) -> set[str]:
    return {t["function"]["name"] for t in llm.requests[request_index]["tools"]}


async def enable(deps: Deps, goal: int | None = None) -> None:
    """Включает дневник калорий — как будто человек об этом попросил."""
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        features.unfreeze(user, ["calories"])
        user.calorie_goal = goal
        await session.commit()


async def diary(deps: Deps) -> list[FoodEntry]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(FoodEntry).order_by(FoodEntry.id))).all())


async def stored_user(deps: Deps) -> User:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return user


# --- расчёты ---


def test_goal_suggestion_follows_the_formula_and_has_a_floor() -> None:
    # Мужчина, 80 кг, 180 см, 30 лет, спорт 3–5 раз в неделю: (800 + 1125 − 150 + 5) × 1,55.
    man = nutrition.suggest_goal(
        sex="male", weight_kg=80, height_cm=180, age=30, activity="moderate"
    )
    assert (man.maintenance, man.for_slow_loss, man.for_slow_gain) == (2750, 2350, 3150)
    # Небольшой расход: вариант «для снижения» не опускается ниже безопасного минимума.
    woman = nutrition.suggest_goal(
        sex="female", weight_kg=55, height_cm=160, age=40, activity="low"
    )
    assert (woman.maintenance, woman.for_slow_loss, woman.for_slow_gain) == (1450, 1200, 1650)
    # Совсем небольшой расход: и «поддерживать», и «снижать» упираются в минимум 1200.
    small = nutrition.suggest_goal(
        sex="female", weight_kg=45, height_cm=150, age=60, activity="low"
    )
    assert (small.maintenance, small.for_slow_loss, small.for_slow_gain) == (1200, 1200, 1300)
    for wrong in (
        {"sex": "male", "weight_kg": 80, "height_cm": 18, "age": 30, "activity": "low"},
        {"sex": "male", "weight_kg": 80, "height_cm": 180, "age": 9, "activity": "low"},
        {"sex": "male", "weight_kg": 800, "height_cm": 180, "age": 30, "activity": "low"},
        {"sex": "other", "weight_kg": 80, "height_cm": 180, "age": 30, "activity": "low"},
    ):
        with pytest.raises(NutritionError):
            nutrition.suggest_goal(**wrong)  # type: ignore[arg-type]


def test_correction_rescales_calories_by_the_new_portion() -> None:
    entry = FoodEntry(user_id=1, day=dt.date(2026, 11, 30), title="Гречка", kcal=520, grams=350)
    nutrition.correct(entry, grams=200)  # «там было 200 г»
    assert (entry.kcal, entry.grams) == (297, 200)
    nutrition.correct(entry, kcal=450, title="  Гречка  с курицей ")
    assert (entry.title, entry.kcal, entry.grams) == ("Гречка с курицей", 450, 200)
    # У записи без веса порции пересчитывать не из чего.
    coffee = FoodEntry(user_id=1, day=dt.date(2026, 11, 30), title="Капучино", kcal=120)
    with pytest.raises(NutritionError, match="не был указан вес порции"):
        nutrition.correct(coffee, grams=300)
    nutrition.correct(coffee, grams=300, kcal=150)
    assert (coffee.kcal, coffee.grams) == (150, 300)


async def test_balance_counts_only_days_with_records(deps: Deps, user: User) -> None:
    monday = dt.date(2026, 11, 23)
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.calorie_goal = 2000
        for offset, kcal in ((0, 1800), (1, 2300), (3, 1500)):
            day = monday + dt.timedelta(days=offset)
            await nutrition.add_food(session, USER_ID, day, [NewFood("Еда", kcal)])
        await nutrition.add_food(session, USER_ID, monday, [NewFood("Перекус", 200)])
        # Взвешивания: до недели, в начале и в конце.
        for day, kg in (
            (monday - dt.timedelta(days=2), 80.0),
            (monday, 79.6),
            (monday + dt.timedelta(days=5), 78.9),
        ):
            await nutrition.set_weight(session, USER_ID, day, kg)
        stats = await nutrition.period_stats(session, stored, monday, monday + dt.timedelta(days=6))
        empty = await nutrition.period_stats(
            session, stored, monday - dt.timedelta(days=30), monday - dt.timedelta(days=20)
        )
    assert stats.per_day == {
        monday: 2000,
        monday + dt.timedelta(days=1): 2300,
        monday + dt.timedelta(days=3): 1500,
    }
    assert (stats.days_recorded, stats.days_total, stats.total, stats.average) == (3, 7, 5800, 1933)
    # 5 800 съедено против 3 × 2 000: четыре дня без записей в дефицит не превращаются.
    assert stats.balance == -200
    # Началом служит последнее взвешивание до недели.
    assert (stats.weight_start, stats.weight_end, stats.weight_change) == (80.0, 78.9, -1.1)
    assert food.period_line(stats) == (
        "в среднем 1 933 ккал в день (записи за 3 из 7 дней), к норме −200 ккал по расчёту"
    )
    assert food.weight_line(stats) == "⚖️ Вес: 78,9 кг (−1,1 за период)"
    assert empty.average is None and empty.balance is None and food.period_line(empty) is None


# --- включение ---


async def test_diary_is_off_until_the_person_asks_for_it(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.text("/food")
    off = telegram.of("SendMessage")[-1]
    assert off.text == "🍽 Функция «Калории и вес» пока выключена. Включить?"
    llm.say("Примерно 520 ккал. Могу вести дневник калорий — включить?")
    await tg.text("сколько калорий в гречке с курицей?")
    assert "log_food" not in tool_names(llm)
    assert (
        "«Калории и вес» (calories)"
        in llm.context().split("Выключены, пока пользователь не попросит:")[1].split("\n")[0]
    )

    # Человек согласился: дневник включается и запись делается в том же ходе.
    llm.call(("update_settings", {"unfreeze": ["calories"]}))
    llm.call(("log_food", {"items": [BUCKWHEAT]})).say(
        "Включил дневник и записал: примерно 520 ккал."
    )
    await tg.text("да, включи и запиши")
    assert "log_food" not in tool_names(llm, -3) and "log_food" in tool_names(llm, -2)
    assert llm.tool_results(-2)[-1]["unfrozen"] == ["Калории и вес"]
    assert [(e.title, e.kcal, e.grams) for e in await diary(deps)] == [
        ("Гречка с курицей", 520, 350)
    ]

    llm.say("Сегодня 520 ккал.")
    await tg.text("сколько я съел?")
    assert "Дневник калорий включён. Норма: не задана." in llm.context()
    assert "«Калории и вес» (calories)" not in llm.context()

    # Кнопкой под сообщением «функция выключена» — то же самое.
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.enabled_features = []
        await session.commit()
    await tg.click(buttons(off)[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text == "✅ «Калории и вес» включено."
    assert features.is_on(await stored_user(deps), "calories")


# --- запись ---


async def test_food_is_logged_and_shown_with_the_daily_total(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps)
    llm.call(("log_food", {"items": [BUCKWHEAT, COFFEE]})).say("Записал: примерно 640 ккал.")
    await tg.text("съел гречку с курицей и выпил капучино")
    (result,) = llm.tool_results()
    assert [e["kcal"] for e in result["logged"]] == [520, 120]
    today = now_for(user).date()
    assert result["day"] == {"date": today.isoformat(), "eaten_kcal": 640, "goal_kcal": None}
    assert "Норма калорий не задана" in result["note"]
    reply = answer(telegram, "Записал: примерно 640 ккал.")
    assert [b.text for b in buttons(reply)] == ["🗑 Убрать", "✏️ Исправить", "🍽 За сегодня"]

    await enable(deps, goal=2200)
    llm.call(("log_food", {"items": [{"title": "Борщ <со сметаной>", "kcal": 300}]})).say(
        "Записал."
    )
    await tg.text("ещё борщ со сметаной")
    result = llm.tool_results()[-1]
    assert result["day"]["goal_kcal"] == 2200 and result["day"]["left_kcal"] == 1260
    assert "note" not in result

    await tg.text("/food")
    screen = telegram.of("SendMessage")[-1]
    assert screen.text.startswith("🍽 <b>Калории — ")
    assert "• Гречка с курицей, 350 г — 520 ккал\n• Капучино — 120 ккал" in screen.text
    assert "• Борщ &lt;со сметаной&gt; — 300 ккал" in screen.text
    assert "<b>Итого:</b> 940 из 2 200 ккал · осталось 1 260" in screen.text
    assert "За 7 дней: в среднем 940 ккал в день (записи за 1 из 7 дней)" in screen.text
    assert [b.text for b in buttons(screen)][1] == "🗑 Капучино — 120 ккал"

    # Нажатие на запись убирает её.
    coffee = (await diary(deps))[1]
    await tg.click(FoodCb(action="drop", value=coffee.id).pack())
    edited = telegram.of("EditMessageText")[-1]
    assert "Капучино" not in edited.text and "820 из 2 200 ккал" in edited.text
    await tg.click(FoodCb(action="drop", value=coffee.id).pack())
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Этой записи уже нет"

    # Больше нормы — так и сказано, без оценок.
    assert food.total_line(2500, 2200) == "2 500 из 2 200 ккал · сверх нормы 300"


async def test_food_photo_goes_to_the_model_and_is_logged(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps, goal=2000)
    telegram.files["plate"] = b"jpeg-bytes"
    llm.call(("log_food", {"items": [BUCKWHEAT]})).say(
        "Похоже на гречку с курицей, примерно 520 ккал."
    )
    await tg.photo("plate")
    content = llm.said(0)["content"]
    assert content[1]["type"] == "image_url"
    # Фото без подписи при включённом дневнике — просьба записать еду, а не «что это?».
    assert content[0] == {"type": "text", "text": NO_CAPTION_FOOD}
    assert "log_food" in NO_CAPTION_FOOD and "log_food" not in NO_CAPTION
    assert [e.kcal for e in await diary(deps)] == [520]

    # Вчерашняя еда записывается на вчера, завтрашняя — нет.
    yesterday = now_for(user).date() - dt.timedelta(days=1)
    tomorrow = now_for(user).date() + dt.timedelta(days=1)
    llm.call(
        ("log_food", {"items": [COFFEE], "date": yesterday.isoformat()}),
        ("log_food", {"items": [COFFEE], "date": tomorrow.isoformat()}),
    ).say("Вчерашнее записал.")
    await tg.text("вчера пил капучино")
    first, second = llm.tool_results()[-2:]
    assert first["day"] == {
        "date": yesterday.isoformat(), "eaten_kcal": 120, "goal_kcal": 2000, "left_kcal": 1880,
    }  # fmt: skip
    assert second == {"error": "нельзя записать еду на будущий день"}


async def test_whole_dish_asks_which_part_to_log(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps, goal=2200)
    llm.call(("log_food", {"items": [PIZZA], "whole_dish": True})).say(
        "Это целая пицца, примерно 1 700 ккал. Сколько ты съел?"
    )
    await tg.text("вот моя пицца")
    assert await diary(deps) == []  # до ответа ничего не записано
    (result,) = llm.tool_results()
    assert result["status"] == "awaiting_portion" and result["whole_dish_kcal"] == 1700
    question = telegram.of("SendMessage")[-1]
    assert question.text == (
        "🍽 Похоже, это блюдо целиком: Пицца «Маргарита» — примерно 1700 ккал. Какую часть записать?"
    )
    assert [b.text for b in buttons(question)] == ["Четверть", "Половину", "Всё"]
    # Под самим ответом кнопок следующего шага нет: записывать пока нечего.
    assert buttons(answer(telegram, "Это целая пицца, примерно 1 700 ккал. Сколько ты съел?")) == []

    half = buttons(question)[1].callback_data
    await tg.click(half)
    (entry,) = await diary(deps)
    assert (entry.title, entry.kcal, entry.grams) == ("Пицца «Маргарита» (половина)", 850, 400)
    assert telegram.of("EditMessageText")[-1].text == (
        "🍽 Записал половину:\n• Пицца «Маргарита» (половина), 400 г — 850 ккал\n"
        "За день: 850 из 2 200 ккал · осталось 1 350"
    )
    # Вторая кнопка того же вопроса уже ничего не запишет.
    await tg.click(buttons(question)[2].callback_data)
    late = telegram.of("AnswerCallbackQuery")[-1]
    assert late.text == OUTDATED and late.show_alert and len(await diary(deps)) == 1

    llm.say("Ты записал половину пиццы.")
    await tg.text("что я записал?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("какую часть блюда записать: половину" in note for note in notes)


async def test_part_named_by_words_closes_the_question(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps)
    llm.call(("log_food", {"items": [PIZZA], "whole_dish": True})).say("Сколько ты съел?")
    await tg.text("вот пицца")
    question = telegram.of("SendMessage")[-1]
    # Ответ словами — модель записывает названную часть обычным вызовом.
    llm.call(("log_food", {"items": [{"title": "Пицца, два куска", "kcal": 420}]})).say("Записал.")
    await tg.text("я съел два куска")
    assert [e.kcal for e in await diary(deps)] == [420]
    # Кнопка под прежним вопросом после этого не срабатывает: двойной записи не будет.
    await tg.click(buttons(question)[2].callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].text == OUTDATED
    assert [e.kcal for e in await diary(deps)] == [420]


# --- правки ---


async def test_logged_food_is_removed_or_fixed_from_the_answer(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps, goal=2000)
    llm.call(("log_food", {"items": [BUCKWHEAT]})).say("Записал гречку.")
    await tg.text("съел гречку с курицей")
    undo, fix, _screen = buttons(answer(telegram, "Записал гречку."))

    # «Исправить» ждёт фразу — правку вносит ассистент, зная, о какой записи речь.
    await tg.click(fix.callback_data)
    prompt = telegram.of("SendMessage")[-1]
    assert prompt.text == (
        "✏️ Напиши, что исправить в записи «Гречка с курицей»: например, «там было 200 г» или "
        "«это 450 ккал»."
    )
    assert isinstance(prompt.reply_markup, ForceReply)
    entry = (await diary(deps))[0]
    llm.call(("edit_food_entry", {"entry_id": entry.id, "grams": 200})).say("Исправил: 297 ккал.")
    await tg.text("там было 200 г", reply_to=1, reply_to_text=prompt.text)
    notes = [m.get("content") or "" for m in llm.requests[-2]["messages"]]
    assert any(f"(id {entry.id})" in note and "«Исправить»" in note for note in notes)
    result = llm.tool_results()[-1]
    assert result["entry"] == {
        "id": entry.id,
        "title": "Гречка с курицей",
        "kcal": 297,
        "grams": 200,
    }
    assert result["day"]["eaten_kcal"] == 297 and result["day"]["left_kcal"] == 1703

    # Ошибки правки модель получает словами.
    for arguments, reason in (
        ({"entry_id": 9999, "kcal": 100}, "такой записи в дневнике нет"),
        ({"entry_id": entry.id}, "не указано, что исправить"),
    ):
        llm.call(("edit_food_entry", arguments)).say("Не получилось.")
        await tg.text("исправь")
        assert reason in llm.tool_results()[-1]["error"]

    # «Убрать» работает сразу.
    await tg.click(undo.callback_data)
    assert await diary(deps) == []
    assert telegram.last_text == (
        "🗑 Убрал из дневника: Гречка с курицей.\nЗа день: 0 из 2 000 ккал · осталось 2 000"
    )
    await tg.click(undo.callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].show_alert
    async with deps.db.session() as session:
        assert (await session.scalars(select(PendingAction))).all() == []

    llm.call(("log_food", {"items": [COFFEE]})).say("Записал капучино.")
    await tg.text("капучино")
    coffee = (await diary(deps))[0]
    llm.call(("edit_food_entry", {"entry_id": coffee.id, "delete": True})).say("Убрал капучино.")
    await tg.text("убери капучино")
    assert llm.tool_results()[-1]["status"] == "deleted" and await diary(deps) == []
    # После правки под ответом — кнопка дневника, а не «Убрать».
    assert [b.text for b in buttons(answer(telegram, "Убрал капучино."))] == ["🍽 Дневник"]


# --- вес и норма ---


async def test_weight_is_logged_with_the_change(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps)
    today = now_for(user).date()
    async with deps.db.session() as session:
        await nutrition.set_weight(session, USER_ID, today - dt.timedelta(days=13), 79.5)
        await nutrition.set_weight(session, USER_ID, today - dt.timedelta(days=3), 78.9)
        await session.commit()

    llm.call(("log_weight", {"kg": 78.44})).say("Записал 78,4 кг.")
    await tg.text("я вешу 78,4")
    assert llm.tool_results()[-1] == {
        "weight_kg": 78.4,
        "date": today.isoformat(),
        "previous": {"weight_kg": 78.9, "date": (today - dt.timedelta(days=3)).isoformat()},
        "change_kg": -0.5,
        "change_in_two_weeks_kg": -1.1,
    }
    # Второе взвешивание за день заменяет первое, а не добавляется.
    llm.call(("log_weight", {"kg": 78.0})).say("Поправил.")
    await tg.text("точнее, 78 ровно")
    async with deps.db.session() as session:
        rows = (await session.scalars(select(WeightEntry).order_by(WeightEntry.day))).all()
    assert [row.kg for row in rows] == [79.5, 78.9, 78.0]

    llm.call(("log_weight", {"kg": 78.0, "date": (today + dt.timedelta(days=1)).isoformat()}))
    llm.say("На завтра записать нельзя.")
    await tg.text("завтра буду весить 78")
    assert llm.tool_results()[-1] == {"error": "нельзя записать вес на будущий день"}
    # Записанный вес лежит в контексте: для подбора нормы модель его не переспрашивает.
    assert "Дневник калорий включён. Норма: не задана. Последний записанный вес: 78 кг." in (
        llm.context()
    )

    await tg.text("/food")
    assert "⚖️ Вес: 78,0 кг (−1,5 за период)" in telegram.last_text


async def test_goal_is_set_by_the_person_or_suggested_by_the_bot(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await enable(deps)
    # Данных не хватает — модель узнаёт, чего именно, и спрашивает.
    llm.call(("set_calorie_goal", {"sex": "male", "age": 30})).say("Какой у тебя рост и вес?")
    await tg.text("подбери мне норму, мне 30, я мужчина")
    assert llm.tool_results()[-1] == {
        "error": "для подбора нормы не хватает: рост, вес, подвижность"
    }
    # Уже названное помнится: повторять его не нужно.
    llm.call(("set_calorie_goal", {"height_cm": 180, "weight_kg": 80, "activity": "moderate"})).say(
        "Для поддержания веса примерно 2 750 ккал."
    )
    await tg.text("180 см, 80 кг, спорт три раза в неделю")
    result = llm.tool_results()[-1]
    assert result["status"] == "suggested"
    assert result["based_on"] == {
        "sex": "male", "age": 30, "height_cm": 180, "weight_kg": 80.0, "activity": "moderate",
    }  # fmt: skip
    assert (
        result["to_keep_weight_kcal"], result["to_lose_slowly_kcal"], result["to_gain_slowly_kcal"]
    ) == (2750, 2350, 3150)  # fmt: skip
    stored = await stored_user(deps)
    assert stored.calorie_goal is None  # подсказка ничего не меняет
    assert stored.body_profile == {
        "sex": "male",
        "birth_year": now_for(user).year - 30,
        "height_cm": 180,
        "activity": "moderate",
    }
    async with deps.db.session() as session:
        assert [w.kg for w in (await session.scalars(select(WeightEntry))).all()] == [80.0]

    llm.call(("set_calorie_goal", {"kcal": 2350})).say("Поставил норму 2 350 ккал.")
    await tg.text("ставь 2350")
    assert llm.tool_results()[-1] == {"status": "set", "goal_kcal": 2350}
    assert (await stored_user(deps)).calorie_goal == 2350
    llm.say("Норма 2 350.")
    await tg.text("какая у меня норма?")
    assert "Дневник калорий включён. Норма: 2350 ккал в день." in llm.context()

    # Очень низкую норму человек поставить может — бот один раз спокойно заметит.
    llm.call(("set_calorie_goal", {"kcal": 1000})).say("Поставил 1 000.")
    await tg.text("моя норма 1000")
    assert "меньше 1500 ккал" in llm.tool_results()[-1]["note"]
    llm.call(("set_calorie_goal", {"remove": True})).say("Убрал норму.")
    await tg.text("убери норму")
    assert (await stored_user(deps)).calorie_goal is None


async def test_period_log_gives_ready_numbers(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    await enable(deps, goal=2000)
    today = now_for(user).date()
    async with deps.db.session() as session:
        await nutrition.add_food(
            session, USER_ID, today, [NewFood("Обед", 700), NewFood("Ужин", 900)]
        )
        await nutrition.add_food(
            session, USER_ID, today - dt.timedelta(days=2), [NewFood("Еда", 2400)]
        )
        await nutrition.add_food(
            session, USER_ID, today - dt.timedelta(days=20), [NewFood("Еда", 3000)]
        )
        await session.commit()

    llm.call(("get_food_log", {"period": "day"}), ("get_food_log", {"period": "week"})).say(
        "Вот итоги."
    )
    await tg.text("сколько я съел сегодня и за неделю?")
    day, week = llm.tool_results()
    assert [e["title"] for e in day["entries"]] == ["Обед", "Ужин"]
    assert day["day"]["eaten_kcal"] == 1600 and day["day"]["left_kcal"] == 400
    assert week["days_with_records"] == 2 and week["days_in_period"] == 7
    assert week["average_kcal_per_recorded_day"] == 2000 and week["balance_kcal"] == 0
    assert list(week["kcal_by_day"].values()) == [2400, 1600]
    assert "по расчёту" in week["balance_note"]

    llm.call(("get_food_log", {"period": "month"})).say("За месяц.")
    await tg.text("а за месяц?")
    month = llm.tool_results()[-1]
    assert month["days_with_records"] == 3 and month["balance_kcal"] == 1000


# --- итоги дня и недели ---


async def test_calories_appear_in_evening_and_weekly_summaries(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await enable(deps, goal=2200)
    today = now_for(user).date()
    async with deps.db.session() as session:
        await nutrition.add_food(session, USER_ID, today, [NewFood("Обед", 1430)])
        await nutrition.add_food(
            session, USER_ID, today - dt.timedelta(days=1), [NewFood("Еда", 2100)]
        )
        await nutrition.set_weight(session, USER_ID, today - dt.timedelta(days=5), 79.5)
        await nutrition.set_weight(session, USER_ID, today, 78.4)
        await session.commit()

    await tg.text("/evening")
    summary = telegram.texts[-2]
    assert "🍽 Калории: 1 430 из 2 200 ккал · осталось 770" in summary
    await tg.text("/summary")
    assert (
        "🍽 <b>Калории и вес</b>\nВ среднем 1 765 ккал в день (записи за 2 из 7 дней), к норме "
        "−870 ккал по расчёту\n⚖️ Вес: 78,4 кг (−1,1 за период)"
    ) in telegram.last_text

    # Замороженный дневник из итогов пропадает и ничего не записывает.
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        features.freeze(stored, ["calories"])
        await session.commit()
    await tg.text("/evening")
    assert "Калории" not in telegram.texts[-2]
    await tg.text("/food")
    assert telegram.last_text == "❄️ Функция «Калории и вес» заморожена. Данные на месте."
    assert jobs is not None
