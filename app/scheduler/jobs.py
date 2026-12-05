"""Фоновые задачи: будильники, напоминания, утреннее и вечернее сообщения, почта, уборка."""

from __future__ import annotations

import contextlib
import datetime as dt
import logging

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import formatting as fmt
from app.bot import nag, views, weekly
from app.bot import rules as rules_view
from app.bot import waiting as waiting_view
from app.bot.keyboards import (
    fired_alarm_keyboard,
    habit_reminder_keyboard,
    weekly_offer_keyboard,
)
from app.bot.news import run_digest
from app.bot.screens import send_evening_messages
from app.bot.sending import send_html
from app.db.models import (
    GoogleAccount,
    Habit,
    MailContact,
    OAuthState,
    Reminder,
    Rule,
    User,
    Waiting,
    WebSubscription,
)
from app.deps import Deps
from app.errors import AssistantError, GoogleAccessLost, GoogleApiError
from app.google.gmail import MAX_EMAILS
from app.google.oauth import STATE_TTL
from app.services import (
    actions,
    activity,
    contacts,
    friends,
    habits,
    history,
    lists,
    nagging,
    places,
    reminders,
    rules,
    waiting,
    web,
)
from app.services.users import in_quiet_hours, now_for, tz_of
from app.timeutils import UTC, fmt_datetime_relative, fmt_time, parse_hhmm, utcnow

log = logging.getLogger(__name__)

SCAN_INTERVAL = dt.timedelta(minutes=5)
# Сообщение по расписанию уходит только в течение часа после назначенного времени: если бот
# был выключен всё утро, вечером «доброе утро» уже не нужно.
SEND_WINDOW = dt.timedelta(hours=1)
# Напоминание, которое не удаётся доставить дольше этого срока, снимается.
DELIVERY_DEADLINE = dt.timedelta(hours=6)
# Сколько важных писем показывать в одном уведомлении.
MAIL_ALERT_LIMIT = 3


def build_scheduler(deps: Deps) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(
        timezone=UTC,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60},
    )
    scheduler.add_job(fire_due_reminders, "cron", second="*/15", args=[deps], id="reminders")
    scheduler.add_job(
        scan_calendar_events, "cron", minute="*/5", second=5, args=[deps], id="calendar_scan"
    )
    scheduler.add_job(send_morning, "cron", second=20, args=[deps], id="morning")
    scheduler.add_job(send_evening, "cron", second=30, args=[deps], id="evening")
    scheduler.add_job(remind_habits, "cron", second=40, args=[deps], id="habits")
    scheduler.add_job(remind_waitings, "cron", second=45, args=[deps], id="waitings")
    scheduler.add_job(run_rules, "cron", second=15, args=[deps], id="rules")
    scheduler.add_job(
        check_slow_rules, "cron", minute="*/5", second=25, args=[deps], id="rules_mail"
    )
    scheduler.add_job(
        check_important_mail, "cron", minute="*/15", second=50, args=[deps], id="mail_alerts"
    )
    scheduler.add_job(
        forward_contact_mail, "cron", minute="*/15", second=20, args=[deps], id="contact_mail"
    )
    scheduler.add_job(
        send_web_subscriptions, "cron", second=55, args=[deps], id="web_subscriptions"
    )
    scheduler.add_job(send_news_digests, "cron", second=35, args=[deps], id="news_digests")
    scheduler.add_job(send_weekly_summaries, "cron", second=40, args=[deps], id="weekly_summaries")
    scheduler.add_job(cleanup, "cron", minute=47, args=[deps], id="cleanup")
    return scheduler


def _is_due(now: dt.datetime, time_text: str, last_sent: dt.date | None) -> bool:
    """Пора ли отправлять ежедневное сообщение: время наступило, а сегодня ещё не отправляли."""
    if last_sent == now.date():
        return False
    try:
        due = dt.datetime.combine(now.date(), parse_hhmm(time_text), now.tzinfo)
    except ValueError:
        return False
    return due <= now < due + SEND_WINDOW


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
            needed = "calendar" if reminder.kind == "event" else "alarms"
            if not features.is_on(user, needed, now):
                # Функция заморожена: напоминание считается пропущенным и не приходит
                # задним числом, когда её включат. Повторяющееся переходит на следующий раз.
                if reminder.persistent:
                    nagging.close(session, reminder, user, tz_of(user), now, None)
                else:
                    reminders.mark_fired(reminder, tz_of(user), now)
                await session.commit()
                continue
            if reminder.persistent:
                # Настойчивое напоминание живёт своим расписанием: предупреждения, «пора»,
                # повторные вопросы — и само решает, когда оно закончится.
                try:
                    sent += await nag.step(deps, session, user, reminder, now)
                except TelegramForbiddenError:
                    log.info("пользователь %s заблокировал бота, напоминание снято", user.id)
                    reminder.status = "cancelled"
                except TelegramAPIError as exc:
                    log.warning("не удалось отправить напоминание %s: %s", reminder.id, exc)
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
        await history.note_bot_message(session, user.id, f"Напоминание о событии. {text}")
        return True
    when = fmt_time(reminder.fire_at.astimezone(tz_of(user)))
    text = f"⏰ <b>{fmt.esc(reminder.text)}</b>\n<i>{when}</i>"
    await send_html(deps.bot, user.id, text, fired_alarm_keyboard(reminder.id))
    await history.note_bot_message(
        session, user.id, f"Сработал будильник с текстом «{reminder.text}» в {when}."
    )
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
            select(User.id)
            .join(GoogleAccount, GoogleAccount.user_id == User.id)
            .where(
                User.event_reminders_enabled.is_(True),
                User.work_calendar_id.is_not(None),
                User.family_calendar_id.is_not(None),
            )
            .order_by(User.id)
        )
        for user_id in await _ids(session, stmt):
            user = await session.get(User, user_id)
            if user is None or not features.is_on(user, "calendar"):
                continue
            try:
                created += await _scan_user(deps, session, user)
                await session.commit()
                deps.service_ok("google")
            except GoogleAccessLost as exc:
                await _google_lost(deps, session, user_id, exc)
            except AssistantError as exc:
                await session.rollback()
                log.info("календарь пользователя %s недоступен: %s", user_id, exc)
                if isinstance(exc, GoogleApiError) and exc.status >= 500:
                    # Сбой на стороне Google, а не у пользователя: о затяжном отказе
                    # узнают разработчики.
                    deps.service_failed("google")
            except Exception:
                await session.rollback()
                log.exception("ошибка при просмотре календаря пользователя %s", user_id)
    return created


async def _ids(session: AsyncSession, stmt: Select[tuple[int]]) -> list[int]:
    """Номера людей для прохода задания.

    Проход идёт по номерам, а сам человек читается заново на каждом шаге: откат после чужой
    ошибки делает устаревшими все объекты сессии, и обращение к такому объекту — даже к его
    номеру в сообщении журнала — обрывает задание для всех, кто стоит в списке дальше.
    """
    return list((await session.scalars(stmt)).all())


GOOGLE_LOST = (
    "🔌 {reason}\n\n"
    "Пока Google не подключён, я не вижу календарь и почту: напоминаний о встречах и сообщений "
    "о письмах не будет."
)


async def _google_lost(
    deps: Deps, session: AsyncSession, user_id: int, error: GoogleAccessLost
) -> None:
    """Доступ к Google отозван или истёк: запоминает это и один раз говорит человеку.

    Токены к этому моменту уже удалены из сессии. Если удаление откатить, бот при каждой
    проверке снова ходил бы к Google за тем же отказом, а человек так и не узнал бы, почему
    замолчали напоминания.
    """
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        log.exception("не удалось записать отключение Google у пользователя %s", user_id)
        return
    log.info("пользователь %s: %s", user_id, error)
    user = await session.get(User, user_id)
    with contextlib.suppress(TelegramAPIError):
        await deps.bot.send_message(
            user_id,
            GOOGLE_LOST.format(reason=fmt.esc(str(error))),
            disable_notification=user is not None and in_quiet_hours(user),
        )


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


# --- утро и вечер ---


async def send_morning(deps: Deps) -> int:
    """Утреннее сообщение. Если оно выключено, уходят только напоминания о датах и сроках дел."""
    sent = 0
    async with deps.db.session() as session:
        for user in (await session.scalars(select(User))).all():
            if not _is_due(now_for(user), user.digest_time, user.digest_last_sent):
                continue
            # Отметка ставится до отправки: лучше пропустить сообщение, чем прислать его дважды.
            user.digest_last_sent = now_for(user).date()
            await session.commit()
            try:
                if user.digest_enabled:
                    text: str | None = await views.morning(deps, session, user)
                else:
                    text = await views.morning_reminders(session, user)
                if text:
                    await send_html(deps.bot, user.id, text)
                    await history.note_bot_message(session, user.id, text)
                    sent += 1
            except TelegramForbiddenError:
                user.digest_enabled = False
            except Exception:
                log.exception("не удалось отправить утреннее сообщение пользователю %s", user.id)
            await session.commit()
    return sent


async def send_evening(deps: Deps) -> int:
    """Вечером: итоги дня и следом планы на завтра."""
    sent = 0
    async with deps.db.session() as session:
        stmt = select(User).where(User.evening_enabled.is_(True))
        for user in (await session.scalars(stmt)).all():
            if not _is_due(now_for(user), user.evening_time, user.evening_last_sent):
                continue
            user.evening_last_sent = now_for(user).date()
            await session.commit()
            try:
                await send_evening_messages(deps, session, user)
                sent += 1
            except TelegramForbiddenError:
                user.evening_enabled = False
            except Exception:
                log.exception("не удалось отправить вечерние итоги пользователю %s", user.id)
            await session.commit()
    return sent


# --- привычки ---


async def remind_habits(deps: Deps) -> int:
    """Напоминает о привычках, у которых задано время и которые сегодня ещё не отмечены."""
    sent = 0
    async with deps.db.session() as session:
        stmt = select(Habit).where(Habit.reminder_time.is_not(None))
        for habit in (await session.scalars(stmt)).all():
            user = await session.get(User, habit.user_id)
            if user is None or not _is_due(
                now_for(user), habit.reminder_time or "", habit.last_reminded
            ):
                continue
            if not features.is_on(user, "habits"):
                continue
            today = now_for(user).date()
            habit.last_reminded = today
            await session.commit()
            states = await habits.states(session, user.id, today)
            state = next((s for s in states if s.habit.id == habit.id), None)
            if state is None or state.done_today:
                continue
            streak = f" Серия: 🔥 {state.streak}." if state.streak else ""
            try:
                await send_html(
                    deps.bot,
                    user.id,
                    f"🔥 <b>{fmt.esc(habit.title)}</b>\nПора!{streak}",
                    habit_reminder_keyboard(habit.id),
                )
                await history.note_bot_message(
                    session, user.id, f"Напоминание о привычке «{habit.title}»."
                )
                await session.commit()
                sent += 1
            except TelegramForbiddenError:
                habit.reminder_time = None
                await session.commit()
            except TelegramAPIError as exc:
                log.warning("не удалось напомнить о привычке %s: %s", habit.id, exc)
    return sent


# --- жду ответа ---


async def remind_waitings(deps: Deps) -> int:
    """Напоминает о том, чего человек ждёт: накануне срока, в срок и один раз после него.

    В тихие часы молчит: напоминание уйдёт, как только они закончатся.
    """
    sent = 0
    async with deps.db.session() as session:
        stmt = select(Waiting).where(Waiting.status == waiting.OPEN).order_by(Waiting.id)
        for item in (await session.scalars(stmt)).all():
            user = await session.get(User, item.user_id)
            if user is None or not features.is_on(user, "waiting"):
                continue
            stage = waiting.pending(item, user, now_for(user))
            if stage is None or in_quiet_hours(user):
                continue
            try:
                await waiting_view.remind(deps, session, user, item, stage)
                sent += 1
            except TelegramForbiddenError:
                # Человек остановил бота: напоминать некому.
                waiting.close(item, waiting.DROPPED)
            except TelegramAPIError as exc:
                log.warning("не удалось напомнить об ожидании %s: %s", item.id, exc)
            await session.commit()
    return sent


# --- правила «когда X — сделай Y» ---


async def run_rules(deps: Deps) -> int:
    """Проверяет правила о делах, событиях и днях. Возвращает число сработавших и снятых."""
    changed = 0
    async with deps.db.session() as session:
        triggers = (rules.TODO, rules.EVENT, rules.DATE)
        ids = [rule.id for rule in await rules.list_active(session, triggers=triggers)]
        for rule_id in ids:
            rule = await session.get(Rule, rule_id)
            if rule is None or rule.status != rules.ACTIVE:
                continue
            user = await session.get(User, rule.user_id)
            if user is None or not features.is_on(user, "rules"):
                continue
            try:
                changed += await rules_view.check(deps, session, user, rule)
                await session.commit()
            except TelegramForbiddenError:
                # Человек остановил бота: сообщать о правиле некому.
                await session.rollback()
                await _drop_rule(session, rule_id)
            except (AssistantError, TelegramAPIError) as exc:
                # Действия откатываются вместе с отчётом: правило сработает при следующей проверке.
                await session.rollback()
                log.info("правило %s пока не проверить: %s", rule_id, exc)
            except Exception:
                await session.rollback()
                log.exception("ошибка при проверке правила %s", rule_id)
    return changed


async def _drop_rule(session: AsyncSession, rule_id: int) -> None:
    rule = await session.get(Rule, rule_id)
    if rule is not None:
        rules.cancel(rule)
        await session.commit()


async def check_slow_rules(deps: Deps) -> int:
    """Сверяет правила о письмах с новой почтой, а правила о событиях — с календарём.

    Письмо может прийти и ночью: действие выполняется сразу, сообщение приходит без звука.
    Возвращает число срабатываний правил о письмах.
    """
    if not deps.google.configured:
        return 0
    fired = 0
    async with deps.db.session() as session:
        by_user: dict[int, list[int]] = {}
        for rule in await rules.list_active(session, triggers=(rules.MAIL, rules.EVENT)):
            by_user.setdefault(rule.user_id, []).append(rule.id)
        for user_id, rule_ids in by_user.items():
            user = await session.get(User, user_id)
            if user is None or not features.is_on(user, "rules"):
                continue
            try:
                fired += await _check_user_rules(deps, session, user, rule_ids)
                await session.commit()
            except TelegramForbiddenError:
                await session.rollback()
            except (AssistantError, TelegramAPIError) as exc:
                await session.rollback()
                log.info("правила пользователя %s пока не проверить: %s", user_id, exc)
            except Exception:
                await session.rollback()
                log.exception("ошибка при проверке правил пользователя %s", user_id)
    return fired


async def _check_user_rules(
    deps: Deps, session: AsyncSession, user: User, rule_ids: list[int]
) -> int:
    loaded = [await session.get(Rule, rule_id) for rule_id in rule_ids]
    mine = [rule for rule in loaded if rule is not None and rule.status == rules.ACTIVE]
    now = utcnow()
    for rule in mine:
        if rule.trigger != rules.EVENT:
            continue
        # Событие могли перенести или удалить: правило идёт за ним или отменяется.
        with contextlib.suppress(AssistantError):
            await rules_view.sync_event(deps, session, user, rule, now)
    mail_rules = [rule for rule in mine if rule.trigger == rules.MAIL]
    if not mail_rules or not features.is_on(user, "mail"):
        return 0
    return await rules_view.check_mail(deps, session, user, mail_rules)


# --- важные письма ---


async def check_important_mail(deps: Deps) -> int:
    """Сообщает о новых письмах, которые Gmail пометил важными. Возвращает число уведомлений.

    В тихие часы проверка не делается: письма, пришедшие ночью, попадут в первое уведомление
    после их окончания.
    """
    if not deps.google.configured:
        return 0
    sent = 0
    async with deps.db.session() as session:
        stmt = (
            select(User.id)
            .join(GoogleAccount, GoogleAccount.user_id == User.id)
            .where(User.mail_alerts_enabled.is_(True))
            .order_by(User.id)
        )
        for user_id in await _ids(session, stmt):
            user = await session.get(User, user_id)
            if user is None or in_quiet_hours(user) or not features.is_on(user, "mail"):
                continue
            try:
                sent += await _alert_user_about_mail(deps, session, user)
                await session.commit()
            except GoogleAccessLost as exc:
                await _google_lost(deps, session, user_id, exc)
            except AssistantError as exc:
                await session.rollback()
                log.info("почта пользователя %s недоступна: %s", user_id, exc)
            except TelegramForbiddenError:
                user.mail_alerts_enabled = False
                await session.commit()
            except Exception:
                await session.rollback()
                log.exception("ошибка при проверке почты пользователя %s", user_id)
    return sent


async def _alert_user_about_mail(deps: Deps, session: AsyncSession, user: User) -> int:
    now = utcnow()
    if user.mail_alert_cursor is None:
        # Первая проверка: о письмах, пришедших до включения уведомлений, не сообщаем.
        user.mail_alert_cursor = now
        return 0
    gmail = await deps.google.gmail(session, user)
    emails = await gmail.unread(limit=10, query="is:important")
    fresh = [e for e in emails if e.date > user.mail_alert_cursor]
    if not fresh:
        return 0
    user.mail_alert_cursor = max(e.date for e in fresh)
    # Письма от важных отправителей приходят отдельным сообщением — здесь их не повторяем.
    forwarded = {c.email for c in await contacts.list_contacts(session, user.id)}
    fresh = [e for e in fresh if e.sender_email.lower() not in forwarded]
    if not fresh:
        return 0
    local_now = now_for(user)
    blocks = ["📬 <b>Важное письмо</b>" if len(fresh) == 1 else "📬 <b>Важные письма</b>"]
    for email in fresh[:MAIL_ALERT_LIMIT]:
        block = (
            f"<b>{fmt.esc(email.sender)}</b>\n{fmt.esc(email.subject)}\n"
            f"<i>{fmt_datetime_relative(email.date, local_now)}</i>"
        )
        if email.snippet:
            block += f" · {fmt.esc(email.snippet)}"
        blocks.append(block)
    if len(fresh) > MAIL_ALERT_LIMIT:
        blocks.append(f"…и ещё {len(fresh) - MAIL_ALERT_LIMIT} — /mail")
    text = "\n\n".join(blocks)
    await send_html(deps.bot, user.id, text)
    await history.note_bot_message(session, user.id, text)
    return 1


# --- письма от важных отправителей ---


async def forward_contact_mail(deps: Deps) -> int:
    """Пересылает в Telegram новые непрочитанные письма от важных отправителей.

    Тихие часы здесь не действуют: человек сам назвал тех, чьи письма нельзя пропустить.
    Возвращает число отправленных сообщений.
    """
    if not deps.google.configured:
        return 0
    sent = 0
    async with deps.db.session() as session:
        stmt = (
            select(User.id)
            .join(GoogleAccount, GoogleAccount.user_id == User.id)
            .where(User.id.in_(select(MailContact.user_id)))
            .order_by(User.id)
        )
        for user_id in await _ids(session, stmt):
            user = await session.get(User, user_id)
            if user is None or not features.is_on(user, "contacts"):
                continue
            try:
                sent += await _forward_letters(deps, session, user)
                await session.commit()
            except GoogleAccessLost as exc:
                await _google_lost(deps, session, user_id, exc)
            except AssistantError as exc:
                await session.rollback()
                log.info("почта пользователя %s недоступна: %s", user_id, exc)
            except TelegramForbiddenError:
                await session.rollback()
            except Exception:
                await session.rollback()
                log.exception("ошибка при пересылке писем пользователю %s", user_id)
    return sent


async def _forward_letters(deps: Deps, session: AsyncSession, user: User) -> int:
    by_email = {c.email: c for c in await contacts.list_contacts(session, user.id)}
    gmail = await deps.google.gmail(session, user)
    emails = await gmail.unread(limit=MAX_EMAILS, query=contacts.gmail_query(list(by_email)))
    letters = []
    for email in emails:
        # Поиск Gmail нестрогий, поэтому адрес сверяется точно.
        contact = by_email.get(email.sender_email.lower())
        if contact is not None and email.date > contact.seen_until:
            letters.append((contact, email))
    if not letters:
        return 0
    letters.sort(key=lambda pair: pair[1].date)
    text = fmt.format_contact_mail(letters, now_for(user))
    await send_html(deps.bot, user.id, text)
    # Отметка ставится после отправки: если сообщение не ушло, письмо придёт в следующий раз.
    for contact, email in letters:
        contact.seen_until = max(contact.seen_until, email.date)
    await history.note_bot_message(session, user.id, text)
    return 1


# --- сводки из интернета ---


async def send_web_subscriptions(deps: Deps) -> int:
    """Присылает сводки из интернета по подпискам, время которых наступило."""
    if deps.web is None or not deps.settings.web_search_enabled:
        return 0
    sent = 0
    async with deps.db.session() as session:
        for item in (await session.scalars(select(WebSubscription))).all():
            user = await session.get(User, item.user_id)
            if user is None:
                continue
            now = now_for(user)
            if not web.is_day_for(item, now.date()) or not _is_due(now, item.time, item.last_sent):
                continue
            if not features.is_on(user, "web"):
                continue
            # Отметка до поиска: при сбое сводка пропускается, а не оплачивается повторно.
            item.last_sent = now.date()
            await session.commit()
            try:
                answer = await deps.web.ask(item.query, now=now, previous=item.last_answer)
                # Поиск уже оплачен — он учитывается, даже если сообщение потом не дойдёт.
                await web.log_search(session, user.id, item.query, "subscription", answer.cost)
                item.last_answer = answer.text
                await session.commit()
                text = fmt.format_web_answer(item.query, answer)
                await send_html(deps.bot, user.id, text)
                await history.note_bot_message(session, user.id, text)
                sent += 1
            except TelegramForbiddenError:
                await session.delete(item)
            except AssistantError as exc:
                log.warning("сводка %s не получена: %s", item.id, exc)
                with contextlib.suppress(TelegramAPIError):
                    await send_html(
                        deps.bot,
                        user.id,
                        f"🔎 Не получилось собрать сводку «{fmt.esc(item.query)}»: {fmt.esc(exc)}",
                    )
            except Exception:
                log.exception("ошибка при отправке сводки %s", item.id)
            await session.commit()
    return sent


# --- новости из каналов ---


async def send_news_digests(deps: Deps) -> int:
    """Запускает ежедневные сводки новостей, время которых наступило.

    Сама сводка готовится в фоне около минуты; здесь только отметка и запуск. Возвращает
    число запущенных сводок.
    """
    if deps.channels is None or deps.digest is None or not deps.settings.news_enabled:
        return 0
    started = 0
    async with deps.db.session() as session:
        users_with_news = await session.scalars(select(User).where(User.news_time.is_not(None)))
        for user in users_with_news.all():
            now = now_for(user)
            if not _is_due(now, user.news_time or "", user.news_last_sent):
                continue
            if not features.is_on(user, "news"):
                continue
            # Отметка до запуска: неудавшаяся сводка в этот день не повторяется и не
            # оплачивается второй раз.
            user.news_last_sent = now.date()
            await session.commit()
            deps.spawn(run_digest(deps, user.id, "schedule"))
            started += 1
    return started


# --- итоги недели ---


async def send_weekly_summaries(deps: Deps) -> int:
    """Воскресным вечером присылает итоги недели тем, кто их включил.

    Остальным один раз предлагает их включить — и только когда есть что показать. Если бот
    в это время был выключен, итоги приходят в течение суток. Возвращает число сообщений.
    """
    sent = 0
    async with deps.db.session() as session:
        for user_id in await _ids(session, select(User.id).order_by(User.id)):
            user = await session.get(User, user_id)
            if user is None:
                continue
            now = now_for(user)
            if not weekly.is_due(user, now):
                continue
            sunday = weekly.anchor(now).date()
            if not user.weekly_enabled and user.weekly_offered:
                user.weekly_last_sent = sunday
                await session.commit()
                continue
            try:
                text = await weekly.summary(deps, session, user, sunday)
                if text is not None:
                    if user.weekly_enabled:
                        await send_html(deps.bot, user.id, text)
                        await history.note_bot_message(session, user.id, text)
                    else:
                        await send_html(deps.bot, user.id, weekly.OFFER, weekly_offer_keyboard())
                        user.weekly_offered = True
                    sent += 1
            except TelegramForbiddenError:
                log.info("пользователь %s заблокировал бота, итоги недели не отправлены", user_id)
            except TelegramAPIError as exc:
                # Временный сбой: попробуем на следующей минуте, пока не вышли сутки.
                log.warning("не удалось отправить итоги недели пользователю %s: %s", user_id, exc)
                await session.rollback()
                continue
            except Exception:
                log.exception("ошибка при подготовке итогов недели пользователя %s", user_id)
            user.weekly_last_sent = sunday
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
        await places.purge_old(session, now - places.CARD_TTL)
        await web.purge_old_log(session, now - dt.timedelta(days=90))
        keep_from = now - dt.timedelta(days=90)
        await activity.purge_old(session, keep_from.date(), keep_from)
        await friends.purge_old(session, now)
        await session.execute(delete(OAuthState).where(OAuthState.created_at < now - STATE_TTL))
        await session.commit()
