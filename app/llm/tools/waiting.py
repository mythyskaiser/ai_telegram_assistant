"""Инструменты «Жду ответа»: что и от кого человек ждёт к сроку."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app.db.models import Waiting
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, ToolArgs, ToolContext, plain_if
from app.services import waiting
from app.services.waiting import MAX_TEXT, MAX_WHO, WaitingError


def waiting_to_dict(item: Waiting) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": item.id,
        "who": item.who,
        "what": item.text,
        "due_date": item.due_date.isoformat(),
    }
    if item.due_time:
        data["due_time"] = item.due_time
    return data


def _reminders(item: Waiting, ctx: ToolContext) -> list[str]:
    """Когда придут напоминания накануне и в день срока — те, что ещё впереди."""
    moments = []
    for day, sent in (
        (item.due_date - dt.timedelta(days=1), item.sent_before),
        (item.due_date, item.sent_due),
    ):
        if not sent:
            moment = waiting.slot(ctx.user, day, item.due_time)
            moments.append(moment.isoformat(timespec="minutes"))
    return moments


class AddWaitingArgs(ToolArgs):
    who: str = Field(
        min_length=1,
        max_length=MAX_WHO,
        description="От кого пользователь ждёт ответа, в именительном падеже: «Иван», "
        "«бухгалтерия».",
    )
    what: str = Field(
        min_length=3,
        max_length=MAX_TEXT,
        description="Чего он ждёт — полным предложением без слов «сегодня» и «завтра»: «Иван "
        "должен прислать информацию о приходе товаров на склад».",
    )
    due_date: dt.date = Field(
        description="Срок, ГГГГ-ММ-ДД: «до пятницы» — ближайшая пятница, «завтра» — завтра."
    )
    due_time: str | None = Field(
        default=None,
        pattern=r"^\d{1,2}:\d{2}$",
        description="Время срока ЧЧ:ММ — только если пользователь его назвал: тогда "
        "напоминания придут в это время.",
    )


@registry.tool(
    "add_waiting",
    """Записывает, что пользователь ждёт чего-то от другого человека к сроку: «жду от Ивана
    отчёт до пятницы», «Маша обещала прислать договор к среде». Бот сам напомнит накануне и в
    день срока — утром или в названное время, — а если человек так и не отметит, что получил,
    один раз спросит на следующий день. Будильник и дело для этого ставить не нужно.""",
    plain=plain_if({"status", "waiting", "reminders"}, status="saved"),
)
async def add_waiting(ctx: ToolContext, args: AddWaitingArgs) -> dict[str, Any]:
    try:
        item = await waiting.add(
            ctx.session,
            ctx.user,
            who=args.who,
            text=args.what,
            due_date=args.due_date,
            due_time=args.due_time,
            now=ctx.now,
        )
    except (WaitingError, ValueError) as exc:
        raise AssistantError(str(exc)) from exc
    return {
        "status": "saved",
        "waiting": waiting_to_dict(item),
        "reminders": _reminders(item, ctx),
    }


@registry.tool(
    "list_waiting",
    "Возвращает, чего и от кого пользователь сейчас ждёт, со сроками: «чего я жду?».",
)
async def list_waiting(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    items = await waiting.list_open(ctx.session, ctx.user.id)
    return {"count": len(items), "waiting": [waiting_to_dict(item) for item in items]}


class UpdateWaitingArgs(ToolArgs):
    waiting_id: int = Field(description="id ожидания из раздела «Контекст» или из list_waiting.")
    outcome: Literal["received", "dropped"] | None = Field(
        default=None,
        description="received — пользователь получил то, чего ждал («Иван прислал»); dropped — "
        "больше не ждёт.",
    )
    due_date: dt.date | None = Field(
        default=None, description="Новый срок, если его нужно перенести: «жду до понедельника»."
    )
    due_time: str | None = Field(
        default=None, pattern=r"^\d{1,2}:\d{2}$", description="Новое время срока, если названо."
    )


def _closed_or_moved(result: dict[str, Any]) -> bool:
    known = result.get("status") in ("received", "dropped", "moved")
    return known and set(result) <= {"status", "waiting", "reminders"}


@registry.tool(
    "update_waiting",
    """Закрывает ожидание — пользователь получил то, чего ждал, или больше не ждёт — либо
    переносит его срок.""",
    plain=_closed_or_moved,
)
async def update_waiting(ctx: ToolContext, args: UpdateWaitingArgs) -> dict[str, Any]:
    item = await waiting.get_open(ctx.session, ctx.user.id, args.waiting_id)
    if item is None:
        raise AssistantError("открытого ожидания с таким id нет — сверься с list_waiting")
    if args.outcome is not None:
        waiting.close(item, args.outcome)
        return {"status": args.outcome, "waiting": waiting_to_dict(item)}
    if args.due_date is None:
        raise AssistantError("укажи outcome или новый срок due_date")
    try:
        waiting.move(item, ctx.user, args.due_date, args.due_time, ctx.now)
    except (WaitingError, ValueError) as exc:
        raise AssistantError(str(exc)) from exc
    return {
        "status": "moved",
        "waiting": waiting_to_dict(item),
        "reminders": _reminders(item, ctx),
    }
