"""Инструменты правил «когда X — сделай Y»."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app import features
from app.db.models import Rule, TodoItem
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext, plain_if
from app.services import rules
from app.services.rules import MAX_ACTION_TEXT, MAX_ACTIONS, MAX_CONDITION, MAX_SUMMARY, RuleError
from app.timeutils import UTC, parse_hhmm

# Время срабатывания правила «в такой-то день», если час не назван.
DEFAULT_TIME = dt.time(9, 0)
ASK_REPEAT = (
    "Спроси пользователя: срабатывать один раз или каждый раз, когда придёт такое письмо? "
    "Кнопки «Один раз» и «Каждый раз» уже под твоим ответом. Пока он не выбрал — один раз."
)


def rule_to_dict(rule: Rule) -> dict[str, Any]:
    data: dict[str, Any] = {"id": rule.id, "summary": rule.summary, "trigger": rule.trigger}
    if rule.trigger == rules.MAIL:
        data["repeat"] = rule.repeat
    return data


class RuleActionArgs(ToolArgs):
    kind: Literal["add_todo", "add_shopping", "save_note", "remind"] = Field(
        description="add_todo — добавить дело; add_shopping — покупку; save_note — заметку; "
        "remind — напомнить или сообщить."
    )
    text: str = Field(
        min_length=1,
        max_length=MAX_ACTION_TEXT,
        description="Что добавить или о чём напомнить: «Забрать заказ».",
    )
    when: (
        Literal["now", "at_time", "after_delay", "after_work_events", "after_all_events"] | None
    ) = Field(
        default=None,
        description="Только для remind: now — сразу, как сработает правило; at_time — в "
        "ближайшее время time; after_delay — через delay_minutes; after_work_events — после "
        "последней рабочей встречи того дня; after_all_events — после последнего события дня.",
    )
    time: str | None = Field(default=None, pattern=r"^\d{1,2}:\d{2}$", description="ЧЧ:ММ.")
    delay_minutes: int | None = Field(default=None, ge=1, le=1440)


class CreateRuleArgs(ToolArgs):
    summary: str = Field(
        min_length=5,
        max_length=MAX_SUMMARY,
        description="Правило одной фразой, как его прочтёт пользователь: «Когда придёт письмо, "
        "что заказ готов, — добавить „Забрать заказ“ в дела и напомнить после последней "
        "рабочей встречи».",
    )
    trigger: Literal["mail", "todo_done", "event_ended", "date"] = Field(
        description="mail — пришло письмо определённого смысла; todo_done — отмечено сделанным "
        "конкретное дело; event_ended — закончилось конкретное событие календаря; date — "
        "наступил названный день."
    )
    mail_about: str | None = Field(
        default=None,
        max_length=MAX_CONDITION,
        description="Для mail: о чём должно быть письмо, по смыслу: «заказ готов к выдаче».",
    )
    repeat: Literal["once", "always"] | None = Field(
        default=None,
        description="Для mail: always — пользователь сказал «каждый раз», once — «один раз». "
        "Не сказал — не указывай: бот спросит кнопками.",
    )
    todo_id: int | None = Field(
        default=None, description="Для todo_done: id существующего дела из get_todo_list."
    )
    calendar: Literal["work", "family"] | None = Field(
        default=None, description="Для event_ended: календарь события."
    )
    event_id: str | None = Field(
        default=None,
        max_length=255,
        description="Для event_ended: id существующего события из get_calendar_events.",
    )
    date: dt.date | None = Field(default=None, description="Для date: день, ГГГГ-ММ-ДД.")
    time: str | None = Field(
        default=None,
        pattern=r"^\d{1,2}:\d{2}$",
        description="Для date: время ЧЧ:ММ, если названо; иначе правило сработает в 9:00.",
    )
    actions: list[RuleActionArgs] = Field(
        min_length=1, max_length=MAX_ACTIONS, description="Что сделать, когда условие наступит."
    )


def _actions(args: CreateRuleArgs) -> list[dict[str, Any]]:
    result = []
    for action in args.actions:
        data: dict[str, Any] = {"kind": action.kind, "text": " ".join(action.text.split())}
        if action.kind == "remind":
            when = action.when or "now"
            if when == "at_time":
                if not action.time:
                    raise AssistantError("для напоминания at_time укажи time")
                data["time"] = parse_hhmm(action.time).strftime("%H:%M")
            if when == "after_delay":
                if not action.delay_minutes:
                    raise AssistantError("для напоминания after_delay укажи delay_minutes")
                data["delay_minutes"] = action.delay_minutes
            data["when"] = when
        result.append(data)
    return result


async def _condition(ctx: ToolContext, args: CreateRuleArgs) -> dict[str, Any]:
    """Проверяет условие правила и возвращает поля для записи."""
    if args.trigger == "mail":
        if not (args.mail_about or "").strip():
            raise AssistantError("для правила о письме укажи mail_about")
        if not features.is_on(ctx.user, "mail") or not await ctx.google.account(
            ctx.session, ctx.user.id
        ):
            raise AssistantError("почта не подключена — правило о письме не сработает")
        return {
            "trigger": rules.MAIL,
            "condition": " ".join((args.mail_about or "").split()),
            "repeat": args.repeat or rules.ONCE,
        }
    if args.trigger == "todo_done":
        item = await ctx.session.get(TodoItem, args.todo_id) if args.todo_id else None
        if item is None or item.user_id != ctx.user.id or item.is_done:
            raise AssistantError(
                "несделанного дела с таким id нет — найди его через get_todo_list или сначала "
                "добавь через add_todo"
            )
        return {"trigger": rules.TODO, "todo_id": item.id}
    if args.trigger == "event_ended":
        if not args.calendar or not args.event_id:
            raise AssistantError("для правила о событии укажи calendar и event_id")
        service = await ctx.google.calendar(ctx.session, ctx.user, require_both=False)
        event = await service.get_event(args.calendar, args.event_id)
        if event is None:
            raise AssistantError("такого события нет — найди его через get_calendar_events")
        if event.end <= ctx.now:
            raise AssistantError("это событие уже закончилось")
        return {
            "trigger": rules.EVENT,
            "calendar": args.calendar,
            "event_id": args.event_id,
            "event_title": event.title[:255],
            "event_end": event.end.astimezone(UTC),
        }
    if args.date is None:
        raise AssistantError("для правила о дне укажи date")
    clock = parse_hhmm(args.time) if args.time else DEFAULT_TIME
    moment = dt.datetime.combine(args.date, clock, ctx.tz)
    if moment <= ctx.now:
        raise AssistantError("этот момент уже прошёл")
    return {"trigger": rules.DATE, "fire_at": moment.astimezone(UTC)}


@registry.tool(
    "create_rule",
    """Заводит правило «когда случится X — сделай Y»: бот сам выполнит действия и сообщит об
    этом, когда придёт письмо определённого смысла, будет отмечено сделанным конкретное дело,
    закончится конкретное событие календаря или наступит названный день. Действия — только
    добавить дело, покупку, заметку или напомнить. Для дела и события сначала узнай их id
    (get_todo_list, get_calendar_events). Обычное напоминание на время — это set_alarm, а не
    правило.""",
)
async def create_rule(ctx: ToolContext, args: CreateRuleArgs) -> dict[str, Any]:
    try:
        fields = await _condition(ctx, args)
        rule = await rules.create(
            ctx.session, ctx.user.id, summary=args.summary, actions=_actions(args), **fields
        )
    except (RuleError, ValueError) as exc:
        raise AssistantError(str(exc)) from exc
    result: dict[str, Any] = {"status": "created", "rule": rule_to_dict(rule)}
    if rule.trigger == rules.MAIL and args.repeat is None:
        result["ask"] = ASK_REPEAT
    return result


@registry.tool(
    "list_rules",
    "Возвращает действующие правила «когда X — сделай Y»: «какие у меня правила?».",
)
async def list_rules(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    items = await rules.list_active(ctx.session, ctx.user.id)
    return {"count": len(items), "rules": [rule_to_dict(rule) for rule in items]}


class DeleteRuleArgs(ToolArgs):
    rule_id: int = Field(description="id правила из раздела «Контекст» или из list_rules.")


@registry.tool(
    "delete_rule",
    "Удаляет правило: оно больше не сработает.",
    plain=plain_if({"status", "rule"}, status="deleted"),
)
async def delete_rule(ctx: ToolContext, args: DeleteRuleArgs) -> dict[str, Any]:
    rule = await rules.get_active(ctx.session, ctx.user.id, args.rule_id)
    if rule is None:
        raise AssistantError("действующего правила с таким id нет — сверься с list_rules")
    rules.cancel(rule)
    return {"status": "deleted", "rule": rule_to_dict(rule)}
