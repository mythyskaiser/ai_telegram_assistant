"""Инструменты для друзей: приглашение, общее свободное время и предложение встречи."""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydantic import Field

from app.db.models import User
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, NoArgs, ToolArgs, ToolContext
from app.services import actions, friends
from app.services.friends import FriendError, Person, display_name
from app.services.users import tz_of
from app.timeutils import MONTHS_GEN, WEEKDAYS, WEEKDAYS_SHORT, fmt_time, localize, tz_offset

PROPOSAL_ACTION = "meeting_proposal"


def when_text(start: dt.datetime, end: dt.datetime) -> str:
    """«сб, 5 декабря, 15:00–16:00» — время встречи в часовом поясе переданных значений."""
    day = f"{WEEKDAYS_SHORT[start.weekday()]}, {start.day} {MONTHS_GEN[start.month - 1]}"
    return f"{day}, {fmt_time(start)}–{fmt_time(end)}"


@registry.tool(
    "invite_friend",
    """Готовит приглашение в друзья: бот пришлёт пользователю ссылку, которую тот сам
    перешлёт другу. Когда друг откроет её и согласится, можно будет искать общее свободное
    время и предлагать встречи. Вызывай на «добавь друга», «хочу добавить Виталия в друзья».""",
)
async def invite_friend(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    if "friend_invite" not in ctx.screens:
        ctx.screens.append("friend_invite")
    return {
        "status": "invite_will_be_shown",
        "note": "Ссылка-приглашение придёт пользователю отдельным сообщением: её нужно переслать "
        "другу. Написать незнакомому человеку первым бот не может.",
    }


class FindTimeArgs(ToolArgs):
    friend: str = Field(max_length=100, description="Имя друга, как его назвал пользователь.")
    date_from: dt.date = Field(description="Первый день, в котором искать, ГГГГ-ММ-ДД.")
    date_to: dt.date | None = Field(
        default=None, description="Последний день; если не указан — только date_from."
    )
    duration_minutes: int = Field(
        default=60, ge=15, le=8 * 60, description="Сколько времени нужно на встречу."
    )


async def _events_of(
    ctx: ToolContext, person: User, start: dt.datetime, end: dt.datetime
) -> Person:
    """События человека за период. Ошибку объясняем так, чтобы было понятно, у кого она."""
    try:
        service = await ctx.google.calendar(ctx.session, person)
        return Person(person, await service.get_events(start, end))
    except AssistantError as exc:
        if person.id == ctx.user.id:
            raise
        raise AssistantError(
            f"у друга ({display_name(person)}) сейчас недоступен календарь: ему нужно "
            "подключить Google и выбрать календари в боте (/connect)"
        ) from exc


@registry.tool(
    "find_time_with_friend",
    """Находит время, когда свободны и пользователь, и его друг: у обоих нет событий в
    календарях и не ночь. Событий друга ты не видишь — только общие свободные окна. Вызывай
    на «когда мы с Виталием можем встретиться в выходные?».""",
)
async def find_time_with_friend(ctx: ToolContext, args: FindTimeArgs) -> dict[str, Any]:
    date_to = args.date_to or args.date_from
    if date_to < args.date_from:
        raise AssistantError("date_to раньше date_from")
    if (date_to - args.date_from).days >= friends.MAX_SEARCH_DAYS:
        raise AssistantError(f"искать можно не больше чем в {friends.MAX_SEARCH_DAYS} днях подряд")
    try:
        friend = await friends.find(ctx.session, ctx.user.id, args.friend)
    except FriendError as exc:
        raise AssistantError(str(exc)) from exc
    start = dt.datetime.combine(args.date_from, dt.time(), ctx.tz)
    end = dt.datetime.combine(date_to + dt.timedelta(days=1), dt.time(), ctx.tz)
    start = max(start, ctx.now.replace(second=0, microsecond=0))
    if start >= end:
        raise AssistantError("этот период уже прошёл")
    people = [
        await _events_of(ctx, ctx.user, start, end),
        await _events_of(ctx, friend, start, end),
    ]
    slots = friends.common_free_time(
        people, start, end, dt.timedelta(minutes=args.duration_minutes)
    )
    shown = []
    for begin, finish in slots[: friends.MAX_SLOTS]:
        local_begin, local_end = begin.astimezone(ctx.tz), finish.astimezone(ctx.tz)
        shown.append(
            {
                "date": local_begin.date().isoformat(),
                "weekday": WEEKDAYS[local_begin.weekday()],
                "from": fmt_time(local_begin),
                "to": fmt_time(local_end),
                "minutes": int((finish - begin).total_seconds() // 60),
            }
        )
    result: dict[str, Any] = {"friend": display_name(friend), "both_free": shown}
    if not shown:
        result["note"] = "общего свободного времени в этом периоде нет — предложи другие дни"
    if tz_offset(ctx.tz) != tz_offset(tz_of(friend)):
        result["friend_timezone"] = (
            f"у друга другой часовой пояс ({tz_offset(tz_of(friend))}); время выше — по часам "
            "пользователя"
        )
    return result


class ProposeArgs(ToolArgs):
    friend: str = Field(max_length=100, description="Имя друга.")
    start: dt.datetime = Field(description="Начало встречи, местное время пользователя.")
    duration_minutes: int = Field(default=60, ge=15, le=8 * 60, description="Длительность.")
    title: str = Field(default="Встреча", max_length=200, description="Название встречи.")


@registry.tool(
    "propose_meeting",
    """Готовит предложение встречи другу. Вызывай сразу, как только пользователь попросил
    предложить встречу и назвал время, — словами не переспрашивай: инструмент сам ничего не
    отправляет, а показывает пользователю кнопки «Отправить» и «Не надо». Другу предложение
    уйдёт только после нажатия; он ответит «Подходит» или «Не подходит», и при согласии
    событие появится в календарях у обоих. Встречных предложений нет.""",
)
async def propose_meeting(ctx: ToolContext, args: ProposeArgs) -> dict[str, Any]:
    try:
        friend = await friends.find(ctx.session, ctx.user.id, args.friend)
    except FriendError as exc:
        raise AssistantError(str(exc)) from exc
    start = localize(args.start, ctx.tz)
    end = start + dt.timedelta(minutes=args.duration_minutes)
    if start <= ctx.now:
        raise AssistantError("это время уже прошло — уточни дату")
    title = " ".join(args.title.split()) or "Встреча"
    action = await actions.create(
        ctx.session,
        ctx.user.id,
        PROPOSAL_ACTION,
        {
            "friend_id": friend.id,
            "title": title,
            "start": start.astimezone(dt.UTC).isoformat(),
            "end": end.astimezone(dt.UTC).isoformat(),
        },
    )
    name = display_name(friend)
    ctx.confirmations.append(
        Confirmation(
            action_id=action.id,
            text=f"Отправить {name} предложение встречи: «{title}», {when_text(start, end)}?",
            yes_label="📨 Отправить",
            no_label="Не надо",
        )
    )
    return {
        "status": "awaiting_confirmation",
        "friend": name,
        "note": "Другу пока ничего не отправлено: пользователю показаны кнопки «Отправить» и "
        "«Не надо». Не пиши, что предложение отправлено.",
    }
