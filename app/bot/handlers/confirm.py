"""Подтверждение действий кнопками: отмена события, план дня, поиск, заморозка функций."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Awaitable, Callable

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot import freeze
from app.bot import friends as friends_view
from app.bot.formatting import esc, format_web_answer
from app.bot.keyboards import ConfirmCb
from app.bot.sending import drop_keyboard, edit_or_ignore, menu_state, refresh_menu
from app.db.models import PendingAction, User
from app.deps import Deps
from app.errors import AssistantError
from app.services import actions, freezing, friends, history, web
from app.services.users import now_for

router = Router(name="confirm")

MAX_REPLY_WORDS = 4
_WORD_RE = re.compile(r"[a-zа-я]+")
_YES_FIRST = {"да", "ага", "угу", "ок", "окей", "хорошо", "давай", "конечно", "подтверждаю"}
_YES_WORDS = _YES_FIRST | {
    "пожалуйста", "отменяй", "отмени", "удаляй", "удали", "применяй", "примени", "применить",
    "ставь", "поставь", "согласен", "согласна", "верно",
}  # fmt: skip
# На предложение поискать в интернете отвечают и просто «посмотри». А слова отмены согласием
# на поиск не считаются: «да, отмени» — не просьба искать.
_SEARCH_WORDS = {"посмотри", "поищи", "ищи", "найди", "смотри", "глянь", "погугли"}
_CANCEL_WORDS = {"отменяй", "отмени", "удаляй", "удали"}
_NO_FIRST = {"нет", "не", "неа", "отмена", "стоп", "оставь"}
_NO_WORDS = _NO_FIRST | {"надо", "нужно", "стоит", "спасибо", "пока", "как", "есть", "ничего"}


@router.callback_query(ConfirmCb.filter())
async def on_confirm(
    query: CallbackQuery,
    callback_data: ConfirmCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    action = await actions.pop(session, callback_data.action_id, user.id)
    if action is None or action.kind not in _HANDLERS:
        await drop_keyboard(query)
        await query.answer("Запрос устарел. Попроси меня ещё раз.", show_alert=True)
        return
    # На нажатие отвечаем сразу: поиск в интернете идёт секунды, а Telegram ждёт недолго.
    await query.answer()
    if action.kind == "web_search" and callback_data.ok:
        await edit_or_ignore(query, "🔎 Ищу в интернете…")
    try:
        message, outcome = await _HANDLERS[action.kind](
            action, callback_data.ok, deps, session, user
        )
    except AssistantError as exc:
        await edit_or_ignore(query, f"⚠️ Не получилось: {esc(exc)}")
        return
    await edit_or_ignore(query, message)
    # Итог попадает в историю, чтобы модель в следующих репликах знала, чем всё закончилось.
    await history.append(session, user.id, [{"role": "assistant", "content": f"({outcome})"}])


def parse_yes_no(text: str, *, searching: bool = False) -> bool | None:
    """Распознаёт короткий однозначный ответ: True — «да», False — «нет», None — что-то иное.

    Длинные и смешанные фразы («да, и ещё добавь молоко») сюда не попадают: их разбирает
    модель, а подтверждение остаётся за кнопкой. `searching` — вопрос был о поиске в интернете.
    """
    words = _WORD_RE.findall(text.lower().replace("ё", "е"))
    if not words or len(words) > MAX_REPLY_WORDS:
        return None
    yes_first, yes_words = _YES_FIRST, _YES_WORDS
    if searching:
        yes_first = _YES_FIRST | _SEARCH_WORDS
        yes_words = (_YES_WORDS | _SEARCH_WORDS) - _CANCEL_WORDS
    if words[0] in yes_first and all(word in yes_words for word in words):
        return True
    if words[0] in _NO_FIRST and all(word in _NO_WORDS for word in words):
        return False
    return None


async def confirm_by_words(
    message: Message, text: str, deps: Deps, session: AsyncSession, user: User
) -> bool:
    """Подтверждает или отклоняет действие, если пользователь ответил «да» или «нет».

    Нужно для голоса: кнопку словами не нажать. Возвращает True, если ответ обработан здесь
    и передавать его модели не нужно.
    """
    if len(text.split()) > MAX_REPLY_WORDS:
        return False
    waiting = await actions.awaiting_reply(session, user.id)
    if waiting is None:
        return False
    decision = parse_yes_no(text, searching=waiting.kind == "web_search")
    if decision is None:
        return False
    action = await actions.pop(session, waiting.id, user.id)
    if action is None:
        return False
    assert message.bot is not None
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            answer, outcome = await _HANDLERS[action.kind](action, decision, deps, session, user)
    except AssistantError as exc:
        await message.answer(f"⚠️ Не получилось: {esc(exc)}")
        return True
    await message.answer(answer)
    await history.append(
        session,
        user.id,
        [{"role": "user", "content": text}, {"role": "assistant", "content": f"({outcome})"}],
    )
    return True


async def _delete_event(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Отмена события календаря. Возвращает текст для пользователя и запись для истории."""
    summary: str = action.payload["summary"]
    if not ok:
        return (
            f"👌 Оставил как есть: {esc(summary)}",
            f"Пользователь отказался отменять событие {summary}. Событие осталось.",
        )
    service = await deps.google.calendar(session, user)
    await service.delete_event(action.payload["calendar"], action.payload["event_id"])
    return (
        f"🗑 Отменено: {esc(summary)}",
        f"Пользователь подтвердил кнопкой: событие {summary} удалено из календаря.",
    )


async def _apply_day_plan(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """План дня: каждый блок становится событием в своём календаре."""
    summary: str = action.payload["summary"]
    if not ok:
        return (
            "👌 План не применяю. Скажи, что поменять, — предложу другой.",
            "Пользователь отклонил предложенный план дня. В календарь ничего не добавлено.",
        )
    service = await deps.google.calendar(session, user)
    for block in action.payload["blocks"]:
        await service.create_event(
            block["calendar"],
            title=block["title"],
            start=dt.datetime.fromisoformat(block["start"]),
            end=dt.datetime.fromisoformat(block["end"]),
            description="Запланировано ассистентом из списка дел.",
        )
    return (
        f"✅ План в календаре.\n\n{esc(summary)}",
        f"Пользователь подтвердил кнопкой план дня, блоки добавлены в календарь. {summary}",
    )


async def _web_search(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Платный поиск в интернете: выполняется только после явного согласия пользователя."""
    question: str = action.payload["query"]
    if not ok:
        return (
            "👌 Хорошо, искать не буду.",
            f"Пользователь отказался от поиска в интернете по запросу «{question}».",
        )
    settings = deps.settings
    if deps.web is None or not settings.web_search_enabled:
        raise AssistantError("поиск в интернете на этом боте выключен")
    if await web.searches_last_day(session, user.id) >= settings.web_search_daily_limit:
        raise AssistantError(
            f"на сегодня поиски закончились — не больше {settings.web_search_daily_limit} в сутки"
        )
    answer = await deps.web.ask(question, now=now_for(user))
    await web.log_search(session, user.id, question, "button", answer.cost)
    return (
        format_web_answer(question, answer),
        f"Пользователь попросил посмотреть в интернете «{question}». Найдено: {answer.text}",
    )


async def _freeze(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Заморозка функции, вместе с которой остановятся другие: человек подтвердил кнопкой."""
    keys: list[str] = action.payload["keys"]
    titles = freeze.names([features.BY_KEY[key] for key in keys if key in features.BY_KEY])
    if not ok:
        return (
            f"👌 Оставил как есть: {esc(titles)} работает.",
            f"Пользователь отказался замораживать функции: {titles}. Ничего не изменилось.",
        )
    raw_until = action.payload.get("until")
    until = dt.datetime.fromisoformat(raw_until) if raw_until else None
    menu_before = menu_state(user)
    outcome = await freezing.apply(session, user, freeze=keys, until=until)
    await refresh_menu(deps.bot, user, menu_before)
    term = freeze.until_label(until, user)
    also = (
        f" Вместе с этим остановлено: {freeze.names(outcome.stopped)}." if outcome.stopped else ""
    )
    return (
        f"❄️ Заморожено{f' {term}' if term else ''}: {esc(titles)}.{esc(also)} Данные на месте, "
        "вернуть — /features.",
        f"Пользователь подтвердил кнопкой: функции {titles} заморожены"
        f"{f' {term}' if term else ''}.{also}",
    )


async def _send_proposal(
    action: PendingAction, ok: bool, deps: Deps, session: AsyncSession, user: User
) -> tuple[str, str]:
    """Предложение встречи другу: уходит только после согласия того, кто предлагает."""
    title: str = action.payload["title"]
    friend = await session.get(User, action.payload["friend_id"])
    if not ok or friend is None:
        return (
            "👌 Никому ничего не отправил.",
            f"Пользователь не стал отправлять предложение встречи «{title}».",
        )
    if not await friends.are_friends(session, user.id, friend.id):
        raise AssistantError("этого человека больше нет в друзьях")
    start = dt.datetime.fromisoformat(action.payload["start"])
    end = dt.datetime.fromisoformat(action.payload["end"])
    proposal = await friends.create_proposal(
        session, user, friend, title=title, start=start, end=end
    )
    await session.commit()
    try:
        await friends_view.send_proposal(deps, user, friend, proposal)
    except TelegramAPIError as exc:
        proposal.status = "declined"
        raise AssistantError(
            f"{friends.display_name(friend)} сейчас недоступен в Telegram — возможно, он "
            "остановил бота"
        ) from exc
    name = friends.display_name(friend)
    when = friends_view.when_for(user, start, end)
    return (
        f"📨 Отправил {esc(name)} предложение: «{esc(title)}», {when}. Сообщу, когда ответит.",
        f"Предложение встречи «{title}» ({when}) отправлено другу {name}; ждём его ответа.",
    )


_HANDLERS: dict[str, Callable[..., Awaitable[tuple[str, str]]]] = {
    "delete_event": _delete_event,
    "day_plan": _apply_day_plan,
    "web_search": _web_search,
    "freeze": _freeze,
    "meeting_proposal": _send_proposal,
}
