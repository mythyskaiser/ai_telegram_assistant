"""Свободное общение: текст и голос уходят в LLM-ядро."""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from aiogram import F, Router
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import booking as booking_view
from app.bot import nextsteps
from app.bot import places as places_view
from app.bot.formatting import esc
from app.bot.handlers.confirm import confirm_by_words
from app.bot.handlers.feedback import forward_feedback
from app.bot.handlers.nag import answer_by_words
from app.bot.keyboards import main_menu
from app.bot.news import run_digest
from app.bot.screens import send_screen
from app.bot.search import answer_from_web
from app.bot.sending import menu_state, refresh_menu, send_agent_reply, send_html
from app.bot.trace import format_trace
from app.db.models import User
from app.deps import Deps
from app.errors import LLMError
from app.files import Attachment
from app.llm.usage import total_cost
from app.services import activity

log = logging.getLogger(__name__)
router = Router(name="chat")

# Ограничение Bot API на скачивание файлов.
MAX_FILE_BYTES = 20 * 1024 * 1024

STT_LOADING = (
    "⏳ Готовлю распознавание речи: при первом запуске модель скачивается, это может занять "
    "несколько минут. Запись обработаю, как только модель загрузится. "
    "Текстом можно писать уже сейчас."
)

LLM_DOWN = (
    "⚠️ {reason}\n\nПопробуй ещё раз чуть позже. Команды /today, /week, /mail, /shop, /todo и "
    "/alarms работают и без модели."
)


async def process_text(
    message: Message,
    text: str,
    deps: Deps,
    session: AsyncSession,
    user: User,
    attachments: Sequence[Attachment] = (),
) -> None:
    """Передаёт реплику (и присланные с ней файлы) агенту и отправляет его ответ."""
    assert message.bot is not None
    started = time.monotonic()
    async with deps.user_locks[user.id]:
        # Короткое «да» или «нет» сразу после вопроса с кнопками — это ответ на него.
        if not attachments and await confirm_by_words(message, text, deps, session, user):
            return
        # Код из SMS, которого ждёт запись в салон, — завершает её.
        if not attachments and await booking_view.code_by_words(message, text, deps, session, user):
            return
        # «Сделал» или «ещё нет» сразу после настойчивого напоминания — ответ на него.
        if not attachments and await answer_by_words(message, text, session, user):
            return
        menu_before = menu_state(user)
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                reply = await deps.agent.run(session, user, text, attachments)
        except LLMError as exc:
            deps.service_failed("llm")
            await message.answer(LLM_DOWN.format(reason=esc(exc)))
            return
    deps.service_ok("llm")
    for name in reply.tools_used:
        await activity.record(session, user.id, deps.stats_day(), "tool", name)
    spent = total_cost(reply.steps)
    log.info(
        "пользователь %s: ответ готов за %.1f с, обращений к модели: %d, токенов запроса: %d "
        "(из кеша %d), стоимость: %s, инструменты: %s",
        user.id,
        time.monotonic() - started,
        len(reply.steps),
        sum(step.usage.prompt_tokens for step in reply.steps),
        sum(step.usage.cached_tokens for step in reply.steps),
        f"{spent:.3f} ₽" if spent is not None else "неизвестна",
        ", ".join(reply.tools_used) or "нет",
    )
    steps = await nextsteps.suggest(deps, session, user, reply)
    for step in steps:
        await activity.record(session, user.id, deps.stats_day(), "hint", step.key)
    await send_agent_reply(message, reply, nextsteps.keyboard(steps))
    # Ассистент мог заморозить или вернуть функцию — тогда кнопки меню уже другие.
    await refresh_menu(message.bot, user, menu_before)
    # След ответа — только разработчикам, даже если режим когда-то включил обычный человек.
    if user.debug_enabled and deps.is_admin(user.id) and reply.steps:
        await send_html(message.bot, message.chat.id, format_trace(reply.steps))
    for screen in reply.screens:
        await send_screen(deps, session, user, screen)
    await forward_feedback(deps, session, user, reply.feedback_ids)
    if reply.news_digest:
        # Сводка готовится около минуты — в фоне, чтобы бот оставался доступен.
        deps.spawn(run_digest(deps, user.id, "request"))
    # Места из 2ГИС приходят списком с рейтингом и кнопками — его собирает бот, а не модель.
    await places_view.send_cards(deps, session, user, reply.place_cards)
    if reply.location_request:
        # Для поиска «рядом» нужна геопозиция: её передаёт сам Telegram по кнопке.
        await message.answer(places_view.ASK_LOCATION, reply_markup=places_view.location_keyboard())
    if "set_booking_contact" in reply.tools_used and not reply.contact_request:
        # Номер назван словами: кнопка «Поделиться номером» больше не нужна — возвращаем меню.
        await message.answer(booking_view.MENU_BACK, reply_markup=main_menu(user))
    if reply.contact_request:
        # Для записи в салон нужен телефон: его передаёт сам Telegram по кнопке.
        await message.answer(booking_view.ASK_PHONE, reply_markup=booking_view.contact_keyboard())
    for question in reply.web_queries:
        # Из вопроса было ясно, что нужен интернет: ассистент сказал, что ищет, — ищем.
        await answer_from_web(message, deps, session, user, question)


def with_forward_note(message: Message, text: str) -> str:
    """Добавляет к пересланному посту канала пометку, откуда он.

    По ней ассистент узнаёт @имя канала — например, чтобы добавить его в новости.
    """
    origin = message.forward_origin
    chat = getattr(origin, "chat", None)
    if chat is None or getattr(origin, "type", None) != "channel":
        return text
    name = f"@{chat.username}" if chat.username else "закрытый канал без @имени"
    return f"[Пост переслан из канала «{chat.title}» ({name})]\n{text}".strip()


@router.message(F.voice | F.video_note | F.audio)
async def on_voice(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Голосовое, «кружочек» или аудиофайл: распознаём речь и обрабатываем как текст."""
    assert message.bot is not None
    media = message.voice or message.video_note or message.audio
    assert media is not None
    if deps.stt is None:
        await message.answer("Распознавание речи на этом сервере выключено. Напиши текстом 🙏")
        return
    limit = deps.settings.stt_max_duration_seconds
    if (media.duration or 0) > limit:
        await message.answer(
            f"Запись длиннее {limit // 60} мин — такую не возьму. Скажи покороче или напиши."
        )
        return
    if (media.file_size or 0) > MAX_FILE_BYTES:
        await message.answer("Файл слишком большой, Telegram не даёт его скачать (больше 20 МБ).")
        return

    if not deps.stt.ready:
        # Модель скачивается один раз и может грузиться несколько минут — молчать нельзя.
        await message.answer(STT_LOADING)

    with tempfile.TemporaryDirectory(prefix="voice-") as tmp:
        path = Path(tmp) / "audio"
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            await message.bot.download(media, destination=path)
            try:
                text = await deps.stt.transcribe(path)
            except Exception:
                log.exception("не удалось распознать голосовое сообщение")
                await message.answer("Не получилось распознать запись. Попробуй ещё раз.")
                return
    if not text:
        await message.answer("Не расслышал речь в записи. Попробуй ещё раз или напиши текстом.")
        return
    await message.reply(f"🎙 <i>{esc(text)}</i>")
    await process_text(message, text, deps, session, user)


@router.message(F.text.startswith("/"))
async def on_unknown_command(message: Message) -> None:
    await message.answer("Такой команды я не знаю. Список команд — /help.")


@router.message(F.text)
async def on_text(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    assert message.text is not None
    await process_text(message, with_forward_note(message, message.text), deps, session, user)


@router.message()
async def on_other(message: Message) -> None:
    await message.answer(
        "Я понимаю текст, голосовые, фото и документы (PDF, Word, текстовые файлы). "
        "Стикеры, видео и остальное пока не умею."
    )
