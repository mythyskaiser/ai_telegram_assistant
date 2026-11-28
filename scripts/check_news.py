"""Проверка сводки новостей на настоящих каналах и настоящей модели.

Читает посты публичных каналов за сутки, собирает сводку моделью (LLM_API_KEY и NEWS_MODEL из
.env или окружения) и показывает, что получилось: сколько постов, сюжетов, склеек и сколько
это стоило. С ключом --publish ещё и публикует статью в Telegraph и печатает её адрес. Токен
бота и Telegram-аккаунт не нужны.

    python -m scripts.check_news @durov @telegram
    python -m scripts.check_news @durov @telegram --publish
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
from app.telegraph import MAX_CONTENT_BYTES, Telegraph, content_size


class NewsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    llm_base_url: str = "https://routerai.ru/api/v1"
    llm_api_key: SecretStr
    news_model: str = "openai/gpt-6-luna"
    news_timeout: float = 180.0
    news_main_stories: int = 25
    news_max_posts: int = 240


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
            print(f"✓ @{channel.username} «{channel.title}»: {len(found)} постов, {chars} знаков")
        if not posts:
            print("Постов за период нет — сводку собирать не из чего.")
            return 1
        posts.sort(key=lambda p: (p.when, p.channel, p.number))
        posts = posts[-settings.news_max_posts :]

        builder = DigestBuilder(
            create_llm_client(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key.get_secret_value(),
                timeout=settings.news_timeout,
            ),
            model=settings.news_model,
            timeout=settings.news_timeout,
        )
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
        )

        article = compose_article(
            digest.stories,
            titles,
            intro=f"Каналы: {', '.join(titles.values())}.",
            main_count=settings.news_main_stories,
        )
        size = content_size(article.content)
        print(
            f"Статья: главное {len(article.main)}, ещё {len(article.extra)}, не поместилось "
            f"{article.dropped}; {size} байт из {ARTICLE_BUDGET} (предел сервиса "
            f"{MAX_CONTENT_BYTES})\n"
        )
        for story in digest.stories[:8]:
            sources = ", ".join(sorted({titles[p.channel] for p in story.posts}))
            print(f"• [{story.section}] {story.title}\n    {story.summary[:200]}\n    — {sources}")

        if publish:
            telegraph = Telegraph(http)
            token = await telegraph.create_account("news-check", "")
            url = await telegraph.create_page(
                token, title="Новости за сутки · проверка", content=article.content
            )
            print(f"\nСтатья опубликована: {url}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Проверка сводки новостей на настоящих каналах")
    parser.add_argument("channels", nargs="+", help="@имя или ссылка на публичный канал")
    parser.add_argument("--hours", type=float, default=24, help="за сколько часов брать посты")
    parser.add_argument("--publish", action="store_true", help="опубликовать статью в Telegraph")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.channels, args.hours, args.publish)))


if __name__ == "__main__":
    main()
