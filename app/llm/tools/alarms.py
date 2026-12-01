"""Инструменты будильников и напоминаний."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import Field

from app.db.models import Reminder
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext, plain_if
from app.services import nagging, reminders
from app.services.nagging import NagError
from app.services.reminders import Repeat
from app.timeutils import localize, utcnow


def nearest_occurrence(clock: dt.datetime, now: dt.datetime) -> dt.datetime:
    """Ближайшее наступление этого времени суток: сегодня, если оно ещё впереди, иначе завтра."""
    today = now.replace(hour=clock.hour, minute=clock.minute, second=clock.second, microsecond=0)
    return today if today > now else today + dt.timedelta(days=1)


def alarm_to_dict(alarm: Reminder, ctx: ToolContext) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": alarm.id,
        "time": reminders.when(alarm).astimezone(ctx.tz).isoformat(timespec="minutes"),
        "text": alarm.text,
        "repeat": alarm.repeat,
    }
    if alarm.persistent:
        plan = nagging.plan_of(alarm, ctx.user)
        data["persistent"] = True
        data["warn_before_minutes"] = list(plan.pre)
        data["ask_again_every_minutes"] = plan.every
        data["give_up_after_minutes"] = plan.give_up
        if nagging.is_waiting(alarm, utcnow()):
            data["waiting_for_answer"] = True
    return data


DAY_NAMED = "day_named"


class SetAlarmArgs(ToolArgs):
    time: dt.datetime = Field(
        description="Когда сработать, местное время пользователя, например 2026-11-28T07:00. "
        "Если названо только время — ближайшее такое: сегодня, пока оно не наступило (и ночью "
        "тоже), иначе завтра."
    )
    day_named: bool | None = Field(
        default=None,
        description="true — пользователь сам назвал день или срок: «сегодня», «завтра», «в "
        "пятницу», дату, «через 20 минут». false — назвал только время («на 7:00», «в 15:30»): "
        "тогда бот сам поставит на ближайшее такое время.",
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
    persistent: bool = Field(
        default=False,
        description="true — настойчивое напоминание: бот предупредит заранее и будет "
        "переспрашивать, пока пользователь не отметит, что сделал. Только если он сам сказал "
        "«срочно», «настойчиво», «пока не отмечу», «не отставай».",
    )
    warn_before_minutes: list[int] | None = Field(
        default=None,
        description="Для настойчивого, только если названо: за сколько минут предупредить "
        "заранее («за час и за 10 минут» — [60, 10]; [] — без предупреждений). По умолчанию у "
        "разового 120, 30 и 5, у повторяющегося их нет.",
    )
    ask_again_every_minutes: int | None = Field(
        default=None,
        description="Для настойчивого, только если названо: как часто переспрашивать после "
        "срока (обычно 15).",
    )
    give_up_after_minutes: int | None = Field(
        default=None,
        description="Для настойчивого, только если названо: сколько минут переспрашивать, "
        "прежде чем отметить пропущенным (обычно 120).",
    )
    remember_intervals: bool = Field(
        default=False,
        description="true — запомнить названные интервалы для всех будущих настойчивых "
        "напоминаний («всегда переспрашивай каждые 10 минут»).",
    )

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Для модели day_named — обязательное «да» или «нет»: без ответа защита не сработает.

        Проверка аргументов при этом по-прежнему допускает его отсутствие: тогда время берётся
        таким, каким его назвала модель.
        """
        schema = super().model_json_schema(*args, **kwargs)
        description = schema["properties"][DAY_NAMED]["description"]
        schema["properties"][DAY_NAMED] = {"type": "boolean", "description": description}
        schema["required"] = [*schema.get("required", []), DAY_NAMED]
        return schema


@registry.tool(
    "set_alarm",
    """Ставит будильник или напоминание: в назначенное время бот пришлёт сообщение. Примеры:
    «поставь будильник на 7:00», «напомни через 20 минут выключить духовку», «каждый будний
    день в 9 напоминай про стендап». С persistent — настойчивое напоминание, которое не
    отстаёт, пока его не отметят: «срочно напомни в 18:00 сдать отчёт», «каждый день в 12
    напоминай выпить лекарство, пока не отмечу». Напоминание привычки («хочу каждый день
    делать зарядку, напоминай в 7:15») задаётся в start_habit_tracking — будильник для него
    не ставь.""",
    plain=plain_if({"status", "alarm"}, status="set"),
)
async def set_alarm(ctx: ToolContext, args: SetAlarmArgs) -> dict[str, Any]:
    fire_at = localize(args.time, ctx.tz)
    moved: str | None = None
    if args.day_named is False:
        # День не назван — значит, ближайшее такое время. Это решает код, а не модель: ночью
        # она иногда ставила «на 7:00» на завтрашнее утро, хотя до семи оставалось три часа.
        nearest = nearest_occurrence(fire_at, ctx.now)
        if nearest != fire_at:
            fire_at = nearest
            moved = (
                "Пользователь не назвал день, поэтому поставлено на ближайшее такое время: "
                f"{fire_at.isoformat(timespec='minutes')}. Назови ему именно это время."
            )
    if fire_at <= ctx.now:
        raise AssistantError(
            f"время {fire_at.isoformat(timespec='minutes')} уже прошло, сейчас "
            f"{ctx.now.isoformat(timespec='minutes')}. Уточни дату или поставь на следующий день."
        )
    if not args.persistent:
        alarm = await reminders.create_alarm(
            ctx.session, ctx.user.id, fire_at=fire_at, text=args.text, repeat=args.repeat
        )
        plain: dict[str, Any] = {"status": "set", "alarm": alarm_to_dict(alarm, ctx)}
        if moved:
            plain["note"] = moved
        return plain
    user = ctx.user
    try:
        plan = nagging.make_plan(
            nagging.default_plan(user, repeating=args.repeat != "none"),
            pre=args.warn_before_minutes,
            ask_after=None,
            every=args.ask_again_every_minutes,
            give_up=args.give_up_after_minutes,
        )
    except NagError as exc:
        raise AssistantError(str(exc)) from exc
    if args.remember_intervals:
        # Запоминаются только названные интервалы; остальные остаются обычными.
        stored = dict(user.nag_defaults or {})
        if args.warn_before_minutes is not None:
            stored["pre"] = list(plan.pre)
        if args.ask_again_every_minutes is not None:
            stored["every"] = plan.every
        if args.give_up_after_minutes is not None:
            stored["give_up"] = plan.give_up
        user.nag_defaults = stored
    alarm = await nagging.create(
        ctx.session,
        user,
        due=fire_at,
        text=args.text,
        repeat=args.repeat,
        plan=plan,
        now=utcnow(),
    )
    result: dict[str, Any] = {"status": "set", "alarm": alarm_to_dict(alarm, ctx)}
    first = alarm.fire_at.astimezone(ctx.tz)
    if first < fire_at:
        result["first_warning_at"] = first.isoformat(timespec="minutes")
    result["note"] = (
        "Скажи коротко, когда придут предупреждения и что после срока бот будет переспрашивать, "
        "пока пользователь не отметит «сделано» кнопкой или словом."
    )
    if moved:
        result["note"] = f"{moved} {result['note']}"
    return result


@registry.tool("list_alarms", "Возвращает активные будильники и напоминания пользователя.")
async def list_alarms(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    alarms = await reminders.list_alarms(ctx.session, ctx.user.id)
    return {"count": len(alarms), "alarms": [alarm_to_dict(a, ctx) for a in alarms]}


class CancelAlarmArgs(ToolArgs):
    alarm_id: int = Field(description="id будильника из list_alarms или set_alarm.")
    done: bool = Field(
        default=False,
        description="true — пользователь говорит, что уже сделал то, о чём настойчивое "
        "напоминание («я уже выпил таблетку»): оно перестанет переспрашивать, а повторяющееся "
        "перейдёт на следующий раз. false — отменить напоминание совсем.",
    )


@registry.tool(
    "cancel_alarm",
    """Отменяет будильник или напоминание либо отмечает настойчивое напоминание сделанным
    (done). Если id неизвестен, сначала вызови list_alarms.""",
    plain=plain_if({"status", "alarm"}, status="cancelled"),
)
async def cancel_alarm(ctx: ToolContext, args: CancelAlarmArgs) -> dict[str, Any]:
    if args.done:
        alarm = await reminders.get_owned(ctx.session, ctx.user.id, args.alarm_id)
        now = utcnow()
        if alarm is None or not nagging.is_waiting(alarm, now):
            raise AssistantError(
                "это напоминание сейчас не ждёт отметки: отмечать нечего. Если его нужно убрать "
                "совсем — вызови без done"
            )
        described = alarm_to_dict(alarm, ctx)
        following = nagging.close(ctx.session, alarm, ctx.user, ctx.tz, now, "done")
        result: dict[str, Any] = {"status": "done", "alarm": described}
        if following is not None:
            result["next_time"] = following.astimezone(ctx.tz).isoformat(timespec="minutes")
        return result
    alarm = await reminders.cancel(ctx.session, ctx.user.id, args.alarm_id)
    if alarm is None or alarm.kind != "alarm":
        raise AssistantError("активный будильник с таким id не найден")
    return {"status": "cancelled", "alarm": alarm_to_dict(alarm, ctx)}
