"""Сводка новостей из каналов: сбор постов, статья в Telegraph и сообщение пользователю.

Сводка готовится около минуты, поэтому работает в фоне: бот сразу отвечает, что взялся,
а готовую статью присылает отдельным сообщением.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import html
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import LinkPreviewOptions
from aiogram.utils.chat_action import ChatActionSender
from cryptography.fernet import InvalidToken

from app.bot.formatting import esc, plural
from app.bot.sending import send_html
from app.channels import ChannelError, Post
from app.db.models import NewsChannel, User
from app.deps import Deps
from app.errors import AssistantError
from app.google.oauth import TokenCipher
from app.llm.digest import SECTIONS, Story
from app.services import history, news, web
from app.services.users import tz_of
from app.telegraph import MAX_CONTENT_BYTES, Node, TelegraphError, content_size, node
from app.timeutils import MONTHS_GEN, utcnow

log = logging.getLogger(__name__)

Source = Literal["request", "schedule"]

# Запас до предела Telegraph: заголовок и служебные поля страницы тоже занимают место.
ARTICLE_BUDGET = MAX_CONTENT_BYTES - 4 * 1024
# Ссылок на источники у одного сюжета: по одной на канал.
MAX_STORY_LINKS = 4
# Сколько заголовков показать прямо в сообщении, рядом со ссылкой на статью.
HEADLINES_IN_MESSAGE = 5
# Не меньше стольких постов берётся из каждого канала, сколько бы каналов ни было.
MIN_POSTS_PER_CHANNEL = 20

NEWS_OFF = "Новости из каналов на этом боте выключены."
NO_CHANNELS = (
    "📰 Каналы для новостей пока не выбраны.\n\n"
    "Напиши, например: «хочу видеть новости из @durov и @telegram» — подойдёт @имя канала "
    "или ссылка на него. Читать можно только публичные каналы."
)
STARTED = "📰 Собираю новости из каналов — пришлю статью примерно через минуту."
ALREADY_RUNNING = "📰 Сводка уже готовится — пришлю, как только будет готова."
NO_NEW_POSTS = "📰 Новых постов в твоих каналах {period} не было."
FAILED = "📰 Не получилось собрать сводку: {reason}"


@dataclass(frozen=True)
class Article:
    content: list[Node]
    main: list[Story]
    extra: list[Story]
    dropped: int  # сюжеты, которые не поместились на страницу


def period_label(since: dt.datetime, now: dt.datetime, full_day: bool) -> str:
    """«за сутки», «с 12:40» или «со вчера, 21:30». Время — местное для пользователя."""
    if full_day:
        return "за сутки"
    if since.date() == now.date():
        return f"с {since:%H:%M}"
    return f"со вчера, {since:%H:%M}"


def _sources(story: Story, titles: Mapping[str, str]) -> list[Node]:
    """Ссылки на исходные посты: по одной на канал, в порядке упоминания."""
    first: dict[str, Post] = {}
    for post in story.posts:
        first.setdefault(post.channel, post)
    nodes: list[Node] = []
    for channel, post in list(first.items())[:MAX_STORY_LINKS]:
        if nodes:
            nodes.append(", ")
        nodes.append(node("a", titles.get(channel, channel), href=post.url))
    return nodes


def _picture(story: Story) -> list[Node]:
    """Картинка сюжета — первая фотография из его постов. Сюжет без фото идёт без картинки."""
    for post in story.posts:
        if post.photo:
            return [node("figure", node("img", src=post.photo))]
    return []


def compose_article(
    stories: Sequence[Story],
    titles: Mapping[str, str],
    *,
    intro: str,
    main_count: int,
    budget: int = ARTICLE_BUDGET,
) -> Article:
    """Собирает страницу: сначала главное, затем остальные сюжеты — пока хватает места.

    Сюжеты приходят упорядоченными по значимости. Первые `main_count` идут в раздел
    «Главное», остальные — следом по рубрикам. У сюжета, в исходном посте которого есть
    фотография, она стоит перед текстом, так что статью можно листать как ленту. Что не
    поместилось в предел страницы, отбрасывается с конца, а в статье остаётся строка о том,
    сколько их.
    """
    main = list(stories[:main_count])
    rest = list(stories[main_count:])

    def build(extra: Sequence[Story], dropped: int) -> list[Node]:
        content: list[Node] = [node("p", node("i", intro)), node("h3", "Главное")]
        for story in main:
            content.append(node("h4", story.title))
            content += _picture(story)
            content.append(node("p", f"{story.summary} ", node("i", *_sources(story, titles))))
        if extra:
            content.append(node("h3", "Ещё новости"))
            for section in SECTIONS:
                items = [s for s in extra if s.section == section]
                if items:
                    content.append(node("h4", section))
                for story in items:
                    content += _picture(story)
                    sources = node("i", *_sources(story, titles))
                    content.append(
                        node("p", node("b", f"{story.title}. "), f"{story.summary} ", sources)
                    )
        if dropped:
            word = plural(dropped, "сюжет", "сюжета", "сюжетов")
            content.append(node("p", node("i", f"Ещё {dropped} {word} не поместились в статью.")))
        return content

    # Главное должно войти всегда; если даже оно не помещается, убираем сюжеты с конца.
    while len(main) > 1 and content_size(build([], len(rest))) > budget:
        rest.insert(0, main.pop())
    extra: list[Story] = []
    for index, story in enumerate(rest):
        if content_size(build([*extra, story], len(rest) - index - 1)) > budget:
            break
        extra.append(story)
    dropped = len(rest) - len(extra)
    return Article(content=build(extra, dropped), main=main, extra=extra, dropped=dropped)


def _posts_line(posts: int, stories: int) -> str:
    return (
        f"{posts} {plural(posts, 'пост', 'поста', 'постов')} → "
        f"{stories} {plural(stories, 'сюжет', 'сюжета', 'сюжетов')}"
    )


def _counts_line(channels: int, posts: int, stories: int) -> str:
    word = plural(channels, "канал", "канала", "каналов")
    return f"{channels} {word} · {_posts_line(posts, stories)}"


def _failed_line(failed: Sequence[str]) -> str:
    return f"\n\n<i>Не удалось прочитать: {esc(', '.join(failed))}.</i>" if failed else ""


def format_message(
    label: str, counts: str, article: Article, url: str, failed: Sequence[str]
) -> str:
    """Короткое сообщение со ссылкой на статью и главными заголовками."""
    headlines = "\n".join(f"• {esc(s.title)}" for s in article.main[:HEADLINES_IN_MESSAGE])
    return (
        f"📰 <b>Новости {esc(label)}</b>\n{counts}\n\n{headlines}\n\n"
        f'📖 <a href="{html.escape(url, quote=True)}">Читать статью</a>{_failed_line(failed)}'
    )


def format_fallback(
    label: str,
    counts: str,
    article: Article,
    titles: Mapping[str, str],
    failed: Sequence[str],
) -> str:
    """Главное прямо в чате — на случай, когда статью опубликовать не удалось."""
    lines = [f"📰 <b>Новости {esc(label)}</b>\n{counts}"]
    for story in article.main:
        first: dict[str, Post] = {}
        for post in story.posts:
            first.setdefault(post.channel, post)
        links = ", ".join(
            f'<a href="{html.escape(post.url, quote=True)}">{esc(titles.get(channel, channel))}</a>'
            for channel, post in list(first.items())[:MAX_STORY_LINKS]
        )
        lines.append(f"<b>{esc(story.title)}</b>\n{esc(story.summary)} <i>{links}</i>")
    lines.append("<i>Страницу со статьёй создать не удалось, поэтому присылаю главное сюда.</i>")
    return "\n\n".join(lines) + _failed_line(failed)


async def _say(deps: Deps, user_id: int, text: str) -> None:
    with contextlib.suppress(TelegramAPIError):
        await send_html(deps.bot, user_id, text)


async def _collect(
    deps: Deps, channels: Sequence[NewsChannel], since: dt.datetime, day_ago: dt.datetime
) -> tuple[list[Post], list[str]]:
    """Новые посты всех каналов и названия каналов, которые прочитать не удалось.

    У канала, который уже попадал в сводку, новыми считаются посты с номером больше
    запомненного (но не старше суток); у остальных — посты, вышедшие после `since`.
    """
    assert deps.channels is not None
    reader = deps.channels
    per_channel = max(MIN_POSTS_PER_CHANNEL, deps.settings.news_max_posts // len(channels))
    results = await asyncio.gather(
        *(
            reader.posts_since(
                c.username,
                since if c.last_post is None else day_ago,
                limit=per_channel,
                after=c.last_post,
            )
            for c in channels
        ),
        return_exceptions=True,
    )
    posts: list[Post] = []
    failed: list[str] = []
    for channel, result in zip(channels, results, strict=True):
        if isinstance(result, ChannelError):
            log.info("канал @%s не прочитан: %s", channel.username, result)
            failed.append(channel.title)
        elif isinstance(result, BaseException):
            raise result
        else:
            posts += result
    posts.sort(key=lambda p: (p.when, p.channel, p.number))
    return posts[-deps.settings.news_max_posts :], failed


async def _telegraph_token(deps: Deps, *, renew: bool = False) -> str:
    """Токен учётной записи Telegraph: хранится в базе зашифрованным, заводится один раз."""
    assert deps.telegraph is not None
    cipher = TokenCipher(deps.settings.token_encryption_key.get_secret_value())
    async with deps.db.session() as session:
        stored = None if renew else await news.get_state(session, news.TELEGRAPH_TOKEN_KEY)
        if stored:
            with contextlib.suppress(InvalidToken):
                return cipher.decrypt(stored)
        token = await deps.telegraph.create_account(deps.bot_username or "assistant", "")
        await news.set_state(session, news.TELEGRAPH_TOKEN_KEY, cipher.encrypt(token))
        await session.commit()
        return token


async def _publish(deps: Deps, title: str, content: list[Node]) -> str | None:
    """Публикует статью и возвращает её адрес. None — Telegraph недоступен."""
    if deps.telegraph is None:
        return None
    try:
        token = await _telegraph_token(deps)
        try:
            return await deps.telegraph.create_page(token, title=title, content=content)
        except TelegraphError as exc:
            if exc.code != "ACCESS_TOKEN_INVALID":
                raise
            # Учётную запись могли отозвать — заводим новую и пробуем ещё раз.
            token = await _telegraph_token(deps, renew=True)
            return await deps.telegraph.create_page(token, title=title, content=content)
    except TelegraphError as exc:
        log.warning(
            "не удалось опубликовать статью в Telegraph: %s. Проверить адреса сервиса с этого "
            "компьютера: python -m scripts.check_news --telegraph",
            exc,
        )
        return None


async def _run(deps: Deps, user_id: int, source: Source, announce: bool) -> bool:
    settings = deps.settings
    assert deps.channels is not None and deps.digest is not None
    asked = source == "request"
    async with deps.db.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            return False
        channels = await news.list_channels(session, user_id)
        if not channels:
            if asked:
                await _say(deps, user_id, NO_CHANNELS)
            return False
        if asked and await news.digests_last_day(session, user_id) >= settings.news_daily_limit:
            limit = settings.news_daily_limit
            await _say(
                deps,
                user_id,
                f"📰 На сегодня сводки закончились: по запросу доступно {limit} в сутки.",
            )
            return False
        now = utcnow()
        since, full_day = news.period_start(user, now)
        day_ago = now - news.PERIOD_LIMIT
        tz = tz_of(user)
    if announce:
        await _say(deps, user_id, STARTED)
    titles = {c.username: c.title for c in channels}
    label = period_label(since.astimezone(tz), now.astimezone(tz), full_day)

    async with ChatActionSender.typing(bot=deps.bot, chat_id=user_id):
        posts, failed = await _collect(deps, channels, since, day_ago)
        if not posts:
            if failed and len(failed) == len(channels):
                reason = "ни один из каналов сейчас не читается. Попробуй позже."
                await _say(deps, user_id, FAILED.format(reason=reason))
            else:
                await _say(deps, user_id, NO_NEW_POSTS.format(period=label))
            return False
        try:
            digest = await deps.digest.build(posts, titles)
        except AssistantError as exc:
            await _say(deps, user_id, FAILED.format(reason=esc(exc)))
            return False
        # Модель уже отработала — сводка учитывается сразу, даже если сообщение не дойдёт.
        async with deps.db.session() as session:
            await web.log_search(
                session,
                user_id,
                ", ".join(f"@{c.username}" for c in channels),
                news.SOURCE_REQUEST if asked else news.SOURCE_SCHEDULE,
                digest.cost,
            )
            await session.commit()
        counts = _counts_line(len(channels) - len(failed), len(posts), len(digest.stories))
        local_now = now.astimezone(tz)
        day = f"{local_now.day} {MONTHS_GEN[local_now.month - 1]}"
        names = ", ".join(c.title for c in channels if c.title not in failed)
        article = compose_article(
            digest.stories,
            titles,
            intro=f"Каналы: {names}. {_posts_line(len(posts), len(digest.stories))}.",
            main_count=settings.news_main_stories,
        )
        url = await _publish(deps, f"Новости {label} · {day}", article.content)

    if url:
        await deps.bot.send_message(
            user_id,
            format_message(label, counts, article, url, failed),
            # По ссылке на статью Telegram показывает кнопку «Быстрый просмотр».
            link_preview_options=LinkPreviewOptions(is_disabled=False, url=url),
        )
    else:
        await send_html(deps.bot, user_id, format_fallback(label, counts, article, titles, failed))

    async with deps.db.session() as session:
        user = await session.get(User, user_id)
        if user is not None:
            # Следующая сводка начнётся с этого момента.
            user.news_last_at = now
        newest: dict[str, int] = {}
        for post in posts:
            newest[post.channel] = max(newest.get(post.channel, 0), post.number)
        for channel in await news.list_channels(session, user_id):
            if channel.username in newest:
                channel.last_post = newest[channel.username]
        note = "\n".join(f"• {s.title} — {s.summary}" for s in article.main)
        await history.note_bot_message(session, user_id, f"Сводка новостей {label}:\n{note}")
        await session.commit()
    return True


async def run_digest(deps: Deps, user_id: int, source: Source, *, announce: bool = False) -> bool:
    """Готовит и присылает сводку новостей. Возвращает True, если она отправлена.

    `announce` — сначала написать, что сводка готовится: нужно, когда её запросили кнопкой
    и ассистент сам об этом не сказал.
    """
    asked = source == "request"
    if deps.channels is None or deps.digest is None or not deps.settings.news_enabled:
        if asked:
            await _say(deps, user_id, NEWS_OFF)
        return False
    if user_id in deps.news_running:
        if asked:
            await _say(deps, user_id, ALREADY_RUNNING)
        return False
    deps.news_running.add(user_id)
    try:
        async with deps.news_slots:
            return await _run(deps, user_id, source, announce)
    except TelegramForbiddenError:
        log.info("пользователь %s заблокировал бота, сводка новостей не отправлена", user_id)
        return False
    except Exception:
        log.exception("ошибка при подготовке сводки новостей для пользователя %s", user_id)
        await _say(deps, user_id, FAILED.format(reason="что-то пошло не так. Попробуй позже."))
        return False
    finally:
        deps.news_running.discard(user_id)
