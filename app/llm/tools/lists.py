"""Инструменты списков покупок и дел."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import Field

from app.db.models import ShoppingItem
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext, plain_if
from app.services import lists
from app.services.lists import Item, ListKind, NewItem, Resolution


def item_to_dict(item: Item) -> dict[str, Any]:
    data: dict[str, Any] = {"id": item.id, "title": item.title, "done": item.is_done}
    if isinstance(item, ShoppingItem):
        if item.quantity:
            data["quantity"] = item.quantity
    elif item.due_date:
        data["due_date"] = item.due_date.isoformat()
    return data


class SelectArgs(ToolArgs):
    """Выбор позиций списка по названиям или id."""

    names: list[str] = Field(
        default_factory=list,
        description="Названия позиций, как их назвал пользователь. Сопоставляются нестрого.",
    )
    ids: list[int] = Field(
        default_factory=list, description="id позиций, если они известны из списка."
    )


class RemoveArgs(SelectArgs):
    all_done: bool = Field(
        default=False, description="Удалить все отмеченные выполненными позиции."
    )


def _resolution_report(resolution: Resolution) -> dict[str, Any]:
    report: dict[str, Any] = {}
    if resolution.missing:
        report["not_found"] = resolution.missing
    if resolution.ambiguous:
        report["ambiguous"] = {
            name: [item_to_dict(i) for i in items] for name, items in resolution.ambiguous.items()
        }
        report["hint"] = "уточни у пользователя или повтори вызов с ids"
    return report


async def _get(ctx: ToolContext, kind: ListKind, include_done: bool = False) -> dict[str, Any]:
    items = await lists.get_items(ctx.session, ctx.user.id, kind, include_done=include_done)
    return {"count": len(items), "items": [item_to_dict(i) for i in items]}


async def _add(ctx: ToolContext, kind: ListKind, new_items: list[NewItem]) -> dict[str, Any]:
    result = await lists.add_items(ctx.session, ctx.user.id, kind, new_items)
    payload: dict[str, Any] = {"added": [item_to_dict(i) for i in result.added]}
    if result.existing:
        payload["already_in_list"] = [item_to_dict(i) for i in result.existing]
    return payload


async def _mark_done(ctx: ToolContext, kind: ListKind, args: SelectArgs) -> dict[str, Any]:
    if not args.names and not args.ids:
        raise AssistantError("укажи names или ids")
    resolution = await lists.resolve(ctx.session, ctx.user.id, kind, ids=args.ids, names=args.names)
    lists.set_done(resolution.found)
    return {"done": [item_to_dict(i) for i in resolution.found], **_resolution_report(resolution)}


async def _remove(ctx: ToolContext, kind: ListKind, args: RemoveArgs) -> dict[str, Any]:
    if not args.names and not args.ids and not args.all_done:
        raise AssistantError("укажи names, ids или all_done")
    resolution = await lists.resolve(
        ctx.session, ctx.user.id, kind, ids=args.ids, names=args.names, include_done=True
    )
    removed = [item_to_dict(i) for i in resolution.found]
    await lists.remove(ctx.session, resolution.found)
    payload: dict[str, Any] = {"removed": removed, **_resolution_report(resolution)}
    if args.all_done:
        payload["removed_done_count"] = await lists.clear_done(ctx.session, ctx.user.id, kind)
    return payload


# --- покупки ---


class ShoppingEntry(ToolArgs):
    title: str = Field(min_length=1, max_length=200, description="Что купить, например «молоко».")
    quantity: str | None = Field(
        default=None, max_length=60, description="Количество, например «2 л» или «3 шт»."
    )


class AddShoppingArgs(ToolArgs):
    items: list[ShoppingEntry] = Field(min_length=1, max_length=50)


# Когда об исходе нечего добавить к готовому ответу модели (см. plain_if): всё названное
# добавлено, отмечено или убрано, ничего не оказалось лишним, ненайденным или неоднозначным.
_ADDED = plain_if({"added"}, filled="added")
_DONE = plain_if({"done"}, filled="done")


def _removed(result: dict[str, Any]) -> bool:
    if not set(result) <= {"removed", "removed_done_count"}:
        return False
    return bool(result.get("removed") or result.get("removed_done_count"))


@registry.tool(
    "get_shopping_list",
    "Возвращает текущий список покупок: то, что ещё нужно купить.",
)
async def get_shopping_list(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    return await _get(ctx, "shopping")


@registry.tool(
    "add_to_shopping_list",
    """Добавляет одну или несколько позиций в список покупок. Каждую позицию передавай
    отдельным элементом: «молоко, хлеб и яйца» — это три элемента.""",
    plain=_ADDED,
)
async def add_to_shopping_list(ctx: ToolContext, args: AddShoppingArgs) -> dict[str, Any]:
    return await _add(ctx, "shopping", [NewItem(i.title, quantity=i.quantity) for i in args.items])


@registry.tool(
    "mark_shopping_done",
    "Отмечает позиции списка покупок купленными («купил молоко и хлеб»).",
    plain=_DONE,
)
async def mark_shopping_done(ctx: ToolContext, args: SelectArgs) -> dict[str, Any]:
    return await _mark_done(ctx, "shopping", args)


@registry.tool(
    "remove_from_shopping_list",
    """Удаляет позиции из списка покупок без отметки о покупке («убери сыр, он не нужен»)
    или очищает все уже купленные (all_done).""",
    plain=_removed,
)
async def remove_from_shopping_list(ctx: ToolContext, args: RemoveArgs) -> dict[str, Any]:
    return await _remove(ctx, "shopping", args)


# --- дела ---


class TodoEntry(ToolArgs):
    title: str = Field(min_length=1, max_length=200, description="Что нужно сделать.")
    due_date: dt.date | None = Field(
        default=None,
        description="Срок в формате ГГГГ-ММ-ДД. Передавай, только если пользователь сам назвал "
        "срок («до пятницы», «к 5 декабря»). Если срок не назван — не указывай и не придумывай.",
    )


class AddTodoArgs(ToolArgs):
    items: list[TodoEntry] = Field(min_length=1, max_length=50)


class GetTodoArgs(ToolArgs):
    include_done: bool = Field(default=False, description="Показать и выполненные дела.")


@registry.tool(
    "get_todo_list",
    "Возвращает список дел пользователя. По умолчанию только невыполненные.",
)
async def get_todo_list(ctx: ToolContext, args: GetTodoArgs) -> dict[str, Any]:
    return await _get(ctx, "todo", args.include_done)


@registry.tool(
    "add_todo",
    """Добавляет дела в список дел. Это задачи без точного времени («позвонить в банк»).
    Если нужно напомнить в конкретное время — дополнительно поставь set_alarm. Встречи со
    временем записывай в календарь, а не сюда.""",
    plain=_ADDED,
)
async def add_todo(ctx: ToolContext, args: AddTodoArgs) -> dict[str, Any]:
    return await _add(ctx, "todo", [NewItem(i.title, due_date=i.due_date) for i in args.items])


@registry.tool("mark_todo_done", "Отмечает дела выполненными («я позвонил в банк»).", plain=_DONE)
async def mark_todo_done(ctx: ToolContext, args: SelectArgs) -> dict[str, Any]:
    return await _mark_done(ctx, "todo", args)


@registry.tool(
    "remove_todo",
    "Удаляет дела из списка без отметки о выполнении или очищает все выполненные (all_done).",
    plain=_removed,
)
async def remove_todo(ctx: ToolContext, args: RemoveArgs) -> dict[str, Any]:
    return await _remove(ctx, "todo", args)
