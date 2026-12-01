"""«На свободное время»: список занятий, выбор по свободному времени и экран."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app import features
from app.bot import leisure as leisure_view
from app.bot import screens, views
from app.db.models import LeisureItem, User
from app.deps import Deps
from app.llm import prompts
from app.services import leisure
from app.services.leisure import LeisureError
from tests.conftest import USER_ID, FakeLLM, FakeTelegram, UpdateFactory

FILM = "Посмотреть фильм «Дюна»"
PHOTOS = "Разобрать фото из отпуска"
SERIES = "Посмотреть серию «Теда Лассо»"
BOOK = "Дочитать книгу"


def thing(item_id: int, title: str, minutes: int | None) -> LeisureItem:
    return LeisureItem(id=item_id, user_id=1, title=title, minutes=minutes, status=leisure.OPEN)


def labels(method: Any) -> list[str]:
    markup = getattr(method, "reply_markup", None)
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def stored(deps: Deps) -> list[LeisureItem]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(LeisureItem).order_by(LeisureItem.id))).all())


async def add(deps: Deps, title: str, minutes: int | None = None) -> int:
    async with deps.db.session() as session:
        item = await leisure.add(session, USER_ID, title=title, minutes=minutes)
        await session.commit()
        return item.id


def test_choice_starts_with_what_fits_into_the_free_time() -> None:
    items = [
        thing(1, FILM, 150), thing(2, PHOTOS, 40), thing(3, BOOK, None),
        thing(4, SERIES, 60), thing(5, "Пройти урок", 90), thing(6, "Размяться", 10),
    ]  # fmt: skip
    choice = leisure.choose(items, 60)
    # Помещается в час — от самого долгого: ровно час тоже помещается.
    assert [item.id for item in choice.fits] == [4, 2, 6]
    assert [item.id for item in choice.unknown] == [3]
    # Остальное не теряется: оно идёт следом, от самого короткого.
    assert [item.id for item in choice.longer] == [5, 1]
    empty = leisure.choose(items, 5)
    assert empty.fits == [] and len(empty.longer) == 5


async def test_list_keeps_order_and_refuses_nonsense(deps: Deps, user: User) -> None:
    async with deps.db.session() as session:
        first = await leisure.add(session, USER_ID, title=f"  {FILM}  ", minutes=150)
        second = await leisure.add(session, USER_ID, title=BOOK, minutes=None)
        assert (first.title, first.minutes, second.minutes) == (FILM, 150, None)
        assert [i.id for i in await leisure.list_open(session, USER_ID)] == [first.id, second.id]
        for title, minutes, reason in (("   ", 30, "чем заняться"), (FILM, 0, "от минуты"),
                                       (FILM, 24 * 60 + 1, "до суток")):  # fmt: skip
            with pytest.raises(LeisureError, match=reason):
                await leisure.add(session, USER_ID, title=title, minutes=minutes)
        # Чужое и закрытое занятие не находится.
        assert await leisure.get_open(session, USER_ID + 1, first.id) is None
        leisure.close(first, leisure.DONE)
        assert await leisure.get_open(session, USER_ID, first.id) is None
        assert first.closed_at is not None
        for number in range(leisure.LIMIT - 1):
            await leisure.add(session, USER_ID, title=f"Занятие {number}", minutes=None)
        with pytest.raises(LeisureError, match="уже 50"):
            await leisure.add(session, USER_ID, title="Ещё одно", minutes=None)


async def test_assistant_keeps_the_list_and_picks_by_free_time(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    llm.call(
        ("add_leisure", {"title": FILM, "minutes": 150}),
        ("add_leisure", {"title": PHOTOS, "minutes": 40}),
        ("add_leisure", {"title": BOOK}),
    ).say("Записал три занятия на свободное время.")
    await tg.text("на досуге хочу посмотреть «Дюну», разобрать фото и дочитать книгу")
    saved = llm.tool_results()[-3:]
    assert [r["status"] for r in saved] == ["saved"] * 3
    assert saved[0]["item"] == {"id": saved[0]["item"]["id"], "title": FILM, "minutes": 150}
    assert "minutes" not in saved[2]["item"]  # длительность неизвестна — так и записано
    answer = telegram.of("SendMessage")[-1]
    assert labels(answer) == ["🛋 Весь список"]  # кнопка следующего шага открывает список
    film, photos, book = await stored(deps)

    # Занятия с id попадают в контекст: «посмотрел» закрывается одним вызовом.
    llm.call(("list_leisure", {"free_minutes": 60})).say("За час успеешь разобрать фото.")
    await tg.text("у меня есть час, чем заняться?")
    assert (
        f"На свободное время (close_leisure): [{film.id}] {FILM} (150 мин); "
        f"[{photos.id}] {PHOTOS} (40 мин); [{book.id}] {BOOK}."
    ) in llm.context(-2)
    picked = llm.tool_results()[-1]
    assert picked["free_minutes"] == 60
    assert [i["title"] for i in picked["fits"]] == [PHOTOS]
    assert [i["title"] for i in picked["unknown"]] == [BOOK]
    assert [i["title"] for i in picked["longer"]] == [FILM]

    # Без времени — весь список по порядку.
    llm.call(("list_leisure", {})).say("Вот весь список.")
    await tg.text("чем заняться?")
    whole = llm.tool_results()[-1]
    assert whole["count"] == 3 and [i["title"] for i in whole["items"]] == [FILM, PHOTOS, BOOK]

    llm.call(("close_leisure", {"item_id": film.id})).say("Убрал «Дюну» из списка.")
    await tg.text("посмотрел Дюну")
    assert llm.tool_results()[-1] == {"status": "done", "item": picked["longer"][0]}
    assert [i.status for i in await stored(deps)] == ["done", "open", "open"]
    # Закрытого в контексте уже нет, и второй раз его не закрыть.
    llm.call(("close_leisure", {"item_id": film.id, "outcome": "dropped"})).say("Такого нет.")
    await tg.text("и Дюну убери")
    assert FILM not in llm.context(-2) and "error" in llm.tool_results()[-1]
    llm.call(("close_leisure", {"item_id": book.id, "outcome": "dropped"})).say("Убрал.")
    await tg.text("книгу дочитывать не буду")
    assert [i.status for i in await stored(deps)] == ["done", "open", "dropped"]
    # Пустое название модель не запишет.
    llm.call(("add_leisure", {"title": "  \n ", "minutes": 30})).say("Что записать?")
    await tg.text("запиши на свободное время")
    assert "error" in llm.tool_results()[-1] and len(await stored(deps)) == 3


async def test_leisure_is_recorded_in_one_request(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    deps.agent._quick_replies = True
    llm.call(("add_leisure", {"title": FILM, "minutes": 150, "finished": True,
                              "reply": "Записал на свободное время."}))  # fmt: skip
    await tg.text("напомни посмотреть «Дюну», когда будет пара свободных часов")
    assert telegram.last_text == "Записал на свободное время." and len(llm.requests) == 1
    assert [i.title for i in await stored(deps)] == [FILM]


async def test_long_list_is_cut_in_the_context(deps: Deps, user: User) -> None:
    items = [thing(n, f"Занятие {n}", 30 if n == 1 else None) for n in range(1, 19)]
    text = prompts._leisure_line(items)
    assert text.startswith("На свободное время (close_leisure): [1] Занятие 1 (30 мин); [2] Зан")
    assert "[15] Занятие 15; и ещё 3 — list_leisure." in text and "[16]" not in text
    assert prompts._leisure_line(items[:2]).endswith("[2] Занятие 2.")


async def test_screen_lists_things_and_removes_them_in_place(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, user: User
) -> None:
    await tg.text("/freetime")
    assert telegram.last_text == leisure_view.EMPTY
    film = await add(deps, FILM, 150)
    await add(deps, PHOTOS, 40)
    await add(deps, BOOK)
    await add(deps, "Сделать зарядку <b>", 120)
    await tg.text("/freetime")
    screen = telegram.of("SendMessage")[-1]
    assert screen.text.startswith(
        f"🛋 <b>На свободное время</b>\n\n• {FILM} — 2 ч 30 мин\n• {PHOTOS} — 40 мин\n"
        f"• {BOOK}\n• Сделать зарядку &lt;b&gt; — 2 ч\n"
    )
    assert labels(screen)[:2] == ["✅ Посмотреть фильм «Дюна»", "✅ Разобрать фото из отпуска"]
    done = buttons(screen)[0].callback_data
    await tg.click(done)
    refreshed = telegram.of("EditMessageText")[-1]
    assert FILM not in refreshed.text and len(labels(refreshed)) == 3
    assert next(i for i in await stored(deps) if i.id == film).status == leisure.DONE
    # Нажатие на кнопку со старого экрана ничего не ломает.
    await tg.click(done)
    assert telegram.of("AnswerCallbackQuery")[-1].text == "Этого занятия в списке уже нет."
    # Отметка кнопкой остаётся в разговоре: ассистент знает, что это уже сделано.
    llm.say("Отлично.")
    await tg.text("спасибо")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any(f"отметил сделанным занятие на свободное время: «{FILM}»" in n for n in notes)

    # У замороженной функции экран не открывается, и в контексте списка нет.
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        stored_user.frozen_features = {"leisure": None}
        await session.commit()
    await tg.text("/freetime")
    assert "заморожен" in telegram.last_text.lower()
    # Экран по кнопке меню и по просьбе словами тоже не открывается.
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        await screens.send_screen(deps, session, stored_user, "leisure")
    assert "заморожен" in telegram.last_text.lower() and PHOTOS not in telegram.last_text
    llm.say("Хорошо.")
    await tg.text("привет")
    assert "close_leisure" not in llm.context(-1) and PHOTOS not in llm.context(-1)


async def test_bot_never_mentions_leisure_on_its_own(deps: Deps, user: User) -> None:
    """Занятия всплывают только по вопросу: ни утром, ни вечером бот о них не говорит."""
    await add(deps, FILM, 150)
    async with deps.db.session() as session:
        stored_user = await session.get(User, USER_ID)
        assert stored_user is not None
        morning = await views.morning(deps, session, stored_user)
        evening, _ = await views.evening_summary(session, stored_user)
        plan, _ = await views.tomorrow_plan(deps, session, stored_user)
    assert "Дюна" not in morning + evening + plan


def test_leisure_is_a_regular_feature() -> None:
    feature = features.BY_KEY["leisure"]
    assert (feature.title, feature.opt_in) == ("На свободное время", False)
    assert feature.tools == ("add_leisure", "list_leisure", "close_leisure")
    assert features.owner_of_command("freetime") is feature
    assert [leisure_view.duration(m) for m in (45, 120, 150)] == ["45 мин", "2 ч", "2 ч 30 мин"]
