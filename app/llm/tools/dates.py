"""Инструменты важных дат: дни рождения, годовщины, ежегодные события."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext
from app.services import dates
from app.services.dates import REMIND_DAYS, Upcoming


def upcoming_to_dict(entry: Upcoming) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": entry.item.id,
        "title": entry.item.title,
        "next_date": entry.when.isoformat(),
        "days_left": entry.days_left,
    }
    if entry.years is not None:
        data["turns_years"] = entry.years
    return data


class AddDateArgs(ToolArgs):
    title: str = Field(
        min_length=1,
        max_length=200,
        description="Что за дата: «День рождения мамы», «Годовщина свадьбы».",
    )
    month: int = Field(ge=1, le=12, description="Месяц, 1–12.")
    day: int = Field(ge=1, le=31, description="День месяца.")
    year: int | None = Field(
        default=None,
        ge=1900,
        le=2100,
        description="Год рождения или события, если пользователь его назвал. Не придумывай.",
    )


@registry.tool(
    "add_important_date",
    """Сохраняет дату, которая повторяется каждый год: день рождения, годовщину, памятный
    день. Бот сам напомнит о ней за неделю, за три дня, за день и в сам день.""",
)
async def add_important_date(ctx: ToolContext, args: AddDateArgs) -> dict[str, Any]:
    try:
        item = await dates.add(
            ctx.session,
            ctx.user.id,
            title=args.title,
            month=args.month,
            day=args.day,
            year=args.year,
        )
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    today = ctx.now.date()
    when = dates.next_occurrence(item.month, item.day, today)
    return {
        "status": "saved",
        "date": upcoming_to_dict(Upcoming(item, when, (when - today).days)),
        "reminders_days_before": list(REMIND_DAYS),
    }


@registry.tool(
    "list_important_dates",
    "Возвращает важные даты пользователя по порядку наступления, с числом оставшихся дней.",
)
async def list_important_dates(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    entries = await dates.upcoming(ctx.session, ctx.user.id, ctx.now.date())
    return {"count": len(entries), "dates": [upcoming_to_dict(e) for e in entries]}


class DeleteDateArgs(ToolArgs):
    date_id: int = Field(description="id даты из list_important_dates.")


@registry.tool("delete_important_date", "Удаляет важную дату по id.")
async def delete_important_date(ctx: ToolContext, args: DeleteDateArgs) -> dict[str, Any]:
    item = await dates.remove(ctx.session, ctx.user.id, args.date_id)
    if item is None:
        raise AssistantError("дата с таким id не найдена")
    return {"status": "deleted", "title": item.title}
