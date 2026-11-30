"""Дневник калорий в боте: экран /food и тексты о записанном."""

from __future__ import annotations

import datetime as dt

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import formatting as fmt
from app.bot.keyboards import food_keyboard
from app.db.models import FoodEntry, User
from app.services import nutrition
from app.services.nutrition import PeriodStats
from app.services.users import now_for
from app.timeutils import fmt_date

EMPTY_HINT = (
    "Пришли фото еды или напиши, что съел, — оценю калории и запишу. Вес записывается фразой "
    "«я вешу 78,4»."
)
GOAL_HINT = "Норму можно задать словами: «моя норма 2200» или «подбери мне норму»."


def kcal(value: int) -> str:
    """Число килокалорий с разделителем тысяч: «2 050»."""
    return f"{value:,}".replace(",", " ")


def kg(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def signed_kg(value: float) -> str:
    sign = "+" if value > 0 else "−" if value < 0 else ""
    return f"{sign}{kg(abs(value))}"


def entry_line(entry: FoodEntry) -> str:
    portion = f", {entry.grams} г" if entry.grams else ""
    return f"• {fmt.esc(entry.title)}{portion} — {kcal(entry.kcal)} ккал"


def total_line(total: int, goal: int | None) -> str:
    """«640 из 2 200 ккал · осталось 1 560» — сколько съедено за день относительно нормы."""
    if goal is None:
        return f"{kcal(total)} ккал"
    left = goal - total
    tail = f"осталось {kcal(left)}" if left >= 0 else f"сверх нормы {kcal(-left)}"
    return f"{kcal(total)} из {kcal(goal)} ккал · {tail}"


def balance_text(stats: PeriodStats) -> str | None:
    """«к норме −1 050 ккал по расчёту» — баланс за дни с записями."""
    balance = stats.balance
    if balance is None:
        return None
    if balance == 0:
        return "ровно по норме"
    sign = "−" if balance < 0 else "+"
    return f"к норме {sign}{kcal(abs(balance))} ккал по расчёту"


def period_line(stats: PeriodStats) -> str | None:
    """Итог дневника за период одной строкой; None, если записей не было."""
    if stats.average is None:
        return None
    line = (
        f"в среднем {kcal(stats.average)} ккал в день "
        f"(записи за {stats.days_recorded} из {stats.days_total} дней)"
    )
    balance = balance_text(stats)
    return f"{line}, {balance}" if balance else line


def weight_line(stats: PeriodStats) -> str | None:
    if stats.weight_end is None:
        return None
    line = f"⚖️ Вес: {kg(stats.weight_end)} кг"
    if stats.weight_change is not None:
        line += f" ({signed_kg(stats.weight_change)} за период)"
    return line


async def food_view(session: AsyncSession, user: User) -> tuple[str, InlineKeyboardMarkup | None]:
    """Экран дневника: что записано сегодня, сколько осталось до нормы и итог за неделю."""
    today = now_for(user).date()
    entries = await nutrition.entries(session, user.id, today)
    total = sum(entry.kcal for entry in entries)
    parts = [f"🍽 <b>Калории — {fmt.esc(fmt_date(today))}</b>"]
    if entries:
        parts.append("\n".join(entry_line(entry) for entry in entries))
        parts.append(f"<b>Итого:</b> {total_line(total, user.calorie_goal)}")
    else:
        parts.append(f"Сегодня записей нет. {EMPTY_HINT}")
    week = await nutrition.period_stats(session, user, today - dt.timedelta(days=6), today)
    summary = [f"За 7 дней: {line}" for line in [period_line(week)] if line]
    weight = weight_line(week)
    if weight is None:
        last = await nutrition.latest_weight(session, user.id)
        weight = f"⚖️ Вес: {kg(last.kg)} кг" if last is not None else None
    if weight:
        summary.append(weight)
    if summary:
        parts.append("\n".join(summary))
    if user.calorie_goal is None:
        parts.append(f"<i>{GOAL_HINT}</i>")
    if entries:
        parts.append(
            "<i>Нажми на запись, чтобы убрать её. Исправить — словами: «там было 200 г».</i>"
        )
    return "\n\n".join(parts), food_keyboard(entries)


def period_section(stats: PeriodStats) -> str | None:
    """Раздел итогов недели; None, если за период нет ни еды, ни взвешиваний."""
    lines = [line[0].upper() + line[1:] for line in [period_line(stats)] if line]
    weight = weight_line(stats)
    if weight:
        lines.append(weight)
    return "\n".join(["🍽 <b>Калории и вес</b>", *lines]) if lines else None


async def today_line(session: AsyncSession, user: User) -> str | None:
    """Строка для вечерних итогов; None, если за сегодня ничего не записано."""
    today = now_for(user).date()
    total = await nutrition.day_total(session, user.id, today)
    return f"🍽 Калории: {total_line(total, user.calorie_goal)}" if total else None
