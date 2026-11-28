"""Оповещения от разработчиков: одно сообщение всем пользователям бота.

Например, «сегодня с 22:00 ведутся технические работы». Перед отправкой разработчик видит
сообщение ровно таким, каким его получат люди, и число получателей; рассылка начинается
только после нажатия кнопки.
"""

from __future__ import annotations

import asyncio
import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, ForceReply, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import plural
from app.bot.keyboards import BroadcastCb, broadcast_keyboard
from app.bot.sending import drop_keyboard, edit_or_ignore, send_html
from app.db.models import User
from app.deps import Deps
from app.services import actions, history, users

log = logging.getLogger(__name__)
router = Router(name="broadcast")

ACTION_KIND = "broadcast"
ADMINS_ONLY = "Эта команда доступна только разработчикам бота."
# По этому началу бот узнаёт ответ на своё приглашение написать текст оповещения.
BROADCAST_PROMPT = "📣 Напиши текст оповещения"
ASK_FOR_TEXT = (
    f"{BROADCAST_PROMPT} ответом на это сообщение.\n\n"
    "Сначала покажу, как оно будет выглядеть и скольким людям придёт, — отправлю только "
    "после подтверждения."
)
HEADER = "📣 <b>Сообщение от разработчиков</b>"
# С заголовком сообщение должно уложиться в одно сообщение Telegram (4096 знаков).
MAX_TEXT = 3500
# Пауза между сообщениями: Telegram разрешает боту около 30 сообщений в секунду.
SEND_INTERVAL = 0.05
# Сколько ждать по требованию Telegram, прежде чем считать сообщение недоставленным.
MAX_RETRY_WAIT = 60

_COMMAND_RE = re.compile(r"^/\w+(?:@\w+)?\s*")
# Оповещения, которые уже начали рассылаться: защита от двойного нажатия кнопки.
_claimed: set[str] = set()


def render(text: str) -> str:
    """Сообщение в том виде, в каком его получат пользователи."""
    return f"{HEADER}\n\n{text}"


def _people(count: int) -> str:
    return f"{count} {plural(count, 'человек', 'человека', 'человек')}"


async def _preview(
    message: Message, text: str, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Показывает оповещение так, как его увидят люди, и спрашивает, отправлять ли."""
    assert message.bot is not None
    if not text:
        await message.answer(ASK_FOR_TEXT, reply_markup=ForceReply(selective=True))
        return
    if len(text) > MAX_TEXT:
        await message.answer(
            f"Текст слишком длинный: {len(text)} знаков при пределе {MAX_TEXT}. Сократи его."
        )
        return
    body = render(text)
    await send_html(message.bot, message.chat.id, body)
    recipients = await users.ids_except(session, user.id)
    if not recipients:
        await message.answer(
            "👆 Так выглядит оповещение. Отправлять его пока некому: кроме тебя, ботом никто "
            "не пользовался."
        )
        return
    action = await actions.create(session, user.id, ACTION_KIND, {"text": body})
    await message.answer(
        "👆 Так оповещение увидят пользователи.\n\n"
        f"Получателей: <b>{len(recipients)}</b> — все, кто пользовался ботом, кроме тебя.\n"
        "Отправить?",
        reply_markup=broadcast_keyboard(action.id, len(recipients)),
    )


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message, command: CommandObject, deps: Deps, session: AsyncSession, user: User
) -> None:
    if not deps.is_admin(user.id):
        await message.answer(ADMINS_ONLY)
        return
    # Текст берётся вместе с оформлением (жирный, ссылки), без самой команды.
    text = _COMMAND_RE.sub("", message.html_text, count=1) if command.args else ""
    await _preview(message, text.strip(), deps, session, user)


@router.message(F.text, F.reply_to_message.text.startswith(BROADCAST_PROMPT))
async def on_text_reply(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Ответ на приглашение написать текст оповещения."""
    if not deps.is_admin(user.id):
        await message.answer(ADMINS_ONLY)
        return
    await _preview(message, message.html_text.strip(), deps, session, user)


@router.callback_query(BroadcastCb.filter())
async def on_decision(
    query: CallbackQuery,
    callback_data: BroadcastCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    action_id = callback_data.action_id
    # Проверка и отметка идут подряд, без ожиданий: второе нажатие той же кнопки, пришедшее
    # одновременно, сюда уже не пройдёт, и оповещение не уйдёт людям дважды.
    if action_id in _claimed:
        await query.answer()
        return
    _claimed.add(action_id)
    try:
        action = await actions.pop(session, action_id, user.id, ACTION_KIND)
        await session.commit()
    finally:
        _claimed.discard(action_id)
    if action is None or not deps.is_admin(user.id):
        await drop_keyboard(query)
        await query.answer("Запрос устарел. Отправь /broadcast ещё раз.", show_alert=True)
        return
    await query.answer()
    if not callback_data.send:
        await edit_or_ignore(query, "Отменено. Оповещение никому не отправлено.")
        return
    recipients = await users.ids_except(session, user.id)
    await edit_or_ignore(query, f"📣 Отправляю оповещение: {_people(len(recipients))}…")
    # Рассылка идёт в фоне: на сотнях получателей она занимает время, а бот остаётся доступен.
    deps.spawn(deliver(deps, user.id, recipients, action.payload["text"]))


async def _send(deps: Deps, user_id: int, text: str) -> None:
    try:
        await send_html(deps.bot, user_id, text)
    except TelegramRetryAfter as exc:
        # Telegram просит подождать — ждём и пробуем ещё раз, но не бесконечно.
        if exc.retry_after > MAX_RETRY_WAIT:
            raise
        await asyncio.sleep(exc.retry_after)
        await send_html(deps.bot, user_id, text)


async def deliver(deps: Deps, sender_id: int, recipients: list[int], text: str) -> int:
    """Рассылает оповещение и сообщает отправителю итог. Возвращает число доставленных."""
    delivered = blocked = failed = 0
    async with deps.db.session() as session:
        for user_id in recipients:
            try:
                await _send(deps, user_id, text)
            except TelegramForbiddenError:
                blocked += 1  # человек заблокировал бота или удалил аккаунт
                continue
            except TelegramAPIError as exc:
                log.warning("оповещение не доставлено пользователю %s: %s", user_id, exc)
                failed += 1
                continue
            delivered += 1
            # Оповещение — часть разговора: на вопрос «а когда закончатся работы?» ассистент
            # должен знать, о чём речь.
            await history.note_bot_message(session, user_id, text)
            await session.commit()
            await asyncio.sleep(SEND_INTERVAL)
    log.info(
        "оповещение от %s: доставлено %s из %s (заблокировали бота: %s, ошибок: %s)",
        sender_id, delivered, len(recipients), blocked, failed,
    )  # fmt: skip
    lines = [f"✅ Оповещение отправлено: {delivered} из {len(recipients)}."]
    if blocked:
        lines.append(f"Не получили {_people(blocked)}: заблокировали бота или удалили аккаунт.")
    if failed:
        lines.append(f"Ещё {failed} не доставлено из-за ошибки Telegram — подробности в журнале.")
    try:
        await send_html(deps.bot, sender_id, "\n".join(lines))
    except TelegramAPIError as exc:
        log.warning("не удалось сообщить отправителю итог оповещения: %s", exc)
    return delivered
