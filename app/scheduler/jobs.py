"""Фоновые задачи: будильники, напоминания о событиях, утренняя сводка, уборка."""

from __future__ import annotations

import datetime as dt
import logging

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import formatting as fmt
from app.bot import views
from app.bot.keyboards import fired_alarm_keyboard
from app.bot.sending import send_html
from app.db.models import GoogleAccount, OAuthState, Reminder, User
from app.deps import Deps
from app.errors import AssistantError
from app.google.oauth import STATE_TTL
from app.services import actions, history, lists, reminders
from app.services.users import now_for, tz_of
from app.timeutils import UTC, fmt_time, parse_hhmm, utcnow

log = logging.getLogger(__name__)

SCAN_INTERVAL = dt.timedelta(minutes=5)
# Сводка уходит только в течение часа после назначенного времени: если бот был выключен
# всё утро, вечером «доброе утро» уже не нужно.
DIGEST_WINDOW = dt.timedelta(hours=1)
# Напоминание, которое не удаётся доставить дольше этого срока, снимается.
DELIVERY_DEADLINE = dt.timedelta(hours=6)


def build_scheduler(deps: Deps) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(
        timezone=UTC,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60},
    )
    scheduler.add_job(fire_due_reminders, "cron", second="*/15", args=[deps], id="reminders")
    scheduler.add_job(
        scan_calendar_events, "cron", minute="*/5", second=5, args=[deps], id="calendar_scan"
    )
    scheduler.add_job(send_digests, "cron", second=20, args=[deps], id="digests")
    scheduler.add_job(cleanup, "cron", minute=47, args=[deps], id="cleanup")
    return scheduler


# --- будильники и напоминания ---


async def fire_due_reminders(deps: Deps) -> int:
    """Отправляет наступившие напоминания. Возвращает число отправленных."""
    now = utcnow()
    sent = 0
    async with deps.db.session() as session:
        for reminder in await reminders.due(session, now):
            user = await session.get(User, reminder.user_id)
            if user is None:
                reminder.status = "cancelled"
                await session.commit()
                continue
            try:
                delivered = await _deliver(deps, session, user, reminder, now)
            except TelegramForbiddenError:
                log.info("пользователь %s заблокировал бота, напоминание снято", user.id)
                reminder.status = "cancelled"
            except TelegramAPIError as exc:
                # Временный сбой: напоминание остаётся в очереди до следующего прохода.
                log.warning("не удалось отправить напоминание %s: %s", reminder.id, exc)
                if now - reminder.fire_at > DELIVERY_DEADLINE:
                    reminder.status = "cancelled"
            else:
                if delivered:
                    sent += 1
                    reminders.mark_fired(reminder, tz_of(user), now)
                else:
                    reminder.status = "cancelled"
            await session.commit()
    return sent


async def _deliver(
    deps: Deps, session: AsyncSession, user: User, reminder: Reminder, now: dt.datetime
) -> bool:
    """Отправляет одно напоминание. False — оно устарело и отправлять не нужно."""
    if reminder.kind == "event":
        text = await _event_reminder_text(deps, session, user, reminder, now)
        if text is None:
            return False
        await send_html(deps.bot, user.id, text)
        return True
    when = fmt_time(reminder.fire_at.astimezone(tz_of(user)))
    text = f"⏰ <b>{fmt.esc(reminder.text)}</b>\n<i>{when}</i>"
    await send_html(deps.bot, user.id, text, fired_alarm_keyboard(reminder.id))
    return True


async def _event_reminder_text(
    deps: Deps, session: AsyncSession, user: User, reminder: Reminder, now: dt.datetime
) -> str | None:
    """Текст напоминания о событии; None, если событие отменили или перенесли.

    Перед отправкой событие перечитывается из календаря: за время ожидания его могли
    перенести или удалить, в том числе не через бота.
    """
    meta = reminder.meta or {}
    start = dt.datetime.fromisoformat(meta["start"])
    line = reminder.text
    try:
        service = await deps.google.calendar(session, user)
        event = await service.get_event(meta["calendar"], meta["event_id"])
    except AssistantError as exc:
        log.info("не удалось перепроверить событие для напоминания %s: %s", reminder.id, exc)
    else:
        if event is None or event.start.astimezone(UTC) != start:
            return None
        line = fmt.event_line(event)
    minutes = round((start - now).total_seconds() / 60)
    if minutes <= 0:
        return None if minutes < -15 else f"🔔 <b>Начинается сейчас</b>\n{line}"
    return f"🔔 <b>Через {minutes} мин</b>\n{line}"


async def scan_calendar_events(deps: Deps) -> int:
    """Ставит в очередь напоминания о ближайших событиях. Возвращает число новых."""
    if not deps.google.configured:
        return 0
    created = 0
    async with deps.db.session() as session:
        stmt = (
            select(User)
            .join(GoogleAccount, GoogleAccount.user_id == User.id)
            .where(
                User.event_reminders_enabled.is_(True),
                User.work_calendar_id.is_not(None),
                User.family_calendar_id.is_not(None),
            )
        )
        for user in (await session.scalars(stmt)).all():
            try:
                created += await _scan_user(deps, session, user)
                await session.commit()
            except AssistantError as exc:
                await session.rollback()
                log.info("календарь пользователя %s недоступен: %s", user.id, exc)
            except Exception:
                await session.rollback()
                log.exception("ошибка при просмотре календаря пользователя %s", user.id)
    return created


async def _scan_user(deps: Deps, session: AsyncSession, user: User) -> int:
    now = utcnow()
    lead = dt.timedelta(minutes=user.reminder_lead_minutes)
    service = await deps.google.calendar(session, user)
    # Запас в два интервала: событие не потеряется, даже если один проход не состоится.
    events = await service.get_events(now, now + lead + SCAN_INTERVAL * 2)
    created = 0
    for event in events:
        if event.all_day or event.start <= now:
            continue
        start_utc = event.start.astimezone(UTC)
        created += await reminders.ensure_event_reminder(
            session,
            user.id,
            dedupe_key=f"{user.id}:{event.id}:{start_utc.isoformat()}",
            fire_at=max(start_utc - lead, now),
            text=fmt.event_line(event),
            meta={"calendar": event.calendar, "event_id": event.id, "start": start_utc.isoformat()},
        )
    return created


# --- утренняя сводка ---


async def send_digests(deps: Deps) -> int:
    sent = 0
    async with deps.db.session() as session:
        users = (await session.scalars(select(User).where(User.digest_enabled.is_(True)))).all()
        for user in users:
            now = now_for(user)
            today = now.date()
            if user.digest_last_sent == today:
                continue
            try:
                due = dt.datetime.combine(today, parse_hhmm(user.digest_time), now.tzinfo)
            except ValueError:
                continue
            if not due <= now < due + DIGEST_WINDOW:
                continue
            # Отметка ставится до отправки: лучше пропустить сводку, чем прислать её дважды.
            user.digest_last_sent = today
            await session.commit()
            try:
                await send_html(deps.bot, user.id, await views.digest(deps, session, user))
                sent += 1
            except TelegramForbiddenError:
                user.digest_enabled = False
            except Exception:
                log.exception("не удалось отправить сводку пользователю %s", user.id)
            await session.commit()
    return sent


# --- уборка ---


async def cleanup(deps: Deps) -> None:
    """Удаляет то, что больше не понадобится: старую историю, отработавшие напоминания."""
    now = utcnow()
    async with deps.db.session() as session:
        await history.purge_old(session, now - dt.timedelta(days=2))
        await reminders.purge_old(session, now - dt.timedelta(days=14))
        await lists.purge_old_done(session, now - dt.timedelta(days=30))
        await actions.purge_old(session)
        await session.execute(delete(OAuthState).where(OAuthState.created_at < now - STATE_TTL))
        await session.commit()
