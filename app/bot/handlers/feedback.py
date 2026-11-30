"""Идеи для разработчиков: отправка пользователем, доставка разработчикам и их ответы."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import ForceReply, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc, plural
from app.bot.keyboards import BTN_IDEA, BTN_IDEA_OLD
from app.db.models import Feedback, User
from app.deps import Deps
from app.services import activity, feedback, web
from app.services.feedback import DAILY_LIMIT, FeedbackLimit
from app.services.news import SOURCE_REQUEST, SOURCE_SCHEDULE
from app.services.users import tz_of
from app.timeutils import utcnow

log = logging.getLogger(__name__)
router = Router(name="feedback")

# По этому началу бот узнаёт ответ на своё приглашение написать идею.
IDEA_PROMPT = "💡 Напиши свою идею"
ASK_FOR_IDEA = (
    f"{IDEA_PROMPT} или замечание ответом на это сообщение — передам разработчикам.\n\n"
    "<i>Можно и просто сказать в разговоре: «передай разработчикам, что…»</i>"
)
THANKS = "Спасибо! Передал разработчикам. Если они ответят, я пришлю ответ сюда."
NEWS_SOURCES = (SOURCE_REQUEST, SOURCE_SCHEDULE)
LIMIT_REACHED = f"За сутки уже отправлено {DAILY_LIMIT} обращений — это предел. Напиши завтра 🙏"


async def notify_admins(deps: Deps, session: AsyncSession, item: Feedback, author: User) -> int:
    """Пересылает обращение разработчикам. Возвращает число тех, кому оно дошло."""
    username = f" @{author.username}" if author.username else ""
    text = (
        f"💡 <b>Идея от пользователя</b>\n"
        f"{esc(author.first_name or 'Без имени')}{esc(username)} · id <code>{author.id}</code>\n\n"
        f"{esc(item.text)}\n\n"
        "<i>Чтобы ответить автору, ответь на это сообщение.</i>"
    )
    delivered = 0
    for admin_id in deps.settings.admin_user_ids:
        try:
            sent = await deps.bot.send_message(admin_id, text)
        except TelegramAPIError as exc:
            # Разработчик должен хотя бы раз написать боту, иначе Telegram не даст ему писать.
            log.warning("не удалось доставить обращение разработчику %s: %s", admin_id, exc)
            continue
        feedback.mark_delivered(item, admin_id, sent.message_id)
        delivered += 1
    if not deps.settings.admin_user_ids:
        log.warning("ADMIN_USER_IDS не задан: обращение %s сохранено, но не переслано", item.id)
    await session.flush()
    return delivered


async def forward_feedback(
    deps: Deps, session: AsyncSession, user: User, feedback_ids: list[int]
) -> None:
    """Пересылает обращения, сохранённые ассистентом в ходе разговора."""
    for feedback_id in feedback_ids:
        item = await session.get(Feedback, feedback_id)
        if item is not None:
            await notify_admins(deps, session, item, user)


async def _accept(
    message: Message, text: str, deps: Deps, session: AsyncSession, user: User
) -> None:
    try:
        item = await feedback.add(session, user.id, text)
    except FeedbackLimit:
        await message.answer(LIMIT_REACHED)
        return
    await notify_admins(deps, session, item, user)
    await message.answer(THANKS)


# --- пользователь ---


@router.message(Command("idea"))
async def cmd_idea(
    message: Message, command: CommandObject, deps: Deps, session: AsyncSession, user: User
) -> None:
    if command.args and command.args.strip():
        await _accept(message, command.args, deps, session, user)
    else:
        await message.answer(ASK_FOR_IDEA, reply_markup=ForceReply(selective=True))


@router.message(F.text.in_({BTN_IDEA, BTN_IDEA_OLD}))
async def btn_idea(message: Message) -> None:
    await message.answer(ASK_FOR_IDEA, reply_markup=ForceReply(selective=True))


@router.message(F.text, F.reply_to_message.text.startswith(IDEA_PROMPT))
async def on_idea_reply(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Ответ на приглашение написать идею."""
    await _accept(message, message.text or "", deps, session, user)


# --- разработчики ---


def _is_admin(message: Message, deps: Deps) -> bool:
    return deps.is_admin(message.from_user.id if message.from_user else None)


async def is_reply_to_feedback(
    message: Message, deps: Deps, session: AsyncSession
) -> bool | dict[str, Any]:
    """Фильтр: разработчик отвечает на сообщение, которым бот доставил ему обращение."""
    if not _is_admin(message, deps) or message.reply_to_message is None or not message.text:
        return False
    assert message.from_user is not None
    item = await feedback.find_by_delivery(
        session, message.from_user.id, message.reply_to_message.message_id
    )
    return {"item": item} if item is not None else False


@router.message(is_reply_to_feedback)
async def on_admin_reply(
    message: Message, deps: Deps, session: AsyncSession, item: Feedback
) -> None:
    """Пересылает ответ разработчика автору обращения."""
    quote = item.text if len(item.text) <= 200 else item.text[:200] + "…"
    try:
        await deps.bot.send_message(
            item.user_id,
            f"💬 <b>Ответ разработчиков</b> на твоё сообщение «{esc(quote)}»:\n\n"
            f"{esc(message.text or '')}",
        )
    except TelegramAPIError as exc:
        await message.reply(f"Не удалось доставить ответ: {esc(exc)}")
        return
    item.answered_at = message.date
    await message.reply("✅ Ответ отправлен автору.")


@router.message(Command("ideas"))
async def cmd_ideas(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Последние обращения — только для разработчиков."""
    if not _is_admin(message, deps):
        await message.answer("Эта команда доступна только разработчикам бота.")
        return
    items = await feedback.recent(session, 10)
    if not items:
        await message.answer("Обращений пока нет.")
        return
    tz = tz_of(user)
    lines = ["💡 <b>Последние обращения</b>", ""]
    for item in items:
        author = await session.get(User, item.user_id)
        name = esc(author.first_name or "Без имени") if author else "?"
        when = item.created_at.astimezone(tz).strftime("%d.%m %H:%M")
        mark = "✅" if item.answered_at else "•"
        lines.append(f"{mark} <i>{when}, {name}</i> — {esc(item.text[:300])}")
    lines += ["", "<i>✅ — на обращение уже ответили.</i>"]
    await message.answer("\n".join(lines))


@router.message(Command("costs"))
async def cmd_costs(message: Message, deps: Deps, session: AsyncSession) -> None:
    """Расходы на модели: ответы ассистента, поиск и сводки новостей — только разработчикам."""
    if not _is_admin(message, deps):
        await message.answer("Эта команда доступна только разработчикам бота.")
        return
    now = utcnow()
    paid = ["<b>Поиск и новости</b>"]
    answers = ["<b>Ответы ассистента</b>"]
    total = 0.0
    for title, period in (("За сутки", 1), ("За 30 дней", 30)):
        since = now - dt.timedelta(days=period)
        count, cost = await web.spending(session, since)
        news_count, news_cost = await web.spending(session, since, NEWS_SOURCES)
        paid.append(
            f"{title}: {count} на {cost:.2f} ₽ — поиск в интернете {count - news_count} на "
            f"{cost - news_cost:.2f} ₽, сводки новостей {news_count} на {news_cost:.2f} ₽"
        )
        calls, spent = await activity.model_spending(session, since)
        word = plural(calls, "обращение", "обращения", "обращений")
        answers.append(f"{title}: {calls} {word} к модели на {spent:.2f} ₽")
        total = cost + spent  # после цикла здесь остаётся сумма за 30 дней
    settings = deps.settings
    lines = [
        "💸 <b>Расходы на модели</b>",
        "",
        *answers,
        "",
        *paid,
        "",
        f"<b>Всего за 30 дней: {total:.2f} ₽</b>",
        "",
        f"<i>Ответы — модель {esc(settings.llm_model)}, поиск — {esc(settings.web_search_model)}, "
        f"новости — {esc(settings.news_model)}. Считается по данным провайдера с момента "
        "обновления бота.</i>",
    ]
    await message.answer("\n".join(lines))
