"""Дневник калорий и веса.

Оценку блюда — что это и сколько в нём примерно килокалорий — даёт модель: по фото, тексту
или голосу. Всё остальное считает код: суммы за день, средние, баланс к норме и изменение
веса. Модель эти числа только пересказывает.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FoodEntry, User, WeightEntry

# Просьба вести дневник калорий или вес: по ней дневник включается сам (см. Agent.run).
# Вопрос о калорийности блюда («сколько калорий в борще?») сюда не попадает.
_KEEP = re.compile(
    r"\b(?:хочу|давай|начни|начнем|буду|помоги|можешь|нужно|надо)\b[^.?!\n]{0,40}"
    r"\b(?:счита|вести|учитыва|следи|записыва|контролир)\w*[^.?!\n]{0,30}"
    r"(?:калори|\bвес(?:ом|а|у)?\b|питани|рацион|что я ем)"
    r"|\b(?:считай|записывай|веди|учитывай|включи|заведи)\b[^.?!\n]{0,30}"
    r"(?:калори|что я ем|\bвес\b|питани)"
    r"|\b(?:запиши|запомни)\b[^.?!\n]{0,12}\bвес\b"
)


def is_request(text: str) -> bool:
    """Похоже ли сообщение на просьбу вести учёт калорий или веса."""
    return bool(_KEEP.search(text.casefold().replace("ё", "е")))


MAX_ITEM_KCAL = 6000
MAX_ENTRIES_PER_DAY = 40
MIN_WEIGHT, MAX_WEIGHT = 20.0, 400.0
MIN_GOAL, MAX_GOAL = 800, 8000
# Ниже этого норму сам бот не предлагает: меньше обычно не советуют без врача.
SAFE_MINIMUM = {"female": 1200, "male": 1500}
# На сколько меньше или больше поддерживающей нормы предлагать для плавного изменения веса.
GENTLE_STEP = 0.15

Sex = Literal["male", "female"]
Activity = Literal["low", "light", "moderate", "high"]
ACTIVITY_FACTORS: dict[str, float] = {"low": 1.2, "light": 1.375, "moderate": 1.55, "high": 1.725}


class NutritionError(ValueError):
    """Запись нельзя сохранить; текст ошибки — для человека."""


@dataclass(frozen=True)
class NewFood:
    title: str
    kcal: int
    grams: int | None = None


@dataclass
class PeriodStats:
    """Итоги дневника за период. Всё посчитано только по дням, в которые есть записи."""

    first: dt.date
    last: dt.date
    per_day: dict[dt.date, int] = field(default_factory=dict)
    goal: int | None = None
    weight_start: float | None = None
    weight_end: float | None = None

    @property
    def days_total(self) -> int:
        return (self.last - self.first).days + 1

    @property
    def days_recorded(self) -> int:
        return len(self.per_day)

    @property
    def total(self) -> int:
        return sum(self.per_day.values())

    @property
    def average(self) -> int | None:
        return round(self.total / self.days_recorded) if self.per_day else None

    @property
    def balance(self) -> int | None:
        """Съедено минус норма за дни с записями: меньше нуля — дефицит, больше — избыток.

        Дни без записей не считаются: иначе за неделю с тремя пустыми днями получился бы
        огромный «дефицит», которого не было.
        """
        if self.goal is None or not self.per_day:
            return None
        return self.total - self.goal * self.days_recorded

    @property
    def weight_change(self) -> float | None:
        if self.weight_start is None or self.weight_end is None:
            return None
        return round(self.weight_end - self.weight_start, 1)


@dataclass(frozen=True)
class GoalSuggestion:
    maintenance: int  # столько нужно, чтобы вес не менялся
    for_slow_loss: int
    for_slow_gain: int


def _clean_title(title: str) -> str:
    text = " ".join(title.split())
    if not text:
        raise NutritionError("не указано, что съедено")
    return text[:200]


async def add_food(
    session: AsyncSession, user_id: int, day: dt.date, items: Sequence[NewFood]
) -> list[FoodEntry]:
    """Записывает съеденное за день. Возвращает созданные записи."""
    if not items:
        raise NutritionError("не указано, что съедено")
    existing = await entries(session, user_id, day)
    if len(existing) + len(items) > MAX_ENTRIES_PER_DAY:
        raise NutritionError(f"за один день можно записать не больше {MAX_ENTRIES_PER_DAY} блюд")
    created = []
    for item in items:
        if not 0 < item.kcal <= MAX_ITEM_KCAL:
            raise NutritionError(
                f"калорийность блюда должна быть от 1 до {MAX_ITEM_KCAL} ккал, а не {item.kcal}"
            )
        entry = FoodEntry(
            user_id=user_id,
            day=day,
            title=_clean_title(item.title),
            kcal=int(item.kcal),
            grams=int(item.grams) if item.grams else None,
        )
        session.add(entry)
        created.append(entry)
    await session.flush()
    return created


async def entries(session: AsyncSession, user_id: int, day: dt.date) -> list[FoodEntry]:
    stmt = (
        select(FoodEntry)
        .where(FoodEntry.user_id == user_id, FoodEntry.day == day)
        .order_by(FoodEntry.id)
    )
    return list((await session.scalars(stmt)).all())


async def day_total(session: AsyncSession, user_id: int, day: dt.date) -> int:
    return sum(entry.kcal for entry in await entries(session, user_id, day))


async def get_entry(session: AsyncSession, user_id: int, entry_id: int) -> FoodEntry | None:
    entry = await session.get(FoodEntry, entry_id)
    return entry if entry is not None and entry.user_id == user_id else None


async def remove_entries(
    session: AsyncSession, user_id: int, ids: Sequence[int]
) -> list[FoodEntry]:
    """Убирает записи дневника. Чужие и уже удалённые пропускаются."""
    removed = []
    for entry_id in ids:
        entry = await get_entry(session, user_id, entry_id)
        if entry is not None:
            removed.append(entry)
            await session.delete(entry)
    await session.flush()
    return removed


def correct(
    entry: FoodEntry, *, title: str | None = None, kcal: int | None = None, grams: int | None = None
) -> None:
    """Исправляет запись. Если назван только новый вес порции, калории пересчитываются.

    «Там было 200 г, а не 350» — калорийность меняется в той же пропорции; для записи без
    веса порции пересчитывать не из чего, и тогда нужна сама калорийность.
    """
    if title is not None:
        entry.title = _clean_title(title)
    if grams is not None:
        if grams <= 0:
            raise NutritionError("вес порции должен быть больше нуля")
        if kcal is None:
            if not entry.grams:
                raise NutritionError(
                    "у этой записи не был указан вес порции — назови новую калорийность"
                )
            kcal = round(entry.kcal * grams / entry.grams)
        entry.grams = int(grams)
    if kcal is not None:
        if not 0 < kcal <= MAX_ITEM_KCAL:
            raise NutritionError(f"калорийность блюда должна быть от 1 до {MAX_ITEM_KCAL} ккал")
        entry.kcal = int(kcal)


# --- вес ---


async def set_weight(
    session: AsyncSession, user_id: int, day: dt.date, kg: float
) -> tuple[WeightEntry, WeightEntry | None]:
    """Записывает вес за день. Возвращает запись и предыдущее взвешивание, если оно было.

    Второе взвешивание в тот же день заменяет первое.
    """
    if not MIN_WEIGHT <= kg <= MAX_WEIGHT:
        raise NutritionError(f"вес {kg} кг не похож на правду — уточни число")
    previous = await session.scalar(
        select(WeightEntry)
        .where(WeightEntry.user_id == user_id, WeightEntry.day < day)
        .order_by(WeightEntry.day.desc())
        .limit(1)
    )
    entry = await session.scalar(
        select(WeightEntry).where(WeightEntry.user_id == user_id, WeightEntry.day == day)
    )
    if entry is None:
        entry = WeightEntry(user_id=user_id, day=day, kg=round(kg, 1))
        session.add(entry)
    else:
        entry.kg = round(kg, 1)
    await session.flush()
    return entry, previous


async def weights(
    session: AsyncSession, user_id: int, first: dt.date | None = None, last: dt.date | None = None
) -> list[WeightEntry]:
    stmt = select(WeightEntry).where(WeightEntry.user_id == user_id)
    if first is not None:
        stmt = stmt.where(WeightEntry.day >= first)
    if last is not None:
        stmt = stmt.where(WeightEntry.day <= last)
    return list((await session.scalars(stmt.order_by(WeightEntry.day))).all())


async def latest_weight(session: AsyncSession, user_id: int) -> WeightEntry | None:
    return await session.scalar(
        select(WeightEntry)
        .where(WeightEntry.user_id == user_id)
        .order_by(WeightEntry.day.desc())
        .limit(1)
    )


# --- итоги ---


async def period_stats(
    session: AsyncSession, user: User, first: dt.date, last: dt.date
) -> PeriodStats:
    """Съеденное по дням, норма и вес в начале и в конце периода."""
    stats = PeriodStats(first=first, last=last, goal=user.calorie_goal)
    rows = await session.execute(
        select(FoodEntry.day, FoodEntry.kcal).where(
            FoodEntry.user_id == user.id, FoodEntry.day >= first, FoodEntry.day <= last
        )
    )
    for day, kcal in rows.all():
        stats.per_day[day] = stats.per_day.get(day, 0) + kcal
    stats.per_day = dict(sorted(stats.per_day.items()))
    weighed = await weights(session, user.id, first, last)
    if weighed:
        stats.weight_end = weighed[-1].kg
        # Началом считается последнее взвешивание до периода, а если его нет — первое в нём.
        before = await session.scalar(
            select(WeightEntry)
            .where(WeightEntry.user_id == user.id, WeightEntry.day < first)
            .order_by(WeightEntry.day.desc())
            .limit(1)
        )
        start = before or weighed[0]
        if start.day != weighed[-1].day:
            stats.weight_start = start.kg
    return stats


# --- норма ---


def set_goal(user: User, kcal: int | None) -> None:
    """Задаёт дневную норму калорий; None — убирает её."""
    if kcal is not None and not MIN_GOAL <= kcal <= MAX_GOAL:
        raise NutritionError(f"норма должна быть от {MIN_GOAL} до {MAX_GOAL} ккал в день")
    user.calorie_goal = kcal


def suggest_goal(
    *, sex: str, weight_kg: float, height_cm: int, age: int, activity: str
) -> GoalSuggestion:
    """Подсказывает норму по формуле Миффлина — Сан Жеора.

    Это оценка, а не назначение: она нужна, чтобы человеку было от чего оттолкнуться.
    """
    if sex not in SAFE_MINIMUM:
        raise NutritionError("пол нужен для расчёта: male или female")
    if activity not in ACTIVITY_FACTORS:
        raise NutritionError("подвижность: low, light, moderate или high")
    if not MIN_WEIGHT <= weight_kg <= MAX_WEIGHT:
        raise NutritionError("вес не похож на правду — уточни число")
    if not 100 <= height_cm <= 250:
        raise NutritionError("рост должен быть в сантиметрах, от 100 до 250")
    if not 14 <= age <= 100:
        raise NutritionError("норму подсказываю людям от 14 до 100 лет")
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if sex == "male" else -161)
    maintenance = base * ACTIVITY_FACTORS[activity]
    floor = SAFE_MINIMUM[sex]

    def rounded(value: float) -> int:
        return max(floor, int(round(value / 50) * 50))

    return GoalSuggestion(
        maintenance=rounded(maintenance),
        for_slow_loss=rounded(maintenance * (1 - GENTLE_STEP)),
        for_slow_gain=rounded(maintenance * (1 + GENTLE_STEP)),
    )


def age_from(profile: dict[str, object] | None, today: dt.date) -> int | None:
    year = (profile or {}).get("birth_year")
    return today.year - int(year) if isinstance(year, int) else None
