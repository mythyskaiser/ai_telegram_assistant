"""Поиск мест через 2ГИС: клиент, инструмент, список с кнопками, геопозиция."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest
from sqlalchemy import select

from app import features
from app.bot import places as places_view
from app.bot.handlers import places as places_handlers
from app.db.models import PendingAction, PlaceSearch, User
from app.deps import Deps
from app.dgis import DgisClient, DgisError, Place, meters_between, opening, parse_place
from app.llm.routing import why_strong
from app.llm.tools import registry
from app.llm.tools.places import CARD_NOTE, NOT_CONFIGURED, FindPlacesArgs
from app.llm.tools.registry import ToolContext
from app.services import places
from app.services.users import now_for
from app.timeutils import get_tz, utcnow
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_dgis import ALL_DAY, FakeDgis

TOKYO = get_tz("Asia/Tokyo")
# Центр Токио (как в настройках пользователя) и точка, где человек стоит.
CENTER = (35.6895, 139.69171)
HERE = (35.7000, 139.7000)
MONDAY_NOON = dt.datetime(2026, 12, 7, 12, 0, tzinfo=TOKYO)
DAYTIME = [{"from": "10:00", "to": "23:00"}]


def labels(method: Any) -> list[str]:
    markup = getattr(method, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) or getattr(markup, "keyboard", None) or []
    return [button.text for row in rows for button in row]


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def rows(deps: Deps, model: Any) -> list[Any]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(model))).all())


async def change_user(deps: Deps, **fields: Any) -> None:
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        for name, value in fields.items():
            setattr(stored, name, value)
        await session.commit()


@pytest.fixture
async def in_tokyo(deps: Deps, user: User) -> None:
    """У человека задан город — поиск «в городе» идёт вокруг его центра."""
    await change_user(deps, city="Токио", latitude=CENTER[0], longitude=CENTER[1])


@pytest.fixture
def sushi(dgis: FakeDgis) -> dict[str, str]:
    """Три суши-бара на разном расстоянии от человека и кофейня."""
    return {
        "far": dgis.add("Суши Мастер", 35.6600, 139.7000, address="ул. Гиндза, 5", rating=4.84,
                        reviews=312, rubric="Суши-бары", is_24x7=True),
        "near": dgis.add("Суши у дома", 35.7010, 139.7005, address="пр. Мира, 2", rating=4.2,
                         reviews=40, rubric="Суши-бары", hours=ALL_DAY),
        "mid": dgis.add("Токио Суши <бар>", 35.7100, 139.7000, address="ул. Сакуры, 9",
                        rating=None, rubric="Суши-бары"),
        "coffee": dgis.add("Кофейня Зерно", 35.7001, 139.7001, rubric="Кофейни"),
    }  # fmt: skip


# --- разбор ответа и часы работы ---


def test_opening_hours_are_read_like_a_person_would() -> None:
    week = {day: {"working_hours": DAYTIME} for day in ("Mon", "Tue", "Wed", "Thu", "Fri")}
    assert opening(week, MONDAY_NOON) == (True, "открыто до 23:00")
    assert opening(week, MONDAY_NOON.replace(hour=9)) == (False, "закрыто, откроется в 10:00")
    assert opening(week, MONDAY_NOON.replace(hour=23, minute=30)) == (False, "сейчас закрыто")
    # В выходной часов нет вовсе — место закрыто, а не «неизвестно».
    assert opening(week, MONDAY_NOON + dt.timedelta(days=5)) == (False, "сейчас закрыто")
    assert opening({"is_24x7": True}, MONDAY_NOON) == (True, "круглосуточно")
    assert opening({"Mon": {"working_hours": ALL_DAY}}, MONDAY_NOON) == (True, "круглосуточно")
    # Ночное заведение: смена, начатая в воскресенье, идёт и в понедельник после полуночи.
    night = {day: {"working_hours": [{"from": "22:00", "to": "02:00"}]} for day in ("Sun", "Mon")}
    assert opening(night, MONDAY_NOON.replace(hour=1)) == (True, "открыто до 02:00")
    assert opening(night, MONDAY_NOON.replace(hour=3)) == (False, "закрыто, откроется в 22:00")
    assert opening(night, MONDAY_NOON.replace(hour=23)) == (True, "открыто до 02:00")
    # Часы не указаны или пришли пустыми — бот ничего не утверждает.
    empty = {"Mon": {"working_hours": [{"from": None, "to": None}]}}
    for unknown in (None, {}, "мусор", empty):
        assert opening(unknown, MONDAY_NOON) == (None, "")


def test_place_is_read_from_the_documented_answer() -> None:
    item = {
        "id": "70000001029535674_f91d4H3777058262347790J0e8g28", "name": "Солнышко, кафе",
        "address_name": "Димитрова проспект, 7", "address_comment": "офис 413",
        "point": {"lat": 35.70, "lon": 139.70}, "timezone_offset": 420,
        "reviews": {"general_rating": 4.73, "general_review_count": 32},
        "rubrics": [{"name": "Кафе"}, {"name": "Бары"}], "context": {"distance": 3483},
        "schedule": {"Mon": {"working_hours": [{"from": "09:00", "to": "11:00"}]}},
    }  # fmt: skip
    place = parse_place(item, origin=HERE, now=MONDAY_NOON)
    assert place == Place(
        id="70000001029535674", name="Солнышко, кафе", address="Димитрова проспект, 7, офис 413",
        lat=35.70, lon=139.70, rating=4.7, reviews=32, rubric="Кафе", distance=3483,
        # В Токио полдень, а у места (UTC+7) только десять утра — оно ещё открыто.
        is_open=True, hours="открыто до 11:00",
    )  # fmt: skip
    assert place.url == "https://2gis.ru/firm/70000001029535674"
    assert Place.from_dict(place.to_dict()) == place
    # Без расстояния от сервиса оно считается по координатам; без пояса — по часам человека.
    del item["context"], item["timezone_offset"]
    bare = parse_place(item, origin=HERE, now=MONDAY_NOON)
    assert bare is not None and bare.distance == 0 and bare.hours == "сейчас закрыто"
    # Неполные объекты не роняют разбор: без названия — пропускаются, остальное необязательно.
    assert parse_place({"id": "5"}, origin=None, now=MONDAY_NOON) is None
    lone = parse_place({"id": 5, "name": "Ларёк"}, origin=HERE, now=MONDAY_NOON)
    assert lone == Place(id="5", name="Ларёк")
    assert 1100 < meters_between(*HERE, 35.7100, 139.7000) < 1125  # 0,01° широты ≈ 1,1 км
    assert [places_view.distance_text(m) for m in (4, 347, 1240, 14_300)] == [
        "10 м", "350 м", "1,2 км", "14 км",
    ]  # fmt: skip


async def test_client_asks_only_what_the_key_allows(
    deps: Deps, dgis: FakeDgis, sushi: dict[str, str]
) -> None:
    client = deps.places
    assert client is not None and client.configured
    found = await client.search("суши", lat=HERE[0], lon=HERE[1], radius=3000, now=MONDAY_NOON,
                                sort="distance", open_now=True)  # fmt: skip
    assert [p.id for p in found] == [sushi["near"]]  # дальние — за радиусом, у третьего нет часов
    asked = dgis.requests[-1]
    assert asked["key"] == dgis.key and asked["type"] == "branch" and asked["locale"] == "ru_RU"
    # Сначала долгота, потом широта — так их ждёт 2ГИС.
    assert asked["point"] == asked["location"] == "139.700000,35.700000"
    assert (asked["radius"], asked["sort"], asked["work_time"]) == ("3000", "distance", "now")
    # Платные поля (контакты) бот не запрашивает.
    assert "contact" not in asked["fields"] and "items.reviews" in asked["fields"]
    wide = await client.search("суши", lat=HERE[0], lon=HERE[1], radius=10**7, now=MONDAY_NOON,
                               sort="как-нибудь")  # fmt: skip
    assert len(wide) == 3 and dgis.requests[-1]["radius"] == "50000"
    assert dgis.requests[-1]["sort"] == "relevance" and "work_time" not in dgis.requests[-1]
    # «Ничего не найдено» — не ошибка.
    assert await client.search("пицца", lat=0, lon=0, radius=100, now=MONDAY_NOON) == []
    for code, said in ((403, "ключ бота или лимит"), (429, "подождать"), (500, "не отвечает"),
                       (400, "не принял запрос: Bad radius")):  # fmt: skip
        dgis.failures.append((code, "Bad radius"))
        with pytest.raises(DgisError, match=said):
            await client.search("суши", lat=1, lon=1, radius=10, now=MONDAY_NOON)
    dgis.down = True
    with pytest.raises(DgisError, match="не отвечает"):
        await client.search("суши", lat=1, lon=1, radius=10, now=MONDAY_NOON)
    dgis.down = False
    # Без ключа клиент к сервису не обращается; с чужим — получает отказ.
    asked_before = len(dgis.requests)
    silent = DgisClient(deps.http, " ")
    with pytest.raises(DgisError, match="не настроен"):
        await silent.search("суши", lat=1, lon=1, radius=10, now=MONDAY_NOON)
    assert not silent.configured and len(dgis.requests) == asked_before
    with pytest.raises(DgisError, match="ключ бота"):
        await DgisClient(deps.http, "чужой").search(
            "суши", lat=1, lon=1, radius=10, now=MONDAY_NOON
        )


# --- поиск по просьбе ---


async def test_city_search_comes_as_a_list_with_buttons(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, dgis: FakeDgis,
    sushi: dict[str, str], in_tokyo: None,
) -> None:  # fmt: skip
    deps.agent._quick_replies = True
    llm.call(("find_places", {"query": "суши", "finished": True, "reply": "Нашёл — список ниже."}))
    await tg.text("где можно поесть суши?")
    assert len(llm.requests) == 1  # ответ вместе с действием: второго обращения к модели нет
    said, card = telegram.of("SendMessage")[-2:]
    assert said.text == "Нашёл — список ниже."
    assert card.text == (
        "📍 <b>Суши</b> — в городе Токио\n\n"
        "1. <b>Суши Мастер</b> ⭐ 4,8 (312)\n   ул. Гиндза, 5 · круглосуточно\n"
        "2. <b>Суши у дома</b> ⭐ 4,2 (40)\n   пр. Мира, 2 · круглосуточно\n"
        "3. <b>Токио Суши &lt;бар&gt;</b>\n   ул. Сакуры, 9\n\n"
        f"{places_view.SOURCE}"
    )
    assert labels(card) == [
        "📍 1. Суши Мастер", "2ГИС ↗", "📍 2. Суши у дома", "2ГИС ↗",
        "📍 3. Токио Суши <бар>", "2ГИС ↗",
    ]  # fmt: skip
    assert buttons(card)[1].url == f"https://2gis.ru/firm/{sushi['far']}"
    asked = dgis.requests[-1]
    assert (asked["q"], asked["radius"], asked["sort"]) == ("суши", "40000", "relevance")
    assert asked["point"] == f"{CENTER[1]:.6f},{CENTER[0]:.6f}"
    (search,) = await rows(deps, PlaceSearch)
    assert (search.query, search.label, len(search.places)) == ("суши", "Токио", 3)

    # «На карте»: место приходит точкой, которую можно открыть в картах.
    await tg.click(buttons(card)[2].callback_data)
    venue = telegram.of("SendVenue")[-1]
    assert (venue.latitude, venue.longitude) == (35.7010, 139.7005)
    assert (venue.title, venue.address) == ("Суши у дома", "пр. Мира, 2")
    # Модель знает, что показано, и может отвечать на уточнения без нового поиска.
    llm.say("У «Суши Мастер» рейтинг выше.")
    await tg.text("у какого рейтинг выше?")
    shown = llm.tool_results()[-1]
    assert shown["status"] == "found" and shown["where"] == "Токио" and shown["note"] == CARD_NOTE
    first = shown["places"][0]
    assert first == {"n": 1, "name": "Суши Мастер", "rating": 4.8, "reviews": 312,
                     "address": "ул. Гиндза, 5", "distance_m": first["distance_m"],
                     "hours": "круглосуточно"}  # fmt: skip
    assert "rating" not in shown["places"][2]
    # Сортировка и «открыто сейчас» доходят до сервиса; пустой результат — без списка.
    llm.call(("find_places", {"query": "суши", "sort": "rating", "open_now": True})).say("Вот.")
    await tg.text("лучшие суши, которые сейчас открыты")
    assert (dgis.requests[-1]["sort"], dgis.requests[-1]["work_time"]) == ("rating", "now")
    sent = len(telegram.of("SendMessage"))
    llm.call(("find_places", {"query": "бассейн"})).say("Ничего не нашёл.")
    await tg.text("где бассейн?")
    assert llm.tool_results()[-1]["status"] == "nothing_found"
    assert len(telegram.of("SendMessage")) == sent + 1  # только ответ ассистента
    # Кнопка под списком, которого уже нет, сообщает об этом.
    async with deps.db.session() as session:
        assert await places.purge_old(session, utcnow() + dt.timedelta(minutes=1)) == 3
        await session.commit()
    await tg.click(buttons(card)[0].callback_data)
    assert telegram.of("AnswerCallbackQuery")[-1].text == places_handlers.OUTDATED


async def test_nearby_search_waits_for_the_location(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, dgis: FakeDgis,
    sushi: dict[str, str], in_tokyo: None,
) -> None:  # fmt: skip
    llm.call(("find_places", {"query": "суши", "where": "nearby"})).say("Пришли геопозицию.")
    await tg.text("суши рядом со мной")
    assert llm.tool_results()[-1]["status"] == "need_location" and dgis.requests == []
    ask = telegram.of("SendMessage")[-1]
    assert ask.text == places_view.ASK_LOCATION
    assert labels(ask) == ["📍 Отправить геопозицию", "🚫 Не отправлять геопозицию"]
    assert ask.reply_markup.keyboard[0][0].request_location is True

    # Геопозиция пришла — бот ищет сам, без модели, и начинает с ближайшего.
    requests = len(llm.requests)
    await tg.location(*HERE)
    remembered, card = telegram.of("SendMessage")[-2:]
    assert remembered.text == places_handlers.REMEMBERED
    assert "Сегодня" in " ".join(labels(remembered))  # вернулось обычное меню
    assert card.text.startswith(
        "📍 <b>Суши</b> — рядом с тобой\n\n"
        "1. <b>Суши у дома</b> ⭐ 4,2 (40)\n   пр. Мира, 2 · 120 м · круглосуточно\n"
        "2. <b>Токио Суши &lt;бар&gt;</b>\n   ул. Сакуры, 9 · 1,1 км\n"
    )
    assert "Суши Мастер" not in card.text  # он дальше трёх километров
    assert len(llm.requests) == requests
    asked = dgis.requests[-1]
    assert (asked["point"], asked["radius"], asked["sort"]) == (
        "139.700000,35.700000", "3000", "distance",
    )  # fmt: skip
    assert await rows(deps, PendingAction) == []
    # Показанное остаётся в разговоре.
    llm.say("Ближе всего «Суши у дома».")
    await tg.text("что ближе?")
    history = " ".join(str(m.get("content")) for m in llm.requests[-1]["messages"])
    assert "Бот показал места из 2ГИС по запросу «суши» (рядом с тобой): 1. Суши у дома" in history

    # Пока геопозиция свежая, «рядом» ищется сразу; через час бот спросит её снова.
    llm.call(("find_places", {"query": "кофе", "where": "nearby"})).say("Вот кофейня.")
    await tg.text("а кофе рядом?")
    assert llm.tool_results()[-1]["where"] == "рядом с тобой"
    assert "Кофейня Зерно" in telegram.of("SendMessage")[-1].text
    await change_user(deps, geo_at=utcnow() - dt.timedelta(hours=2))
    llm.call(("find_places", {"query": "кофе", "where": "nearby"})).say("Пришли геопозицию.")
    await tg.text("кофе рядом")
    assert llm.tool_results()[-1]["status"] == "need_location"
    # Человек не стал делиться: меню возвращается, вопрос забыт.
    await tg.text(places_view.KEEP_LOCATION)
    assert telegram.last_text.startswith("👌 Хорошо.") and await rows(deps, PendingAction) == []
    # Геопозиция без вопроса — бот запоминает её и подсказывает, что спросить.
    await tg.location(*HERE)
    assert telegram.last_text == places_handlers.NEXT_STEP
    # Рядом ничего нет — так и сказано, список не присылается.
    await change_user(deps, geo_at=None)
    llm.call(("find_places", {"query": "бассейн", "where": "nearby"})).say("Пришли геопозицию.")
    await tg.text("бассейн рядом")
    await tg.location(*HERE)
    assert telegram.last_text == "📍 Рядом по запросу «бассейн» в 2ГИС ничего не нашлось."
    # 2ГИС не ответил после геопозиции — человек узнаёт об этом.
    await change_user(deps, geo_at=None)
    llm.call(("find_places", {"query": "суши", "where": "nearby"})).say("Пришли геопозицию.")
    await tg.text("суши рядом")
    dgis.down = True
    await tg.location(*HERE)
    assert telegram.last_text == "⚠️ Не получилось найти: 2ГИС сейчас не отвечает — попробуй позже."


async def test_other_city_missing_city_and_daily_limit(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, dgis: FakeDgis, user: User
) -> None:
    async def find(**args: Any) -> dict[str, Any]:
        llm.call(("find_places", {"query": "кафе", **args})).say("Вот.")
        await tg.text("найди кафе")
        return llm.tool_results()[-1]

    # Город не задан и геопозиции нет — искать негде, модель знает, что предложить.
    assert "город пользователя не задан" in (await find())["error"]
    assert dgis.requests == []
    # Другой город находится по названию; неизвестный — ошибка.
    dgis.add("Кафе Пушкин", 55.7600, 37.6200, address="Тверской бульвар, 26а")
    moscow = await find(city="Москва", where="nearby")
    assert moscow["where"] == "Москва" and moscow["places"][0]["name"] == "Кафе Пушкин"
    assert dgis.requests[-1]["point"] == "37.617810,55.752040"
    assert "📍 <b>Кафе</b> — в городе Москва" in telegram.of("SendMessage")[-1].text
    assert "не знаю города «Нарния»" in (await find(city="Нарния"))["error"]
    # 2ГИС отказал (кончился срок ключа, лимит, сбой) — модель знает, что искать в интернете.
    for code in (403, 500):
        dgis.failures.append((code, "expired"))
        said = (await find(city="Москва"))["error"]
        assert "2ГИС" in said and "search_web с тем же вопросом" in said
    # В списке — не больше пяти мест, даже если 2ГИС нашёл больше.
    for number in range(7):
        dgis.add(f"Кафе №{number}", 55.7510 + number / 1000, 37.6180)
    many = await find(city="Москва")
    assert len(many["places"]) == places.SHOWN == 5
    assert telegram.of("SendMessage")[-1].text.count("<b>") == 1 + places.SHOWN
    # Суточный лимит бережёт ключ: считаются и удачные, и пустые поиски.
    deps.agent._limits = deps.agent._limits.__class__(places_daily_limit=3)
    assert (await find(city="Москва", query="бассейн"))["status"] == "nothing_found"
    assert "на сегодня поиск мест закончился: доступно 3" in (await find(city="Москва"))["error"]
    assert len(dgis.requests) == 5
    async with deps.db.session() as session:
        assert await places.used_last_day(session, USER_ID) == 3
        assert await places.get(session, USER_ID + 1, (await rows(deps, PlaceSearch))[0].id) is None


async def test_place_search_exists_only_with_the_key_and_the_feature(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, dgis: FakeDgis, user: User
) -> None:
    def offered() -> set[str]:
        return {tool["function"]["name"] for tool in llm.requests[-1]["tools"]}

    llm.say("Привет.")
    await tg.text("привет")
    assert "find_places" in offered()
    # Функцию заморозили — инструмента нет.
    await change_user(deps, frozen_features={"places": None})
    llm.say("Привет.")
    await tg.text("привет")
    assert "find_places" not in offered() and "search_web" in offered()
    await change_user(deps, frozen_features=None)
    # На боте без ключа 2ГИС инструмента нет вовсе: вопросы о местах идут в поиск в интернете.
    deps.agent._places = DgisClient(deps.http, "")
    llm.say("Привет.")
    await tg.text("привет")
    assert "find_places" not in offered() and "search_web" in offered()
    deps.agent._places = None
    llm.say("Привет.")
    await tg.text("привет")
    assert "find_places" not in offered()

    # «Рядом или в городе» модель обязана выбрать сама; если всё же пропустит — ищем по городу.
    schema = next(t for t in llm.requests[0]["tools"] if t["function"]["name"] == "find_places")
    assert schema["function"]["parameters"]["required"] == ["query", "where"]
    assert "default" not in schema["function"]["parameters"]["properties"]["where"]
    assert FindPlacesArgs(query="кафе").where == "city"

    feature = features.BY_KEY["places"]
    assert feature.tools == ("find_places",) and not feature.opt_in
    # Поиск мест — чтение: вместе с одним действием он не делает просьбу «сложной».
    assert why_strong(["find_places", "add_todo"]) is None
    # Инструмент и сам отказывает без ключа — на случай, если его вызовут в обход набора.
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        ctx = ToolContext(session=session, user=stored_user, google=deps.google,
                          weather=deps.weather, places=DgisClient(deps.http, ""))  # fmt: skip
        refused = json.loads(await registry.execute("find_places", '{"query": "кафе"}', ctx))
    assert refused == {"error": NOT_CONFIGURED} and dgis.requests == []
    stored = (await rows(deps, User))[0]
    assert places.fresh_location(stored) is None
    places.set_location(stored, *HERE)
    assert places.fresh_location(stored) == HERE
    assert places.fresh_location(stored, now_for(stored) + dt.timedelta(minutes=61)) is None
