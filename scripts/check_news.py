"""Проверка сводки новостей на настоящих каналах и настоящей модели.

Читает посты публичных каналов за сутки, собирает сводку моделью (LLM_API_KEY и NEWS_MODEL из
.env или окружения) и показывает, что получилось: сколько постов, сюжетов, склеек и сколько
это стоило. С ключом --publish ещё и публикует статью в Telegraph и печатает её адрес. Токен
бота и Telegram-аккаунт не нужны.

    python -m scripts.check_news @durov @telegram
    python -m scripts.check_news @durov @telegram --publish

Если бот присылает сводку сообщениями, а не статьёй, значит, с этого компьютера не отвечает
Telegraph. Проверить его адреса отдельно — бесплатно, модель не нужна:

    python -m scripts.check_news --telegraph
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys
import time

import httpx
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.bot.news import ARTICLE_BUDGET, compose_article
from app.channels import ChannelError, ChannelReader, Post
from app.errors import AssistantError
from app.llm.agent import create_llm_client
from app.llm.digest import DigestBuilder
from app.llm.providers import Backup
from app.llm.tier import ServiceTier
from app.telegraph import API_URLS, MAX_CONTENT_BYTES, Telegraph, TelegraphError, content_size


class TelegraphSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegraph_proxy: str = ""


async def check_telegraph() -> int:
    """Пробует каждый адрес Telegraph по отдельности и говорит, какой отвечает."""
    proxy = TelegraphSettings().telegraph_proxy
    print("Проверяю адреса Telegraph" + (f" через прокси {proxy}" if proxy else "") + ":")
    working = 0
    async with httpx.AsyncClient() as http:
        for url in API_URLS:
            started = time.monotonic()
            try:
                await Telegraph(http, api_urls=[url], proxy=proxy).create_account("check", "")
            except TelegraphError as exc:
                print(f"✗ {url}: {exc.code} — {time.monotonic() - started:.1f} с")
            else:
                working += 1
                print(f"✓ {url}: отвечает — {time.monotonic() - started:.1f} с")
    if working:
        print("\nСтатьи будут создаваться: бот сам выбирает адрес, который отвечает.")
        return 0
    print(
        "\nНи один адрес не отвечает: скорее всего, их закрыл провайдер. Сводка будет приходить "
        "сообщениями.\nЧтобы получать статьи, укажи в .env прокси: "
        "TELEGRAPH_PROXY=http://адрес:порт — либо включи VPN на этом компьютере."
    )
    return 1


class NewsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    llm_base_url: str = "https://routerai.ru/api/v1"
    llm_api_key: SecretStr
    # Как и в боте: с запасным сервисом сводку пишет он, а основной — только если в
    # NEWS_MODEL названа та же модель, что в LLM_MODEL.
    llm_model: str = "openai/gpt-6-luna"
    llm_service_tier: str = "priority"
    llm_backup_base_url: str = ""
    llm_backup_api_key: SecretStr = SecretStr("")
    llm_backup_model: str = ""
    llm_backup_service_tier: str = ""
    llm_probe_after: float = 0.0
    news_model: str = "openai/gpt-6-luna"
    news_posts_per_request: int = 0
    news_timeout: float = 180.0
    news_main_stories: int = 25
    news_max_posts: int = 240
    telegraph_proxy: str = ""


async def run(references: list[str], hours: float, publish: bool) -> int:
    try:
        settings = NewsSettings()  # type: ignore[call-arg]
    except ValidationError:
        print("Не задан LLM_API_KEY (в .env или в окружении).", file=sys.stderr)
        return 2
    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
    async with httpx.AsyncClient(timeout=20) as http:
        reader = ChannelReader(http)
        titles: dict[str, str] = {}
        posts: list[Post] = []
        per_channel = max(20, settings.news_max_posts // len(references))
        for reference in references:
            try:
                channel = await reader.resolve(reference)
                found = await reader.posts_since(channel.username, since, limit=per_channel)
            except ChannelError as exc:
                print(f"✗ {reference}: {exc}")
                continue
            titles[channel.username] = channel.title
            posts += found
            chars = sum(len(p.text) for p in found)
            photos = sum(1 for p in found if p.photo)
            print(
                f"✓ @{channel.username} «{channel.title}»: {len(found)} постов, {chars} знаков, "
                f"с фото {photos}"
            )
        if not posts:
            print("Постов за период нет — сводку собирать не из чего.")
            return 1
        posts.sort(key=lambda p: (p.when, p.channel, p.number))
        posts = posts[-settings.news_max_posts :]

        primary = create_llm_client(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key.get_secret_value(),
            timeout=settings.news_timeout,
        )
        backup = None
        if settings.llm_backup_base_url and settings.llm_backup_model:
            backup = Backup(
                create_llm_client(
                    base_url=settings.llm_backup_base_url,
                    api_key=settings.llm_backup_api_key.get_secret_value(),
                    timeout=settings.news_timeout,
                ),
                model=settings.llm_backup_model,
                tier=ServiceTier(settings.llm_backup_service_tier),
                probe_after=settings.llm_probe_after,
            )
        on_main = backup is None or settings.news_model == settings.llm_model
        builder = DigestBuilder(
            primary if on_main or backup is None else backup.client,
            model=settings.news_model,
            timeout=settings.news_timeout,
            service_tier=ServiceTier(settings.llm_service_tier)
            if on_main or backup is None
            else backup.tier,
            posts_per_request=settings.news_posts_per_request,
            backup=backup if on_main else None,
        )
        where = "основной сервис" if on_main else "запасной сервис"
        print(f"Сводку пишет {settings.news_model} ({where})")
        started = time.monotonic()
        try:
            digest = await builder.build(posts, titles)
        except AssistantError as exc:
            print(f"✗ Модель не собрала сводку: {exc}")
            return 1
        elapsed = time.monotonic() - started
        merged = [s for s in digest.stories if len(s.posts) > 1]
        across = [s for s in merged if len({p.channel for p in s.posts}) > 1]
        used = {(p.channel, p.number) for s in digest.stories for p in s.posts}
        cost = f"{digest.cost:.2f} ₽" if digest.cost is not None else "провайдер не сообщил"
        print(
            f"\nМодель {settings.news_model}: {elapsed:.0f} с, стоимость {cost}\n"
            f"Постов {len(posts)} → сюжетов {len(digest.stories)}; склеено из нескольких постов "
            f"{len(merged)}, из них из разных каналов {len(across)}; постов без сюжета "
            f"(реклама, шутки) {len(posts) - len(used)}"
            + (
                f"; модель отказалась читать постов: {digest.skipped} (фильтр содержания)"
                if digest.skipped
                else ""
            )
        )

        article = compose_article(
            digest.stories,
            titles,
            intro=f"Каналы: {', '.join(titles.values())}.",
            main_count=settings.news_main_stories,
        )
        size = content_size(article.content)
        pictures = sum(1 for item in article.content if item["tag"] == "figure")  # type: ignore[index]
        print(
            f"Статья: главное {len(article.main)}, ещё {len(article.extra)}, не поместилось "
            f"{article.dropped}, картинок {pictures}; {size} байт из {ARTICLE_BUDGET} (предел "
            f"сервиса {MAX_CONTENT_BYTES})\n"
        )
        for story in digest.stories[:8]:
            sources = ", ".join(sorted({titles[p.channel] for p in story.posts}))
            print(f"• [{story.section}] {story.title}\n    {story.summary[:200]}\n    — {sources}")

        if publish:
            telegraph = Telegraph(http, proxy=settings.telegraph_proxy)
            try:
                token = await telegraph.create_account("news-check", "")
                url = await telegraph.create_page(
                    token, title="Новости за сутки · проверка", content=article.content
                )
            except TelegraphError as exc:
                print(f"\n✗ Статью опубликовать не удалось: {exc.code}")
                print("  Подробности: python -m scripts.check_news --telegraph")
                return 1
            print(f"\nСтатья опубликована: {url}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Проверка сводки новостей на настоящих каналах")
    parser.add_argument("channels", nargs="*", help="@имя или ссылка на публичный канал")
    parser.add_argument("--hours", type=float, default=24, help="за сколько часов брать посты")
    parser.add_argument("--publish", action="store_true", help="опубликовать статью в Telegraph")
    parser.add_argument(
        "--telegraph", action="store_true", help="только проверить, отвечает ли Telegraph"
    )
    args = parser.parse_args()
    if args.telegraph:
        sys.exit(asyncio.run(check_telegraph()))
    if not args.channels:
        parser.error("назови хотя бы один канал: @имя или ссылку")
    sys.exit(asyncio.run(run(args.channels, args.hours, args.publish)))


if __name__ == "__main__":
    main()
