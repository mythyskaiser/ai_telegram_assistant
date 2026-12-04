"""Новости из Telegram-каналов: чтение постов, сводка, статья в Telegraph, расписание."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import httpx
import openai
import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import select

from app.bot import news as runner
from app.bot.keyboards import BTN_NEWS, NewsCb
from app.bot.news import compose_article, period_label
from app.channels import ChannelError, ChannelReader, Post, parse_page, parse_reference
from app.db.models import AppState, NewsChannel, User, WebSearchLog
from app.deps import Deps
from app.errors import LLMError
from app.llm.digest import (
    DigestBuilder,
    Story,
    interleave,
    parse_stories,
    render_posts,
    split_posts,
)
from app.llm.providers import Backup
from app.llm.tools.registry import ToolLimits
from app.scheduler import jobs
from app.services import news
from app.services.users import now_for
from app.telegraph import MAX_CONTENT_BYTES, Telegraph, TelegraphError, content_size, node
from app.timeutils import utcnow
from tests.conftest import (
    ADMIN_ID,
    USER_ID,
    FakeDigestLLM,
    FakeLLM,
    FakeTelegram,
    UpdateFactory,
)
from tests.fake_telegram_web import CDN, FakeChannels, FakeTelegraph


def buttons(method: Any) -> list[Any]:
    return [b for row in method.reply_markup.inline_keyboard for b in row]


async def drain(deps: Deps) -> None:
    """Ждёт, пока доделаются фоновые сводки."""
    while deps.tasks:
        await asyncio.gather(*list(deps.tasks))


async def make_digest(deps: Deps) -> bool:
    """Готовит сводку по запросу и дожидается фоновой публикации статьи."""
    sent = await runner.run_digest(deps, USER_ID, "request")
    await drain(deps)
    return sent


def digest_text(telegram: FakeTelegram) -> str:
    """Последняя сводка в чате: все её сообщения подряд, без ссылки на статью."""
    texts = [call.text for call in telegram.of("SendMessage")]
    start = max(index for index, text in enumerate(texts) if text.startswith("📰 <b>Новости"))
    return "\n".join(text for text in texts[start:] if not text.startswith("📖"))


@pytest.fixture(autouse=True)
def no_publish_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторные попытки публикации статьи в тестах идут без пауз."""
    monkeypatch.setattr(runner, "PUBLISH_PAUSES", (0.0, 0.0))


async def subscribe(deps: Deps, site: FakeChannels, *channels: tuple[str, str]) -> None:
    """Заводит каналы на подставном сайте и добавляет их пользователю."""
    async with deps.db.session() as session:
        for username, title in channels:
            site.add_channel(username, title)
            session.add(NewsChannel(user_id=USER_ID, username=username, title=title))
        await session.commit()


async def stored_user(deps: Deps) -> User:
    async with deps.db.session() as session:
        user = await session.get(User, USER_ID)
        assert user is not None
        return user


async def digest_logs(deps: Deps) -> list[WebSearchLog]:
    async with deps.db.session() as session:
        return list((await session.scalars(select(WebSearchLog))).all())


def post(channel: str, number: int, text: str = "Новость", photo: str | None = None) -> Post:
    return Post(channel=channel, number=number, when=utcnow(), text=text, photo=photo)


# --- ссылки на каналы ---


@pytest.mark.parametrize(
    ("reference", "username"),
    [
        ("@durov", "durov"), ("durov", "durov"), ("t.me/durov", "durov"),
        ("https://t.me/s/durov?before=5", "durov"), ("https://t.me/durov/575", "durov"),
        ("tg://resolve?domain=durov", "durov"), (" «@Ru2Ch», ", "Ru2Ch"),
    ],
)  # fmt: skip
def test_channel_reference_forms(reference: str, username: str) -> None:
    assert parse_reference(reference) == username


@pytest.mark.parametrize(
    ("reference", "reason"),
    [
        ("https://t.me/+n0B2XbLYjbMwMDEy", "закрытый канал"),
        ("t.me/joinchat/AAAAAEzMyMJ", "закрытый канал"),
        ("https://t.me/c/1234567/89", "закрытый канал"),
        ("Двач", "По названию"), ("топор +18", "По названию"), ("@ab", "По названию"),
        ("https://t.me/share", "По названию"),
    ],
)  # fmt: skip
def test_private_links_and_plain_names_are_refused(reference: str, reason: str) -> None:
    with pytest.raises(ChannelError, match=reason):
        parse_reference(reference)


# --- разбор страницы канала ---


def test_page_markup_is_parsed(site: FakeChannels) -> None:
    site.add_channel("toporlive", "Топор Live")
    site.add_post("toporlive", "", service=True, minutes_ago=600)
    plain = site.add_post(
        "toporlive", "В Киеве отключили свет\nПодробности позже", minutes_ago=30,
        photo=f"{CDN}/blackout.jpg",
    )  # fmt: skip
    site.add_post(
        "toporlive", "Сбили 462 беспилотника", minutes_ago=20, reply_quote="Сбиты десять дронов"
    )
    site.add_post(
        "toporlive", "Фото с места событий", minutes_ago=10, grouped=True, photo=f"{CDN}/first.jpg"
    )
    site.add_post("toporlive", "Видео и ссылка", minutes_ago=5, video=True, link_preview=True)
    page = site.handle(httpx.Request("GET", "https://t.me/s/toporlive")).text

    title, posts = parse_page(page)
    assert title == "Топор Live"
    # Служебная запись «Channel created» постом не считается.
    assert [p.number for p in posts] == [102, 103, 104, 105]
    first, reply, album, video = posts
    assert first.text == "⚡️В Киеве отключили свет Подробности позже Подписаться"
    assert first.url == "https://t.me/toporlive/102" and first.channel == "toporlive"
    assert abs((first.when - plain.when).total_seconds()) < 1 and first.when.tzinfo is not None
    # Цитата поста, на который отвечают, в текст не попадает.
    assert reply.text == "⚡️Сбили 462 беспилотника Подписаться"
    # У поста с несколькими фото блок текста вложен сам в себя — текст не задваивается.
    assert album.text == "⚡️Фото с места событий Подписаться"
    # Фото поста — его собственная картинка, у альбома — первая. Миниатюра в цитате, заставка
    # видео и картинка предпросмотра ссылки за фото не считаются.
    assert first.photo == f"{CDN}/blackout.jpg" and album.photo == f"{CDN}/first.jpg"
    assert reply.photo is None and video.photo is None
    assert video.text.startswith("⚡️Видео и ссылка Подписаться")


async def test_reader_pages_back_only_as_far_as_the_period(deps: Deps, site: FakeChannels) -> None:
    site.add_channel("news", "Новости")
    for index in range(70):  # по посту каждые 30 минут, от старых к новым
        site.add_post("news", f"Событие {index}", minutes_ago=(70 - index) * 30)
    assert deps.channels is not None

    since = utcnow() - dt.timedelta(hours=12)
    posts = await deps.channels.posts_since("news", since, limit=200)
    assert len(posts) == 23 and all(p.when >= since for p in posts)
    assert [p.number for p in posts] == sorted(p.number for p in posts)
    assert posts[-1].text == "⚡️Событие 69 Подписаться"
    # 23 поста — это две страницы по 20: дальше в прошлое бот не ходит.
    assert site.pages_requested("news") == 2

    # С отметкой «уже учтён пост №…» берутся только посты новее, и хватает одной страницы.
    site.requests.clear()
    fresh = await deps.channels.posts_since("news", since, limit=200, after=posts[-3].number)
    assert [p.number for p in fresh] == [p.number for p in posts[-2:]]
    assert site.pages_requested("news") == 1

    # Предел оставляет самые свежие посты.
    recent = await deps.channels.posts_since("news", since, limit=5)
    assert [p.number for p in recent] == [p.number for p in posts[-5:]]

    site.fail_with = 500
    with pytest.raises(ChannelError, match="ошибку 500"):
        await deps.channels.posts_since("news", since, limit=5)


async def test_channel_is_checked_before_it_is_added(deps: Deps, site: FakeChannels) -> None:
    site.add_channel("ru2ch", "Ньюсач/Двач")
    site.add_post("ru2ch", "Новость")
    assert deps.channels is not None
    # Имя и название берутся у самого канала, как бы его ни написал пользователь.
    channel = await deps.channels.resolve("https://t.me/RU2CH")
    assert (channel.username, channel.title) == ("ru2ch", "Ньюсач/Двач")

    with pytest.raises(ChannelError, match="не нашёл публичный канал @nobody_here"):
        await deps.channels.resolve("@nobody_here")
    requests = len(site.requests)
    with pytest.raises(ChannelError, match="закрытый канал"):
        await deps.channels.resolve("https://t.me/+AbCdEf")
    assert len(site.requests) == requests  # закрытую ссылку бот даже не запрашивает

    broken = ChannelReader(
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(
            httpx.ConnectError("нет сети")
        )))
    )  # fmt: skip
    with pytest.raises(ChannelError, match="не отвечает"):
        await broken.resolve("@ru2ch")


# --- разбор ответа модели и статья ---


def test_model_answer_is_validated() -> None:
    posts = [post("a", 1, "Первая"), post("b", 2, "Вторая"), post("a", 3, "Третья")]
    raw = json.dumps(
        {
            "stories": [
                {"title": " Сюжет  один ", "summary": "Суть.", "section": "Мир",
                 "posts": [1, 2, 2]},
                {"title": "Без источника", "summary": "Суть.", "section": "Мир", "posts": [9, 0]},
                {"title": "Выдуманный раздел", "summary": "Суть.", "section": "Сплетни",
                 "posts": [3, 7]},
                {"title": "", "summary": "Нет заголовка", "posts": [1]},
                {"title": "Нет сути", "posts": [1]},
                "мусор",
            ]
        },
        ensure_ascii=False,
    )  # fmt: skip
    stories = parse_stories(f"```json\n{raw}\n```", posts, max_stories=10)
    assert [s.title for s in stories] == ["Сюжет один", "Выдуманный раздел"]
    # Номера постов превращаются в сами посты; несуществующие и повторные отброшены.
    assert [p.url for p in stories[0].posts] == ["https://t.me/a/1", "https://t.me/b/2"]
    assert stories[1].section == "Другое" and [p.number for p in stories[1].posts] == [3]
    assert len(parse_stories(raw, posts, max_stories=1)) == 1

    for garbage in ("не json", '{"stories": "нет"}', "[1, 2"):
        with pytest.raises(LLMError):
            parse_stories(garbage, posts, max_stories=10)
    assert render_posts(posts[:2], {"a": "Канал А"}) == "[1] (Канал А) Первая\n\n[2] (b) Вторая"


def make_stories(count: int, *, photos: bool = False) -> list[Story]:
    """Сюжеты из трёх постов. С `photos` у каждого чётного сюжета есть фото во втором посте."""
    sections = ("Политика", "Мир", "Общество")
    return [
        Story(
            title=f"Сюжет {index}",
            summary="Короткое изложение новости нейтральным языком, с подробностями. " * 2,
            section=sections[index % 3],
            posts=(
                post("alpha", index + 1),
                post("beta", index + 500, photo=PHOTO.format(index) if photos else None),
                post("alpha", index + 2, photo=f"{CDN}/later.jpg" if photos else None),
            )
            if index % 2 == 0
            else (post("alpha", index + 1), post("beta", index + 500)),
        )
        for index in range(count)
    ]


# Настоящие адреса фотографий Telegram длиной 375 знаков — от этого зависит размер страницы.
PHOTO = CDN + "/" + "x" * 330 + "-{:04d}.jpg"


def flat(content: list[Any]) -> str:
    return json.dumps(content, ensure_ascii=False)


def test_article_puts_main_first_and_fills_the_rest_of_the_page() -> None:
    stories = make_stories(60)
    titles = {"alpha": "Альфа", "beta": "Бета"}
    article = compose_article(stories, titles, intro="Каналы: Альфа, Бета.", main_count=5)
    # Места хватает — в статью вошло всё.
    assert (len(article.main), len(article.extra), article.dropped) == (5, 55, 0)
    assert content_size(article.content) <= runner.ARTICLE_BUDGET < MAX_CONTENT_BYTES
    text = flat(article.content)
    assert text.index("Главное") < text.index("Сюжет 0") < text.index("Ещё новости")
    assert text.index("Ещё новости") < text.index("Сюжет 5")
    # Остальные сюжеты сгруппированы по рубрикам в постоянном порядке.
    assert text.index('"Политика"') < text.index('"Мир"') < text.index('"Общество"')
    # У сюжета по одной ссылке на канал — на первый его пост.
    first_story = article.content[3]
    links = [n for n in first_story["children"][1]["children"] if isinstance(n, dict)]
    assert [(n["attrs"]["href"], n["children"]) for n in links] == [
        ("https://t.me/alpha/1", ["Альфа"]),
        ("https://t.me/beta/500", ["Бета"]),
    ]

    # Страница тесная: главное входит целиком, остальное — сколько поместится, по значимости.
    small = compose_article(stories, titles, intro="Каналы.", main_count=5, budget=6_000)
    assert len(small.main) == 5 and 0 < len(small.extra) < 55
    assert small.extra == stories[5 : 5 + len(small.extra)]
    assert small.dropped == 55 - len(small.extra)
    assert content_size(small.content) <= 6_000
    assert f"Ещё {small.dropped} сюжет" in flat(small.content)

    # Даже главное не помещается — оно сокращается с конца, но статья не превышает предел.
    tiny = compose_article(stories, titles, intro="Каналы.", main_count=25, budget=3_000)
    assert 1 <= len(tiny.main) < 25 and tiny.extra == [] and tiny.dropped == 60 - len(tiny.main)
    assert content_size(tiny.content) <= 3_000


def test_article_shows_the_photo_of_the_original_post() -> None:
    stories = make_stories(60, photos=True)
    titles = {"alpha": "Альфа", "beta": "Бета"}
    article = compose_article(stories, titles, intro="Каналы: Альфа, Бета.", main_count=25)
    content = article.content
    tags = [item["tag"] for item in content]
    # Главное: заголовок, картинка (если у поста есть фото) и текст — подряд, как в ленте.
    assert tags[:7] == ["p", "h3", "h4", "figure", "p", "h4", "p"]
    assert content[3] == {
        "tag": "figure",
        # Берётся первое фото среди постов сюжета, а не каждое.
        "children": [{"tag": "img", "attrs": {"src": PHOTO.format(0)}}],
    }
    assert "Сюжет 1" in flat(content[5]) and "figure" not in flat(content[5:7])
    # В «Ещё новости» картинка тоже стоит прямо перед своим сюжетом.
    start = next(i for i, item in enumerate(content) if item.get("children") == ["Ещё новости"])
    assert tags[start : start + 3] == ["h3", "h4", "p"]  # сюжет 27 — без фото
    position = next(i for i, item in enumerate(content) if "Сюжет 30. " in flat(item))
    assert position > start and content[position - 1]["children"][0]["attrs"]["src"] == (
        PHOTO.format(30)
    )
    shown = len(article.main) + len(article.extra)
    pictures = [item for item in content if item["tag"] == "figure"]
    assert len(pictures) == sum(1 for s in stories[:shown] if any(p.photo for p in s.posts))
    # Картинки занимают место: страница не превышает предел, лишнее отброшено с конца.
    assert content_size(content) <= runner.ARTICLE_BUDGET
    assert article.dropped == 60 - shown and article.extra == stories[25:shown]
    # Адрес одной картинки с обвязкой — около 430 байт.
    assert 400 < content_size([pictures[0]]) < 460


def test_period_label() -> None:
    now = dt.datetime(2026, 11, 28, 15, 0)
    assert period_label(now - dt.timedelta(hours=24), now, full_day=True) == "за сутки"
    assert period_label(now.replace(hour=12, minute=40), now, full_day=False) == "с 12:40"
    yesterday = now - dt.timedelta(hours=18)
    assert period_label(yesterday, now, full_day=False) == "со вчера, 21:00"


async def test_telegraph_client(deps: Deps, telegraph: FakeTelegraph) -> None:
    client = Telegraph(deps.http)
    token = await client.create_account("assistant", "")
    content = [
        node("h3", "Главное"),
        node("p", "Текст ", node("a", "Канал", href="https://t.me/a/1")),
    ]
    url = await client.create_page(token, title="Новости за сутки", content=content)
    assert url.startswith("https://telegra.ph/")
    method, form = telegraph.requests[-1]
    assert method == "createPage" and form["title"] == "Новости за сутки"
    # Кириллица уходит как есть: в виде \\uXXXX страница занимала бы втрое больше места.
    assert "Главное" in form["content"] and "\\u" not in form["content"]
    assert telegraph.links() == ["https://t.me/a/1"]

    with pytest.raises(TelegraphError) as wrong_token:
        await client.create_page("чужой", title="t", content=content)
    assert wrong_token.value.code == "ACCESS_TOKEN_INVALID"
    huge = [node("p", "я" * MAX_CONTENT_BYTES)]
    with pytest.raises(TelegraphError, match="CONTENT_TOO_BIG"):
        await client.create_page(token, title="t", content=huge)


# --- каналы пользователя ---


async def test_channels_are_added_by_words(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    user: User,
) -> None:  # fmt: skip
    site.add_channel("ru2ch", "Ньюсач/Двач")
    site.add_post("ru2ch", "Новость")
    site.add_channel("toporlive", "Топор Live")
    site.add_post("toporlive", "Новость")
    refs = ["@RU2CH", "t.me/toporlive", "https://t.me/+AbCdEf", "@nobody_here", "Новости Японии"]
    llm.call(("add_news_channels", {"channels": refs})).say("Добавил Ньюсач/Двач и Топор Live.")
    await tg.text("хочу видеть новости в каналах …")

    result = llm.tool_results()[-1]
    assert result["added"] == [
        {"username": "@ru2ch", "title": "Ньюсач/Двач"},
        {"username": "@toporlive", "title": "Топор Live"},
    ]
    reasons = {item["channel"]: item["reason"] for item in result["failed"]}
    assert "закрытый канал" in reasons["https://t.me/+AbCdEf"]
    assert "не нашёл публичный канал" in reasons["@nobody_here"]
    assert "По названию" in reasons["Новости Японии"]
    assert (result["channels_total"], result["limit"]) == (2, 6)

    # Каналы видны модели в контексте: она знает, что сводку уже можно делать.
    llm.call(("add_news_channels", {"channels": ["ru2ch"]})).say("Этот канал уже есть.")
    await tg.text("добавь ещё @ru2ch")
    system = llm.context()
    assert "Каналы для новостей: «Ньюсач/Двач» (@ru2ch), «Топор Live» (@toporlive)" in system
    assert llm.tool_results()[-1]["already_added"] == [
        {"username": "@ru2ch", "title": "Ньюсач/Двач"}
    ]

    # Убрать канал можно по названию, как его говорят вслух.
    llm.call(("remove_news_channels", {"channels": ["двач", "неизвестный"]})).say("Убрал.")
    await tg.text("убери двач из новостей")
    removed = llm.tool_results()[-1]
    assert removed["removed"] == [{"username": "@ru2ch", "title": "Ньюсач/Двач"}]
    assert removed["not_found"] == ["неизвестный"]
    assert removed["channels_left"] == [{"username": "@toporlive", "title": "Топор Live"}]


async def test_channel_limit(
    deps: Deps, tg: UpdateFactory, llm: FakeLLM, site: FakeChannels, user: User
) -> None:
    deps.agent._limits = ToolLimits(news_channel_limit=2)
    for name in ("first_ch", "second_ch", "third_ch"):
        site.add_channel(name, name.title())
        site.add_post(name, "Новость")
    llm.call(("add_news_channels", {"channels": ["@first_ch", "@second_ch", "@third_ch"]}))
    llm.say("Третий не поместился.")
    await tg.text("добавь три канала")
    result = llm.tool_results()[-1]
    assert len(result["added"]) == 2 and "предел" in result["failed"][0]["reason"]


async def test_news_screen_command_and_buttons(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    user: User,
) -> None:  # fmt: skip
    await tg.text("/news")
    assert "Каналы для новостей пока не выбраны" in telegram.last_text
    assert telegram.of("SendMessage")[-1].reply_markup is None

    # Каналы можно добавить и командой, без модели.
    site.add_channel("durov", "Pavel Durov")
    site.add_post("durov", "Новость")
    await tg.text("/news @durov, https://t.me/+AbCdEf")
    report, screen = telegram.of("SendMessage")[-2:]
    assert "✅ Добавил: Pavel Durov — @durov" in report.text and "закрытый канал" in report.text
    assert "• Pavel Durov — @durov" in screen.text and "только по запросу" in screen.text
    assert "осталось: 3 из 3" in screen.text
    digest, remove = buttons(screen)
    assert digest.text == "📰 Сводка сейчас" and remove.text == "❌ Pavel Durov"
    assert llm.requests == []

    await tg.text(BTN_NEWS)
    assert "• Pavel Durov — @durov" in telegram.last_text
    llm.call(("get_screen", {"screen": "news"})).say("Вот твои каналы.")
    await tg.text("покажи каналы новостей")
    assert "• Pavel Durov — @durov" in telegram.last_text

    await tg.click(remove.callback_data)
    assert "пока не выбраны" in telegram.last_text
    await tg.click(NewsCb(action="remove", channel_id=999).pack())  # уже удалён — не ошибка


# --- сводка ---


async def test_digest_by_request_becomes_an_article(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    telegraph: FakeTelegraph, digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"), ("toporlive", "Топор Live"))
    site.add_post("ru2ch", "Старая новость", minutes_ago=30 * 60)  # старше суток
    site.add_post("ru2ch", "Подлодка «Пермь» вошла в состав флота", minutes_ago=90)
    site.add_post(
        "toporlive", "Флот принял подлодку «Пермь»", minutes_ago=80, photo=f"{CDN}/perm.jpg"
    )
    site.add_post("toporlive", "Розыгрыш: подпишись и выиграй", minutes_ago=60)
    site.add_post("ru2ch", "В Киеве отключили свет", minutes_ago=10)
    # Модель склеила одну новость из двух каналов и отбросила рекламу.
    digest_llm.reply = json.dumps(
        {
            "stories": [
                {"title": "Подлодка «Пермь» в составе флота", "summary": "Флот принял подлодку.",
                 "section": "Политика", "posts": [1, 2]},
                {"title": "Отключения света в Киеве", "summary": "В Киеве отключили свет.",
                 "section": "Мир", "posts": [4]},
            ]
        },
        ensure_ascii=False,
    )  # fmt: skip

    llm.call(("make_news_digest", {})).say("Готовлю сводку, пришлю через минуту.")
    await tg.text("что нового в каналах?")
    assert llm.tool_results()[-1]["status"] == "started"
    assert telegram.last_text == "Готовлю сводку, пришлю через минуту."
    await drain(deps)

    # В модель ушли только посты за сутки, по порядку времени, с названиями каналов.
    request = digest_llm.requests[0]
    assert request["model"] == "news-model" and request["timeout"] == 180.0
    assert digest_llm.posts() == [
        "(Ньюсач/Двач) ⚡️Подлодка «Пермь» вошла в состав флота Подписаться",
        "(Топор Live) ⚡️Флот принял подлодку «Пермь» Подписаться",
        "(Топор Live) ⚡️Розыгрыш: подпишись и выиграй Подписаться",
        "(Ньюсач/Двач) ⚡️В Киеве отключили свет Подписаться",
    ]

    # Статья: главное с ссылками на исходные посты обоих каналов.
    page = telegraph.pages[0]
    assert page["title"].startswith("Новости за сутки · ")
    text = telegraph.text()
    assert "Каналы: Ньюсач/Двач, Топор Live. 4 поста → 2 сюжета." in text
    assert "Главное" in text and "Подлодка «Пермь» в составе флота" in text
    assert telegraph.links() == [
        "https://t.me/ru2ch/102", "https://t.me/toporlive/101", "https://t.me/ru2ch/103",
    ]  # fmt: skip
    assert "Розыгрыш" not in text
    # Фото исходного поста стоит между заголовком и текстом сюжета; сюжет без фото — без него.
    assert telegraph.images() == [f"{CDN}/perm.jpg"]
    assert telegraph.tags() == ["p", "h3", "h4", "figure", "p", "h4", "p"]

    # В чат приходит одно короткое сообщение: заголовки главного и ссылка на статью, по которой
    # Telegram откроет её у себя. Пересказы — в статье, чат ими не заливается.
    message = telegram.of("SendMessage")[-1]
    assert message.text == (
        "📰 <b>Новости за сутки</b>\n2 канала · 4 поста → 2 сюжета\n\n"
        "• Подлодка «Пермь» в составе флота\n• Отключения света в Киеве\n\n"
        '📖 <a href="https://telegra.ph/Novosti-11-28-1">Читать статью</a> — 2 сюжета с картинками.'
    )
    assert sum(c.text.startswith("📰") for c in telegram.of("SendMessage")) == 1
    preview = message.link_preview_options
    assert preview.is_disabled is False and preview.url == "https://telegra.ph/Novosti-11-28-1"

    (logged,) = await digest_logs(deps)
    assert (logged.source, logged.cost, logged.query) == ("news", 0.57, "@ru2ch, @toporlive")
    assert (await stored_user(deps)).news_last_at is not None

    # Сводка — часть разговора: на вопрос о новости модель видит, о чём шла речь.
    llm.say("Подлодку приняли в Северодвинске.")
    await tg.text("а что за подлодка?")
    notes = [m.get("content") or "" for m in llm.requests[-1]["messages"]]
    assert any("Сводка новостей за сутки" in n and "Флот принял подлодку" in n for n in notes)


async def test_next_digest_covers_only_what_is_new(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, site: FakeChannels,
    telegraph: FakeTelegraph, digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Утренняя новость", minutes_ago=120)
    assert await make_digest(deps) is True
    first_at = (await stored_user(deps)).news_last_at
    assert first_at is not None

    # Новых постов нет: модель не вызывается, сводка не тратится и отсчёт не сдвигается.
    telegram.clear()
    assert await make_digest(deps) is False
    assert "Новых постов в твоих каналах с " in telegram.last_text
    assert len(digest_llm.requests) == 1 and len(await digest_logs(deps)) == 1
    assert (await stored_user(deps)).news_last_at == first_at

    # Пост вышел за минуту до прошлой сводки, но на странице канала появился с опозданием:
    # он не теряется, потому что отсчёт идёт по номеру поста, а не только по времени.
    site.add_post("ru2ch", "Опоздавшая новость", minutes_ago=1)
    site.add_post("ru2ch", "Свежая новость", minutes_ago=0)
    assert await make_digest(deps) is True
    assert digest_llm.posts() == [
        "(Ньюсач/Двач) ⚡️Опоздавшая новость Подписаться",
        "(Ньюсач/Двач) ⚡️Свежая новость Подписаться",
    ]
    async with deps.db.session() as session:
        assert (await news.list_channels(session, USER_ID))[0].last_post == 103
    local = first_at.astimezone(now_for(user).tzinfo)
    assert digest_text(telegram).startswith(f"📰 <b>Новости с {local:%H:%M}</b>")
    assert telegraph.pages[-1]["title"].startswith(f"Новости с {local:%H:%M} · ")


async def test_period_is_never_longer_than_a_day(
    deps: Deps, site: FakeChannels, digest_llm: FakeDigestLLM, telegram: FakeTelegram, user: User
) -> None:
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Позавчерашняя", minutes_ago=40 * 60)
    site.add_post("ru2ch", "Вчерашняя", minutes_ago=20 * 60)
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        stored.news_last_at = utcnow() - dt.timedelta(days=3)  # прошлая сводка была давно
        await session.commit()
    assert await make_digest(deps) is True
    assert digest_llm.posts() == ["(Ньюсач/Двач) ⚡️Вчерашняя Подписаться"]
    assert "Новости за сутки" in digest_text(telegram)


async def test_request_limit_and_missing_channels(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    llm.call(("make_news_digest", {})).say("Сначала выбери каналы.")
    await tg.text("какие новости?")
    assert "каналы для новостей не выбраны" in llm.tool_results()[-1]["error"]
    assert await make_digest(deps) is False
    assert "Каналы для новостей пока не выбраны" in telegram.last_text

    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    for number in range(3):
        site.add_post("ru2ch", f"Новость {number}", minutes_ago=0)
        assert await make_digest(deps) is True
    site.add_post("ru2ch", "Четвёртая", minutes_ago=0)

    llm.call(("make_news_digest", {})).say("На сегодня сводки закончились.")
    await tg.text("ещё сводку")
    assert "доступно 3 в сутки" in llm.tool_results()[-1]["error"]
    await drain(deps)
    assert len(digest_llm.requests) == 3
    # Кнопка «Сводка сейчас» упирается в тот же предел.
    await tg.click(NewsCb(action="digest").pack())
    await drain(deps)
    assert "На сегодня сводки закончились" in telegram.last_text and len(digest_llm.requests) == 3


async def test_digest_button_and_parallel_requests(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, site: FakeChannels,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    # Второй запрос, пока первый ещё готовится, новую сводку не запускает.
    await asyncio.gather(
        tg.click(NewsCb(action="digest").pack()), tg.click(NewsCb(action="digest").pack())
    )
    await drain(deps)
    assert len(digest_llm.requests) == 1 and deps.news_running == set()
    texts = [c.text for c in telegram.of("SendMessage")]
    assert sum("Сводка уже готовится" in t for t in texts) == 1
    assert sum(t.startswith("📰 <b>Новости") for t in texts) == 1
    assert sum("Читать статью" in t for t in texts) == 1
    # По кнопке бот сразу говорит, что взялся: сводка готовится около минуты.
    started = [t for t in texts if t == runner.STARTED]
    assert len(started) == 1 and texts.index(runner.STARTED) < len(texts) - 1


async def test_digest_does_not_depend_on_the_article(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, telegraph: FakeTelegraph, user: User,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Цены <выросли> на 5%")
    telegraph.fail_with = "FLOOD_WAIT_300"
    assert await make_digest(deps) is True
    # Статьи нет — сводка пришла в чат целиком и без оговорок: заголовки на виду, пересказы со
    # ссылками на исходные посты — в раскрывающемся блоке.
    text = telegram.last_text
    assert text.startswith(
        "📰 <b>Новости за сутки</b>\n1 канал · 1 пост → 1 сюжет\n\n"
        "• ⚡️Цены &lt;выросли&gt; на 5% Подписаться\n\n"
        "<blockquote expandable><b>⚡️Цены &lt;выросли&gt; на 5% Подписаться</b>\n"
    )
    assert '<i><a href="https://t.me/ru2ch/101">Ньюсач/Двач</a></i></blockquote>' in text
    assert "создать не удалось" not in text and "Читать статью" not in text
    assert not any(call.text.startswith("📖") for call in telegram.of("SendMessage"))
    assert len(await digest_logs(deps)) == 1  # модель отработала — сводка учтена
    # Отказ сервиса повтором не лечится: попытка одна, причина — в журнале.
    assert [method for method, _ in telegraph.requests].count("createPage") == 1
    assert "FLOOD_WAIT_300" in caplog.text and "без ссылки на статью" in caplog.text


async def test_long_digest_is_split_into_folded_messages(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, digest_llm: FakeDigestLLM,
    telegraph: FakeTelegraph, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    telegraph.fail_with = "FLOOD_WAIT_300"  # статьи нет: сводка целиком идёт в чат
    for number in range(30):
        site.add_post("ru2ch", f"Новость {number}", minutes_ago=30 - number)
    digest_llm.reply = json.dumps(
        {
            "stories": [
                {"title": f"Сюжет {n}", "summary": "Подробности. " * 50, "section": "Мир",
                 "posts": [n + 1]}
                for n in range(30)
            ]
        },
        ensure_ascii=False,
    )  # fmt: skip
    telegram.clear()
    assert await make_digest(deps) is True
    texts = [c.text for c in telegram.of("SendMessage") if not c.text.startswith("📖")]
    # Не больше четырёх сообщений, каждое в пределах Telegram и свёрнуто раскрывающимся блоком.
    assert len(texts) == runner.MAX_DIGEST_MESSAGES
    assert all(len(text) < 4096 and "<blockquote expandable>" in text for text in texts)
    assert texts[0].startswith("📰 <b>Новости") and texts[1].startswith("<blockquote expandable>")
    # Что не поместилось из главного, названо числом; остальное — в статье.
    shown = sum(text.count("<b>Сюжет ") for text in texts)
    assert f"Ещё {25 - shown} " in texts[-1] and 0 < shown < 25

    # Со статьёй та же сводка — одно сообщение: пять заголовков и ссылка на все тридцать сюжетов.
    telegraph.fail_with = None
    for number in range(30):
        site.add_post("ru2ch", f"Свежая новость {number}", minutes_ago=0)
    telegram.clear()
    assert await make_digest(deps) is True
    (text,) = telegram.texts
    assert text.count("• Сюжет ") == runner.HEADLINES_IN_MESSAGE and "<blockquote" not in text
    assert text.endswith("Читать статью</a> — 30 сюжетов с картинками.")


async def test_mirror_is_used_when_the_main_address_is_blocked(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, telegraph: FakeTelegraph, user: User,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    telegraph.unreachable = {"api.telegra.ph"}  # так бывает у провайдеров, закрывших сайт
    assert await make_digest(deps) is True
    # Статья опубликована через зеркало, и ссылка ведёт на его домен.
    assert '<a href="https://graph.org/Novosti-11-28-1">Читать статью</a>' in telegram.last_text
    assert telegraph.hosts == ["api.telegra.ph", "api.graph.org", "api.graph.org"]

    # Дальше бот сразу идёт на зеркало и не ждёт основной адрес.
    telegraph.hosts.clear()
    site.add_post("ru2ch", "Ещё новость", minutes_ago=0)
    assert await make_digest(deps) is True
    assert telegraph.hosts == ["api.graph.org"]

    # Закрыты оба адреса: сводка всё равно в чате, просто без ссылки на статью. Публикация
    # пробуется трижды по обоим адресам, а в журнале видно, что не ответило.
    telegraph.unreachable = {"api.telegra.ph", "api.graph.org"}
    telegraph.hosts.clear()
    site.add_post("ru2ch", "Третья новость", minutes_ago=0)
    assert await make_digest(deps) is True
    assert telegram.last_text.startswith("📰 <b>Новости") and "Третья новость" in telegram.last_text
    assert telegraph.hosts == ["api.graph.org", "api.telegra.ph"] * 3
    assert "api.graph.org: ConnectTimeout; api.telegra.ph: ConnectTimeout" in caplog.text


async def test_article_is_published_when_the_network_recovers(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, telegraph: FakeTelegraph, user: User
) -> None:
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    # Сеть до Telegraph молчит на первой попытке — по обоим адресам — и отвечает на второй.
    telegraph.silent_requests = 2
    telegram.clear()
    assert await make_digest(deps) is True
    # Статья успела со второй попытки: сводка пришла одним сообщением со ссылкой.
    (text,) = telegram.texts
    assert "Читать статью" in text and len(telegraph.pages) == 1


async def test_digest_does_not_wait_for_a_slow_article(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, telegraph: FakeTelegraph, user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    # Сервис статей молчит дольше, чем сводка готова ждать, и отвечает только потом.
    monkeypatch.setattr(runner, "ARTICLE_WAIT", 0.05)
    monkeypatch.setattr(runner, "PUBLISH_PAUSES", (0.3, 0.3))
    telegraph.silent_requests = 2
    telegram.clear()
    assert await make_digest(deps) is True
    # Сводка пришла текстом, не дожидаясь статьи, а ссылка — следом, когда страница создалась.
    digest, link = telegram.texts
    assert digest.startswith("📰 <b>Новости") and "<blockquote expandable>" in digest
    assert link == (
        '📖 <a href="https://telegra.ph/Novosti-11-28-1">Эта же сводка статьёй</a> — с картинками.'
    )
    assert digest_text(telegram) == digest


async def test_provider_stub_page_counts_as_unreachable(
    deps: Deps, telegraph: FakeTelegraph
) -> None:
    # Вместо ответа сервиса провайдер отдаёт свою страницу «доступ ограничен».
    telegraph.stubbed = {"api.telegra.ph"}
    client = Telegraph(deps.http)
    token = await client.create_account("assistant", "")
    url = await client.create_page(token, title="t", content=[node("p", "текст")])
    assert url.startswith("https://graph.org/")
    # Отказ самого сервиса — не повод идти на зеркало: ответ у него будет тот же.
    telegraph.stubbed = set()
    hosts_before = len(telegraph.hosts)
    with pytest.raises(TelegraphError, match="ACCESS_TOKEN_INVALID"):
        await client.create_page("чужой", title="t", content=[node("p", "текст")])
    assert len(telegraph.hosts) == hosts_before + 1

    # С прокси запросы идут через него, а не напрямую: до подставного сервиса они не доходят.
    through_proxy = Telegraph(deps.http, proxy="http://127.0.0.1:9")
    with pytest.raises(TelegraphError, match="сервис не отвечает"):
        await through_proxy.create_account("assistant", "")
    assert len(telegraph.hosts) == hosts_before + 1


async def test_telegraph_account_is_created_once_and_kept_encrypted(
    deps: Deps, site: FakeChannels, telegraph: FakeTelegraph, user: User
) -> None:
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    for number in range(2):
        site.add_post("ru2ch", f"Новость {number}", minutes_ago=0)
        assert await make_digest(deps) is True
    assert telegraph.tokens == ["telegraph-token-1"] and len(telegraph.pages) == 2
    async with deps.db.session() as session:
        stored = await session.get(AppState, news.TELEGRAPH_TOKEN_KEY)
        assert stored is not None and "telegraph-token" not in stored.value

    # Учётную запись отозвали — бот заводит новую и публикует статью с ней.
    telegraph.tokens.clear()
    site.add_post("ru2ch", "Ещё новость", minutes_ago=0)
    assert await make_digest(deps) is True
    assert telegraph.pages[-1]["access_token"] == "telegraph-token-1" and len(telegraph.pages) == 3
    assert [m for m, _ in telegraph.requests].count("createAccount") == 2


async def test_paid_digest_is_counted_even_if_the_message_does_not_arrive(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")

    async def blocked(*args: Any, **kwargs: Any) -> None:
        raise TelegramForbiddenError(SendMessage(chat_id=USER_ID, text="x"), "bot was blocked")

    monkeypatch.setattr(deps.bot, "send_message", blocked)
    assert await make_digest(deps) is False
    assert [log.source for log in await digest_logs(deps)] == ["news"]
    # Посты остаются «новыми»: человек их не увидел.
    async with deps.db.session() as session:
        assert (await news.list_channels(session, USER_ID))[0].last_post is None


async def test_unreadable_channel_does_not_stop_the_digest(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, telegraph: FakeTelegraph,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"), ("gone_channel", "Закрывшийся"))
    site.add_post("ru2ch", "Новость")
    del site.channels["gone_channel"]  # канал стал закрытым или удалён
    assert await make_digest(deps) is True
    assert "1 канал · 1 пост → 1 сюжет" in digest_text(telegram)
    assert digest_text(telegram).endswith("<i>Не удалось прочитать: Закрывшийся.</i>")
    assert "Каналы: Ньюсач/Двач." in telegraph.text()

    site.fail_with = 503
    site.add_post("ru2ch", "Ещё", minutes_ago=0)
    assert await make_digest(deps) is False
    assert "ни один из каналов сейчас не читается" in telegram.last_text
    assert len(digest_llm.requests) == 1


async def test_failed_digest_is_explained_and_costs_nothing(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, digest_llm: FakeDigestLLM,
    telegraph: FakeTelegraph, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    digest_llm.error = openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test"))
    assert await make_digest(deps) is False
    assert "Не получилось собрать сводку: Модель сейчас недоступна" in telegram.last_text

    digest_llm.error = None
    digest_llm.reply = "извините, не могу"
    assert await make_digest(deps) is False
    assert "в непонятном виде" in telegram.last_text

    # Модель не стала читать посты из-за своего фильтра содержания: человек видит причину.
    digest_llm.reply, digest_llm.refuses = None, True
    assert await make_digest(deps) is False
    assert "Не получилось собрать сводку: Модель отказалась читать эти посты" in telegram.last_text
    assert "фильтр содержания" in telegram.last_text
    # Неудачи не расходуют суточный предел и не сдвигают начало следующей сводки.
    assert await digest_logs(deps) == [] and telegraph.pages == []
    assert (await stored_user(deps)).news_last_at is None


# --- сводка по частям: фильтр содержания, короткий ответ, запасной сервис ---


def some_posts(count: int, bad: int | None = None) -> list[Post]:
    """Посты одного канала; пост с номером `bad` содержит слово, на котором срабатывает фильтр."""
    when = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.UTC)
    return [
        Post(
            channel="ru2ch",
            number=number,
            when=when + dt.timedelta(minutes=number),
            text=f"Новость {number}" + (" запретное" if number == bad else ""),
        )
        for number in range(1, count + 1)
    ]


def test_posts_are_split_evenly_and_stories_are_interleaved() -> None:
    posts = some_posts(8)
    assert [len(part) for part in split_posts(posts, 3)] == [3, 3, 2]
    assert [len(part) for part in split_posts(posts, 4)] == [4, 4]
    assert [len(part) for part in split_posts(some_posts(110), 40)] == [37, 37, 36]
    assert split_posts(posts, 0) == [posts] and split_posts(posts, 8) == [posts]
    # В каждой части важное идёт первым, поэтому части складываются по очереди.
    assert interleave(["аб", "вгд", "е"]) == list("авебгд")  # type: ignore[list-item]


async def test_digest_is_built_around_the_posts_the_model_refuses(
    digest_llm: FakeDigestLLM, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    digest_llm.refuse_word = "запретное"
    builder = DigestBuilder(digest_llm, model="giga")  # type: ignore[arg-type]
    digest = await builder.build(some_posts(8, bad=6), {})
    # Отказ на весь запрос делит посты пополам, пока не найдётся тот самый пост: 8 → 4 → 2 → 1.
    assert sorted(len(digest_llm.posts(i)) for i in range(len(digest_llm.requests))) == [
        1, 1, 2, 2, 4, 4, 8,
    ]  # fmt: skip
    # В сводке всё, кроме него, и каждый сюжет ссылается на свой пост.
    assert digest.skipped == 1 and len(digest.stories) == 7
    assert sorted(story.posts[0].number for story in digest.stories) == [1, 2, 3, 4, 5, 7, 8]
    assert all(story.title.endswith(f"Новость {story.posts[0].number}") for story in digest.stories)
    assert "запросов к модели 7, пропущено из-за фильтра содержания 1" in caplog.text

    # Модель не стала читать вообще ничего — это ошибка с понятной причиной.
    with pytest.raises(LLMError, match="фильтр содержания"):
        await builder.build(some_posts(2, bad=1)[:1], {})


async def test_posts_go_to_the_model_in_portions(digest_llm: FakeDigestLLM) -> None:
    builder = DigestBuilder(digest_llm, model="giga", posts_per_request=3)  # type: ignore[arg-type]
    digest = await builder.build(some_posts(8), {})
    assert sorted(len(digest_llm.posts(i)) for i in range(3)) == [2, 3, 3]
    assert len(digest_llm.requests) == 3 and digest.skipped == 0
    # Первые сюжеты каждой части стоят в начале сводки, и номера постов не перепутаны.
    assert [story.posts[0].number for story in digest.stories] == [1, 4, 7, 2, 5, 8, 3, 6]
    assert digest.cost == pytest.approx(0.57 * 3)

    # Ответ не поместился в предел длины и оборвался: та же часть пишется двумя половинами.
    digest_llm.requests.clear()
    digest_llm.cut_over = 4
    digest = await DigestBuilder(digest_llm, model="giga").build(some_posts(8), {})  # type: ignore[arg-type]
    assert sorted(len(digest_llm.posts(i)) for i in range(3)) == [4, 4, 8]
    assert len(digest.stories) == 8
    # Обычный непонятный ответ делить бессмысленно — это ошибка.
    digest_llm.cut_over, digest_llm.reply = None, "извините"
    with pytest.raises(LLMError, match="в непонятном виде"):
        await DigestBuilder(digest_llm, model="giga").build(some_posts(8), {})  # type: ignore[arg-type]


async def test_digest_on_the_main_service_falls_back_to_the_backup_model(
    digest_llm: FakeDigestLLM,
) -> None:
    spare = FakeDigestLLM()
    backup = Backup(spare, model="spare", probe_after=60.0)  # type: ignore[arg-type]
    builder = DigestBuilder(digest_llm, model="giga", backup=backup)  # type: ignore[arg-type]

    # Основной сервис давно не отвечал: сначала крошечный запрос, потом большая сводка.
    digest = await builder.build(some_posts(3), {})
    probe, real = digest_llm.requests
    assert probe["max_tokens"] == 1 and real["model"] == "giga" and len(digest.stories) == 3
    assert spare.requests == [] and not backup.main_down and not backup.probe_due

    # Основной сервис отказал: ту же сводку пишет запасная модель, и человек её получает.
    digest_llm.error = openai.APIConnectionError(request=httpx.Request("POST", "https://llm.test"))
    digest = await builder.build(some_posts(3), {})
    assert len(digest.stories) == 3 and [r["model"] for r in spare.requests] == ["spare"]
    assert len(digest_llm.requests) == 3 and backup.main_down
    # Пока отказ свеж, основной сервис не трогают вовсе.
    await builder.build(some_posts(2), {})
    assert len(digest_llm.requests) == 3 and len(spare.requests) == 2

    # Простой, и сервис не отвечает даже на проверочный запрос: большой запрос ему не уходит.
    backup.main_answered()
    backup._answered_at -= 120
    await builder.build(some_posts(2), {})
    assert [r.get("max_tokens") for r in digest_llm.requests[3:]] == [1, 1] and backup.main_down
    assert len(spare.requests) == 3


async def test_skipped_posts_are_mentioned_in_the_digest(
    deps: Deps, telegram: FakeTelegram, site: FakeChannels, digest_llm: FakeDigestLLM,
    telegraph: FakeTelegraph, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    for number in range(4):
        site.add_post("ru2ch", f"Новость {number}" + (" запретное" if number == 2 else ""))
    digest_llm.refuse_word = "запретное"
    telegram.clear()
    assert await make_digest(deps) is True
    (text,) = telegram.texts
    assert "1 канал · 4 поста → 3 сюжета" in text and "Читать статью" in text
    assert text.endswith("<i>Модель не стала читать 1 пост: сработал её фильтр содержания.</i>")
    assert "запретное" not in telegraph.text()

    # Без статьи та же пометка стоит в конце сводки в чате.
    telegraph.fail_with = "FLOOD_WAIT_300"
    site.add_post("ru2ch", "Ещё запретное", minutes_ago=0)
    site.add_post("ru2ch", "Свежая новость", minutes_ago=0)
    assert await make_digest(deps) is True
    assert telegram.last_text.endswith(
        "</blockquote>\n\n<i>Модель не стала читать 1 пост: сработал её фильтр содержания.</i>"
    )


# --- расписание ---


async def test_daily_digest_on_schedule(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    # Время через три часа: окно отправки — час, и «20:00» совпало бы с запуском теста вечером.
    later = (now_for(user) + dt.timedelta(hours=3)).strftime("%H:%M")
    llm.call(("update_settings", {"news_time": later})).say(f"Буду присылать в {later}.")
    await tg.text(f"присылай новости каждый день в {later}")
    result = llm.tool_results()[-1]
    assert result["settings"]["news_digest"] == later
    assert "каналы для новостей ещё не выбраны" in result["note"]
    assert await jobs.send_news_digests(deps) == 0  # время не наступило

    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость дня")
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        news.set_news_time(stored, now_for(stored).strftime("%H:%M"))
        await session.commit()
    telegram.clear()
    assert await jobs.send_news_digests(deps) == 1
    await drain(deps)
    assert "Читать статью" in telegram.last_text and len(digest_llm.requests) == 1
    assert await jobs.send_news_digests(deps) == 0  # сегодня уже присылали
    # Сводка по расписанию суточный предел запросов не расходует.
    assert [log.source for log in await digest_logs(deps)] == ["news_auto"]
    async with deps.db.session() as session:
        assert await news.digests_last_day(session, USER_ID) == 0

    llm.call(("update_settings", {"news_time": "off"})).say("Больше не присылаю.")
    await tg.text("не присылай новости по расписанию")
    assert llm.tool_results()[-1]["settings"]["news_digest"] == "off"
    assert (await stored_user(deps)).news_time is None


async def test_scheduled_digest_stays_quiet_without_channels(
    deps: Deps, telegram: FakeTelegram, digest_llm: FakeDigestLLM, user: User
) -> None:
    async with deps.db.session() as session:
        stored = await session.get(User, USER_ID)
        assert stored is not None
        news.set_news_time(stored, now_for(stored).strftime("%H:%M"))
        await session.commit()
    assert await jobs.send_news_digests(deps) == 1
    await drain(deps)
    assert telegram.calls == [] and digest_llm.requests == []


# --- прочее ---


async def test_forwarded_post_tells_the_assistant_which_channel_it_is(
    tg: UpdateFactory, llm: FakeLLM, site: FakeChannels, user: User
) -> None:
    llm.say("Это пост из канала Pavel Durov. Добавить канал в новости?")
    await tg.text("Telegram обновился", forwarded_from=("durov", "Pavel Durov"))
    content = llm.said()["content"]
    assert content == "[Пост переслан из канала «Pavel Durov» (@durov)]\nTelegram обновился"

    llm.say("У этого канала нет открытого имени.")
    await tg.text("Секрет", forwarded_from=(None, "Закрытый клуб"))
    assert "(закрытый канал без @имени)" in llm.said()["content"]


async def test_digest_never_starts_right_after_adding_channels(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    site.add_channel("ru2ch", "Ньюсач/Двач")
    site.add_post("ru2ch", "Новость")
    # «Хочу новости из канала» — ещё не просьба собрать платную сводку, даже если модель
    # решила иначе и вызвала оба инструмента сразу.
    llm.call(("add_news_channels", {"channels": ["@ru2ch"]}), ("make_news_digest", {})).say(
        "Добавил канал «Ньюсач/Двач»."
    )
    await tg.text("хочу видеть новости из @ru2ch")
    added, digest = llm.tool_results()
    assert [c["username"] for c in added["added"]] == ["@ru2ch"]
    assert digest["status"] == "not_started" and "платная" in digest["note"]
    await drain(deps)
    assert digest_llm.requests == []

    # Отдельной просьбой сводка запускается как обычно.
    llm.call(("make_news_digest", {})).say("Готовлю сводку.")
    await tg.text("что нового?")
    assert llm.tool_results()[-1]["status"] == "started"
    await drain(deps)
    assert len(digest_llm.requests) == 1


async def test_news_can_be_switched_off_by_the_owner(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, llm: FakeLLM, site: FakeChannels,
    digest_llm: FakeDigestLLM, user: User,
) -> None:  # fmt: skip
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    deps.agent._limits = ToolLimits(news_enabled=False)
    deps.settings.news_enabled = False
    llm.call(("add_news_channels", {"channels": ["@ru2ch"]}), ("make_news_digest", {})).say(
        "Новости на этом боте выключены."
    )
    await tg.text("что нового?")
    assert [r["error"] for r in llm.tool_results()] == [
        "новости из каналов на этом боте выключены"
    ] * 2
    await tg.text("/news")
    assert telegram.last_text == runner.NEWS_OFF
    assert await make_digest(deps) is False
    assert await jobs.send_news_digests(deps) == 0 and digest_llm.requests == []


async def test_costs_show_news_separately(
    deps: Deps, tg: UpdateFactory, telegram: FakeTelegram, site: FakeChannels, user: User
) -> None:
    await subscribe(deps, site, ("ru2ch", "Ньюсач/Двач"))
    site.add_post("ru2ch", "Новость")
    assert await make_digest(deps) is True
    await tg.text("/costs", user_id=ADMIN_ID)
    assert "поиск в интернете 0 на 0.00 ₽, сводки новостей 1 на 0.57 ₽" in telegram.last_text
