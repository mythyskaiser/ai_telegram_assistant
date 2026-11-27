"""Инструменты будильников и напоминаний."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import Field

from app.db.models import Reminder
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext
from app.services import reminders
from app.services.reminders import Repeat
from app.timeutils import localize


def alarm_to_dict(alarm: Reminder, ctx: ToolContext) -> dict[str, Any]:
    return {
        "id": alarm.id,
        "time": alarm.fire_at.astimezone(ctx.tz).isoformat(timespec="minutes"),
        "text": alarm.text,
        "repeat": alarm.repeat,
    }


class SetAlarmArgs(ToolArgs):
    time: dt.datetime = Field(
        description="Когда сработать, местное время пользователя, например 2026-11-28T07:00. "
        "Если названо только время и сегодня оно уже прошло — ставь на завтра."
    )
    text: str = Field(
        default="Будильник",
        max_length=500,
        description="Текст напоминания: о чём напомнить. Для обычного будильника — «Будильник».",
    )
    repeat: Repeat = Field(
        default="none",
        description="Повтор: none — один раз, daily — каждый день, weekdays — по будням, "
        "weekly — раз в неделю.",
    )


@registry.tool(
    "set_alarm",
    """Ставит будильник или напоминание: в назначенное время бот пришлёт сообщение. Примеры:
    «поставь будильник на 7:00», «напомни через 20 минут выключить духовку», «каждый будний
    день в 9 напоминай про стендап».""",
)
async def set_alarm(ctx: ToolContext, args: SetAlarmArgs) -> dict[str, Any]:
    fire_at = localize(args.time, ctx.tz)
    if fire_at <= ctx.now:
        raise AssistantError(
            f"время {fire_at.isoformat(timespec='minutes')} уже прошло, сейчас "
            f"{ctx.now.isoformat(timespec='minutes')}. Уточни дату или поставь на следующий день."
        )
    alarm = await reminders.create_alarm(
        ctx.session, ctx.user.id, fire_at=fire_at, text=args.text, repeat=args.repeat
    )
    return {"status": "set", "alarm": alarm_to_dict(alarm, ctx)}


@registry.tool("list_alarms", "Возвращает активные будильники и напоминания пользователя.")
async def list_alarms(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    alarms = await reminders.list_alarms(ctx.session, ctx.user.id)
    return {"count": len(alarms), "alarms": [alarm_to_dict(a, ctx) for a in alarms]}


class CancelAlarmArgs(ToolArgs):
    alarm_id: int = Field(description="id будильника из list_alarms или set_alarm.")


@registry.tool(
    "cancel_alarm",
    "Отменяет будильник или напоминание. Если id неизвестен, сначала вызови list_alarms.",
)
async def cancel_alarm(ctx: ToolContext, args: CancelAlarmArgs) -> dict[str, Any]:
    alarm = await reminders.cancel(ctx.session, ctx.user.id, args.alarm_id)
    if alarm is None or alarm.kind != "alarm":
        raise AssistantError("активный будильник с таким id не найден")
    return {"status": "cancelled", "alarm": alarm_to_dict(alarm, ctx)}
