"""Поиск в интернете: один путь и для кнопки под ответом, и для поиска, запущенного ассистентом."""

from __future__ import annotations

from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc, format_web_answer
from app.bot.sending import send_html
from app.db.models import User
from app.deps import Deps
from app.errors import AssistantError
from app.services import history, web
from app.services.users import now_for


async def ask_web(
    deps: Deps, session: AsyncSession, user: User, question: str, source: str
) -> tuple[str, str]:
    """Ищет в интернете и возвращает сообщение для человека и запись для истории разговора.

    Суточный предел проверяется здесь, прямо перед платным запросом: он общий для поисков по
    кнопке и тех, что ассистент запустил сам.
    """
    settings = deps.settings
    if deps.web is None or not settings.web_search_enabled:
        raise AssistantError("поиск в интернете на этом боте выключен")
    if await web.searches_last_day(session, user.id) >= settings.web_search_daily_limit:
        raise AssistantError(
            f"на сегодня поиски закончились — не больше {settings.web_search_daily_limit} в сутки"
        )
    answer = await deps.web.ask(question, now=now_for(user))
    await web.log_search(session, user.id, question, source, answer.cost)
    return (
        format_web_answer(question, answer),
        f"Пользователь попросил посмотреть в интернете «{question}». Найдено: {answer.text}",
    )


async def answer_from_web(
    message: Message, deps: Deps, session: AsyncSession, user: User, question: str
) -> None:
    """Выполняет поиск, который ассистент запустил сам, и присылает найденное.

    Ассистент к этому моменту уже ответил, что ищет; найденное приходит следом и попадает в
    историю, чтобы в следующих репликах он на него опирался.
    """
    assert message.bot is not None
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            text, note = await ask_web(deps, session, user, question, web.SOURCE_AUTO)
    except AssistantError as exc:
        text = f"⚠️ Не получилось посмотреть в интернете: {esc(exc)}"
        note = f"Поиск в интернете по запросу «{question}» не удался: {exc}"
    await send_html(message.bot, message.chat.id, text)
    await history.append(session, user.id, [{"role": "assistant", "content": f"({note})"}])
