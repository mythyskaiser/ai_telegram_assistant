"""Инструмент настроек пользователя."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.db.models import User
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.services import news, users
from app.timeutils import tz_offset

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class UpdateSettingsArgs(ToolArgs):
    city: str | None = Field(
        default=None,
        description="Город, где находится пользователь: «Москва», «Токио». По нему берётся "
        "погода, а часовой пояс подстраивается автоматически.",
    )
    timezone: str | None = Field(
        default=None,
        description="Часовой пояс в формате IANA, например Europe/Moscow. Нужен, только если "
        "пользователь назвал именно пояс, а не город.",
    )
    digest_time: str | None = Field(
        default=None,
        description="Время утреннего сообщения (погода, план дня, письма) в формате ЧЧ:ММ "
        "или «off», чтобы выключить.",
    )
    evening_time: str | None = Field(
        default=None,
        description="Время вечернего сообщения (итоги дня и планы на завтра) в формате ЧЧ:ММ "
        "или «off».",
    )
    event_reminder_minutes: int | None = Field(
        default=None,
        ge=0,
        le=1440,
        description="За сколько минут напоминать о событиях календаря. 0 — не напоминать.",
    )
    mail_alerts: bool | None = Field(
        default=None, description="Присылать ли уведомления о важных письмах."
    )
    news_time: str | None = Field(
        default=None,
        description="Время ежедневной сводки новостей из Telegram-каналов в формате ЧЧ:ММ "
        "или «off», чтобы присылать её только по запросу.",
    )
    quiet_hours: str | None = Field(
        default=None,
        description="Тихие часы, когда бот не присылает уведомления о письмах: «23:00-07:00», "
        "«off» — без тихих часов. С quiet_hours_days значение «default» возвращает эти дни к "
        "основному графику.",
    )
    quiet_hours_days: list[Weekday] | None = Field(
        default=None,
        description="Дни недели, для которых задаётся quiet_hours. Не указывай, чтобы изменить "
        "основной график на все дни. День считается по утру, когда тихие часы заканчиваются: "
        "«в выходные тихий час с 2 до 10» — это [sat, sun]; «по будням» — [mon, tue, wed, thu, "
        "fri].",
    )


def settings_to_dict(user: User) -> dict[str, Any]:
    tz = users.tz_of(user)

    def span(start: str, end: str) -> str:
        return "off" if start == end else f"{start}-{end}"

    by_day = {
        users.WEEKDAY_KEYS[int(key)]: span(start, end)
        for key, (start, end) in sorted((user.quiet_overrides or {}).items())
    }
    result = {
        "city": user.city or "не задан",
        "timezone": f"{user.timezone} ({tz_offset(tz)})",
        "local_time": users.now_for(user).isoformat(timespec="minutes"),
        "morning_message": user.digest_time if user.digest_enabled else "off",
        "evening_message": user.evening_time if user.evening_enabled else "off",
        "event_reminder_minutes": (
            user.reminder_lead_minutes if user.event_reminders_enabled else 0
        ),
        "mail_alerts": user.mail_alerts_enabled,
        "quiet_hours": span(user.quiet_start, user.quiet_end),
        "news_digest": user.news_time or "off",
    }
    if by_day:
        result["quiet_hours_by_day"] = by_day
    return result


@registry.tool(
    "update_settings",
    """Меняет настройки пользователя: город («я в Москве», «я переехал в Токио»), время
    утреннего и вечернего сообщений («присылай сводку в 8:30», «итоги дня в 22:00», «отключи
    вечерние итоги»), напоминания о событиях («напоминай о встречах за час»), уведомления о
    важных письмах, ежедневную сводку новостей из каналов («присылай новости каждый день в
    20:00») и тихие часы — общие или свои для отдельных дней недели («в выходные тихий час
    с 2 до 10»). Время может быть любым: «утреннее» сообщение можно получать и в
    13:00. Передавай только то, что меняется; несколько настроек — одним вызовом. Если
    среди полей нет того, о чём просят (например, состав утреннего сообщения), инструмент не
    вызывай: скажи, что так настроить пока нельзя. Если в ответе есть warning, обязательно
    передай его суть пользователю.""",
)
async def update_settings(ctx: ToolContext, args: UpdateSettingsArgs) -> dict[str, Any]:
    if not args.model_fields_set or all(getattr(args, f) is None for f in args.model_fields_set):
        raise AssistantError("не указано, что изменить")
    user = ctx.user
    try:
        if args.city is not None:
            place = await ctx.weather.find_place(args.city)
            if place is None:
                raise AssistantError(
                    f"не нашёл город «{args.city}». Уточни название у пользователя."
                )
            users.set_place(
                user, city=place.name, latitude=place.latitude, longitude=place.longitude
            )
            if place.timezone and args.timezone is None:
                users.set_timezone(user, place.timezone)
        if args.timezone is not None:
            users.set_timezone(user, args.timezone)
        if args.digest_time is not None:
            users.set_digest(user, args.digest_time)
        if args.evening_time is not None:
            users.set_evening(user, args.evening_time)
        if args.event_reminder_minutes is not None:
            users.set_reminder_lead(user, args.event_reminder_minutes)
        if args.mail_alerts is not None:
            user.mail_alerts_enabled = args.mail_alerts
        if args.news_time is not None:
            news.set_news_time(user, args.news_time)
        if args.quiet_hours is not None:
            users.set_quiet_hours(user, args.quiet_hours, args.quiet_hours_days)
        elif args.quiet_hours_days:
            raise AssistantError("вместе с quiet_hours_days нужно передать quiet_hours")
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    await ctx.session.flush()
    result: dict[str, Any] = {"status": "updated", "settings": settings_to_dict(user)}
    if user.news_time and not await news.list_channels(ctx.session, user.id):
        result["note"] = (
            "каналы для новостей ещё не выбраны — без них сводка не придёт. Попроси назвать "
            "каналы: @имя или ссылку."
        )
    conflicts = users.schedule_conflicts(user)
    if conflicts:
        result["warning"] = (
            f"в тихие часы ({users.quiet_hours_text(user)}) попадает: {', '.join(conflicts)}. "
            "Тихие часы останавливают только уведомления о письмах, поэтому это сообщение всё "
            "равно придёт в своё время. Скажи об этом пользователю и предложи перенести его "
            "на время после тихих часов."
        )
    return result
