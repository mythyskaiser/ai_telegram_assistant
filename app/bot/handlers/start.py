"""Знакомство с ботом: /start, /help, /reset."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import main_menu
from app.db.models import User
from app.deps import Deps
from app.services import history
from app.services.users import tz_of
from app.timeutils import tz_offset

router = Router(name="start")

EXAMPLES = (
    "• «Какие у меня сегодня планы?»\n"
    "• «Запиши встречу с врачом на завтра в 15:00 в семейный»\n"
    "• «Перенеси созвон на час позже»\n"
    "• «Есть что-то важное на почте?»\n"
    "• «Добавь молоко и хлеб в покупки», «купил молоко»\n"
    "• «Поставь будильник на 7:00», «напомни через час позвонить маме»\n"
    "• «Запомни, что код от домофона — 1234»\n"
    "• «Когда я завтра свободен?»"
)

HELP = (
    "<b>Что я умею</b>\n\n"
    "Пиши или говори обычным языком — я сам разберусь, куда сходить:\n"
    f"{EXAMPLES}\n\n"
    "<b>Быстрые команды</b>\n"
    "/today — обзор сегодняшнего дня\n"
    "/tomorrow — планы на завтра\n"
    "/week — события на неделю\n"
    "/mail — непрочитанные письма\n"
    "/shop — список покупок (можно сразу: /shop молоко, хлеб)\n"
    "/todo — список дел (можно сразу: /todo позвонить в банк)\n"
    "/alarms — будильники и напоминания\n"
    "/notes — заметки\n"
    "/digest — утренняя сводка прямо сейчас\n\n"
    "<b>Настройка</b>\n"
    "/connect — подключить Google (календари и почта)\n"
    "/calendars — выбрать рабочий и семейный календари\n"
    "/settings — часовой пояс, сводка, напоминания\n"
    "/tz — сменить часовой пояс, например /tz Europe/Moscow\n"
    "/reset — забыть контекст разговора\n"
    "/disconnect — отключить Google\n\n"
    "<i>Голосовые сообщения и «кружочки» тоже понимаю. Из писем я вижу только отправителя, "
    "тему и короткий фрагмент — полный текст не читаю.</i>"
)


@router.message(CommandStart())
async def cmd_start(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    name = f", {esc(user.first_name)}" if user.first_name else ""
    lines = [
        f"Привет{name}! Я твой личный ассистент 👋",
        "Помогаю не листать приложения: спроси — и я соберу ответ из календарей, почты, "
        "списков и напоминаний. Можно текстом, можно голосом.",
        f"<b>Попробуй:</b>\n{EXAMPLES}",
    ]
    if not deps.google.configured:
        lines.append(
            "ℹ️ Интеграция с Google на этом сервере не настроена: календари и почта недоступны, "
            "остальное работает."
        )
    elif await deps.google.account(session, user.id) is None:
        lines.append("🔗 Чтобы я видел календари и почту, подключи Google: /connect")
    lines.append(
        f"🌍 Часовой пояс: {esc(user.timezone)} ({tz_offset(tz_of(user))}). "
        "Сменить — /settings или просто скажи «я в Москве».\n"
        "🌅 Утреннюю сводку можно включить в /settings.\n"
        "Все возможности — /help"
    )
    await message.answer("\n\n".join(lines), reply_markup=main_menu())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP, reply_markup=main_menu())


@router.message(Command("reset"))
async def cmd_reset(message: Message, session: AsyncSession, user: User) -> None:
    await history.clear(session, user.id)
    await message.answer(
        "🧹 Контекст разговора очищен. Списки, будильники и заметки остались на месте."
    )
