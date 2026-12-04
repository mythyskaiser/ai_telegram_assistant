"""Запись в салоны через YCLIENTS: клиент сервиса, инструменты, кнопки, телефон, SMS-код."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app import features
from app import yclients as yclients_api
from app.bot import booking as booking_view
from app.bot import screens
from app.bot.handlers import booking as booking_handlers
from app.db.models import Booking, PendingAction, Reminder, SavedSalon, User
from app.deps import Deps
from app.llm.routing import why_strong
from app.llm.tools.booking import NOT_CONFIGURED
from app.services import booking, friends, nutrition
from app.services.booking import BookingError
from app.timeutils import UTC, get_tz, utcnow
from app.yclients import (
    LinkRef,
    Salon,
    Service,
    YclientsClient,
    YclientsError,
    mask_phone,
    match_salons,
    normalize_phone,
    parse_link,
    sound_alike,
)
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle
from tests.fake_yclients import FakeYclients

MOSCOW = get_tz("Europe/Moscow")
SALON = 678
FORM = 12345
LINK = f"https://n{FORM}.yclients.com/company/{SALON}/menu?o="
PHONE = "79161502239"
TITLE = "Барбершоп Топор"
PLACE = "Москва, ул. Ленина, 1"


def labels(method: Any) -> list[str]:
    markup = getattr(method, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) or getattr(markup, "keyboard", None) or []
    return [button.text for row in rows for button in row]


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def rows(deps: Deps, model: Any) -> list[Any]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(model).order_by(model.id))).all())


async def change_user(deps: Deps, **fields: Any) -> None:
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        for name, value in fields.items():
            setattr(stored, name, value)
        await session.commit()


class Shop:
    """Салон с двумя мастерами и свободным временем послезавтра (по московским часам)."""

    def __init__(self, yclients: FakeYclients) -> None:
        self.api = yclients
        yclients.add_salon(SALON, TITLE, form_id=FORM)
        self.cut = yclients.add_service(SALON, "Стрижка", 1500, 60)
        self.beard = yclients.add_service(SALON, "Стрижка бороды", 800, 30)
        self.kids = yclients.add_service(SALON, "Детская стрижка", 1000, 45)
        self.oleg = yclients.add_master(SALON, "Олег")
        self.anna = yclients.add_master(SALON, "Анна Петрова")
        self.day = dt.datetime.now(MOSCOW).date() + dt.timedelta(days=2)
        self.next_day = self.day + dt.timedelta(days=1)
        yclients.open(SALON, self.oleg, self.day, "12:00", "15:00", "16:00")
        yclients.open(SALON, self.anna, self.day, "15:00", "17:30")
        yclients.open(SALON, self.anna, self.next_day, "11:00")

    def at(self, time: str, day: dt.date | None = None) -> dt.datetime:
        hours, minutes = time.split(":")
        return dt.datetime.combine(day or self.day, dt.time(int(hours), int(minutes)), MOSCOW)

    def propose(self, time: str = "15:00", **extra: Any) -> tuple[str, dict[str, Any]]:
        args = {"salon_id": SALON, "service_id": self.cut, "date": self.day.isoformat(),
                "time": time, **extra}  # fmt: skip
        return ("propose_booking", args)


@pytest.fixture
def shop(yclients: FakeYclients) -> Shop:
    return Shop(yclients)


@pytest.fixture
async def enabled(deps: Deps, user: User) -> None:
    """Человек уже включил запись в салоны и поделился телефоном."""
    await change_user(deps, enabled_features=["booking"], phone=PHONE)


async def book(
    tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, shop: Shop, time: str = "15:00",
    **extra: Any,
) -> Any:  # fmt: skip
    """Проходит путь до созданной записи: заготовка → кнопка «Записать». Возвращает вопрос."""
    llm.call(shop.propose(time, **extra)).say("Нажми «Записать».")
    await tg.text("запиши меня на стрижку")
    question = telegram.of("SendMessage")[-1]
    await tg.click(buttons(question)[0].callback_data)
    return question


# --- клиент сервиса ---


def test_links_and_phones_are_read_carefully() -> None:
    assert parse_link(LINK) == LinkRef(form_id=FORM, company_id=SALON)
    assert parse_link("запиши сюда: n777.yclients.com") == LinkRef(form_id=777)
    assert parse_link("https://b55.yclients.ru/company/9/select-services") == LinkRef(55, 9)
    assert parse_link("https://yclients.com/company/42/") == LinkRef(company_id=42)
    # Чужие сайты и просто слова ссылкой на запись не считаются.
    for text in ("https://example.com/company/5", "запиши на стрижку", "evil-n1.yclients.com.ru",
                 "https://myform123.yclients.com", "n123.yclients.company"):  # fmt: skip
        assert parse_link(text) is None, text
    assert normalize_phone("+7 (916) 150-22-39") == PHONE
    assert normalize_phone("8 916 150 22 39") == PHONE and normalize_phone("9161502239") == PHONE
    assert normalize_phone("+81 90 1234 5678") == "819012345678"
    assert normalize_phone("12345") is None and normalize_phone("нет номера") is None
    assert mask_phone(PHONE) == "+7 916 •••-••-39"
    assert Service(1, "Стрижка", price_min=1500, price_max=1500).price == "1 500 ₽"
    assert Service(1, "Стрижка", price_min=1500, price_max=2000).price == "от 1 500 до 2 000 ₽"
    assert Service(1, "Стрижка").price == ""


async def test_client_speaks_the_documented_api(
    deps: Deps, yclients: FakeYclients, shop: Shop
) -> None:
    client = deps.salons
    assert client is not None and client.configured
    assert await client.form(FORM) == (SALON, 0)
    salon = await client.salon(SALON)
    assert (salon.title, salon.place, salon.timezone) == (TITLE, PLACE, "Europe/Moscow")
    assert not salon.phone_confirmation and salon.allow_change and salon.allow_delete
    # Карточка филиала закрыта для ключа партнёра — данные берутся из общего списка.
    yclients.card_closed = True
    assert (await client.salon(SALON)).title == TITLE
    yclients.card_closed = False

    services = await client.services(SALON)
    assert [(s.title, s.category, s.price, s.seconds) for s in services][:2] == [
        ("Стрижка", "Стрижки", "1 500 ₽", 3600), ("Стрижка бороды", "Стрижки", "800 ₽", 1800),
    ]  # fmt: skip
    masters = await client.masters(SALON, [shop.cut])
    # Номера мастеров сервис присылает строками — клиент приводит их к числам.
    assert [(m.id, m.name, m.bookable) for m in masters] == [
        (shop.oleg, "Олег", True), (shop.anna, "Анна Петрова", True),
    ]  # fmt: skip
    slots = await client.times(SALON, 0, shop.day, [shop.cut], MOSCOW)
    assert [s.time for s in slots] == ["12:00", "15:00", "16:00", "17:30"]
    assert slots[1].start == shop.at("15:00") and slots[1].raw.endswith("T15:00:00+03:00")
    assert [s.time for s in await client.times(SALON, shop.anna, shop.day, [shop.cut], MOSCOW)] == [
        "15:00", "17:30",
    ]  # fmt: skip
    assert await client.days(SALON, [shop.cut], shop.anna, MOSCOW) == [shop.day, shop.next_day]

    await client.check(SALON, [shop.cut], 0, slots[1].raw)
    for staff, raw, code in ((shop.oleg, slots[3].raw, 433), (0, "2030-01-01T10:00:00", 436)):
        with pytest.raises(YclientsError) as failed:
            await client.check(SALON, [shop.cut], staff, raw)
        assert failed.value.code == code
    record = await client.book(
        SALON, phone=PHONE, name="Иван", email="", service_ids=[shop.cut], staff_id=0,
        raw_time=slots[1].raw, comment="Без спешки",
    )  # fmt: skip
    stored = yclients.records[record.record_id]
    assert (stored["phone"], stored["fullname"], stored["master"]) == (PHONE, "Иван", shop.oleg)
    assert record.record_hash == f"hash{record.record_id}"
    # Время занято у Олега, но Анна в 15:00 ещё свободна.
    assert "15:00" in [s.time for s in await client.times(SALON, 0, shop.day, [shop.cut], MOSCOW)]
    await client.move(SALON, record.record_id, slots[3].raw)
    assert (stored["time"], stored["master"]) == ("17:30", shop.anna)
    await client.cancel(record.record_id, record.record_hash)
    assert stored["deleted"]
    with pytest.raises(YclientsError, match="нет"):
        await client.cancel(record.record_id, "чужой-хеш")
    # Настоящий сервис присылает названия с HTML-кодами, время — без ведущего нуля, а город
    # повторяет в адресе: клиент всё это выравнивает.
    yclients.add_salon(77, "Barber&#039;s Club", "Москва, ул. Мира, 3")
    odd = yclients.add_service(77, "Бритьё | head&#039;s shave")
    barber = yclients.add_master(77, "Лев")
    yclients.open(77, barber, shop.day, "09:00", "09:30")
    yclients.short_times = True
    salon = await client.salon(77)
    assert (salon.title, salon.place) == ("Barber's Club", "Москва, ул. Мира, 3")
    assert [s.title for s in await client.services(77)] == ["Бритьё | head's shave"]
    early = await client.times(77, 0, shop.day, [odd], MOSCOW)
    assert [s.time for s in early] == ["09:00", "09:30"] and early[0].start == shop.at("09:00")
    yclients.short_times = False
    # Каждый запрос подписан ключом партнёра и называет версию ответа.
    assert set(yclients.paths()) >= {f"bookform/{FORM}", f"book_services/{SALON}"}


async def test_client_explains_failures(deps: Deps, yclients: FakeYclients, shop: Shop) -> None:
    client = deps.salons
    assert client is not None
    with pytest.raises(YclientsError, match="нет") as missing:
        await client.salon(404)
    assert missing.value.status == 404
    for status, said in ((429, "подождать"), (500, "не отвечает"), (403, "не разрешает")):
        yclients.fail_next("book_services", status, "что-то внутреннее")
        with pytest.raises(YclientsError, match=said):
            await client.services(SALON)
    # Незнакомую ошибку сервиса человек видит его словами.
    yclients.fail_next("book_services", 422, "Услуги временно скрыты")
    with pytest.raises(YclientsError, match="Услуги временно скрыты"):
        await client.services(SALON)
    # Отказ бывает и с кодом ответа 200: тогда о нём говорит поле success.
    yclients.fail_next("book_services", 200, "Онлайн-запись отключена")
    with pytest.raises(YclientsError, match="Онлайн-запись отключена"):
        await client.services(SALON)
    yclients.down = True
    with pytest.raises(YclientsError, match="не отвечает"):
        await client.services(SALON)
    yclients.down = False
    # Чужой ключ сервис не принимает; без ключа клиент даже не обращается к нему.
    stranger = YclientsClient(deps.http, "wrong-token")
    with pytest.raises(YclientsError, match="ключ бота"):
        await stranger.services(SALON)
    asked = len(yclients.requests)
    silent = YclientsClient(deps.http, "  ")
    assert not silent.configured
    with pytest.raises(YclientsError, match="не настроена"):
        await silent.services(SALON)
    assert len(yclients.requests) == asked


# --- от просьбы до записи ---


async def test_first_booking_asks_for_phone_and_books_after_the_button(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, user: User,
) -> None:  # fmt: skip
    # Функция «по желанию»: пока человек о записи не просил, её инструментов у модели нет.
    assert "propose_booking" not in features.allowed_tools(user, utcnow())
    llm.call(("update_settings", {"unfreeze": ["booking"]})).call(
        ("find_salon", {"link": LINK})
    ).call(
        (
            "find_booking_slots",
            {
                "salon_id": SALON,
                "service": "стрижка",
                "date": shop.day.isoformat(),
                "time": "15:00",
            },
        )
    ).call(shop.propose()).say("Запись подготовил — поделись номером.")
    await tg.text(f"запиши меня на стрижку послезавтра в 15:00, салон: {LINK}")
    found, slots, proposed = llm.tool_results()[-3:]
    known = {"salon_id": SALON, "title": TITLE, "address": PLACE, "phone": "+7 495 000-00-00"}
    assert found == {"status": "found", "salon": known}
    assert slots["status"] == "free" and slots["master"] == "любой свободный"
    assert slots["service"] == {"service_id": shop.cut, "title": "Стрижка", "category": "Стрижки",
                                "price": "1 500 ₽", "length": "1 ч"}  # fmt: skip
    assert slots["slot"] == {"date": shop.day.isoformat(), "time": "15:00"}
    # Телефона ещё нет: запись подготовлена, а человеку показана кнопка Telegram.
    assert proposed["status"] == "need_phone" and "Стрижка (1 ч, 1 500 ₽)" in proposed["prepared"]
    ask = telegram.of("SendMessage")[-1]
    assert ask.text == booking_view.ASK_PHONE
    assert labels(ask) == ["📱 Поделиться номером", "🚫 Не делиться номером"]
    assert ask.reply_markup.keyboard[0][0].request_contact is True
    assert yclients.records == {} and await rows(deps, Booking) == []
    # Ещё до вопроса сервис подтвердил, что на это время можно записаться.
    assert f"book_check/{SALON}" in yclients.paths("POST")

    await tg.contact("+7 916 150-22-39")
    remembered, question = telegram.of("SendMessage")[-2:]
    assert remembered.text.startswith("📱 Запомнил номер +7 916 •••-••-39.")
    assert "Сегодня" in " ".join(labels(remembered))  # вернулось обычное меню
    when = f"{booking.when_text(shop.at('15:00'))}"
    assert question.text == (
        f"❓ Записать? Стрижка (1 ч, 1 500 ₽) в «{TITLE}» ({PLACE}) — {when}; мастер — любой "
        "свободный. Салону передам имя «Иван» и телефон +7 916 •••-••-39. Время — по часам "
        "салона."
    )
    assert labels(question) == ["✅ Записать", "Не надо"]
    assert yclients.records == {}  # до нажатия в салоне ничего не появилось

    await tg.click(buttons(question)[0].callback_data)
    done = telegram.of("EditMessageText")[-1].text
    assert done.startswith(
        f"✅ <b>Записал.</b>\nСтрижка (1 ч, 1 500 ₽) в «{TITLE}» ({PLACE}) — {when}"
    )
    assert "Телефон салона: +7 495 000-00-00" in done and "/bookings" in done
    (record,) = yclients.records.values()
    assert (record["phone"], record["fullname"], record["email"]) == (PHONE, "Иван", "")
    assert (record["day"], record["time"]) == (shop.day.isoformat(), "15:00")
    assert (
        record["comment"] == "Запись через Telegram-ассистента" and not record["master_requested"]
    )
    (item,) = await rows(deps, Booking)
    assert (item.company_id, item.service_title, item.staff_id) == (SALON, "Стрижка", 0)
    assert item.starts_at == shop.at("15:00").astimezone(UTC) and item.seconds == 3600
    assert (item.record_id, item.record_hash) == (
        next(iter(yclients.records)),
        f"hash{item.record_id}",
    )
    # Календарь не подключён — бот сам напомнит за два часа.
    (alarm,) = await rows(deps, Reminder)
    assert alarm.fire_at == item.starts_at - dt.timedelta(hours=2) and item.reminder_id == alarm.id
    assert "Напомню за два часа." in done
    # Повторное нажатие той же кнопки второй записи не создаёт.
    await tg.click(buttons(question)[0].callback_data)
    assert len(yclients.records) == 1 and "устарел" in telegram.of("AnswerCallbackQuery")[-1].text

    # Салон и запись теперь в контексте: дальше ни ссылка, ни поиск не нужны.
    llm.say("Ты записан на стрижку.")
    await tg.text("куда я записан?")
    context = llm.context(-1)
    assert f"Известные салоны: [salon_id {SALON}] {TITLE}, {PLACE}." in context
    assert "Телефон для записи: есть." in context
    assert f"[{item.id}] {shop.day.isoformat()} 15:00 — Стрижка, «{TITLE}»" in context
    assert any("запись в салон создана" in (m.get("content") or "")
               for m in llm.requests[-1]["messages"])  # fmt: skip


async def test_slots_help_to_choose(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, yclients: FakeYclients, shop: Shop, enabled: None
) -> None:
    async def slots(**args: Any) -> dict[str, Any]:
        llm.call(("find_booking_slots", {"salon_id": SALON, "date": shop.day.isoformat(), **args}))
        llm.say("Вот что есть.")
        await tg.text("когда можно?")
        return llm.tool_results()[-1]

    # Названное время занято — ближайшее свободное с обеих сторон, по порядку.
    taken = await slots(service="стрижка", time="14:00")
    assert taken["status"] == "time_taken" and taken["nearest"] == [
        "12:00",
        "15:00",
        "16:00",
        "17:30",
    ]
    # Время не названо — всё свободное в этот день.
    assert (await slots(service_id=shop.cut))["times"] == ["12:00", "15:00", "16:00", "17:30"]
    # Время, которое сегодня уже прошло, не предлагается.
    now = dt.datetime.now(MOSCOW)
    if 1 <= now.hour < 23:
        earlier = (now - dt.timedelta(hours=1)).strftime("%H:%M")
        yclients.open(SALON, shop.oleg, now.date(), earlier, "23:59")
        today = await slots(service_id=shop.cut, date=now.date().isoformat())
        assert today["times"] == ["23:59"]
    # К названному мастеру — только его время.
    anna = await slots(service="стрижка", master="анна")
    assert anna["master"] == {"master_id": shop.anna, "name": "Анна Петрова"}
    assert anna["times"] == ["15:00", "17:30"]
    unknown = await slots(service="стрижка", master="Виктор")
    assert unknown["status"] == "choose_master" and len(unknown["masters"]) == 2
    # «Стрижка» — точное название услуги; «стрижка бороды» находится по словам.
    assert (await slots(service="стрижки бороды"))["service"]["service_id"] == shop.beard
    # Двуязычное название: «Мужская стрижка | Haircut» — та же услуга, что «мужская стрижка».
    yclients.services[SALON][0]["title"] = "Мужская стрижка | Haircut"
    yclients.services[SALON][2]["title"] = "Мужская стрижка + борода | Haircut + Beard"
    assert (await slots(service="мужская стрижка"))["service"]["service_id"] == shop.cut
    assert (await slots(service="haircut"))["service"]["service_id"] == shop.cut
    yclients.services[SALON][2]["title"] = "Детская стрижка"
    # Слово подходит нескольким услугам — модель получает, из чего выбрать.
    yclients.services[SALON][0]["title"] = "Стрижка мужская"
    several = await slots(service="стрижка")
    assert several["status"] == "choose_service"
    assert [s["title"] for s in several["services"]] == [
        "Стрижка мужская", "Стрижка бороды", "Детская стрижка",
    ]  # fmt: skip
    missing = await slots(service="маникюр")
    assert missing["status"] == "service_not_found" and len(missing["services"]) == 3
    # В этот день всё занято — ближайшие дни со свободным временем.
    yclients.free[SALON][shop.oleg].clear()
    yclients.free[SALON][shop.anna][shop.day.isoformat()].clear()
    empty = await slots(service_id=shop.cut, time="15:00")
    assert empty["status"] == "no_time_that_day"
    assert empty["next_days_with_time"] == [shop.next_day.isoformat()]
    # Прошедший день и услуга без названия — ошибки, понятные модели.
    yesterday = (dt.datetime.now(MOSCOW).date() - dt.timedelta(days=1)).isoformat()
    assert "уже прошёл" in (await slots(service_id=shop.cut, date=yesterday))["error"]
    assert "укажи услугу" in (await slots())["error"]
    assert "нет" in (await slots(service_id=999))["error"]
    # Салон, которого человек ещё не называл, запоминается по номеру.
    yclients.add_salon(900, "Салон Лотос", "пр. Мира, 5")
    yclients.add_service(900, "Массаж")
    lotus = {"salon_id": 900, "service": "массаж", "date": shop.day.isoformat()}
    llm.call(("find_booking_slots", lotus)).say("Нет времени.")
    await tg.text("а в Лотосе?")
    assert llm.tool_results()[-1]["salon"] == "Салон Лотос"
    assert [s.company_id for s in await rows(deps, SavedSalon)] == [SALON, 900]


def test_booking_requests_are_recognised_by_their_words() -> None:
    asked = [
        "Запиши меня в барбершоп Kedr-Barber",
        "Запиши меня на стрижку в Топор завтра в 15:00",
        "Хочу записаться в барбершоп в Якутске",
        "Запиши на стрижку в барбершоп сегодня в 17:00",
        "можешь записать меня в салон?",
        "запишите меня, пожалуйста, на маникюр",
        "Запиши, пожалуйста, меня к мастеру",
        "запишусь-ка я на массаж",
        "нужна запись на маникюр в субботу",
        "запишешь меня на стрижку?",
        "Запиши нас с сыном на стрижку",
        "как записаться в парикмахерскую",
        "ЗАПИШИ МЕНЯ НА СТРИЖКУ",
        "Запиши-ка меня на бороду",
        "Запиши меня в студию Kedr на пятницу",
        "запиши меня к косметологу в клинику на приём",
    ]
    other = [
        "Запиши встречу с врачом на завтра в 15:00 в семейный",
        "Запиши, что код от домофона 4815",
        "запиши в покупки молоко и хлеб",
        "Запиши дело: оплатить интернет",
        "запиши мой вес 80 кг",
        "Что у меня записано на завтра?",
        "Запиши идею: сделать тёмную тему",
        "я записал видео, посмотри",
        "Запиши для меня заметку про отпуск",
        "Запиши, что меня зовут Саша",
        # Визит к врачу без названия места — событие в календаре, а не запись через сервис.
        "Запиши меня к врачу на завтра в 15:00",
        "запишите меня на приём к стоматологу в четверг",
        "хочу записаться к терапевту",
        "покажи записи за неделю",
        "сколько стоит стрижка в барбершопе?",
        "напомни постричь газон",
        "Где поесть суши?",
        "",
    ]
    assert [text for text in asked if not booking.is_request(text)] == []
    assert [text for text in other if booking.is_request(text)] == []


async def test_booking_switches_on_by_the_request_itself(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, user: User,
) -> None:  # fmt: skip
    def offered() -> set[str]:
        return {tool["function"]["name"] for tool in llm.requests[-1]["tools"]}

    async def enabled_features() -> list[str]:
        (stored,) = await rows(deps, User)
        return list(stored.enabled_features or [])

    # Обычная просьба запись не включает: инструментов записи у модели нет.
    llm.say("Записал встречу.")
    await tg.text("Запиши встречу с врачом на завтра в 15:00")
    assert "find_salon" not in offered() and await enabled_features() == []
    assert "Запись в салоны включена" not in llm.context()

    # Просьба записать в салон включает запись ещё до первого обращения к модели: модели не
    # нужно делать этот шаг самой, и ей нечем «вместо записи» искать салон в интернете.
    llm.say("В какой салон записать?")
    await tg.text("Запиши меня на стрижку завтра в 15:00")
    assert len(llm.requests) == 2
    assert {"find_salon", "find_booking_slots", "propose_booking"} <= offered()
    assert "Запись в салоны включена" in llm.context()
    assert await enabled_features() == ["booking"]
    assert telegram.last_text == "В какой салон записать?"

    # Человек сам заморозил запись: по словам она обратно не включается — модель спросит.
    (stored,) = await rows(deps, User)
    await change_user(deps, frozen_features={"booking": None})
    llm.say("Запись в салоны заморожена. Включить?")
    await tg.text("Запиши меня на маникюр")
    assert "find_salon" not in offered()
    (stored,) = await rows(deps, User)
    assert stored.frozen_features == {"booking": None}


async def test_calories_and_friends_switch_on_by_the_request_too(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    def offered() -> set[str]:
        return {tool["function"]["name"] for tool in llm.requests[-1]["tools"]}

    async def enabled_features() -> list[str]:
        (stored,) = await rows(deps, User)
        return list(stored.enabled_features or [])

    # Вопрос о калорийности дневник не включает; просьба вести учёт — включает сразу.
    llm.say("Примерно 250 ккал.")
    await tg.text("Сколько калорий в тарелке борща?")
    assert "log_food" not in offered() and await enabled_features() == []
    llm.say("Дневник включён. Что ты сегодня ел?")
    await tg.text("Хочу считать калории")
    assert {"log_food", "log_weight", "set_calorie_goal"} <= offered()
    assert await enabled_features() == ["calories"]

    # То же с друзьями: день рождения друга — это важная дата, а не просьба добавить друга.
    llm.say("Записал.")
    await tg.text("День рождения друга 5 марта")
    assert "invite_friend" not in offered()
    llm.say("Вот ссылка-приглашение.")
    await tg.text("Хочу добавить друга")
    assert {"invite_friend", "find_time_with_friend", "propose_meeting"} <= offered()
    assert await enabled_features() == ["calories", "friends"]

    assert [
        text for text in ("веди мой вес", "Записывай, что я ем") if not nutrition.is_request(text)
    ] == []
    assert [
        text for text in ("хочу сбросить вес", "Съел гречку") if nutrition.is_request(text)
    ] == []
    assert friends.is_request("Когда мы с Машей оба свободны завтра?")
    assert not friends.is_request("напомни позвонить другу")


async def test_booking_does_not_switch_on_without_the_service_key(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    # У бота нет ключа YCLIENTS: записать он всё равно не сможет, включать нечего.
    monkeypatch.setattr(deps.agent, "_salons", YclientsClient(deps.http, ""))
    llm.say("Запись в салоны на этом боте не настроена.")
    await tg.text("Запиши меня на стрижку")
    assert "find_salon" not in {tool["function"]["name"] for tool in llm.requests[-1]["tools"]}
    (stored,) = await rows(deps, User)
    assert not stored.enabled_features


def test_salon_names_are_matched_the_way_people_say_them() -> None:
    def named(*titles: str) -> list[Salon]:
        return [Salon(id=number, title=title) for number, title in enumerate(titles, start=1)]

    city = named("Kedr-Barber", "Барбершоп «Топор»", "Аура", "Аура эстетики", "NORDWIND Якутск")

    def found(name: str) -> list[str]:
        return [salon.title for salon in match_salons(city, name)]

    # Регистр, кавычки и «ё» не мешают; латиница и кириллица — одно и то же название.
    assert found("топор") == ["Барбершоп «Топор»"] and found("Кедр-барбер") == ["Kedr-Barber"]
    # Слова «салон», «барбершоп», которые человек добавил от себя, не мешают найти салон.
    assert found("барбершоп Kedr Barber") == ["Kedr-Barber"]
    assert found("салон красоты Топор") == ["Барбершоп «Топор»"]
    # Точное совпадение вытесняет похожие; без него показываются все подходящие.
    assert found("аура") == ["Аура"] and found("ауры") == []
    # Название на слух: «нордвинд» вместо NORDWIND — похожее находится.
    assert found("нордвинд якутск") == ["NORDWIND Якутск"] and found("nordwind") == [
        "NORDWIND Якутск"
    ]
    assert found("эстетики") == ["Аура эстетики"]
    assert found("") == [] and found("такого нет") == []

    # Город называют вместе с салоном, хотя в названии его нет, — в любом падеже.
    def in_yakutsk(name: str) -> list[str]:
        return [salon.title for salon in match_salons(city, name, town="г. Якутск")]

    assert in_yakutsk("Kedr-Barber Якутск") == ["Kedr-Barber"]
    assert in_yakutsk("барбершоп кедр барбер в Якутске") == ["Kedr-Barber"]
    assert in_yakutsk("nordwind") == ["NORDWIND Якутск"] and in_yakutsk("Якутск") == []
    assert found("Kedr-Barber Якутск") == []  # без города поиска это слово — часть названия

    # Латинское название русскими буквами и на слух: гласные гуляют, согласные те же. Это не
    # точное совпадение, поэтому такие салоны только предлагаются.
    heard = named("Sunrise", "No Limits", "Мила", "Мела")

    def alike(name: str, town: str = "") -> list[str]:
        return [salon.title for salon in sound_alike(heard, name, town=town)]

    assert match_salons(heard, "санрайз") == [] and alike("санрайз") == ["Sunrise"]
    assert alike("ноу лимитс в Якутске", "Якутск") == ["No Limits"]
    assert alike("барбершоп Санрайз") == ["Sunrise"]
    # Короткие названия по одним согласным не сравниваются: «Мила» и «Мела» — разные салоны.
    assert alike("мыла") == [] and alike("") == [] and alike("совсем другое") == []
    assert len(match_salons(named(*[f"Сеть {n}" for n in range(30)]), "сеть", limit=5)) == 5


async def test_salon_is_found_by_name_in_the_city_directory(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, yclients: FakeYclients, shop: Shop,
    enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    async def find(**args: Any) -> dict[str, Any]:
        llm.call(("find_salon", args)).say("Вот.")
        await tg.text("найди салон")
        return llm.tool_results()[-1]

    def listings() -> int:
        return yclients.city_listings

    yclients.add_salon(801, "Kedr-Barber", "пр. Ленина, 10", city="Якутск")
    yclients.add_salon(802, "Аура", "ул. Кирова, 3", city="Якутск")
    yclients.add_salon(803, "Аура эстетики", "ул. Лермонтова, 7", city="Якутск")
    await change_user(deps, city="Якутск")

    # Салон находится по названию в городе человека — без ссылки — и запоминается.
    result = await find(name="кедр-барбер")
    assert result == {
        "status": "found",
        "salon": {"salon_id": 801, "title": "Kedr-Barber", "address": "Якутск, пр. Ленина, 10",
                  "phone": "+7 495 000-00-00"},
    }  # fmt: skip
    assert [s.company_id for s in await rows(deps, SavedSalon)] == [801]
    # Список салонов города читается один раз: второй поиск к сервису за ним не ходит.
    assert listings() == 1
    # Подходит несколько — выбирает человек, и ничего не запоминается, пока он не выбрал.
    several = await find(name="аура эст")
    assert several["status"] == "found" and several["salon"]["salon_id"] == 803
    yclients.add_salon(804, "Топор на Кирова", "ул. Кирова, 9", city="Якутск")
    yclients.add_salon(805, "Топор на Ленина", "пр. Ленина, 1", city="Якутск")
    deps.salons._directory.clear()
    choice = await find(name="Топор")
    assert choice["status"] == "choose" and "salon_id" in choice["note"]
    assert [s["salon_id"] for s in choice["salons"]] == [804, 805]
    assert (await find(salon_id=805))["salon"]["title"] == "Топор на Ленина"
    assert [s.company_id for s in await rows(deps, SavedSalon)] == [801, 803, 805]
    assert listings() == 2

    # Название на слух: точного совпадения нет, поэтому бот не выбирает сам, а спрашивает.
    yclients.add_salon(806, "Sunrise", "ул. Орджоникидзе, 5", city="Якутск")
    deps.salons._directory.clear()
    heard = await find(name="санрайз")
    assert heard["status"] == "choose" and "Точного совпадения нет" in heard["note"]
    assert [s["salon_id"] for s in heard["salons"]] == [806]
    assert 806 not in [s.company_id for s in await rows(deps, SavedSalon)]
    # Город в названии не мешает: «Kedr-Barber Якутск» — это тот же салон.
    assert (await find(name="Kedr-Barber Якутск"))["salon"]["salon_id"] == 801

    # Город можно назвать в просьбе: московский салон находится, хотя человек из Якутска.
    assert (await find(name="топор", city="г. Москва"))["salon"]["salon_id"] == SALON
    # Понятные отказы: нет такого салона, нет такого города.
    assert "не нашлось салона «Лотос»" in (await find(name="Лотос"))["error"]
    assert "n12345.yclients.com" in llm.tool_results()[-1]["error"]
    assert (
        "города «Нарния» в справочнике YCLIENTS нет"
        in (await find(name="топор", city="Нарния"))["error"]
    )
    # Большой город целиком бот не читает: там по-прежнему нужна ссылка.
    monkeypatch.setattr(yclients_api, "CITY_PAGE", 2)
    monkeypatch.setattr(yclients_api, "CITY_PAGES", 2)
    deps.salons._directory.clear()
    before = listings()
    assert "слишком много салонов" in (await find(name="лотос"))["error"]
    assert listings() - before == 2


async def test_salons_are_found_by_link_name_and_branch(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    async def find(**args: Any) -> dict[str, Any]:
        llm.call(("find_salon", args)).say("Вот.")
        await tg.text("найди салон")
        return llm.tool_results()[-1]

    assert "не ссылка" in (await find(link="https://example.com/salon"))["error"]
    assert (await find())["salons"] == []
    # Город человека неизвестен, а ссылки нет: искать по названию негде.
    assert "в каком городе искать" in (await find(name="топор"))["error"]
    # Ссылка только с номером формы: филиал узнаётся у сервиса.
    assert (await find(link=f"n{FORM}.yclients.com"))["salon"]["salon_id"] == SALON
    assert labels(telegram.of("SendMessage")[-1]) == ["💈 Мои записи"]
    # Дальше салон находится по названию или адресу.
    assert (await find(name="топор"))["salon"] == {
        "salon_id": SALON,
        "title": TITLE,
        "address": PLACE,
    }
    assert (await find(name="ленина"))["status"] == "found"
    # Сеть салонов: человек выбирает филиал.
    yclients.add_salon(701, "Топор на Тверской", "ул. Тверская, 7", form_id=500, group_id=9)
    yclients.add_salon(702, "Топор на Арбате", "ул. Арбат, 2", group_id=9)
    chain = await find(link="https://n500.yclients.com/")
    assert chain["status"] == "choose_branch"
    assert [b["salon_id"] for b in chain["branches"]] == [701, 702]
    assert (await find(salon_id=702))["salon"]["title"] == "Топор на Арбате"
    assert (await find(name="топор"))["status"] == "choose"
    assert "нет" in (await find(salon_id=31337))["error"]
    saved = await rows(deps, SavedSalon)
    assert [s.company_id for s in saved] == [SALON, 702] and saved[0].timezone == "Europe/Moscow"
    # Старые салоны вытесняются новыми: список не растёт без конца.
    async with deps.db.session() as session:
        for number in range(booking.SALON_LIMIT + 3):
            yclients.add_salon(2000 + number, f"Салон {number}")
            client = deps.salons
            assert client is not None
            await booking.remember_salon(session, USER_ID, await client.salon(2000 + number))
        await session.commit()
        assert len(await booking.salons(session, USER_ID)) == booking.SALON_LIMIT


async def test_sms_code_finishes_the_booking(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    yclients.salons[SALON]["phone_confirmation"] = True
    llm.call(shop.propose()).say("Нажми «Записать».")
    await tg.text("запиши меня на стрижку")
    assert "После нажатия салон пришлёт ему SMS" in llm.tool_results()[-1]["note"]
    question = telegram.of("SendMessage")[-1]
    assert question.text.endswith("SMS с кодом — его нужно будет написать сюда.")
    await tg.click(buttons(question)[0].callback_data)
    assert yclients.sent_codes == [(SALON, PHONE)] and yclients.records == {}
    assert telegram.of("EditMessageText")[-1].text.startswith(
        "📲 Салон отправил SMS с кодом на +7 916 •••-••-39."
    )
    # Обычная реплика, пока бот ждёт код, идёт ассистенту как всегда.
    llm.say("Жду код из SMS.")
    await tg.text("а код длинный?")
    assert telegram.last_text == "Жду код из SMS." and yclients.records == {}
    # Неверный код: запись не создана, можно попробовать ещё раз.
    requests = len(llm.requests)
    await tg.text("0000")
    assert telegram.last_text == "⚠️ Код не подошёл. Проверь SMS и напиши код ещё раз."
    await tg.text("код 4815")
    assert telegram.last_text.startswith("✅ <b>Записал.</b>")
    assert len(llm.requests) == requests  # код разбирает бот, а не модель
    assert yclients.bodies(f"book_record/{SALON}")[-1]["code"] == "4815"
    assert len(yclients.records) == 1 and len(await rows(deps, Booking)) == 1
    # Сам код в историю разговора не попадает.
    llm.say("Да.")
    await tg.text("записал?")
    history = " ".join(str(m.get("content")) for m in llm.requests[-1]["messages"])
    assert "4815" not in history and "пользователь написал код из SMS" in history
    # Числа без ожидания кода — обычные реплики.
    llm.say("Это число.")
    await tg.text("4815")
    assert telegram.last_text == "Это число."

    # Три неверных кода подряд — запись отменяется, нужно начать заново.
    llm.call(shop.propose("16:00")).say("Нажми «Записать».")
    await tg.text("и ещё раз на 16:00")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    for _ in range(booking.CODE_ATTEMPTS - 1):
        await tg.text("1111")
        assert "ещё раз" in telegram.last_text
    await tg.text("2222")
    assert telegram.last_text == "⚠️ Не получилось записать: код из SMS не подошёл."
    assert len(yclients.records) == 1 and await rows(deps, PendingAction) == []


async def test_booking_lands_in_the_calendar_and_can_be_moved_and_cancelled(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    google: FakeGoogle, shop: Shop, connected_user: User, enabled: None,
) -> None:  # fmt: skip
    await book(tg, telegram, llm, shop, master_id=shop.oleg, comment="  покороче  ")
    assert "Добавил в календарь." in telegram.of("EditMessageText")[-1].text
    (item,) = await rows(deps, Booking)
    (record,) = yclients.records.values()
    assert record["master_requested"] and record["comment"].startswith("покороче; Запись через")
    assert (item.staff_id, item.staff_name) == (shop.oleg, "Олег")
    (event,) = google.events["family@group"].values()
    assert event["summary"] == f"Стрижка — {TITLE}" and event["location"] == PLACE
    assert dt.datetime.fromisoformat(event["start"]["dateTime"]) == shop.at("15:00")
    assert dt.datetime.fromisoformat(event["end"]["dateTime"]) == shop.at("16:00")
    assert await rows(deps, Reminder) == [] and item.calendar == "family"

    # Перенос: занятое время не предлагается, свободное — через кнопку.
    llm.call(("move_booking", {"booking_id": item.id, "date": shop.day.isoformat(),
                               "time": "17:30"})).say("Не вышло.")  # fmt: skip
    await tg.text("перенеси на 17:30")
    assert "Свободно в этот день: 12:00, 16:00" in llm.tool_results()[-1]["error"]
    llm.call(("move_booking", {"booking_id": item.id, "date": shop.day.isoformat(),
                               "time": "12:00"})).say("Нажми «Перенести».")  # fmt: skip
    await tg.text("тогда на 12")
    question = telegram.of("SendMessage")[-1]
    old, new = booking.when_text(shop.at("15:00")), booking.when_text(shop.at("12:00"))
    assert question.text == f"❓ Перенести запись «Стрижка» в «{TITLE}» с {old} на {new}?"
    assert labels(question) == ["🔁 Перенести", "Оставить"]
    assert record["time"] == "15:00"  # до нажатия запись на месте
    await tg.click(buttons(question)[1].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("👌 Оставил как есть")
    assert record["time"] == "15:00" and (await rows(deps, Booking))[0].starts_at == item.starts_at
    llm.call(("move_booking", {"booking_id": item.id, "date": shop.day.isoformat(),
                               "time": "12:00"})).say("Нажми «Перенести».")  # fmt: skip
    await tg.text("нет, всё-таки перенеси")
    question = telegram.of("SendMessage")[-1]
    await tg.click(buttons(question)[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("🔁 <b>Перенёс.</b>\nСтрижка")
    assert (
        record["time"] == "12:00"
        and "15:00" in yclients.free[SALON][shop.oleg][shop.day.isoformat()]
    )
    (item,) = await rows(deps, Booking)
    assert item.starts_at == shop.at("12:00").astimezone(UTC)
    (event,) = google.events["family@group"].values()  # прежнее событие убрано, новое на месте
    assert dt.datetime.fromisoformat(event["start"]["dateTime"]) == shop.at("12:00")

    # Отмена: сначала вопрос, отказ ничего не меняет.
    llm.call(("cancel_booking", {"booking_id": item.id})).say("Нажми кнопку.")
    await tg.text("отмени стрижку")
    question = telegram.of("SendMessage")[-1]
    assert question.text.startswith(f"❓ Отменить запись? Стрижка в «{TITLE}» — ")
    assert labels(question) == ["✖️ Отменить запись", "Оставить"]
    await tg.click(buttons(question)[1].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("👌 Запись осталась")
    assert not record["deleted"] and (await rows(deps, Booking))[0].status == booking.ACTIVE
    llm.call(("cancel_booking", {"booking_id": item.id})).say("Нажми кнопку.")
    await tg.text("всё-таки отмени")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("✖️ <b>Запись отменена.</b>")
    assert record["deleted"] and google.events["family@group"] == {}
    (item,) = await rows(deps, Booking)
    assert item.status == booking.CANCELLED and item.event_id is None
    # Отменённой записи нет в контексте, и повторно её не отменить и не перенести.
    for tool, args in (("cancel_booking", {}), ("move_booking", {"date": shop.day.isoformat(),
                                                                "time": "16:00"})):  # fmt: skip
        llm.call((tool, {"booking_id": item.id, **args})).say("Такой записи нет.")
        await tg.text("ещё раз")
        assert "Предстоящие записи" not in llm.context(-2)
        assert "действующей записи" in llm.tool_results()[-1]["error"]


async def test_salon_rules_and_races_are_respected(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    # Время заняли, пока человек думал над кнопкой: запись не создана, причина названа.
    llm.call(shop.propose("12:00")).say("Нажми «Записать».")
    await tg.text("запиши на 12")
    question = telegram.of("SendMessage")[-1]
    yclients.free[SALON][shop.oleg][shop.day.isoformat()].discard("12:00")
    await tg.click(buttons(question)[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text == (
        "⚠️ Не получилось: на это время нет свободных мастеров"
    )
    assert yclients.records == {} and await rows(deps, Booking) == []
    # «Не надо» — ничего не создаётся.
    llm.call(shop.propose()).say("Нажми «Записать».")
    await tg.text("запиши на 15")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[1].callback_data)
    assert telegram.of("EditMessageText")[-1].text == "👌 Не записываю." and yclients.records == {}
    # Занятое время и чужие номера услуг и мастеров заготовкой не становятся.
    for args, reason in (
        ({"time": "13:00"}, "на 13:00 записаться уже нельзя. Свободно в этот день: 15:00"),
        ({"service_id": 5}, "услуги с таким service_id"),
        ({"master_id": 5}, "мастера с таким master_id"),
        ({"salon_id": 5}, "нет"),
    ):
        llm.call(shop.propose(**args)).say("Не вышло.")
        await tg.text("запиши")
        assert reason in llm.tool_results()[-1]["error"]
    # Сервис видит помеху, которой нет в списке времени, — заготовка не создаётся.
    yclients.fail_next("book_check", 422, "Пересечение с предыдущим визитом", 437)
    llm.call(shop.propose()).say("Не вышло.")
    await tg.text("запиши")
    assert "пересекается с другой твоей записью" in llm.tool_results()[-1]["error"]
    # Салон показывает время «у любого мастера», но записывает только к конкретному:
    # бот сам находит свободного и называет его в вопросе.
    yclients.any_master_refused = True
    llm.call(shop.propose("17:30")).say("Нажми «Записать».")
    await tg.text("запиши на 17:30")
    assert llm.tool_results()[-1]["status"] == "awaiting_confirmation"
    question = telegram.of("SendMessage")[-1]
    assert "в 17:30; мастер — Анна Петрова." in question.text
    await tg.click(buttons(question)[0].callback_data)
    booked = list(yclients.records.values())[-1]
    assert (booked["master"], booked["time"]) == (shop.anna, "17:30")
    (anna_visit,) = await rows(deps, Booking)
    assert (anna_visit.staff_id, anna_visit.staff_name) == (shop.anna, "Анна Петрова")
    # Если свободного мастера на это время не нашлось, отказ остаётся отказом.
    yclients.free[SALON][shop.oleg][shop.day.isoformat()].discard("16:00")
    yclients.free[SALON][shop.anna][shop.day.isoformat()].add("16:00")
    yclients.fail_next(f"book_times/{SALON}/{shop.oleg}", 500, "Сбой")
    llm.call(shop.propose("16:00")).say("Не вышло.")
    await tg.text("запиши на 16")
    assert "не отвечает" in llm.tool_results()[-1]["error"]
    yclients.any_master_refused = False
    yclients.free[SALON][shop.anna][shop.day.isoformat()].discard("16:00")
    yclients.free[SALON][shop.oleg][shop.day.isoformat()].add("16:00")
    async with deps.db.session() as session:
        stored = await session.get(Booking, anna_visit.id)
        assert stored is not None
        await session.delete(stored)  # дальше сценарий идёт с чистого листа
        await session.commit()
    # Салон запретил менять записи онлайн — бот объясняет и даёт телефон.
    await book(tg, telegram, llm, shop, "16:00")
    (item,) = await rows(deps, Booking)
    yclients.salons[SALON]["allow_change_record"] = False
    llm.call(("move_booking", {"booking_id": item.id, "date": shop.day.isoformat(),
                               "time": "12:00"})).say("Нельзя.")  # fmt: skip
    await tg.text("перенеси")
    assert "нужно позвонить: +7 495 000-00-00" in llm.tool_results()[-1]["error"]
    yclients.salons[SALON]["allow_change_record"] = True
    # Сервис не даёт перенести запись напрямую: бот записывает заново и отменяет прежнюю.
    move = ("move_booking", {"booking_id": item.id, "date": shop.day.isoformat(), "time": "12:00"})
    yclients.open(SALON, shop.oleg, shop.day, "12:00")
    old_record = item.record_id
    llm.call(move).say("Нажми «Перенести».")
    await tg.text("перенеси на 12")
    yclients.fail_next(f"book_record/{SALON}/", 403, "Нет прав на изменение записи")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("🔁 <b>Перенёс.</b>")
    assert "⚠️" not in telegram.of("EditMessageText")[-1].text
    (item,) = await rows(deps, Booking)
    assert item.record_id != old_record and item.starts_at == shop.at("12:00").astimezone(UTC)
    assert (
        yclients.records[old_record]["deleted"] and not yclients.records[item.record_id]["deleted"]
    )
    assert yclients.records[item.record_id]["time"] == "12:00"
    # Прежняя запись не отменилась — человек узнаёт, что её нужно отменить в салоне.
    move[1]["time"] = "16:00"
    llm.call(move).say("Нажми «Перенести».")
    await tg.text("перенеси на 16")
    yclients.fail_next(f"book_record/{SALON}/", 405, "Метод не разрешён")
    yclients.fail_next("user/records/", 500, "Сбой")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    assert "прежнюю отменить не получилось — отмени её в салоне по телефону +7 495 000-00-00" in (
        telegram.of("EditMessageText")[-1].text
    )
    (item,) = await rows(deps, Booking)
    assert yclients.records[item.record_id]["time"] == "16:00"
    # Занятое время и салон с SMS-кодом в два шага не переносятся: отказ как есть.
    yclients.open(SALON, shop.oleg, shop.day, "12:00")
    move[1]["time"] = "12:00"
    llm.call(move).say("Нажми «Перенести».")
    await tg.text("перенеси обратно на 12")
    yclients.salons[SALON]["phone_confirmation"] = True
    yclients.fail_next(f"book_record/{SALON}/", 403, "Нет прав на изменение записи")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    assert "не разрешает это действие" in telegram.of("EditMessageText")[-1].text
    assert (await rows(deps, Booking))[0].starts_at == shop.at("16:00").astimezone(UTC)
    yclients.salons[SALON]["phone_confirmation"] = False
    # Салон принимает перенос и отмену онлайн только заранее: позже — по телефону.
    week = 7 * 24 * 3600
    yclients.salons[SALON]["allow_change_record_delay_step"] = week
    yclients.salons[SALON]["allow_delete_record_delay_step"] = week
    for tool, args, word in (("move_booking", move[1], "переносить"),
                             ("cancel_booking", {"booking_id": item.id}, "отменять")):  # fmt: skip
        llm.call((tool, args)).say("Поздно.")
        await tg.text("попробуй")
        said = llm.tool_results()[-1]["error"]
        assert f"разрешает {word} запись онлайн не позже чем за 168 ч до визита" in said
        assert "+7 495 000-00-00" in said
    yclients.salons[SALON]["allow_change_record_delay_step"] = 3600
    yclients.salons[SALON]["allow_delete_record_delay_step"] = 3600
    # Запись уже отменили в самом салоне: у себя бот отмечает то же без ошибки.
    yclients.records[item.record_id]["deleted"] = True
    llm.call(("cancel_booking", {"booking_id": item.id})).say("Нажми кнопку.")
    await tg.text("отмени")
    await tg.click(buttons(telegram.of("SendMessage")[-1])[0].callback_data)
    assert telegram.of("EditMessageText")[-1].text.startswith("✖️ <b>Запись отменена.</b>")
    assert (await rows(deps, Booking))[0].status == booking.CANCELLED
    # Салон запретил отмену онлайн: запись остаётся, человек узнаёт почему.
    await book(tg, telegram, llm, shop, "15:00")
    second = (await rows(deps, Booking))[-1]
    yclients.salons[SALON]["allow_delete_record"] = False
    llm.call(("cancel_booking", {"booking_id": second.id})).say("Нельзя.")
    await tg.text("отмени и эту")
    said = llm.tool_results()[-1]["error"]
    assert "не разрешает отменять запись онлайн — нужно позвонить: +7 495 000-00-00" in said
    # Запрет появился, пока человек думал над кнопкой: отказ сервиса тоже объясняется.
    yclients.salons[SALON]["allow_delete_record"] = True
    llm.call(("cancel_booking", {"booking_id": second.id})).say("Нажми кнопку.")
    await tg.text("всё же отмени")
    question = telegram.of("SendMessage")[-1]
    yclients.salons[SALON]["allow_delete_record"] = False
    await tg.click(buttons(question)[0].callback_data)
    assert "не разрешает" in telegram.of("EditMessageText")[-1].text
    assert (await rows(deps, Booking))[-1].status == booking.ACTIVE
    # Сервис записи не отвечает — заготовки нет, ошибка понятна.
    yclients.down = True
    llm.call(shop.propose("12:00")).say("Сервис недоступен.")
    await tg.text("запиши")
    assert "не отвечает" in llm.tool_results()[-1]["error"]


async def test_contact_details_are_the_persons_own(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, user: User,
) -> None:  # fmt: skip
    await change_user(deps, enabled_features=["booking"])
    llm.call(shop.propose()).say("Поделись номером.")
    await tg.text("запиши меня")
    # Чужой контакт из записной книжки номером клиента не становится.
    for owner in (None, USER_ID + 5):
        await tg.contact("+7 999 000-00-00", owner=owner)
        assert telegram.last_text == booking_handlers.NOT_MINE
    assert (await rows(deps, User))[0].phone is None
    # «Не делиться номером»: меню возвращается, заготовка убирается.
    await tg.text(booking_view.KEEP_PHONE)
    assert telegram.last_text.startswith("👌 Хорошо, номер не беру.")
    assert await rows(deps, PendingAction) == []
    await tg.contact("+7 916 150-22-39")  # номер запомнен, но спрашивать уже не о чем
    remembered, hint = telegram.of("SendMessage")[-2:]
    assert (
        remembered.text.startswith("📱 Запомнил номер") and hint.text == booking_handlers.NEXT_STEP
    )

    # Номер, имя и почту можно назвать и словами.
    llm.call(("set_booking_contact", {"phone": "8 (903) 111-22-33", "name": " Иван  Петров ",
                                      "email": "ivan@example.com"})).say("Запомнил.")  # fmt: skip
    await tg.text("мой телефон 8 903 111-22-33, записывай на Ивана Петрова, почта ivan@example.com")
    assert llm.tool_results()[-1] == {"status": "saved", "saved": ["name", "phone", "email"]}
    # Номер назван словами — кнопка «Поделиться номером» больше не нужна, меню возвращается.
    back = telegram.of("SendMessage")[-1]
    assert back.text == booking_view.MENU_BACK and "Сегодня" in " ".join(labels(back))
    stored = (await rows(deps, User))[0]
    assert (stored.phone, stored.booking_name) == ("79031112233", "Иван Петров")
    for args, reason in (({"phone": "123"}, "не похоже на номер"), ({"email": "почта"}, "почты"),
                         ({"name": "Я"}, "короткое"), ({}, "укажи")):  # fmt: skip
        llm.call(("set_booking_contact", args)).say("Не вышло.")
        await tg.text("запомни")
        assert reason in llm.tool_results()[-1]["error"]
    with pytest.raises(BookingError):
        booking.set_contact(stored, phone="abc")
    # Названные данные уходят салону и видны в вопросе перед записью.
    question = await book(tg, telegram, llm, shop)
    assert (
        "Салону передам имя «Иван Петров» и телефон +7 903 •••-••-33, почту ivan@example.com."
        in (question.text)
    )
    (record,) = yclients.records.values()
    assert (record["fullname"], record["phone"], record["email"]) == (
        "Иван Петров", "79031112233", "ivan@example.com",
    )  # fmt: skip


async def test_email_is_shared_only_when_the_salon_requires_it(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    yclients.salons[SALON]["booking_email_required"] = True
    llm.call(shop.propose()).say("Нужна почта.")
    await tg.text("запиши")
    assert "только с адресом почты" in llm.tool_results()[-1]["error"]


async def test_google_email_is_used_for_salons_that_require_it(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, connected_user: User, enabled: None,
) -> None:  # fmt: skip
    # Обычному салону почта не передаётся, даже если Google подключён.
    question = await book(tg, telegram, llm, shop, "12:00")
    assert "почту" not in question.text and next(iter(yclients.records.values()))["email"] == ""
    # Салону, который без почты не записывает, уходит адрес подключённого аккаунта.
    yclients.salons[SALON]["booking_email_required"] = True
    question = await book(tg, telegram, llm, shop, "16:00")
    assert "почту me@gmail.com" in question.text
    assert list(yclients.records.values())[-1]["email"] == "me@gmail.com"


async def test_screen_shows_visits_and_cancels_through_a_question(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    await tg.text("/bookings")
    assert telegram.last_text == booking_view.EMPTY
    await book(tg, telegram, llm, shop)
    (item,) = await rows(deps, Booking)
    await tg.text("/bookings")
    screen = telegram.of("SendMessage")[-1]
    when = booking.when_text(shop.at("15:00"))
    assert screen.text.startswith(
        f"💈 <b>Запись в салоны</b>\n\n• Стрижка в «{TITLE}» ({PLACE}) — {when}\n\n"
        f"<b>Известные салоны</b>\n• {TITLE} — {PLACE}\n\n"
        "<i>Салону передаю: Иван, +7 916 •••-••-39."
    )
    assert labels(screen) == ["✖️ Отменить: Стрижка"]
    await tg.click(buttons(screen)[0].callback_data)
    question = telegram.of("SendMessage")[-1]
    assert question.text.startswith("❓ Отменить запись? Стрижка")
    # Одной кнопкой запись не отменяется — ни в салоне, ни у бота.
    assert not next(iter(yclients.records.values()))["deleted"]
    assert (await rows(deps, Booking))[0].status == booking.ACTIVE
    await tg.click(buttons(question)[0].callback_data)
    assert (await rows(deps, Booking))[0].status == booking.CANCELLED
    await tg.click(buttons(screen)[0].callback_data)  # кнопка со старого экрана
    assert telegram.of("AnswerCallbackQuery")[-1].text == booking_handlers.OUTDATED
    await tg.text("/bookings")
    assert "Предстоящих записей нет." in telegram.last_text and item.id

    # Прошедшие записи со временем уходят из списка и из контекста.
    async with deps.db.session() as session:
        old = await booking.add(
            session, USER_ID, company_id=SALON, salon_title=TITLE, record_id=1, service_ids=[1],
            service_title="Давняя стрижка", starts_at=utcnow() - dt.timedelta(days=1),
        )  # fmt: skip
        recent = await booking.add(
            session, USER_ID, company_id=SALON, salon_title=TITLE, record_id=2, service_ids=[1],
            service_title="Идёт сейчас", starts_at=utcnow() - dt.timedelta(minutes=30),
        )  # fmt: skip
        await session.commit()
        assert [b.id for b in await booking.upcoming(session, USER_ID)] == [recent.id]
        assert await booking.get_active(session, USER_ID + 1, old.id) is None
    await tg.text("/bookings")
    assert labels(telegram.of("SendMessage")[-1]) == []  # начавшийся визит кнопкой не отменить

    # Замороженная функция: ни экрана, ни команды.
    await change_user(deps, frozen_features={"booking": None})
    await tg.text("/bookings")
    assert "заморожен" in telegram.last_text.lower()
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        await screens.send_screen(deps, session, stored, "bookings")
    assert "заморожен" in telegram.last_text.lower()


async def test_bot_without_the_partner_key_says_so(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, yclients: FakeYclients,
    shop: Shop, enabled: None,
) -> None:  # fmt: skip
    unset = YclientsClient(httpx.AsyncClient(), "")
    deps.salons = deps.agent._salons = unset
    for tool, args in (("find_salon", {"link": LINK}), shop.propose(),
                       ("find_booking_slots", {"salon_id": SALON, "service": "стрижка",
                                               "date": shop.day.isoformat()})):  # fmt: skip
        llm.call((tool, args)).say("Не настроено.")
        await tg.text("запиши")
        assert llm.tool_results()[-1]["error"] == NOT_CONFIGURED
    await tg.text("/bookings")
    assert "запись не настроена" in telegram.last_text and yclients.requests == []


def test_booking_is_optional_and_careful() -> None:
    feature = features.BY_KEY["booking"]
    assert feature.opt_in and feature.title == "Запись в салоны"
    assert feature.tools == (
        "find_salon", "find_booking_slots", "propose_booking", "move_booking", "cancel_booking",
        "set_booking_contact",
    )  # fmt: skip
    assert features.owner_of_command("bookings") is feature
    # Всё, что занимает время мастера, готовит старшая модель; поиск и контакты — основная.
    for tool in ("propose_booking", "move_booking", "cancel_booking"):
        assert why_strong([tool]) is not None, tool
    for tool in ("find_salon", "find_booking_slots", "set_booking_contact"):
        assert why_strong([tool]) is None, tool
    assert booking.length_text(2700) == "45 мин" and booking.length_text(5400) == "1 ч 30 мин"
    assert booking.length_text(None) == ""
