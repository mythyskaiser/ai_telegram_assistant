"""Инструмент настроек пользователя."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.services import users
from app.timeutils import tz_offset


class UpdateSettingsArgs(ToolArgs):
    timezone: str | None = Field(
        default=None,
        description="Часовой пояс в формате IANA, например Europe/Moscow или Asia/Tokyo. "
        "Если пользователь назвал город — подбери его пояс сам.",
    )
    digest_time: str | None = Field(
        default=None,
        description="Время ежедневной утренней сводки в формате ЧЧ:ММ или «off», чтобы выключить.",
    )
    event_reminder_minutes: int | None = Field(
        default=None,
        ge=0,
        le=1440,
        description="За сколько минут напоминать о событиях календаря. 0 — не напоминать.",
    )


@registry.tool(
    "update_settings",
    """Меняет настройки пользователя: часовой пояс («я переехал в Москву»), время утренней
    сводки («присылай сводку в 8:30», «отключи сводку»), интервал напоминаний о событиях
    календаря («напоминай о встречах за час»). Передавай только то, что меняется.""",
)
async def update_settings(ctx: ToolContext, args: UpdateSettingsArgs) -> dict[str, Any]:
    if args.timezone is None and args.digest_time is None and args.event_reminder_minutes is None:
        raise AssistantError("не указано, что изменить")
    try:
        if args.timezone is not None:
            users.set_timezone(ctx.user, args.timezone)
        if args.digest_time is not None:
            users.set_digest(ctx.user, args.digest_time)
        if args.event_reminder_minutes is not None:
            users.set_reminder_lead(ctx.user, args.event_reminder_minutes)
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    await ctx.session.flush()
    user = ctx.user
    return {
        "status": "updated",
        "settings": {
            "timezone": f"{user.timezone} ({tz_offset(ctx.tz)})",
            "local_time": ctx.now.isoformat(timespec="minutes"),
            "digest": user.digest_time if user.digest_enabled else "off",
            "event_reminder_minutes": (
                user.reminder_lead_minutes if user.event_reminders_enabled else 0
            ),
        },
    }
