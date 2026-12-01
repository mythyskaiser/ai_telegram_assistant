"""Важные отправители почты: список людей и пересылка их писем в Telegram."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import select

from app.bot.keyboards import ContactCb
from app.db.models import MailContact, User
from app.deps import Deps
from app.scheduler import jobs
from app.services import contacts, users
from app.services.contacts import normalize_email, parse_contacts
from app.timeutils import utcnow
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory
from tests.fake_google import FakeGoogle

VITALY = "vitaly.ivanov@example.com"
SECRET = "ПОЛНЫЙ-ТЕКСТ-ПИСЬМА"


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def add_contact(deps: Deps, name: str, email: str, *, minutes_ago: float = 60) -> None:
    """Записывает отправителя так, будто это сделали `minutes_ago` минут назад."""
    async with deps.db.session() as session:
        item, _ = await contacts.add(session, USER_ID, name, email)
        item.seen_until = utcnow() - dt.timedelta(minutes=minutes_ago)
        await session.commit()


async def stored(deps: Deps) -> list[MailContact]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(MailContact).order_by(MailContact.id))).all())


# --- разбор адресов ---


def test_email_and_name_are_parsed() -> None:
    assert normalize_email(" <Vitaly.Ivanov@Example.com> ") == VITALY
    assert normalize_email("mailto:boss@company.co.uk") == "boss@company.co.uk"
    for wrong in ("Иванов Виталий", "vitaly@", "@example.com", "a b@example.com", ""):
        with pytest.raises(ValueError, match="не похоже на адрес"):
            normalize_email(wrong)

    assert parse_contacts(f"Иванов Виталий - {VITALY}") == [("Иванов Виталий", VITALY)]
    assert parse_contacts(f"Иванов Виталий: <{VITALY.upper()}>") == [("Иванов Виталий", VITALY)]
    assert parse_contacts("boss@company.ru") == [("", "boss@company.ru")]
    # Несколько человек — по строке на каждого или через точку с запятой.
    assert parse_contacts(f"Виталий — {VITALY}\nБухгалтерия, buh@firm.ru; hr@firm.ru (кадры)") == [
        ("Виталий", VITALY),
        ("Бухгалтерия", "buh@firm.ru"),
        ("кадры", "hr@firm.ru"),
    ]
    assert parse_contacts("просто текст без адреса") == []
    assert contacts.gmail_query([VITALY, "buh@firm.ru"]) == f"from:({VITALY} OR buh@firm.ru)"


# --- список отправителей ---


async def test_contacts_are_added_and_removed_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, connected_user: User
) -> None:
    entries = [
        {"name": "Иванов Виталий", "email": "Vitaly.Ivanov@Example.com"},
        {"name": "Бухгалтерия", "email": "buh@firm.ru"},
        {"name": "Кто-то", "email": "не адрес"},
    ]
    llm.call(("add_mail_contacts", {"contacts": entries})).say("Записал Виталия и бухгалтерию.")
    await tg.text("запиши важную почту: Иванов Виталий - Vitaly.Ivanov@Example.com и buh@firm.ru")
    result = llm.tool_results()[-1]
    assert result["added"] == [
        {"name": "Иванов Виталий", "email": VITALY},
        {"name": "Бухгалтерия", "email": "buh@firm.ru"},
    ]
    assert "не похоже на адрес" in result["failed"][0]["reason"]
    assert (
        "раз в 15 минут, в том числе ночью" in result["note"] and "/connect" not in result["note"]
    )

    # Тот же адрес ещё раз не дублируется — обновляется имя. Список виден модели в контексте.
    llm.call(("add_mail_contacts", {"contacts": [{"name": "Виталий (шеф)", "email": VITALY}]}))
    llm.say("Этот адрес уже был, обновил имя.")
    await tg.text("запиши ещё раз виталия как шефа")
    assert llm.tool_results()[-1]["already_added"] == [{"name": "Виталий (шеф)", "email": VITALY}]
    assert len(await stored(deps)) == 2
    system = llm.context()
    assert (
        f"Важные отправители почты: Иванов Виталий <{VITALY}>; Бухгалтерия <buh@firm.ru>." in system
    )

    # Убрать можно по имени в любой форме или по адресу.
    llm.call(("remove_mail_contacts", {"contacts": ["Виталия", "BUH@firm.ru", "Петров"]}))
    llm.say("Убрал двоих, Петрова в списке не было.")
    await tg.text("убери Виталия и бухгалтерию из важных, и Петрова")
    removed = llm.tool_results()[-1]
    assert [c["email"] for c in removed["removed"]] == [VITALY, "buh@firm.ru"]
    assert removed["not_found"] == ["Петров"] and removed["contacts_left"] == []


async def test_contacts_limit_and_missing_google(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        for number in range(contacts.CONTACT_LIMIT):
            await contacts.add(session, USER_ID, f"Человек {number}", f"p{number}@example.com")
        with pytest.raises(contacts.ContactLimit):
            await contacts.add(session, USER_ID, "Лишний", "extra@example.com")
        await contacts.remove(
            session, USER_ID, (await contacts.list_contacts(session, USER_ID))[0].id
        )
        await session.commit()

    llm.call(
        (
            "add_mail_contacts",
            {"contacts": [{"name": "А", "email": "a@example.com"}, {"email": "b@example.com"}]},
        )
    ).say("Одного записал, второй не поместился.")
    await tg.text("добавь ещё двоих")
    result = llm.tool_results()[-1]
    assert [c["email"] for c in result["added"]] == ["a@example.com"]
    assert (
        "это предел" in result["failed"][0]["reason"]
        and "/contacts" in result["failed"][0]["reason"]
    )
    # Google у этого пользователя не подключён — об этом сказано сразу.
    assert "Google не подключён" in result["note"]
    assert await jobs.forward_contact_mail(deps) == 0


async def test_contacts_screen_and_command(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, connected_user: User
) -> None:
    await tg.text("/contacts")
    assert "Важных отправителей пока нет" in telegram.last_text
    assert telegram.of("SendMessage")[-1].reply_markup is None

    await tg.text(f"/contacts Иванов Виталий - {VITALY}")
    report, screen = telegram.of("SendMessage")[-2:]
    assert report.text == f"✅ Записал: Иванов Виталий — {VITALY}"
    assert f"• Иванов Виталий — {VITALY}" in screen.text and "в том числе ночью" in screen.text
    assert "Google не подключён" not in screen.text
    (remove,) = buttons(screen)
    assert remove.text == "❌ Иванов Виталий"
    assert llm.requests == []  # командой отправитель записывается без модели

    await tg.text("/contacts Иванов без адреса")
    assert "Не вижу адреса почты" in telegram.last_text
    await tg.text("/settings")
    assert "✉️ Важные отправители: 1 — /contacts" in telegram.last_text

    llm.call(("get_screen", {"screen": "contacts"})).say("Вот список.")
    await tg.text("покажи важных отправителей")
    assert f"• Иванов Виталий — {VITALY}" in telegram.last_text

    await tg.click(remove.callback_data)
    assert "пока нет" in telegram.last_text and await stored(deps) == []
    await tg.click(ContactCb(contact_id=999).pack())  # уже удалён — не ошибка


# --- пересылка писем ---


async def test_new_unread_letter_from_a_contact_is_forwarded_once(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, google: FakeGoogle, llm: FakeLLM,
    connected_user: User,
) -> None:  # fmt: skip
    await add_contact(deps, "Иванов Виталий", VITALY)
    now = utcnow()
    google.add_message(
        f"Vitaly I. <{VITALY.upper()}>", "Договор <срочно>", "Привет! Высылаю договор, посмотри",
        body=SECRET, date=now - dt.timedelta(minutes=5),
    )  # fmt: skip
    # Эти письма пересылать не нужно: чужой адрес, похожий адрес, прочитанное и старое.
    google.add_message("Спам <promo@shop.example>", "Скидки", "Купи", date=now)
    google.add_message(f"Чужой <x.{VITALY}>", "Подделка", "Я не Виталий", date=now)
    google.add_message(f"В. <{VITALY}>", "Прочитанное", "Уже открыто", date=now, unread=False)
    google.add_message(
        f"В. <{VITALY}>", "Старое", "Пришло до добавления", date=now - dt.timedelta(hours=3)
    )

    assert await jobs.forward_contact_mail(deps) == 1
    text = telegram.last_text
    assert text.startswith("✉️ <b>Письмо от важного отправителя</b>")
    # Имя — как его записал пользователь, рядом адрес, тема и начало письма.
    assert f"<b>Иванов Виталий</b> · {VITALY}" in text
    assert "<b>Договор &lt;срочно&gt;</b>" in text and "Привет! Высылаю договор, посмотри" in text
    for foreign in ("Скидки", "Подделка", "Прочитанное", "Старое", SECRET):
        assert foreign not in text
    # Текст писем бот не скачивает: все запросы к Gmail — только за заголовками.
    listing = [r for r in google.requests if r.url.path.endswith("/messages")][-1]
    assert listing.url.params["q"] == f"in:inbox is:unread from:({VITALY})"
    fetched = [r for r in google.requests if "/messages/" in r.url.path]
    assert fetched and all(r.url.params["format"] == "metadata" for r in fetched)

    # Повторно то же письмо не приходит; следующее — приходит.
    assert await jobs.forward_contact_mail(deps) == 0
    google.add_message(f"В. <{VITALY}>", "Ещё одно", "Забыл приложить файл", date=utcnow())
    assert await jobs.forward_contact_mail(deps) == 1
    assert "Ещё одно" in telegram.last_text and "Договор" not in telegram.last_text

    # Пересланное письмо — часть разговора.
    llm.say("Виталий пишет, что забыл приложить файл.")
    await tg.text("что он написал?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("Забыл приложить файл" in note for note in notes)


async def test_letters_come_at_night_and_without_other_mail_alerts(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_contact(deps, "Иванов Виталий", VITALY)
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        # Сейчас у пользователя тихие часы, а обычные уведомления о письмах выключены.
        # Окно — вокруг «сейчас»: «00:00-23:59» не накрывает последнюю минуту суток.
        now = users.now_for(stored_user)
        around = f"{now - dt.timedelta(hours=1):%H:%M}-{now + dt.timedelta(hours=1):%H:%M}"
        users.set_quiet_hours(stored_user, around, None)
        stored_user.mail_alerts_enabled = False
        await session.commit()
        assert users.in_quiet_hours(stored_user)
    google.add_message(f"В. <{VITALY}>", "Срочно", "Позвони мне", date=utcnow(), important=True)

    assert await jobs.check_important_mail(deps) == 0
    assert await jobs.forward_contact_mail(deps) == 1
    assert "Позвони мне" in telegram.last_text


async def test_contact_letter_is_not_repeated_as_an_important_one(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_contact(deps, "Иванов Виталий", VITALY)
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        stored_user.mail_alert_cursor = utcnow() - dt.timedelta(hours=1)
        users.set_quiet_hours(stored_user, "off", None)
        await session.commit()
    now = utcnow()
    google.add_message(f"В. <{VITALY}>", "От Виталия", "Привет", date=now, important=True)
    google.add_message("Банк <bank@example.com>", "Списание", "12 000 ₽", date=now, important=True)

    assert await jobs.forward_contact_mail(deps) == 1
    assert await jobs.check_important_mail(deps) == 1
    forwarded, important = telegram.texts[-2:]
    assert "От Виталия" in forwarded and "Списание" not in forwarded
    # Gmail пометил важными оба письма, но письмо Виталия во втором сообщении не повторяется.
    assert "Списание" in important and "От Виталия" not in important


async def test_several_letters_come_in_one_message_oldest_first(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_contact(deps, "Иванов Виталий", VITALY)
    await add_contact(deps, "", "buh@firm.ru")
    now = utcnow()
    for number in range(6):
        google.add_message(
            f"В. <{VITALY}>",
            f"Письмо {number}",
            "текст",
            date=now - dt.timedelta(minutes=30 - number),
        )
    google.add_message("Бухгалтерия <buh@firm.ru>", "Счёт", "Во вложении", date=now)

    assert await jobs.forward_contact_mail(deps) == 1
    text = telegram.last_text
    assert text.startswith("✉️ <b>Письма от важных людей</b>")
    assert text.index("Письмо 0") < text.index("Письмо 4") and "Письмо 5" not in text
    assert "…и ещё 2 — /mail" in text
    assert await jobs.forward_contact_mail(deps) == 0  # все семь писем учтены

    # У отправителя без записанного имени показывается один адрес, без повтора.
    google.add_message("Бухгалтерия <buh@firm.ru>", "Акт сверки", "Подпишите", date=utcnow())
    assert await jobs.forward_contact_mail(deps) == 1
    assert telegram.last_text.split("\n\n")[1].startswith("buh@firm.ru\n<b>Акт сверки</b>")


async def test_undelivered_letter_is_sent_next_time(
    deps: Deps, telegram: FakeTelegram, google: FakeGoogle, connected_user: User
) -> None:
    await add_contact(deps, "Иванов Виталий", VITALY)
    google.add_message(f"В. <{VITALY}>", "Важное", "Не потеряйся", date=utcnow())
    telegram.blocked = {USER_ID}
    assert await jobs.forward_contact_mail(deps) == 0
    telegram.blocked = set()
    assert await jobs.forward_contact_mail(deps) == 1
    assert "Не потеряйся" in telegram.last_text
