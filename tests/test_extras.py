"""Идеи для разработчиков, присланные фото и документы, поиск в интернете и подписки."""

from __future__ import annotations

import asyncio
import datetime as dt
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from pypdf import PdfWriter
from sqlalchemy import func, select

from app import files
from app.bot.handlers import files as file_handlers
from app.bot.handlers.feedback import IDEA_PROMPT, LIMIT_REACHED, THANKS
from app.bot.keyboards import BTN_IDEA, SubscriptionCb
from app.config import Settings
from app.db.models import (
    ChatMessage,
    Feedback,
    PendingAction,
    User,
    WebSearchLog,
    WebSubscription,
)
from app.deps import Deps
from app.files import Attachment, UnsupportedFile, read_attachment
from app.llm.agent import NO_CAPTION, user_content, user_text_for_history
from app.llm.tools.registry import ToolLimits
from app.llm.websearch import Source, WebAnswer, clean_answer, pick_sources
from app.scheduler import jobs
from app.services import feedback, web
from app.services.users import now_for
from tests.conftest import ADMIN_ID, USER_ID, FakeLLM, FakeSearch, FakeTelegram, UpdateFactory

S22 = "Сколько стоит новый Samsung Galaxy S22 Ultra"


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def count(deps: Deps, model: Any) -> int:
    async with deps.db.session() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


# --- идеи для разработчиков ---


async def test_idea_reaches_developers_and_their_reply_comes_back(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.text("/idea Добавьте учёт <воды>")

    (to_admin,) = telegram.sent_to(ADMIN_ID)
    assert "Добавьте учёт &lt;воды&gt;" in to_admin.text  # текст пользователя экранирован
    assert "Иван @ivan" in to_admin.text and str(USER_ID) in to_admin.text
    assert telegram.last_text == THANKS

    async with deps.db.session() as session:
        item = (await session.scalars(select(Feedback))).one()
    delivery_id = item.deliveries[str(ADMIN_ID)]
    assert item.text == "Добавьте учёт <воды>" and item.answered_at is None

    # Разработчик отвечает на сообщение с идеей — ответ уходит автору.
    telegram.clear()
    await tg.text("Сделаем на следующей неделе", user_id=ADMIN_ID, reply_to=delivery_id)
    (to_user,) = telegram.sent_to(USER_ID)
    assert "Ответ разработчиков" in to_user.text and "Сделаем на следующей неделе" in to_user.text
    assert "Добавьте учёт" in to_user.text  # напоминание, на что это ответ
    assert "Ответ отправлен" in telegram.last_text
    async with deps.db.session() as session:
        assert (await session.scalars(select(Feedback))).one().answered_at is not None

    # Тот, кого убрали из разработчиков, писать пользователям от имени бота уже не может.
    deps.settings.admin_user_ids = []
    telegram.clear()
    llm.say("Привет!")
    await tg.text("И ещё кое-что", user_id=ADMIN_ID, reply_to=delivery_id)
    assert telegram.sent_to(USER_ID) == [] and telegram.last_text == "Привет!"


async def test_developer_passes_the_allow_list_and_anyone_can_learn_their_id(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/id")
    assert telegram.last_text == f"Твой Telegram ID: <code>{USER_ID}</code>"

    # Бот закрыт списком приглашённых: разработчик в него входит и так, а чужому бот
    # называет его ID — с ним владельцу проще добавить человека.
    deps.settings.allowed_user_ids = [USER_ID]
    await tg.text("/ideas", user_id=ADMIN_ID)
    assert "Обращений пока нет" in telegram.last_text
    await tg.text("привет", user_id=555)
    assert (
        "только для приглашённых" in telegram.last_text and "<code>555</code>" in telegram.last_text
    )


async def test_idea_button_asks_and_takes_the_reply(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.text(BTN_IDEA)
    prompt = telegram.of("SendMessage")[-1]
    assert prompt.text.startswith(IDEA_PROMPT) and prompt.reply_markup.force_reply is True
    assert await count(deps, Feedback) == 0

    await tg.text("Хочу тёмную тему", reply_to=77, reply_to_text=f"{IDEA_PROMPT} или замечание…")
    assert "Хочу тёмную тему" in telegram.sent_to(ADMIN_ID)[0].text
    assert telegram.last_text == THANKS
    assert llm.requests == []  # это не разговор с ассистентом — модель не вызывалась


async def test_assistant_passes_an_idea_said_in_conversation(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(("send_feedback", {"text": "Нужен общий список покупок для семьи"}))
    llm.say("Спасибо, передал разработчикам!")
    await tg.text("передай разработчикам, что нужен общий список покупок для семьи")

    assert llm.tool_results()[-1]["status"] == "sent"
    assert "общий список покупок" in telegram.sent_to(ADMIN_ID)[0].text
    assert telegram.sent_to(USER_ID)[-1].text == "Спасибо, передал разработчикам!"


async def test_ideas_have_a_daily_limit(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    async with deps.db.session() as session:
        for number in range(feedback.DAILY_LIMIT):
            await feedback.add(session, USER_ID, f"идея {number}")
        await session.commit()

    await tg.text("/idea ещё одна")
    assert telegram.last_text == LIMIT_REACHED and telegram.sent_to(ADMIN_ID) == []

    llm.call(("send_feedback", {"text": "и ещё одна"})).say("Сегодня больше не получится.")
    await tg.text("передай разработчикам ещё одну идею")
    assert "предел" in llm.tool_results()[-1]["error"]
    assert await count(deps, Feedback) == feedback.DAILY_LIMIT


async def test_idea_is_kept_when_a_developer_is_unreachable(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    deps.settings.admin_user_ids = []
    await tg.text("/idea Сделайте экспорт заметок")
    assert telegram.last_text == THANKS
    async with deps.db.session() as session:
        assert (await session.scalars(select(Feedback))).one().deliveries is None


async def test_developer_commands_are_closed_for_users(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, user: User
) -> None:
    await tg.text("/idea Добавьте учёт воды")
    for command in ("/ideas", "/costs"):
        await tg.text(command)
        assert "только разработчикам" in telegram.last_text

    await tg.text("/ideas", user_id=ADMIN_ID)
    assert "Добавьте учёт воды" in telegram.last_text and "Иван" in telegram.last_text

    async with deps.db.session() as session:
        await web.log_search(session, USER_ID, S22, "button", 0.19)
        await web.log_search(session, USER_ID, S22, "subscription", 0.21)
        await session.commit()
    await tg.text("/costs", user_id=ADMIN_ID)
    assert "За сутки: 2 на 0.40 ₽ — поиск в интернете 2 на 0.40 ₽" in telegram.last_text


# --- разбор файлов ---


def make_docx(path: Path, paragraphs: list[str], cells: list[str] | None = None) -> None:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    if cells:
        row = "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in cells)
        body += f"<w:tbl><w:tr>{row}</w:tr></w:tbl>"
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)


def make_pdf(path: Path, lines: list[str]) -> None:
    """Минимальный PDF с текстовым слоем."""
    text = " ".join(f"({line}) Tj 0 -16 Td" for line in lines)
    stream = f"BT /F1 12 Tf 72 720 Td {text} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(out)


def make_scan(path: Path) -> None:
    """PDF без текстового слоя — как скан."""
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with path.open("wb") as out:
        writer.write(out)


def test_text_is_extracted_from_documents_locally(tmp_path: Path) -> None:
    docx = tmp_path / "d.docx"
    make_docx(docx, ["Договор аренды", "Срок: до 31 декабря"], cells=["Цена", "45 000 ₽"])
    doc = read_attachment(docx, "Договор.docx")
    assert doc.kind == "text" and doc.content_part() is None
    assert doc.text == "Договор аренды\nСрок: до 31 декабря\nЦена\n45 000 ₽"
    assert doc.as_text() == f"[Файл «Договор.docx»]\n{doc.text}"

    pdf = tmp_path / "p.pdf"
    make_pdf(pdf, ["Invoice 2026-118 for consulting services", "Total due: 1250 USD by December 5"])
    parsed = read_attachment(pdf, "invoice.pdf", "application/pdf")
    assert parsed.kind == "text" and "Total due: 1250 USD" in (parsed.text or "")

    note = tmp_path / "n"
    note.write_bytes("молоко, хлеб".encode("cp1251"))  # старая кодировка Windows
    assert read_attachment(note, "список.txt").text == "молоко, хлеб"
    assert read_attachment(note, "без-расширения", "text/plain").text == "молоко, хлеб"


def test_images_and_scans_are_passed_to_the_model_as_is(tmp_path: Path) -> None:
    image = tmp_path / "i"
    image.write_bytes(b"\x89PNG-data")
    picture = read_attachment(image, "афиша.png")
    assert picture.kind == "image" and picture.mime == "image/png"
    assert picture.content_part() == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,iVBORy1kYXRh"},
    }

    scan = tmp_path / "s.pdf"
    make_scan(scan)
    scanned = read_attachment(scan, "скан.pdf")
    assert scanned.kind == "pdf" and scanned.as_text() is None
    part = scanned.content_part()
    assert part is not None and part["type"] == "file" and part["file"]["filename"] == "скан.pdf"
    assert part["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_unreadable_files_are_refused_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"PK\x03\x04 not really")
    with pytest.raises(UnsupportedFile, match="пока не читаю"):
        read_attachment(path, "таблица.xlsx")
    with pytest.raises(UnsupportedFile, match="docx или PDF"):
        read_attachment(path, "старый.doc")
    with pytest.raises(UnsupportedFile, match="повреждён"):
        read_attachment(path, "битый.docx")
    with pytest.raises(UnsupportedFile, match="такого формата"):
        read_attachment(path, "снимок.heic", "image/heic")
    path.write_bytes(b"   \n")
    with pytest.raises(UnsupportedFile, match="нет текста"):
        read_attachment(path, "пусто.txt")

    scan = tmp_path / "s.pdf"
    make_scan(scan)
    monkeypatch.setattr(files, "MAX_NATIVE_PDF_BYTES", 10)
    with pytest.raises(UnsupportedFile, match="слишком большой"):
        read_attachment(scan, "скан.pdf")
    monkeypatch.setattr(files, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(UnsupportedFile, match="как фото"):
        read_attachment(scan, "огромное.png")


def test_long_document_is_cut_and_history_keeps_only_an_excerpt(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    path.write_text("я" * (files.MAX_TEXT_CHARS + 500), encoding="utf-8")
    doc = read_attachment(path, "big.txt")
    assert doc.truncated and len(doc.text or "") == files.MAX_TEXT_CHARS
    assert "документ обрезан" in (doc.as_text() or "")

    image = Attachment(kind="image", name="фото.jpg", data=b"12345", mime="image/jpeg")
    content = user_content("что здесь?", [doc, image])
    assert isinstance(content, list) and [part["type"] for part in content] == ["text", "image_url"]
    assert content[0]["text"].startswith("что здесь?\n\n[Файл «big.txt»]")

    # В историю диалога не попадают ни картинки, ни длинные тексты.
    kept = user_text_for_history("что здесь?", [doc, image])
    assert len(kept) < files.HISTORY_TEXT_CHARS + 200 and "base64" not in kept
    assert "[пользователь прислал изображение «фото.jpg»]" in kept
    # Текстовый документ уходит обычной строкой — её поймёт любая модель.
    assert isinstance(user_content("", [read_attachment(path, "big.txt")]), str)


# --- фото и документы в боте ---


async def test_photo_is_shown_to_the_model_but_not_stored(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    telegram.files["photo1"] = b"\xff\xd8 big photo"
    telegram.files["photo1-small"] = b"\xff\xd8 preview"
    llm.say("На афише концерт 5 декабря в 19:00. Добавить в календарь?")
    await tg.photo("photo1")

    content = llm.said(0)["content"]
    assert content[0] == {"type": "text", "text": NO_CAPTION}
    # Берётся самый большой размер фото: на нём читается мелкий текст.
    assert content[1]["image_url"]["url"] == "data:image/jpeg;base64,/9ggYmlnIHBob3Rv"
    assert telegram.last_text.startswith("На афише концерт")

    llm.say("Готово")
    await tg.text("спасибо, не надо")
    earlier = llm.requests[1]["messages"][1]["content"]
    assert earlier == "[пользователь прислал изображение «фото.jpg»]"
    async with deps.db.session() as session:
        stored = (await session.scalars(select(ChatMessage))).all()
    assert all("base64" not in str(row.payload) for row in stored)


async def test_document_text_and_caption_reach_the_model(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    tmp_path: Path,
) -> None:  # fmt: skip
    docx = tmp_path / "d.docx"
    make_docx(docx, ["Купить: молоко, хлеб, сыр"])
    telegram.files["doc1"] = docx.read_bytes()
    llm.call(("add_to_shopping_list", {"items": [{"title": "молоко"}, {"title": "хлеб"}]}))
    llm.say("Добавил молоко и хлеб.")
    await tg.document("doc1", "Список.docx", caption="занеси в покупки")

    content = llm.said(0)["content"]
    assert content == "занеси в покупки\n\n[Файл «Список.docx»]\nКупить: молоко, хлеб, сыр"
    assert [item["title"] for item in llm.tool_results()[-1]["added"]] == ["Молоко", "Хлеб"]
    assert telegram.last_text == "Добавил молоко и хлеб."


async def test_album_is_handled_as_one_message(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(file_handlers, "ALBUM_WAIT", 0.2)
    telegram.files |= {"p1": b"one", "p2": b"two"}
    llm.say("На обоих фото чеки из магазина.")
    await asyncio.gather(
        tg.photo("p1", caption="что на фото?", album="g1"), tg.photo("p2", album="g1")
    )

    assert len(llm.requests) == 1
    content = llm.said(0)["content"]
    assert [part["type"] for part in content] == ["text", "image_url", "image_url"]
    assert content[0]["text"] == "что на фото?"
    assert deps.albums == {}


async def test_unsupported_and_oversized_files_do_not_reach_the_model(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    telegram.files["x1"] = b"PK\x03\x04"
    await tg.document("x1", "Отчёт.xlsx", caption="посчитай итог")
    assert "пока не читаю" in telegram.last_text and "PDF, Word" in telegram.last_text

    await tg.document("x2", "Фильм.pdf", size=30 * 1024 * 1024)
    assert "больше 20 МБ" in telegram.last_text

    telegram.files["x3"] = b"%PDF-1.4 garbage"
    await tg.document("x3", "Битый.pdf")
    assert "Не получилось" in telegram.last_text
    assert llm.requests == []


async def test_yes_under_a_photo_is_not_taken_as_a_confirmation(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    llm.call(("offer_web_search", {"query": S22})).say("Могу посмотреть в интернете.")
    await tg.text("сколько стоит s22 ultra?")
    telegram.files["photo1"] = b"jpeg"
    llm.say("На фото коробка от телефона.")
    await tg.photo("photo1", caption="да")
    # Подпись «да» к фото — новая реплика, а не согласие на платный поиск.
    assert search.requests == [] and telegram.last_text == "На фото коробка от телефона."


# --- поиск в интернете ---


def test_answer_is_cleaned_and_sources_follow_citations() -> None:
    raw = "Цена — 57 990 ₽ [2][3].\nБ/у от 26 990 ₽ ([Авито](https://avito.ru/x)) [1] ."
    assert clean_answer(raw) == "Цена — 57 990 ₽.\nБ/у от 26 990 ₽."

    def cite(title: str | None, url: str) -> Any:
        return SimpleNamespace(url_citation=SimpleNamespace(title=title, url=url))

    found = [
        cite("Авито", "https://avito.ru/x"),
        cite("DNS", "https://www.dns-shop.ru/a"),
        cite(None, "https://www.dns-shop.ru/b"),
        cite("Не упомянут", "https://example.com/"),
    ]
    sources = pick_sources(raw, found)
    # Порядок — как в тексте; второй адрес того же сайта и неупомянутый источник отброшены.
    assert [s.domain for s in sources] == ["dns-shop.ru", "avito.ru"]
    assert sources[0].title == "DNS"
    # Сносок в тексте нет — берутся первые источники из списка, не больше трёх.
    plain = pick_sources("Цена — 57 990 ₽.", [*found, {"url_citation": {"url": "https://a.ru/1"}}])
    assert [s.domain for s in plain] == ["avito.ru", "dns-shop.ru", "example.com"]
    assert Source("t", "https://www.mvideo.ru/p?q=1").domain == "mvideo.ru"


async def ask_about_price(tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM) -> list[Any]:
    """Пользователь спрашивает цену, ассистент предлагает кнопку поиска. Возвращает кнопки."""
    llm.call(("offer_web_search", {"query": S22})).say("Точной цены не знаю — могу посмотреть.")
    await tg.text("сколько стоит s22 ultra?")
    return buttons(telegram.of("SendMessage")[-1])


async def test_search_runs_only_after_the_button_is_pressed(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    yes, no = await ask_about_price(tg, telegram, llm)
    assert (yes.text, no.text) == ("🔎 Посмотреть в интернете", "Не надо")
    assert llm.tool_results()[-1]["status"] == "button_shown"
    assert search.requests == [] and await count(deps, WebSearchLog) == 0  # пока бесплатно

    telegram.clear()
    await tg.click(yes.callback_data)
    assert telegram.texts[0] == "🔎 Ищу в интернете…"
    answer = telegram.texts[-1]
    assert answer.startswith(f"🔎 <b>{S22}</b>")
    assert "от 57 990 ₽, б/у — от 26 990 ₽." in answer and "[1]" not in answer
    assert '<a href="https://www.dns-shop.ru/product/s22-ultra/">dns-shop.ru</a>' in answer

    (request,) = search.requests
    assert request["model"] == "perplexity/sonar" and request["extra_body"] is None
    assert request["messages"][1] == {"role": "user", "content": S22}
    async with deps.db.session() as session:
        logged = (await session.scalars(select(WebSearchLog))).one()
        assert (logged.source, logged.cost, logged.user_id) == ("button", 0.19, USER_ID)

    # Найденное остаётся в разговоре: следующий вопрос модель видит вместе с ответом.
    llm.say("Это цена нового телефона.")
    await tg.text("а это за новый?")
    seen = [m.get("content") for m in llm.requests[-1]["messages"] if m["role"] == "assistant"]
    assert any("57 990" in (text or "") for text in seen)

    # Повторное нажатие той же кнопки второй раз поиск не запускает.
    await tg.click(yes.callback_data)
    assert len(search.requests) == 1


async def test_search_can_be_declined_or_confirmed_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    _, no = await ask_about_price(tg, telegram, llm)
    await tg.click(no.callback_data)
    assert "искать не буду" in telegram.last_text and search.requests == []

    await ask_about_price(tg, telegram, llm)
    await tg.text("не надо")
    assert "искать не буду" in telegram.last_text and search.requests == []

    await ask_about_price(tg, telegram, llm)
    await tg.text("да, посмотри")
    assert len(search.requests) == 1 and "57 990" in telegram.last_text
    assert await count(deps, WebSearchLog) == 1


SUSHI = "Где поесть суши в Токио"


async def test_obvious_question_is_searched_right_away(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    # Из вопроса ясно, что человек ждёт сведений из сети: кнопки нет, поиск идёт сразу.
    llm.call(("search_web", {"query": SUSHI})).say("Сейчас посмотрю в интернете.")
    await tg.text("где можно поесть суши?")
    said, found = telegram.of("SendMessage")[-2:]
    assert said.text == "Сейчас посмотрю в интернете." and said.reply_markup is None
    assert found.text.startswith(f"🔎 <b>{SUSHI}</b>") and "dns-shop.ru" in found.text
    assert llm.tool_results()[-1]["status"] == "searching"
    (request,) = search.requests
    assert request["messages"][1] == {"role": "user", "content": SUSHI}
    async with deps.db.session() as session:
        logged = (await session.scalars(select(WebSearchLog))).one()
        assert (logged.source, logged.cost, logged.query) == ("auto", 0.19, SUSHI)
        # Вопроса с кнопками не было: подтверждать нечего.
        assert (await session.scalars(select(PendingAction))).all() == []

    # Найденное остаётся в разговоре: следующий вопрос модель видит вместе с ним.
    llm.say("Это рядом с вокзалом.")
    await tg.text("а где это?")
    seen = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any(f"посмотреть в интернете «{SUSHI}». Найдено:" in text for text in seen)

    # Один вопрос — один поиск: второй вызов в том же ответе не запускается.
    llm.call(("search_web", {"query": SUSHI}), ("search_web", {"query": S22})).say("Ищу.")
    await tg.text("суши и телефон")
    assert "уже запущен" in llm.tool_results()[-1]["error"] and len(search.requests) == 2


async def test_search_started_by_the_assistant_takes_one_request_to_the_model(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    deps.agent._quick_replies = True
    llm.call(("search_web", {"query": SUSHI, "finished": True, "reply": "Ищу в интернете."}))
    await tg.text("где можно поесть суши?")
    assert [m.text[:16] for m in telegram.of("SendMessage")[-2:]] == [
        "Ищу в интернете.", "🔎 <b>Где поесть ",
    ]  # fmt: skip
    assert len(llm.requests) == 1 and len(search.requests) == 1


async def test_search_without_a_button_respects_the_limit_and_failures(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    # Сбой поиска: человек узнаёт об этом, попытка не считается и остаётся в истории.
    search.error = openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test"))
    llm.call(("search_web", {"query": SUSHI})).say("Ищу.")
    await tg.text("где поесть суши?")
    assert telegram.last_text.startswith("⚠️ Не получилось посмотреть в интернете")
    assert await count(deps, WebSearchLog) == 0
    search.error = None
    attempts = len(search.requests)  # дальше до платного запроса дело дойти не должно

    # Предел общий для поисков по кнопке и без неё, и проверяет его код, а не модель.
    deps.settings.web_search_daily_limit = 2
    deps.agent._limits = ToolLimits(web_search_daily_limit=2)
    async with deps.db.session() as session:
        await web.log_search(session, USER_ID, "раз", "button", 0.2)
        await web.log_search(session, USER_ID, "два", "auto", 0.2)
        await session.commit()
    llm.call(("search_web", {"query": SUSHI})).say("На сегодня поиски закончились.")
    await tg.text("где поесть суши?")
    assert "не больше 2 в сутки" in llm.tool_results()[-1]["error"]
    assert telegram.last_text == "На сегодня поиски закончились."
    assert len(search.requests) == attempts

    # Поиск выключен владельцем — не запускается и так.
    deps.agent._limits = ToolLimits(web_search_enabled=False)
    llm.call(("search_web", {"query": SUSHI})).say("Поиск выключен.")
    await tg.text("где поесть суши?")
    assert "выключен" in llm.tool_results()[-1]["error"] and len(search.requests) == attempts
    # По умолчанию в сутки доступно двадцать поисков.
    assert Settings.model_fields["web_search_daily_limit"].default == 20
    assert ToolLimits().web_search_daily_limit == 20


async def test_search_has_a_daily_limit_per_user(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    deps.settings.web_search_daily_limit = 2
    async with deps.db.session() as session:
        await web.log_search(session, USER_ID, "раз", "button", 0.2)
        await web.log_search(session, USER_ID, "два", "auto", 0.2)
        # Сводки по подпискам в суточный лимит кнопки не входят.
        await web.log_search(session, USER_ID, "три", "subscription", 0.2)
        await session.commit()
    yes, _ = await ask_about_price(tg, telegram, llm)
    await tg.click(yes.callback_data)
    assert "не больше 2 в сутки" in telegram.last_text and search.requests == []


async def test_failed_search_is_reported_and_not_counted(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    search.error = openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test"))
    yes, _ = await ask_about_price(tg, telegram, llm)
    await tg.click(yes.callback_data)
    assert "Поиск в интернете сейчас недоступен" in telegram.last_text
    assert await count(deps, WebSearchLog) == 0


async def test_search_can_be_switched_off_by_the_owner(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    deps.agent._limits = ToolLimits(web_search_enabled=False)
    llm.call(
        ("offer_web_search", {"query": S22}),
        ("create_web_subscription", {"query": S22, "time": "19:00"}),
    ).say("Поиск в интернете на этом боте выключен.")
    await tg.text("сколько стоит s22 ultra?")
    assert [r["error"] for r in llm.tool_results()] == [
        "поиск в интернете на этом боте выключен"
    ] * 2
    assert len(telegram.of("SendMessage")) == 1  # кнопки нет
    assert await count(deps, WebSubscription) == 0

    # Кнопка, оставшаяся с прежних времён, тоже ничего не запускает.
    deps.agent._limits = ToolLimits()
    yes, _ = await ask_about_price(tg, telegram, llm)
    deps.settings.web_search_enabled = False
    await tg.click(yes.callback_data)
    assert "выключен" in telegram.last_text and search.requests == []
    assert await jobs.send_web_subscriptions(deps) == 0


# --- подписки на сводки ---


async def add_subscription(deps: Deps, user: User, **fields: Any) -> int:
    """Подписка, время которой наступило прямо сейчас."""
    values = {"query": S22, "time": now_for(user).strftime("%H:%M"), "repeat": "daily"} | fields
    async with deps.db.session() as session:
        item = WebSubscription(user_id=user.id, **values)
        session.add(item)
        await session.commit()
        return item.id


async def test_subscription_is_created_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, search: FakeSearch,
    user: User,
) -> None:  # fmt: skip
    args = {"query": "Цена Samsung Galaxy S22 Ultra", "time": "19:00", "repeat": "daily"}
    llm.call(("create_web_subscription", args)).say("Буду присылать каждый день в 19:00.")
    await tg.text("говори мне в 19:00 стоимость samsung s22 ultra, ежедневно")
    result = llm.tool_results()[-1]
    assert result["status"] == "created" and result["subscription"]["repeat_title"] == "каждый день"
    assert search.requests == []  # сам поиск — только в назначенное время

    # Тот же запрос ещё раз меняет время и повтор, а не заводит вторую подписку.
    llm.call(("create_web_subscription", args | {"time": "8:30", "repeat": "weekdays"})).say("Ок")
    await tg.text("лучше по будням в 8:30")
    assert llm.tool_results()[-1]["status"] == "updated"
    async with deps.db.session() as session:
        item = (await session.scalars(select(WebSubscription))).one()
        assert (item.time, item.repeat, item.weekday) == ("08:30", "weekdays", None)

    llm.call(("create_web_subscription", args | {"time": "25:00"})).say("Не понял время.")
    await tg.text("а теперь в 25:00")
    assert "error" in llm.tool_results()[-1]


async def test_subscriptions_are_limited_listed_and_deleted(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    limit = deps.settings.web_subscription_limit
    queries = ["Курс доллара", "Цена биткоина", "Новости Токио", "Погода на Марсе"]
    for query in queries:
        llm.call(("create_web_subscription", {"query": query, "time": "09:00"})).say("Ок")
        await tg.text(f"каждый день в 9 присылай: {query}")
    assert (
        "предел" in llm.tool_results()[-1]["error"] and "/subs" in llm.tool_results()[-1]["error"]
    )
    assert await count(deps, WebSubscription) == limit == 3

    llm.call(("list_web_subscriptions", {})).say("У тебя три подписки.")
    await tg.text("какие у меня подписки?")
    listed = llm.tool_results()[-1]
    assert (listed["count"], listed["limit"]) == (3, 3)
    first_id = listed["subscriptions"][0]["id"]

    llm.call(("delete_web_subscription", {"subscription_id": first_id})).say("Удалил.")
    await tg.text("удали первую")
    assert llm.tool_results()[-1]["status"] == "deleted"
    llm.call(("delete_web_subscription", {"subscription_id": first_id})).say("Такой нет.")
    await tg.text("удали её ещё раз")
    assert "не найдена" in llm.tool_results()[-1]["error"]

    # Экран /subs: список и кнопка удаления у каждой подписки.
    await tg.text("/subs")
    screen = telegram.of("SendMessage")[-1]
    assert "09:00, каждый день — Цена биткоина" in screen.text and "до 3" in screen.text
    keys = buttons(screen)
    assert len(keys) == 2 and keys[0].text.startswith("❌ 09:00")
    await tg.click(keys[0].callback_data)
    assert await count(deps, WebSubscription) == 1
    await tg.click(SubscriptionCb(subscription_id=keys[1].callback_data.split(":")[1]).pack())
    assert "пока нет" in telegram.last_text and "в 19:00 сообщай цену" in telegram.last_text

    # Тот же экран открывается и по просьбе словами.
    llm.call(("get_screen", {"screen": "subscriptions"})).say("Вот подписки.")
    await tg.text("покажи мои подписки")
    assert "Подписок на сводки из интернета пока нет" in telegram.last_text


async def test_subscription_digest_is_sent_once_a_day_with_changes(
    deps: Deps, telegram: FakeTelegram, search: FakeSearch, llm: FakeLLM, tg: UpdateFactory,
    user: User,
) -> None:  # fmt: skip
    item_id = await add_subscription(deps, user)
    assert await jobs.send_web_subscriptions(deps) == 1
    text = telegram.last_text
    assert text.startswith(f"🔎 <b>{S22}</b>") and "57 990 ₽" in text and "avito.ru</a>" in text
    assert "В прошлый раз" not in search.requests[0]["messages"][0]["content"]
    async with deps.db.session() as session:
        logged = (await session.scalars(select(WebSearchLog))).one()
        assert (logged.source, logged.cost) == ("subscription", 0.19)

    assert await jobs.send_web_subscriptions(deps) == 0  # сегодня уже присылали
    assert len(search.requests) == 1

    # На следующий день в запрос уходит прошлый ответ — чтобы отметить, что изменилось.
    async with deps.db.session() as session:
        item = await session.get(WebSubscription, item_id)
        assert item is not None and "57 990" in (item.last_answer or "")
        item.last_sent = now_for(user).date() - dt.timedelta(days=1)
        await session.commit()
    search.answer = "Цена снизилась до 54 990 ₽ [1]."
    assert await jobs.send_web_subscriptions(deps) == 1
    system = search.requests[1]["messages"][0]["content"]
    assert "В прошлый раз" in system and "от 57 990 ₽" in system
    assert "54 990" in telegram.last_text

    # Сводка — часть разговора: на «а где дешевле?» модель видит, о чём речь.
    llm.say("Дешевле на Авито.")
    await tg.text("а где дешевле?")
    notes = [m.get("content") for m in llm.requests[-1]["messages"] if m["role"] == "assistant"]
    assert any("54 990" in (note or "") for note in notes)


async def test_subscription_respects_its_days(deps: Deps, search: FakeSearch, user: User) -> None:
    today = now_for(user).date()
    monday = today - dt.timedelta(days=today.weekday())
    weekdays = WebSubscription(repeat="weekdays")
    assert [web.is_day_for(weekdays, monday + dt.timedelta(days=n)) for n in range(7)] == [
        True, True, True, True, True, False, False,
    ]  # fmt: skip
    weekly = WebSubscription(repeat="weekly", weekday=2)
    assert [web.is_day_for(weekly, monday + dt.timedelta(days=n)) for n in (1, 2, 3)] == [
        False, True, False,
    ]  # fmt: skip

    # Еженедельная подписка в «не свой» день и подписка на другое время не срабатывают.
    await add_subscription(deps, user, repeat="weekly", weekday=(today.weekday() + 1) % 7)
    later = (now_for(user) + dt.timedelta(hours=2)).strftime("%H:%M")
    await add_subscription(deps, user, query="Курс доллара", time=later)
    assert await jobs.send_web_subscriptions(deps) == 0 and search.requests == []

    # Подписка, созданная после своего времени, впервые приходит на следующий день.
    async with deps.db.session() as session:
        item, created = await web.subscribe(
            session, USER_ID, query="Курс евро", time="09:00", repeat="weekly",
            today=today, now_time="12:00", limit=5,
        )  # fmt: skip
        assert created and item.last_sent == today and item.weekday == today.weekday()
        with pytest.raises(web.SubscriptionLimit):
            await web.subscribe(
                session, USER_ID, query="Четвёртая", time="09:00", repeat="daily",
                today=today, now_time="08:00", limit=3,
            )  # fmt: skip


async def test_failed_digest_is_explained_and_not_repeated(
    deps: Deps, telegram: FakeTelegram, search: FakeSearch, user: User
) -> None:
    await add_subscription(deps, user)
    search.error = openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test"))
    assert await jobs.send_web_subscriptions(deps) == 0
    assert "Не получилось собрать сводку" in telegram.last_text and S22 in telegram.last_text
    assert await count(deps, WebSearchLog) == 0

    # Повторных попыток в тот же день нет: каждая стоила бы денег.
    search.error = None
    assert await jobs.send_web_subscriptions(deps) == 0 and len(search.requests) == 1


async def test_web_answer_formatting_escapes_everything() -> None:
    from app.bot.formatting import format_web_answer

    answer = WebAnswer(
        text="Цена <b>ниже</b> 50 000 ₽",
        sources=[Source("t", 'https://shop.ru/?a=1&b="2"')],
        cost=None,
    )
    text = format_web_answer("Цена <S22>", answer)
    assert text.startswith("🔎 <b>Цена &lt;S22&gt;</b>")
    assert '<a href="https://shop.ru/?a=1&amp;b=&quot;2&quot;">shop.ru</a>' in text
