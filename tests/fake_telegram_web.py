"""Имитация открытых страниц каналов (t.me/s/<имя>) и сервиса Telegraph.

Разметка страницы канала повторяет настоящую, снятую 28.11.2026: блок текста
`js-message_text`, цитата в ответах `js-message_reply_text`, вложенный блок текста у постов
с несколькими фото, служебные записи, пагинация через `?before=`. Используется тестами и
скриптом проверки LLM.
"""

from __future__ import annotations

import datetime as dt
import html
import json
from dataclasses import dataclass, field
from urllib.parse import parse_qsl

import httpx

PAGE_SIZE = 20
CDN = "https://cdn4.telesco.pe/file"
TELEGRAPH_LIMIT = 64 * 1024


@dataclass
class FakePost:
    number: int
    when: dt.datetime
    text: str
    reply_quote: str | None = None  # пост — ответ на другой: цитата идёт отдельным блоком
    grouped: bool = False  # пост с несколькими фото: блок текста вложен сам в себя
    service: bool = False
    photo: str | None = None  # адрес фотографии поста
    video: bool = False  # пост с видео: у него заставка, а не фото
    link_preview: bool = False  # в посте ссылка с картинкой предпросмотра


@dataclass
class FakeChannel:
    username: str
    title: str
    posts: list[FakePost] = field(default_factory=list)


def _post_html(channel: FakeChannel, post: FakePost) -> str:
    ref = f"{channel.username}/{post.number}"
    body = html.escape(post.text).replace("\n", "<br/>")
    text = (
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">'
        f'<i class="emoji" style="background-image:url(\'//telegram.org/img/emoji/40/E2.png\')">'
        f"<b>⚡️</b></i><b>{body}</b><br/><br/>"
        f'<a href="https://t.me/+AbCdEf" target="_blank" rel="noopener">Подписаться</a></div>'
    )
    if post.grouped:
        text = f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>'
    media = ""
    if post.photo:
        photos = [post.photo, f"{CDN}/second-photo-of-album.jpg"] if post.grouped else [post.photo]
        media = "".join(
            f'<a class="tgme_widget_message_photo_wrap 5213268399977342843 1213808637_460007291" '
            f'href="https://t.me/{ref}" style="width:800px;background-image:url(\'{url}\')">'
            '<div class="tgme_widget_message_photo" style="padding-top:58.125%"></div></a>'
            for url in photos
        )
    if post.video:
        media += (
            '<a class="tgme_widget_message_video_player js-message_video_player" '
            f'href="https://t.me/{ref}"><i class="tgme_widget_message_video_thumb" '
            f"style=\"background-image:url('{CDN}/video-thumb.jpg')\"></i></a>"
        )
    if post.link_preview:
        text += (
            '<a class="tgme_widget_message_link_preview" href="https://example.com/article">'
            f'<i class="link_preview_right_image" style="background-image:url(\'{CDN}/link.jpg\')">'
            '</i><div class="link_preview_title" dir="auto">Заголовок сайта</div></a>'
        )
    reply = ""
    if post.reply_quote:
        reply = (
            f'<a class="tgme_widget_message_reply user-color-default" href="https://t.me/{ref}">'
            '<i class="tgme_widget_message_reply_thumb" '
            f"style=\"background-image:url('{CDN}/reply.jpg')\">"
            "</i>"
            '<div class="tgme_widget_message_author accent_color">'
            f'<span class="tgme_widget_message_author_name" dir="auto">{channel.title}</span>'
            '</div><div class="tgme_widget_message_text js-message_reply_text" dir="auto">'
            f"{html.escape(post.reply_quote)}</div></a>"
        )
    if post.service:
        text = (
            '<div class="tgme_widget_message_text js-message_text" dir="auto">Channel created</div>'
        )
    classes = "tgme_widget_message text_not_supported_wrap js-widget_message"
    if post.service:
        classes += " service_message"
    return (
        '<div class="tgme_widget_message_wrap js-widget_message_wrap">'
        f'<div class="{classes}" data-post="{ref}" data-view="eyJjIjo">'
        f'<div class="tgme_widget_message_user"><a href="https://t.me/{channel.username}">'
        '<i class="tgme_widget_message_user_photo bgcolor0"></i></a></div>'
        '<div class="tgme_widget_message_bubble">'
        '<div class="tgme_widget_message_author accent_color">'
        f'<a class="tgme_widget_message_owner_name" href="https://t.me/{channel.username}">'
        f'<span dir="auto">{html.escape(channel.title)}</span></a></div>'
        f"{reply}{media}{text}"
        '<div class="tgme_widget_message_reactions js-message_reactions">'
        '<span class="tgme_reaction"><i class="emoji"><b>👍</b></i>259</span></div>'
        '<div class="tgme_widget_message_footer compact js-message_footer">'
        '<div class="tgme_widget_message_info short js-message_info">'
        '<span class="tgme_widget_message_views">53K</span>'
        '<span class="tgme_widget_message_meta">'
        f'<a class="tgme_widget_message_date" href="https://t.me/{ref}">'
        f'<time datetime="{post.when.isoformat(timespec="seconds")}" class="time">'
        f"{post.when:%H:%M}</time></a></span></div></div></div></div></div>"
    )


class FakeChannels:
    def __init__(self) -> None:
        self.channels: dict[str, FakeChannel] = {}
        self.requests: list[httpx.Request] = []
        self.fail_with: int | None = None

    def add_channel(self, username: str, title: str) -> FakeChannel:
        channel = FakeChannel(username, title)
        self.channels[username.lower()] = channel
        return channel

    def add_post(
        self,
        username: str,
        text: str,
        *,
        minutes_ago: float = 5,
        reply_quote: str | None = None,
        grouped: bool = False,
        service: bool = False,
        photo: str | None = None,
        video: bool = False,
        link_preview: bool = False,
    ) -> FakePost:
        """Добавляет пост. Посты нужно добавлять от старых к новым."""
        channel = self.channels[username.lower()]
        when = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_ago)
        number = (channel.posts[-1].number if channel.posts else 100) + 1
        post = FakePost(
            number, when, text, reply_quote, grouped, service, photo, video, link_preview
        )
        channel.posts.append(post)
        return post

    def pages_requested(self, username: str) -> int:
        suffix = f"/s/{username}".lower()
        return sum(1 for r in self.requests if r.url.path.lower() == suffix)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with, text="error")
        name = request.url.path.removeprefix("/s/")
        channel = self.channels.get(name.lower())
        if channel is None:
            # Так настоящий Telegram отвечает на имена без открытой ленты.
            return httpx.Response(302, headers={"Location": f"https://t.me/{name}"})
        before = request.url.params.get("before")
        posts = [p for p in channel.posts if before is None or p.number < int(before)]
        page = posts[-PAGE_SIZE:]
        more = ""
        if page and len(posts) > len(page):
            more = f'<link rel="prev" href="/s/{channel.username}?before={page[0].number}">'
        body = "".join(_post_html(channel, post) for post in page)
        return httpx.Response(
            200,
            text="<!DOCTYPE html><html><head>"
            f'<meta property="og:title" content="{html.escape(channel.title)}">'
            f'<meta property="og:description" content="Описание канала">{more}</head><body>'
            f'<section class="tgme_channel_history js-message_history">{body}</section>'
            "</body></html>",
        )


class FakeTelegraph:
    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.pages: list[dict[str, str]] = []
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.hosts: list[str] = []  # к какому адресу пришёл каждый запрос
        # Код ошибки, которым сервис отвечает на создание страницы.
        self.fail_with: str | None = None
        # Адреса, закрытые провайдером: соединение с ними не устанавливается.
        self.unreachable: set[str] = set()
        # Адреса, вместо которых провайдер отдаёт свою страницу-заглушку.
        self.stubbed: set[str] = set()
        # Сколько ближайших запросов останутся без ответа, по какому адресу бы они ни пришли.
        self.silent_requests = 0

    def content(self, index: int = -1) -> list[object]:
        """Содержимое опубликованной страницы в разобранном виде."""
        return json.loads(self.pages[index]["content"])

    def text(self, index: int = -1) -> str:
        """Весь текст страницы подряд — для проверок «есть ли на странице такая строка»."""
        parts: list[str] = []

        def walk(item: object) -> None:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for child in item.get("children", []):
                    walk(child)

        for item in self.content(index):
            walk(item)
        return "\n".join(parts)

    def tags(self, index: int = -1) -> list[str]:
        """Теги верхнего уровня по порядку — по ним видно, как устроена страница."""
        return [item["tag"] for item in self.content(index) if isinstance(item, dict)]

    def images(self, index: int = -1) -> list[str]:
        return [
            item["children"][0]["attrs"]["src"]
            for item in self.content(index)
            if isinstance(item, dict) and item["tag"] == "figure"
        ]

    def links(self, index: int = -1) -> list[str]:
        found: list[str] = []

        def walk(item: object) -> None:
            if isinstance(item, dict):
                if item.get("tag") == "a":
                    found.append(item["attrs"]["href"])
                for child in item.get("children", []):
                    walk(child)

        for item in self.content(index):
            walk(item)
        return found

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.hosts.append(host)
        if self.silent_requests:
            self.silent_requests -= 1
            raise httpx.ConnectTimeout("сеть не отвечает", request=request)
        if host in self.unreachable:
            raise httpx.ConnectTimeout("адрес закрыт провайдером", request=request)
        if host in self.stubbed:
            return httpx.Response(200, text="<html>Доступ к ресурсу ограничен</html>")
        method = request.url.path.strip("/")
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        self.requests.append((method, form))
        if method == "createAccount":
            token = f"telegraph-token-{len(self.tokens) + 1}"
            self.tokens.append(token)
            result = {"short_name": form["short_name"], "access_token": token}
            return httpx.Response(200, json={"ok": True, "result": result})
        if method == "createPage":
            if self.fail_with:
                return httpx.Response(200, json={"ok": False, "error": self.fail_with})
            if form.get("access_token") not in self.tokens:
                return httpx.Response(200, json={"ok": False, "error": "ACCESS_TOKEN_INVALID"})
            if len(form["content"].encode()) > TELEGRAPH_LIMIT:
                return httpx.Response(200, json={"ok": False, "error": "CONTENT_TOO_BIG"})
            self.pages.append(form)
            # Зеркало возвращает адрес страницы на своём домене.
            path = f"Novosti-11-28-{len(self.pages)}"
            url = f"https://{host.removeprefix('api.')}/{path}"
            return httpx.Response(200, json={"ok": True, "result": {"url": url, "path": path}})
        return httpx.Response(200, json={"ok": False, "error": "UNKNOWN_METHOD"})
