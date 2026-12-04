"""Как работает бот изнутри: след ответа и статистика — для разработчиков."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.bot.formatting import esc, plural
from app.db.models import User
from app.deps import Deps
from app.services import activity
from app.timeutils import MONTHS_GEN, utcnow

router = Router(name="insight")

ADMINS_ONLY = "Эта команда доступна только разработчикам бота."
DEBUG_ON = (
    "🔍 Режим показа включён. После каждого ответа пришлю, из каких шагов он сложился: какие "
    "инструменты я выбрал, что получил и сколько токенов, времени и рублей это заняло.\n\n"
    "Выключить — /debug ещё раз."
)
DEBUG_OFF = "Режим показа выключен."
TOP_FEATURES = 6
KIND_TITLES = {"text": "текст", "voice": "голос", "photo": "фото", "file": "файлы"}


@router.message(Command("debug"))
async def cmd_debug(message: Message, deps: Deps, user: User) -> None:
    """Включает и выключает показ шагов ответа — только для разработчиков.

    В следе видны модели, инструменты и расход токенов: пользователю это ни к чему.
    """
    if not deps.is_admin(user.id):
        await message.answer(ADMINS_ONLY)
        return
    user.debug_enabled = not user.debug_enabled
    await message.answer(DEBUG_ON if user.debug_enabled else DEBUG_OFF)


def _share(part: float, whole: float) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "0%"


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def format_stats(data: activity.Summary, today_label: str) -> str:
    """Статистика для разработчика. В ней только счётчики — без имён и текстов."""
    lines = [
        f"📈 <b>Статистика</b> · {today_label}",
        "",
        f"Пользователей: {data.users_total} (новых за 7 дней: {data.users_new})",
        f"Активных: сегодня {data.active_today} · за 7 дней {data.active_week}",
    ]
    line = f"Сообщений: сегодня {data.messages_today} · за 7 дней {data.messages_week}"
    if data.messages_week:
        parts = [
            f"{title} {_share(data.by_kind.get(kind, 0), data.messages_week)}"
            for kind, title in KIND_TITLES.items()
        ]
        line += f" ({', '.join(parts)})"
    lines.append(line)

    if data.by_feature:
        lines += ["", "<b>Чаще всего за 7 дней</b>"]
        for place, (key, count) in enumerate(data.by_feature[:TOP_FEATURES], start=1):
            feature = features.BY_KEY[key]
            lines.append(f"{place}. {feature.emoji} {esc(feature.title)} — {count}")

    lines += ["", "<b>Ассистент за 7 дней</b>"]
    if data.replies:
        word = plural(data.replies, "ответ", "ответа", "ответов")
        per_call = data.prompt_tokens // max(1, data.calls)
        lines += [
            f"{data.replies} {word}: в среднем {data.seconds / data.replies:.1f} с и "
            f"{data.cost / data.replies:.3f} ₽",
            f"Всего на модель: {data.cost:.2f} ₽ за {data.calls} обращений",
            f"Запрос в среднем {_number(per_call)} токенов, из кеша "
            f"{_share(data.cached_tokens, data.prompt_tokens)}",
            f"Без инструментов: {_share(data.replies_without_tools, data.replies)} ответов",
        ]
    else:
        lines.append("Ответов пока не было.")
    if data.hints_shown:
        lines.append(
            f"Кнопки следующего шага: показано {data.hints_shown}, нажато {data.hints_clicked} "
            f"({_share(data.hints_clicked, data.hints_shown)})"
        )
    lines.append(f"Ошибок: {data.errors}")
    lines += ["", "<i>Здесь только счётчики: тексты сообщений и имена не хранятся.</i>"]
    return "\n".join(lines)


@router.message(Command("stats"))
async def cmd_stats(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    """Сколько людей пользуется ботом и чем именно — только для разработчиков."""
    if not deps.is_admin(user.id):
        await message.answer(ADMINS_ONLY)
        return
    today = deps.stats_day()
    data = await activity.summary(session, today, utcnow())
    await message.answer(format_stats(data, f"{today.day} {MONTHS_GEN[today.month - 1]}"))
