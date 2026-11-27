"""Планирование дня: дела раскладываются по свободным окнам и после подтверждения
попадают в календарь."""

from __future__ import annotations

import datetime as dt
import itertools
from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.google.calendar import CALENDAR_TITLES, overlapping
from app.llm.tools.base import CalendarKey, registry
from app.llm.tools.registry import Confirmation, ToolArgs, ToolContext
from app.services import actions
from app.timeutils import day_bounds, fmt_date, fmt_day_relative, fmt_time, parse_hhmm

MAX_BLOCKS = 20


class PlanBlock(ToolArgs):
    title: str = Field(min_length=1, max_length=200, description="Что делать в это время.")
    start: str = Field(description="Начало, ЧЧ:ММ по местному времени.")
    duration_minutes: int = Field(ge=5, le=600, description="Сколько минут отвести.")
    calendar: CalendarKey = Field(
        description="Календарь блока по смыслу дела: work — рабочее, family — личное."
    )


class ProposeDayPlanArgs(ToolArgs):
    date: dt.date = Field(description="День, который планируется.")
    blocks: list[PlanBlock] = Field(min_length=1, max_length=MAX_BLOCKS)


def plan_text(day: dt.date, today: dt.date, blocks: list[dict[str, Any]]) -> str:
    """План в виде списка строк «10:00–10:30 — Оплатить интернет (семейный)»."""
    label = fmt_day_relative(day, today)
    heading = f"{label}, {fmt_date(day)}" if label in ("сегодня", "завтра") else fmt_date(day)
    lines = [f"План на {heading}:"]
    for block in blocks:
        start = dt.datetime.fromisoformat(block["start"])
        end = dt.datetime.fromisoformat(block["end"])
        calendar = CALENDAR_TITLES.get(block["calendar"], block["calendar"])
        lines.append(f"• {fmt_time(start)}–{fmt_time(end)} — {block['title']} ({calendar})")
    return "\n".join(lines)


@registry.tool(
    "propose_day_plan",
    """Предлагает план дня: блоки времени под дела пользователя. План НЕ применяется сразу —
    пользователь видит его и подтверждает кнопкой, после чего блоки становятся событиями
    календаря. Перед вызовом получи дела (get_todo_list) и свободные окна (find_free_slots) и
    сам оцени длительность каждого дела. Блоки не должны пересекаться ни между собой, ни с
    уже существующими событиями; оставляй между ними небольшие перерывы.""",
)
async def propose_day_plan(ctx: ToolContext, args: ProposeDayPlanArgs) -> dict[str, Any]:
    tz, now = ctx.tz, ctx.now
    day_start, day_end = day_bounds(args.date, tz)
    blocks: list[dict[str, Any]] = []
    problems: list[str] = []
    for block in args.blocks:
        try:
            start = dt.datetime.combine(args.date, parse_hhmm(block.start), tz)
        except ValueError as exc:
            raise AssistantError(str(exc)) from exc
        end = start + dt.timedelta(minutes=block.duration_minutes)
        span = f"«{block.title}» {fmt_time(start)}–{fmt_time(end)}"
        if start < now:
            problems.append(f"{span} начинается в прошлом")
        if end > day_end:
            problems.append(f"{span} выходит за пределы дня")
        blocks.append(
            {
                "title": block.title.strip(),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "calendar": block.calendar,
            }
        )
    blocks.sort(key=lambda b: b["start"])
    for previous, current in itertools.pairwise(blocks):
        if current["start"] < previous["end"]:
            problems.append(f"«{previous['title']}» и «{current['title']}» пересекаются")

    service = await ctx.google.calendar(ctx.session, ctx.user)
    events = await service.get_events(day_start, day_end)
    for block in blocks:
        start = dt.datetime.fromisoformat(block["start"])
        end = dt.datetime.fromisoformat(block["end"])
        for event in overlapping(events, start, end):
            problems.append(
                f"«{block['title']}» {fmt_time(start)}–{fmt_time(end)} пересекается с событием "
                f"«{event.title}» {fmt_time(event.start)}–{fmt_time(event.end)}"
            )
    if problems:
        raise AssistantError(
            "план не принят: "
            + "; ".join(problems)
            + ". Подбери другое время по find_free_slots и вызови propose_day_plan снова."
        )

    text = plan_text(args.date, now.date(), blocks)
    action = await actions.create(
        ctx.session,
        ctx.user.id,
        "day_plan",
        {"date": args.date.isoformat(), "blocks": blocks, "summary": text},
    )
    ctx.confirmations.append(
        Confirmation(
            action.id,
            f"{text}\n\nПоставить эти блоки в календарь?",
            yes_label="✅ Применить план",
            no_label="Не надо",
        )
    )
    return {
        "status": "awaiting_user_confirmation",
        "blocks": blocks,
        "note": "Пользователю показан план с кнопками. События появятся в календаре только "
        "после того, как он нажмёт «Применить план». Не пересказывай план повторно.",
    }
