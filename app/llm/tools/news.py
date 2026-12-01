"""Инструменты новостей: каналы пользователя и запрос сводки."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.channels import ChannelError
from app.db.models import NewsChannel
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext, plain_if
from app.services import news

NEWS_OFF = "новости из каналов на этом боте выключены"


def channel_to_dict(item: NewsChannel) -> dict[str, Any]:
    return {"username": f"@{item.username}", "title": item.title}


def _reader(ctx: ToolContext) -> Any:
    if ctx.channels is None or not ctx.limits.news_enabled:
        raise AssistantError(NEWS_OFF)
    return ctx.channels


class ChannelsArgs(ToolArgs):
    channels: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Каналы: @имя («@durov») или ссылка («t.me/durov»), как их дал пользователь.",
    )


@registry.tool(
    "add_news_channels",
    """Добавляет публичные Telegram-каналы, из которых пользователь хочет получать сводку
    новостей («хочу видеть новости из @durov и t.me/telegram»). Каждый канал проверяется:
    в ответе есть его настоящее название — назови его пользователю. Нужны @имя или ссылка.
    Если канал назван только по названию («Двач», «новости Японии») и ты не уверен в его
    @имени, не угадывай: попроси @имя, ссылку или переслать любой пост из канала. Закрытые
    каналы (ссылка-приглашение) читать нельзя.""",
)
async def add_news_channels(ctx: ToolContext, args: ChannelsArgs) -> dict[str, Any]:
    reader = _reader(ctx)
    limit = ctx.limits.news_channel_limit
    added: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for reference in args.channels:
        try:
            item, created = await news.add_channel(
                ctx.session, ctx.user.id, reader, reference, limit
            )
        except ChannelError as exc:
            failed.append({"channel": reference, "reason": str(exc)})
        except news.ChannelLimit:
            failed.append(
                {
                    "channel": reference,
                    "reason": f"каналов уже {limit} — это предел. Чтобы добавить новый, "
                    "нужно убрать один из выбранных",
                }
            )
        else:
            (added if created else already).append(channel_to_dict(item))
    total = await news.list_channels(ctx.session, ctx.user.id)
    result: dict[str, Any] = {"added": added, "channels_total": len(total), "limit": limit}
    if already:
        result["already_added"] = already
    if failed:
        result["failed"] = failed
    if added:
        ctx.news_channels_added = True
        result["note"] = (
            "Скажи, какие каналы добавлены (по названиям), и что сводку можно попросить в любой "
            "момент: кнопкой «Сводка сейчас» под твоим ответом, фразой «что нового?» или "
            "командой /news. Саму сводку сейчас не запускай: она платная, её готовят только по "
            "отдельной просьбе."
        )
    return result


@registry.tool(
    "remove_news_channels",
    "Убирает каналы из новостей пользователя. Канал можно назвать по @имени или по названию.",
)
async def remove_news_channels(ctx: ToolContext, args: ChannelsArgs) -> dict[str, Any]:
    removal = await news.remove_channels(ctx.session, ctx.user.id, args.channels)
    left = await news.list_channels(ctx.session, ctx.user.id)
    result: dict[str, Any] = {
        "removed": [channel_to_dict(item) for item in removal.removed],
        "channels_left": [channel_to_dict(item) for item in left],
    }
    if removal.missing:
        result["not_found"] = removal.missing
    return result


@registry.tool(
    "make_news_digest",
    """Запускает подготовку сводки новостей из каналов пользователя: новости за время с
    прошлой сводки, но не больше суток, где одинаковые новости из разных каналов склеены в
    одну. Сводка готовится около минуты и придёт отдельным сообщением. Вызывай только по
    прямой просьбе («что нового в каналах?», «сделай сводку новостей», «какие новости?»):
    сводка платная, и в сутки их немного.""",
    plain=plain_if({"status", "note"}, status="started"),
)
async def make_news_digest(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    _reader(ctx)
    if ctx.news_channels_added:
        # Каналы добавлены в этом же ходе. «Хочу новости из @канала» — ещё не просьба собрать
        # сводку, а она платная, поэтому следом за добавлением не запускается ни при каких
        # обстоятельствах: решает не модель, а код.
        return {
            "status": "not_started",
            "note": "Каналы только что добавлены, и сводка сразу после этого не запускается: "
            "она платная. Скажи, что её можно попросить кнопкой «Сводка сейчас» под твоим "
            "ответом или фразой «что нового?».",
        }
    if not await news.list_channels(ctx.session, ctx.user.id):
        raise AssistantError(
            "каналы для новостей не выбраны. Попроси пользователя назвать каналы: @имя или ссылку"
        )
    limit = ctx.limits.news_daily_limit
    if await news.digests_last_day(ctx.session, ctx.user.id) >= limit:
        raise AssistantError(f"на сегодня сводки закончились: по запросу доступно {limit} в сутки")
    ctx.news_digest = True
    return {
        "status": "started",
        "note": "Сводка готовится и придёт отдельным сообщением примерно через минуту. Скажи об "
        "этом одной фразой. Сами новости не пересказывай и не выдумывай: у тебя их нет.",
    }
