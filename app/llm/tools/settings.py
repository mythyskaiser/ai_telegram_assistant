"""Инструмент настроек пользователя."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app import features
from app.db.models import User
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, ToolArgs, ToolContext
from app.services import actions, freezing, news, users
from app.timeutils import MONTHS_GEN, UTC, tz_offset, utcnow

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
# Ключи функций из справочника; совпадение со справочником проверяет тест.
FeatureKey = Literal[
    "calendar", "mail", "contacts", "weather", "shopping", "todo", "plan", "alarms", "notes",
    "memory", "dates", "habits", "web", "places", "news", "waiting", "leisure", "rules",
    "friends", "booking", "calories",
]  # fmt: skip
_FEATURE_KEYS = ", ".join(f"{f.key} — {f.title.lower()}" for f in features.FEATURES)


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
    weekly_summary: bool | None = Field(
        default=None,
        description="Присылать ли итоги недели по воскресеньям в 20:00: сделанные дела, "
        "привычки, встречи и то, что впереди.",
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
    freeze: list[FeatureKey] | None = Field(
        default=None,
        description="Функции, которые пользователь просит заморозить — убрать, пока не "
        "понадобятся: «мне не нужны привычки», «убери новости», «отключи почту до понедельника». "
        "Замороженная функция пропадает из меню и сообщений и ничего не присылает, её данные "
        f"сохраняются. Ключи: {_FEATURE_KEYS}.",
    )
    unfreeze: list[FeatureKey] | None = Field(
        default=None,
        description="Функции, которые нужно вернуть: «включи привычки», «верни новости».",
    )
    freeze_until: dt.date | None = Field(
        default=None,
        description="День, в который заморозка закончится сама, ГГГГ-ММ-ДД: «до понедельника» "
        "— дата этого понедельника, «на неделю» — дата через 7 дней. Только вместе с freeze и "
        "только если срок назван.",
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
        "weekly_summary": "sunday 20:00" if user.weekly_enabled else "off",
        "quiet_hours": span(user.quiet_start, user.quiet_end),
        "news_digest": user.news_time or "off",
    }
    if by_day:
        result["quiet_hours_by_day"] = by_day
    waiting = features.not_enabled(user)
    frozen = {
        key: until
        for key, until in features.frozen_until(user, utcnow()).items()
        if key not in waiting
    }
    if waiting:
        result["can_be_enabled"] = [features.BY_KEY[key].title for key in sorted(waiting)]
    if frozen:
        result["frozen_features"] = {
            features.BY_KEY[key].title: _until_text(until, user) or "пока не включит"
            for key, until in frozen.items()
        }
    return result


def _until_text(until: dt.datetime | None, user: User) -> str:
    if until is None:
        return ""
    local = until.astimezone(users.tz_of(user))
    return f"до {local.day} {MONTHS_GEN[local.month - 1]}"


def _titles(items: list[features.Feature]) -> str:
    return ", ".join(f"«{item.title}»" for item in items)


async def _change_features(ctx: ToolContext, args: UpdateSettingsArgs) -> dict[str, Any]:
    """Заморозка и возврат функций по просьбе пользователя."""
    user = ctx.user
    now = utcnow()
    to_freeze = list(dict.fromkeys(args.freeze or []))
    to_unfreeze = [key for key in dict.fromkeys(args.unfreeze or []) if key not in to_freeze]
    until: dt.datetime | None = None
    if args.freeze_until is not None:
        if not to_freeze:
            raise AssistantError("freeze_until задаётся только вместе с freeze")
        if args.freeze_until <= ctx.now.date():
            raise AssistantError("заморозить можно до дня позже сегодняшнего")
        # Заморозка кончается в начале названного дня по времени пользователя.
        until = dt.datetime.combine(args.freeze_until, dt.time(), ctx.tz).astimezone(UTC)

    report: dict[str, Any] = {}
    if to_unfreeze:
        outcome = await freezing.apply(ctx.session, user, unfreeze=to_unfreeze)
        ctx.features_changed = True
        report["unfrozen"] = [f.title for f in outcome.unfrozen]
        still = features.missing_requirements(user, now)
        waiting = {
            features.BY_KEY[key].title: [item.title for item in still[key]]
            for key in to_unfreeze
            if key in still
        }
        if waiting:
            report["still_not_working"] = waiting
            report["unfreeze_note"] = (
                "эти функции не заработают, пока заморожено то, что им нужно. Скажи об этом и "
                "спроси, включить ли и это."
            )
    if not to_freeze:
        return report

    active = features.active_keys(user, now)
    stops = [
        f
        for f in features.FEATURES
        if f.key in active
        and f.key not in to_freeze
        and any(f in features.dependents(key) for key in to_freeze)
    ]
    targets = [features.BY_KEY[key] for key in to_freeze]
    term = _until_text(until, user)
    if stops:
        # Вместе с функцией остановятся другие — о таком человек решает сам, кнопкой.
        action = await actions.create(
            ctx.session,
            user.id,
            "freeze",
            {"keys": to_freeze, "until": until.isoformat() if until else None},
        )
        ctx.confirmations.append(
            Confirmation(
                action_id=action.id,
                text=(
                    f"Заморозить {_titles(targets)}{f' {term}' if term else ''}? Вместе с этим "
                    f"перестанут работать: {_titles(stops)}. Данные сохранятся."
                ),
                yes_label="❄️ Заморозить",
                no_label="Не надо",
            )
        )
        report["freeze"] = "awaiting_confirmation"
        report["freeze_note"] = (
            f"вместе с этим перестанут работать: {_titles(stops)}. Пользователю показаны кнопки "
            "«Заморозить» и «Не надо»: скажи о последствиях и не пиши, что функции уже "
            "заморожены."
        )
        return report
    outcome = await freezing.apply(ctx.session, user, freeze=to_freeze, until=until)
    ctx.features_changed = True
    report["frozen"] = [f.title for f in outcome.frozen]
    if term:
        report["frozen_until"] = term
    report["freeze_note"] = (
        "функции пропали из меню и сообщений, данные сохранены. Вернуть — словами или /features."
    )
    return report


@registry.tool(
    "update_settings",
    """Меняет настройки пользователя: город («я в Москве», «я переехал в Токио»), время
    утреннего и вечернего сообщений («присылай сводку в 8:30», «итоги дня в 22:00», «отключи
    вечерние итоги»), напоминания о событиях («напоминай о встречах за час»), уведомления о
    важных письмах, итоги недели по воскресеньям, ежедневную сводку новостей из каналов
    («присылай новости каждый день в 20:00») и тихие часы — общие или свои для отдельных
    дней недели («в выходные тихий час с 2 до 10»). Здесь же замораживаются и возвращаются
    целые функции бота («мне не нужны привычки и новости», «верни почту»). Время может быть
    любым: «утреннее» сообщение можно получать и в 13:00. Передавай только то, что меняется;
    несколько настроек — одним вызовом. Если среди полей нет того, о чём просят (например,
    состав утреннего сообщения), инструмент не вызывай: скажи, что так настроить пока нельзя.
    Если в ответе есть warning, обязательно передай его суть пользователю.""",
)
async def update_settings(ctx: ToolContext, args: UpdateSettingsArgs) -> dict[str, Any]:
    if not args.model_fields_set or all(getattr(args, f) is None for f in args.model_fields_set):
        raise AssistantError("не указано, что изменить")
    user = ctx.user
    conflicts_before = set(users.schedule_conflicts(user))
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
        if args.weekly_summary is not None:
            user.weekly_enabled = args.weekly_summary
            user.weekly_offered = True  # человек решил сам — предлагать больше незачем
        if args.news_time is not None:
            news.set_news_time(user, args.news_time)
        if args.quiet_hours is not None:
            users.set_quiet_hours(user, args.quiet_hours, args.quiet_hours_days)
        elif args.quiet_hours_days:
            raise AssistantError("вместе с quiet_hours_days нужно передать quiet_hours")
        changed = await _change_features(ctx, args)
    except ValueError as exc:
        raise AssistantError(str(exc)) from exc
    await ctx.session.flush()
    result: dict[str, Any] = {"status": "updated", "settings": settings_to_dict(user), **changed}
    if user.news_time and not await news.list_channels(ctx.session, user.id):
        result["note"] = (
            "каналы для новостей ещё не выбраны — без них сводка не придёт. Попроси назвать "
            "каналы: @имя или ссылку."
        )
    # Предупреждаем только о совпадениях, которые появились из-за этого изменения: о старых
    # человек уже знает, и повторять их при каждой смене настроек незачем.
    conflicts = [c for c in users.schedule_conflicts(user) if c not in conflicts_before]
    if conflicts:
        result["warning"] = (
            f"в тихие часы ({users.quiet_hours_text(user)}) попадает: {', '.join(conflicts)}. "
            "Тихие часы останавливают только уведомления о письмах, поэтому это сообщение всё "
            "равно придёт в своё время. Скажи об этом пользователю и предложи перенести его "
            "на время после тихих часов."
        )
    return result
