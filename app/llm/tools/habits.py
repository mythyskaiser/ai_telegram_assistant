"""Инструменты привычек: пользователь заводит свои и отмечает их по дням."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext
from app.services import habits
from app.services.habits import HabitState, Resolution

MAX_DAYS_BACK = 31


def state_to_dict(state: HabitState) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": state.habit.id,
        "title": state.habit.title,
        "done_today": state.done_today,
        "streak_days": state.streak,
    }
    if state.habit.reminder_time:
        data["reminder_time"] = state.habit.reminder_time
    return data


async def _states(ctx: ToolContext, only_ids: set[int] | None = None) -> list[dict[str, Any]]:
    states = await habits.states(ctx.session, ctx.user.id, ctx.now.date())
    return [state_to_dict(s) for s in states if only_ids is None or s.habit.id in only_ids]


def _report(resolution: Resolution) -> dict[str, Any]:
    report: dict[str, Any] = {}
    if resolution.missing:
        report["not_found"] = resolution.missing
    if resolution.ambiguous:
        report["ambiguous"] = {
            name: [{"id": h.id, "title": h.title} for h in found]
            for name, found in resolution.ambiguous.items()
        }
        report["hint"] = "уточни у пользователя или повтори вызов с ids"
    return report


class AddHabitArgs(ToolArgs):
    title: str = Field(
        min_length=1, max_length=200, description="Название привычки: «Зарядка», «Читать 20 минут»."
    )
    reminder_time: str | None = Field(
        default=None,
        description="Время ежедневного напоминания ЧЧ:ММ, если пользователь его назвал. Для "
        "уже существующей привычки меняет время, а «off» убирает напоминание.",
    )


@registry.tool(
    "start_habit_tracking",
    """Создаёт трекер ежедневной привычки: пользователь будет каждый день отмечать, выполнил
    ли он действие, а бот — считать серию дней. Вызывай, ТОЛЬКО когда пользователь прямо просит
    начать что-то отслеживать: «хочу каждый день делать зарядку», «заведи привычку читать»,
    «буду отмечать, сколько пью воды». НЕ вызывай для сведений о человеке — что он ест или не
    ест, аллергии, имена родных, работа, расписание: это не трекеры, для них remember_fact.""",
)
async def add_habit(ctx: ToolContext, args: AddHabitArgs) -> dict[str, Any]:
    try:
        habit, created = await habits.add(ctx.session, ctx.user.id, args.title, args.reminder_time)
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    return {
        "status": "created" if created else "already_exists",
        "habit": (await _states(ctx, {habit.id}))[0],
    }


@registry.tool(
    "list_habits",
    "Возвращает привычки пользователя: выполнена ли каждая сегодня и сколько дней длится серия.",
)
async def list_habits(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    states = await _states(ctx)
    return {"count": len(states), "habits": states}


class SelectHabitsArgs(ToolArgs):
    names: list[str] = Field(
        default_factory=list, description="Названия привычек, как их назвал пользователь."
    )
    ids: list[int] = Field(default_factory=list, description="id привычек, если известны.")


class MarkHabitArgs(SelectHabitsArgs):
    done: bool = Field(default=True, description="false — снять отметку.")
    date: dt.date | None = Field(
        default=None,
        description="День отметки, если не сегодня: «вчера забыл отметить». Не позже сегодня.",
    )


@registry.tool(
    "mark_habit_done",
    """Отмечает привычки выполненными: за сегодня («сделал зарядку») или за другой день
    («вчера тоже делал»).""",
)
async def mark_habit_done(ctx: ToolContext, args: MarkHabitArgs) -> dict[str, Any]:
    if not args.names and not args.ids:
        raise AssistantError("укажи names или ids")
    today = ctx.now.date()
    day = args.date or today
    if day > today:
        raise AssistantError("привычку нельзя отметить за будущий день")
    if (today - day).days > MAX_DAYS_BACK:
        raise AssistantError(f"отметить можно не более чем за {MAX_DAYS_BACK} дней назад")
    resolution = await habits.resolve(ctx.session, ctx.user.id, ids=args.ids, names=args.names)
    for habit in resolution.found:
        await habits.set_done(ctx.session, habit, day, args.done)
    result: dict[str, Any] = {
        "marked": await _states(ctx, {h.id for h in resolution.found}),
        **_report(resolution),
    }
    if day != today:
        result["date"] = day.isoformat()
    return result


@registry.tool("remove_habit", "Удаляет привычки вместе с историей отметок.")
async def remove_habit(ctx: ToolContext, args: SelectHabitsArgs) -> dict[str, Any]:
    if not args.names and not args.ids:
        raise AssistantError("укажи names или ids")
    resolution = await habits.resolve(ctx.session, ctx.user.id, ids=args.ids, names=args.names)
    removed = [habit.title for habit in resolution.found]
    for habit in resolution.found:
        await habits.remove(ctx.session, habit)
    return {"removed": removed, **_report(resolution)}
