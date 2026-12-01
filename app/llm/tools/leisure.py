"""Инструменты «На свободное время»: чем заняться, когда появится время."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.db.models import LeisureItem
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext, plain_if
from app.services import leisure
from app.services.leisure import MAX_MINUTES, MAX_TITLE, LeisureError


def leisure_to_dict(item: LeisureItem) -> dict[str, Any]:
    data: dict[str, Any] = {"id": item.id, "title": item.title}
    if item.minutes:
        data["minutes"] = item.minutes
    return data


class AddLeisureArgs(ToolArgs):
    title: str = Field(
        min_length=2,
        max_length=MAX_TITLE,
        description="Чем заняться, с глаголом: «Посмотреть фильм „Дюна“», «Разобрать фото».",
    )
    minutes: int | None = Field(
        default=None,
        ge=1,
        le=MAX_MINUTES,
        description="Сколько минут это займёт: названное пользователем («на пару часов» — 120) "
        "или очевидное (фильм — 120, серия — 45). Не знаешь — не указывай.",
    )


@registry.tool(
    "add_leisure",
    """Записывает занятие «на свободное время» — без дня и часа: «напомни посмотреть „Дюну“,
    когда будет пара свободных часов», «как-нибудь на досуге хочу разобрать фото». Бот сам о нём
    не напомнит, а назовёт по вопросу «чем заняться?». Будильник (set_alarm) и дело (add_todo)
    для такой просьбы не подходят: у неё нет времени.""",
    plain=plain_if({"status", "item"}, status="saved"),
)
async def add_leisure(ctx: ToolContext, args: AddLeisureArgs) -> dict[str, Any]:
    try:
        item = await leisure.add(ctx.session, ctx.user.id, title=args.title, minutes=args.minutes)
    except LeisureError as exc:
        raise AssistantError(str(exc)) from exc
    return {"status": "saved", "item": leisure_to_dict(item)}


class ListLeisureArgs(ToolArgs):
    free_minutes: int | None = Field(
        default=None,
        ge=1,
        le=MAX_MINUTES,
        description="Сколько минут свободно, если пользователь сказал: «есть час» — 60.",
    )


@registry.tool(
    "list_leisure",
    """Возвращает занятия «на свободное время»: «чем заняться?», «у меня есть час, что
    поделать?». С free_minutes делит их: fits — помещается в это время, unknown — длительность
    неизвестна, longer — дольше. В ответе назови все: сначала fits, потом остальные с пометкой,
    что на них времени не хватит.""",
)
async def list_leisure(ctx: ToolContext, args: ListLeisureArgs) -> dict[str, Any]:
    items = await leisure.list_open(ctx.session, ctx.user.id)
    if args.free_minutes is None:
        return {"count": len(items), "items": [leisure_to_dict(item) for item in items]}
    choice = leisure.choose(items, args.free_minutes)
    return {
        "free_minutes": args.free_minutes,
        "fits": [leisure_to_dict(item) for item in choice.fits],
        "unknown": [leisure_to_dict(item) for item in choice.unknown],
        "longer": [leisure_to_dict(item) for item in choice.longer],
    }


class CloseLeisureArgs(ToolArgs):
    item_id: int = Field(description="id занятия из раздела «Контекст» или из list_leisure.")
    outcome: Literal["done", "dropped"] = Field(
        default="done",
        description="done — пользователь это сделал («посмотрел»); dropped — передумал.",
    )


@registry.tool(
    "close_leisure",
    "Убирает занятие из списка «на свободное время»: пользователь его сделал или передумал.",
    plain=plain_if({"status", "item"}),
)
async def close_leisure(ctx: ToolContext, args: CloseLeisureArgs) -> dict[str, Any]:
    item = await leisure.get_open(ctx.session, ctx.user.id, args.item_id)
    if item is None:
        raise AssistantError("такого занятия в списке нет — сверься с list_leisure")
    leisure.close(item, args.outcome)
    return {"status": args.outcome, "item": leisure_to_dict(item)}
