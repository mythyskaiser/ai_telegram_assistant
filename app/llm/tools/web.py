"""Инструменты поиска в интернете.

Поиск платный. Когда из вопроса ясно, что человек ждёт сведений из сети («где поесть суши?»),
ассистент запускает его сам — так решил владелец бота: лишняя кнопка только мешала. Когда не
уверен — предлагает кнопку «Посмотреть в интернете». Суточный предел один на оба пути.
Регулярные сводки заводятся только по прямой просьбе.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.db.models import WebSubscription
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, NoArgs, ToolArgs, ToolContext, plain_if
from app.services import actions, web
from app.services.web import MAX_QUERY_LENGTH, REPEAT_LABELS, SubscriptionLimit, SubscriptionRepeat

SEARCH_OFF = "поиск в интернете на этом боте выключен"


def subscription_to_dict(item: WebSubscription) -> dict[str, Any]:
    return {
        "id": item.id,
        "query": item.query,
        "time": item.time,
        "repeat": item.repeat,
        "repeat_title": REPEAT_LABELS.get(item.repeat, item.repeat),
    }


class OfferSearchArgs(ToolArgs):
    query: str = Field(
        min_length=3,
        max_length=MAX_QUERY_LENGTH,
        description="Полный самодостаточный вопрос для поиска: «Сколько стоит новый Samsung "
        "Galaxy S22 Ultra в российских магазинах». Учти известные факты о пользователе — "
        "например, его город.",
    )


@registry.tool(
    "offer_web_search",
    """Предлагает пользователю посмотреть ответ в интернете: под сообщением появится кнопка
    «Посмотреть в интернете», и поиск выполнится, только когда он её нажмёт. Используй, когда
    свежие сведения из сети могли бы пригодиться, но ты не уверен, что человек ждёт именно
    поиска. Если это ясно из вопроса — search_web. Сам ты в интернет не ходишь и такие ответы
    не выдумываешь. Для погоды используй get_weather, а не поиск.""",
)
async def offer_web_search(ctx: ToolContext, args: OfferSearchArgs) -> dict[str, Any]:
    if not ctx.limits.web_search_enabled:
        raise AssistantError(SEARCH_OFF)
    action = await actions.create(ctx.session, ctx.user.id, "web_search", {"query": args.query})
    ctx.confirmations.append(
        Confirmation(
            action.id,
            f"Поискать в интернете: «{args.query}»?",
            yes_label="🔎 Посмотреть в интернете",
            no_label="Не надо",
        )
    )
    return {
        "status": "button_shown",
        "note": "Пользователю показана кнопка «Посмотреть в интернете». Скажи одной фразой, что "
        "сам этого не знаешь, но можешь посмотреть в интернете по кнопке. Ответ не выдумывай.",
    }


@registry.tool(
    "search_web",
    """Ищет ответ в интернете сразу, без кнопки: найденное со ссылками придёт пользователю
    отдельным сообщением через несколько секунд. Вызывай, когда из вопроса ясно, что человек
    ждёт свежих сведений из сети: «где поесть суши?», «курс доллара», «сколько стоит…», «что
    идёт в кино», «во сколько закрывается…», «найди в интернете…». Один вопрос — один вызов.
    Для погоды используй get_weather.""",
    plain=plain_if({"status", "note"}, status="searching"),
)
async def search_web(ctx: ToolContext, args: OfferSearchArgs) -> dict[str, Any]:
    if not ctx.limits.web_search_enabled:
        raise AssistantError(SEARCH_OFF)
    if ctx.web_queries:
        raise AssistantError("поиск в этом ответе уже запущен: один вопрос — один поиск")
    limit = ctx.limits.web_search_daily_limit
    if await web.searches_last_day(ctx.session, ctx.user.id) >= limit:
        raise AssistantError(f"на сегодня поиски закончились — не больше {limit} в сутки")
    ctx.web_queries.append(args.query)
    return {
        "status": "searching",
        "note": "Поиск запущен: найденное со ссылками придёт пользователю отдельным сообщением "
        "через несколько секунд. Скажи одной фразой, что ищешь. Сам ответ не называй.",
    }


class SubscribeArgs(ToolArgs):
    query: str = Field(
        min_length=3,
        max_length=MAX_QUERY_LENGTH,
        description="Что узнавать, полным самодостаточным вопросом: «Цена нового Samsung "
        "Galaxy S22 Ultra в российских магазинах». Если пользователь назвал сайты — включи их.",
    )
    time: str = Field(description="Во сколько присылать, местное время ЧЧ:ММ.")
    repeat: SubscriptionRepeat = Field(
        default="daily",
        description="daily — каждый день, weekdays — по будням, weekly — раз в неделю.",
    )


@registry.tool(
    "create_web_subscription",
    """Заводит регулярную сводку из интернета: в назначенное время бот сам ищет ответ и
    присылает его с источниками. Пример: «говори мне в 19:00 стоимость Samsung S22 Ultra,
    ежедневно». Повторный вызов с тем же запросом меняет время и повтор. Используй только по
    прямой просьбе: каждая сводка платная для владельца бота.""",
)
async def create_web_subscription(ctx: ToolContext, args: SubscribeArgs) -> dict[str, Any]:
    if not ctx.limits.web_search_enabled:
        raise AssistantError(SEARCH_OFF)
    now = ctx.now
    try:
        item, created = await web.subscribe(
            ctx.session,
            ctx.user.id,
            query=args.query,
            time=args.time,
            repeat=args.repeat,
            today=now.date(),
            now_time=now.strftime("%H:%M"),
            limit=ctx.limits.web_subscription_limit,
        )
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    except SubscriptionLimit as exc:
        raise AssistantError(
            f"подписок уже {ctx.limits.web_subscription_limit} — это предел. Предложи "
            "пользователю удалить ненужную: список в /subs."
        ) from exc
    result: dict[str, Any] = {
        "status": "created" if created else "updated",
        "subscription": subscription_to_dict(item),
    }
    if item.last_sent is not None:
        result["note"] = "сегодня это время уже прошло — первая сводка придёт в следующий раз"
    return result


@registry.tool(
    "list_web_subscriptions",
    "Возвращает подписки пользователя на регулярные сводки из интернета.",
)
async def list_web_subscriptions(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    items = await web.list_subscriptions(ctx.session, ctx.user.id)
    return {
        "count": len(items),
        "limit": ctx.limits.web_subscription_limit,
        "subscriptions": [subscription_to_dict(i) for i in items],
    }


class UnsubscribeArgs(ToolArgs):
    subscription_id: int = Field(description="id подписки из list_web_subscriptions.")


@registry.tool(
    "delete_web_subscription",
    "Удаляет подписку на сводку из интернета. Если id неизвестен, сначала получи список.",
)
async def delete_web_subscription(ctx: ToolContext, args: UnsubscribeArgs) -> dict[str, Any]:
    item = await web.unsubscribe(ctx.session, ctx.user.id, args.subscription_id)
    if item is None:
        raise AssistantError("подписка с таким id не найдена")
    return {"status": "deleted", "subscription": subscription_to_dict(item)}
