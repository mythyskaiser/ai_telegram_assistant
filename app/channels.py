"""Чтение публичных Telegram-каналов через их открытую веб-страницу.

Bot API не даёт боту читать каналы, в которых он не состоит, а входить под аккаунтом
человека незачем: у каждого публичного канала есть страница `t.me/s/<имя>` с последними
постами. Закрытые каналы — те, куда попадают по ссылке-приглашению, — так не читаются.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx

from app.errors import AssistantError

PAGE_URL = "https://t.me/s/{username}"
POST_URL = "https://t.me/{username}/{number}"
# Страница отдаёт около 20 постов; столько страниц хватает на сутки очень активного канала.
MAX_PAGES = 12
PAGE_DELAY = 0.3
# Без заголовка браузера страница иногда приходит без постов.
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36",
    "Accept-Language": "ru,en;q=0.8",
}

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?(?P<name>[^/?#\s]+)",
    re.IGNORECASE,
)
_PHOTO_RE = re.compile(r"background-image:\s*url\('(https://[^'\s]+)'\)")
_DOMAIN_RE = re.compile(r"^tg://resolve\?domain=(?P<name>[A-Za-z0-9_]+)", re.IGNORECASE)
# Пути t.me, которые выглядят как имя, но каналом не являются.
_RESERVED = {"joinchat", "addstickers", "addemoji", "share", "c", "s", "proxy", "login", "iv"}

PRIVATE_CHANNEL = (
    "это закрытый канал (ссылка-приглашение): читать можно только публичные каналы, у которых "
    "есть @имя"
)
NEED_USERNAME = "нужно @имя канала или ссылка на него вида t.me/имя. По названию канал найти нельзя"


class ChannelError(AssistantError):
    """Канал не найден, закрыт или Telegram не ответил."""


@dataclass(frozen=True)
class Channel:
    username: str
    title: str


@dataclass(frozen=True)
class Post:
    channel: str  # @имя канала без «@»
    number: int
    when: dt.datetime  # UTC
    text: str
    photo: str | None = None  # адрес первой фотографии поста, если она есть

    @property
    def url(self) -> str:
        return POST_URL.format(username=self.channel, number=self.number)


def parse_reference(reference: str) -> str:
    """Имя канала из «@имя», «t.me/имя», «https://t.me/s/имя», «t.me/имя/123».

    `ChannelError`, если это ссылка-приглашение в закрытый канал или вовсе не имя.
    """
    text = reference.strip().strip("«»\"'.,;")
    lowered = text.lower()
    if "joinchat/" in lowered or "t.me/+" in lowered or text.startswith("+") or "/c/" in lowered:
        raise ChannelError(PRIVATE_CHANNEL)
    match = _LINK_RE.match(text) or _DOMAIN_RE.match(text)
    name = match.group("name") if match else text.removeprefix("@")
    if name.lower() in _RESERVED or not _USERNAME_RE.match(name):
        raise ChannelError(f"«{reference.strip()}» — {NEED_USERNAME}")
    return name


@dataclass
class _RawPost:
    ref: str  # «имя/номер» из атрибута data-post
    service: bool
    parts: list[str] = field(default_factory=list)
    when: str | None = None
    text_done: bool = False
    photo: str | None = None


class _PageParser(HTMLParser):
    """Достаёт со страницы канала название и посты.

    Текст поста лежит в блоке с классом `js-message_text`. Рядом бывает блок
    `js-message_reply_text` — цитата поста, на который отвечают; его брать нельзя. У постов
    с несколькими фото блок текста вложен сам в себя, поэтому считается глубина вложенности.

    Фотография поста — ссылка с классом `tgme_widget_message_photo_wrap`, адрес картинки
    записан в её стиле. Миниатюры в цитатах, заставки видео и картинки предпросмотра ссылок
    имеют другие классы и за фото поста не считаются.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self.posts: list[_RawPost] = []
        self._text_depth = 0
        self._in_date = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if tag == "meta" and values.get("property") == "og:title":
            self.title = values.get("content") or self.title
            return
        if self._text_depth:
            if tag == "div":
                self._text_depth += 1
            elif tag == "br":
                self.posts[-1].parts.append("\n")
            return
        if tag == "div" and "tgme_widget_message" in classes and values.get("data-post"):
            self.posts.append(_RawPost(values["data-post"] or "", "service_message" in classes))
        elif tag == "div" and "js-message_text" in classes and self.posts:
            if not self.posts[-1].text_done:
                self._text_depth = 1
        elif tag == "a" and "tgme_widget_message_photo_wrap" in classes and self.posts:
            match = _PHOTO_RE.search(values.get("style") or "")
            if match and self.posts[-1].photo is None:
                self.posts[-1].photo = match.group(1)
        elif tag == "a" and "tgme_widget_message_date" in classes:
            self._in_date = True
        elif tag == "time" and self._in_date and self.posts:
            self.posts[-1].when = values.get("datetime")

    def handle_endtag(self, tag: str) -> None:
        if self._text_depth:
            if tag == "div":
                self._text_depth -= 1
                if not self._text_depth:
                    self.posts[-1].text_done = True
        elif tag == "a":
            self._in_date = False

    def handle_data(self, data: str) -> None:
        if self._text_depth:
            self.posts[-1].parts.append(data)


def parse_page(page: str) -> tuple[str | None, list[Post]]:
    """Название канала и посты со страницы, от старых к новым. Служебные записи пропущены."""
    parser = _PageParser()
    parser.feed(page)
    parser.close()
    posts = []
    for raw in parser.posts:
        username, _, number = raw.ref.partition("/")
        if raw.service or not number.isdigit() or not raw.when:
            continue
        try:
            when = dt.datetime.fromisoformat(raw.when).astimezone(dt.UTC)
        except ValueError:
            continue
        text = " ".join("".join(raw.parts).split())
        posts.append(
            Post(channel=username, number=int(number), when=when, text=text, photo=raw.photo)
        )
    return parser.title, posts


class ChannelReader:
    def __init__(self, http: httpx.AsyncClient, *, page_delay: float = PAGE_DELAY) -> None:
        self._http = http
        self._page_delay = page_delay

    async def _page(self, username: str, before: int | None = None) -> str | None:
        """HTML страницы канала. None — у такого имени нет открытой страницы с постами."""
        params = {"before": str(before)} if before else None
        try:
            response = await self._http.get(
                PAGE_URL.format(username=username),
                params=params,
                headers=HEADERS,
                follow_redirects=False,
                timeout=20,
            )
        except httpx.HTTPError as exc:
            raise ChannelError("Telegram сейчас не отвечает, попробуй позже") from exc
        if response.is_redirect:
            # Так Telegram отвечает на имена, у которых нет ленты: закрытые каналы, группы,
            # люди, боты и несуществующие имена.
            return None
        if response.status_code != 200:
            raise ChannelError(f"Telegram вернул ошибку {response.status_code}, попробуй позже")
        return response.text

    async def resolve(self, reference: str) -> Channel:
        """Проверяет, что канал существует и читается, и возвращает его название."""
        username = parse_reference(reference)
        page = await self._page(username)
        title, posts = parse_page(page) if page else (None, [])
        if not posts:
            raise ChannelError(
                f"не нашёл публичный канал @{username}: такого имени нет, либо это закрытый "
                "канал, группа или личный аккаунт"
            )
        # Регистр имени берём из самого канала: пользователь мог написать его как угодно.
        return Channel(username=posts[-1].channel, title=(title or username).strip())

    async def posts_since(
        self, username: str, since: dt.datetime, *, limit: int, after: int | None = None
    ) -> list[Post]:
        """Посты канала с текстом, вышедшие после `since`: не больше `limit` самых свежих.

        `after` — номер поста, который уже учтён: берутся только посты с большим номером.
        """
        found: dict[int, Post] = {}
        before: int | None = None
        for page_number in range(MAX_PAGES):
            if page_number:
                await asyncio.sleep(self._page_delay)
            page = await self._page(username, before)
            if page is None:
                raise ChannelError(f"канал @{username} больше не читается: он закрыт или удалён")
            _, posts = parse_page(page)
            if not posts:
                break
            for post in posts:
                if post.when >= since and post.text and (after is None or post.number > after):
                    found[post.number] = post
            oldest = min(posts, key=lambda p: p.number)
            seen_before = after is not None and oldest.number <= after
            if oldest.when < since or seen_before or len(found) >= limit or oldest.number <= 1:
                break
            before = oldest.number
        ordered = sorted(found.values(), key=lambda p: (p.when, p.number))
        return ordered[-limit:]
