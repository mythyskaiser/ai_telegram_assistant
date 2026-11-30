"""Инструменты дневника калорий и веса.

Модель оценивает блюдо — что это и сколько в порции примерно килокалорий. Суммы за день,
средние, баланс к норме и изменение веса считает код и возвращает готовыми.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from app.db.models import FoodEntry
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import PortionQuestion, ToolArgs, ToolContext
from app.services import actions, nutrition
from app.services.nutrition import NewFood, NutritionError, PeriodStats

PORTION_ACTION = "food_portion"


class FoodItem(ToolArgs):
    title: str = Field(max_length=200, description="Что это: «гречка с курицей», «капучино».")
    kcal: int = Field(
        ge=1,
        le=nutrition.MAX_ITEM_KCAL,
        description="Примерная калорийность съеденной порции. Число, названное пользователем "
        "или прочитанное на упаковке, передавай как есть.",
    )
    grams: int | None = Field(
        default=None, ge=1, le=5000, description="Вес порции в граммах, если его можно оценить."
    )


class LogFoodArgs(ToolArgs):
    items: list[FoodItem] = Field(min_length=1, max_length=10, description="Съеденные блюда.")
    date: dt.date | None = Field(
        default=None, description="День, если ели не сегодня: «вчера на ужин» — вчерашняя дата."
    )
    whole_dish: bool = Field(
        default=False,
        description="true, если на фото или в описании блюдо целиком и оно явно не на одного "
        "(целая пицца, торт, противень), а сколько съел пользователь, не сказано. Тогда ничего "
        "не записывается: бот кнопками спросит, какую часть записать. В items — калорийность "
        "всего блюда.",
    )


def entry_to_dict(entry: FoodEntry) -> dict[str, Any]:
    data: dict[str, Any] = {"id": entry.id, "title": entry.title, "kcal": entry.kcal}
    if entry.grams:
        data["grams"] = entry.grams
    return data


async def _day_summary(ctx: ToolContext, day: dt.date) -> dict[str, Any]:
    total = await nutrition.day_total(ctx.session, ctx.user.id, day)
    summary: dict[str, Any] = {"date": day.isoformat(), "eaten_kcal": total}
    goal = ctx.user.calorie_goal
    if goal is None:
        summary["goal_kcal"] = None
    else:
        summary["goal_kcal"] = goal
        summary["left_kcal"] = goal - total
    return summary


@registry.tool(
    "log_food",
    """Записывает съеденное в дневник калорий — по фото еды, описанию или названной
    калорийности: «съел гречку с курицей», «капучино и круассан», «это 450 ккал». Оцени, что
    это и сколько в порции примерно килокалорий, и вызывай сразу, не переспрашивая: запись
    легко исправить. Суммы за день считает бот — бери их из ответа, сам не складывай.""",
)
async def log_food(ctx: ToolContext, args: LogFoodArgs) -> dict[str, Any]:
    day = args.date or ctx.now.date()
    if day > ctx.now.date():
        raise AssistantError("нельзя записать еду на будущий день")
    items = [NewFood(item.title, item.kcal, item.grams) for item in args.items]
    if args.whole_dish:
        # Сколько съедено, решает человек: спрашиваем кнопками и до ответа ничего не пишем.
        total = sum(item.kcal for item in items)
        names = ", ".join(item.title for item in items)
        action = await actions.create(
            ctx.session,
            ctx.user.id,
            PORTION_ACTION,
            {
                "day": day.isoformat(),
                "items": [{"title": i.title, "kcal": i.kcal, "grams": i.grams} for i in items],
            },
        )
        ctx.portion_questions.append(
            PortionQuestion(
                action_id=action.id,
                text=f"Похоже, это блюдо целиком: {names} — примерно {total} ккал. Какую часть "
                "записать?",
            )
        )
        return {
            "status": "awaiting_portion",
            "whole_dish_kcal": total,
            "note": "Ничего не записано. Пользователю показаны кнопки «Четверть», «Половину» и "
            "«Всё»: назови примерную калорийность всего блюда и попроси выбрать. Если он "
            "ответит словами, запиши названную часть обычным вызовом log_food.",
        }
    try:
        created = await nutrition.add_food(ctx.session, ctx.user.id, day, items)
    except NutritionError as exc:
        raise AssistantError(str(exc)) from exc
    # На вопрос о части блюда ответили словами — кнопки под ним больше не нужны.
    await actions.drop_kind(ctx.session, ctx.user.id, PORTION_ACTION)
    result: dict[str, Any] = {
        "logged": [entry_to_dict(entry) for entry in created],
        "day": await _day_summary(ctx, day),
    }
    if ctx.user.calorie_goal is None:
        result["note"] = (
            "Норма калорий не задана. Один раз скажи, что её можно задать («моя норма 2200») "
            "или попросить подобрать."
        )
    return result


class FoodLogArgs(ToolArgs):
    period: Literal["day", "week", "month"] = Field(
        default="day",
        description="day — записи и сумма за день; week и month — итоги за 7 или 30 дней, "
        "считая названный день последним.",
    )
    date: dt.date | None = Field(default=None, description="День; по умолчанию сегодня.")


def stats_to_dict(stats: PeriodStats) -> dict[str, Any]:
    data: dict[str, Any] = {
        "date_from": stats.first.isoformat(),
        "date_to": stats.last.isoformat(),
        "days_in_period": stats.days_total,
        "days_with_records": stats.days_recorded,
        "kcal_by_day": {day.isoformat(): kcal for day, kcal in stats.per_day.items()},
        "goal_kcal": stats.goal,
    }
    if stats.average is not None:
        data["average_kcal_per_recorded_day"] = stats.average
    if stats.balance is not None:
        data["balance_kcal"] = stats.balance
        data["balance_note"] = (
            "съедено минус норма только за дни с записями: меньше нуля — дефицит, больше — "
            "избыток. Это расчёт, а не измерение: говори «по расчёту»."
        )
    if stats.weight_end is not None:
        data["weight_kg"] = stats.weight_end
    if stats.weight_change is not None:
        data["weight_change_kg"] = stats.weight_change
    return data


@registry.tool(
    "get_food_log",
    """Показывает дневник калорий: записи и сумму за день либо итоги за неделю или месяц —
    сколько съедено по дням, среднее, баланс к норме и изменение веса. Все числа уже
    посчитаны: называй их как есть.""",
)
async def get_food_log(ctx: ToolContext, args: FoodLogArgs) -> dict[str, Any]:
    day = args.date or ctx.now.date()
    if args.period == "day":
        found = await nutrition.entries(ctx.session, ctx.user.id, day)
        return {"entries": [entry_to_dict(e) for e in found], "day": await _day_summary(ctx, day)}
    days = 7 if args.period == "week" else 30
    stats = await nutrition.period_stats(
        ctx.session, ctx.user, day - dt.timedelta(days=days - 1), day
    )
    return stats_to_dict(stats)


class EditFoodArgs(ToolArgs):
    entry_id: int = Field(description="id записи из log_food или get_food_log.")
    title: str | None = Field(default=None, max_length=200, description="Новое название блюда.")
    kcal: int | None = Field(
        default=None, ge=1, le=nutrition.MAX_ITEM_KCAL, description="Новая калорийность порции."
    )
    grams: int | None = Field(
        default=None,
        ge=1,
        le=5000,
        description="Новый вес порции: «там было 200 г». Если kcal не указан, калории "
        "пересчитаются в той же пропорции.",
    )
    delete: bool = Field(default=False, description="true — убрать запись из дневника.")


@registry.tool(
    "edit_food_entry",
    """Исправляет или убирает запись дневника калорий: «там было 200 г», «это 450 ккал, а не
    600», «убери круассан». id записи есть в ответах log_food и get_food_log.""",
)
async def edit_food_entry(ctx: ToolContext, args: EditFoodArgs) -> dict[str, Any]:
    entry = await nutrition.get_entry(ctx.session, ctx.user.id, args.entry_id)
    if entry is None:
        raise AssistantError("такой записи в дневнике нет — посмотри id в get_food_log")
    day = entry.day
    if args.delete:
        removed = entry_to_dict(entry)
        await nutrition.remove_entries(ctx.session, ctx.user.id, [entry.id])
        return {"status": "deleted", "entry": removed, "day": await _day_summary(ctx, day)}
    if args.title is None and args.kcal is None and args.grams is None:
        raise AssistantError("не указано, что исправить")
    try:
        nutrition.correct(entry, title=args.title, kcal=args.kcal, grams=args.grams)
    except NutritionError as exc:
        raise AssistantError(str(exc)) from exc
    await ctx.session.flush()
    return {"status": "updated", "entry": entry_to_dict(entry), "day": await _day_summary(ctx, day)}


class WeightArgs(ToolArgs):
    kg: float = Field(
        ge=nutrition.MIN_WEIGHT, le=nutrition.MAX_WEIGHT, description="Вес в килограммах."
    )
    date: dt.date | None = Field(default=None, description="День взвешивания, если не сегодня.")


@registry.tool(
    "log_weight",
    """Записывает вес пользователя («я вешу 78,4», «сегодня 80 кг») и возвращает, как он
    изменился с прошлого взвешивания и за две недели.""",
)
async def log_weight(ctx: ToolContext, args: WeightArgs) -> dict[str, Any]:
    day = args.date or ctx.now.date()
    if day > ctx.now.date():
        raise AssistantError("нельзя записать вес на будущий день")
    try:
        entry, previous = await nutrition.set_weight(ctx.session, ctx.user.id, day, args.kg)
    except NutritionError as exc:
        raise AssistantError(str(exc)) from exc
    result: dict[str, Any] = {"weight_kg": entry.kg, "date": day.isoformat()}
    if previous is not None:
        result["previous"] = {"weight_kg": previous.kg, "date": previous.day.isoformat()}
        result["change_kg"] = round(entry.kg - previous.kg, 1)
    two_weeks = await nutrition.weights(ctx.session, ctx.user.id, day - dt.timedelta(days=14), day)
    if len(two_weeks) > 1 and two_weeks[0].day != (previous.day if previous else None):
        result["change_in_two_weeks_kg"] = round(entry.kg - two_weeks[0].kg, 1)
    return result


class GoalArgs(ToolArgs):
    kcal: int | None = Field(
        default=None,
        ge=nutrition.MIN_GOAL,
        le=nutrition.MAX_GOAL,
        description="Дневная норма, которую назвал или выбрал пользователь: «моя норма 2200».",
    )
    remove: bool = Field(default=False, description="true — убрать норму.")
    sex: Literal["male", "female"] | None = Field(
        default=None, description="Пол — для подбора нормы."
    )
    age: int | None = Field(default=None, ge=14, le=100, description="Возраст, полных лет.")
    height_cm: int | None = Field(default=None, ge=100, le=250, description="Рост в сантиметрах.")
    weight_kg: float | None = Field(
        default=None,
        ge=nutrition.MIN_WEIGHT,
        le=nutrition.MAX_WEIGHT,
        description="Вес в килограммах; если не указан, берётся последнее взвешивание.",
    )
    activity: Literal["low", "light", "moderate", "high"] | None = Field(
        default=None,
        description="Подвижность: low — сидячая работа без спорта; light — прогулки или спорт "
        "1–2 раза в неделю; moderate — спорт 3–5 раз в неделю; high — тяжёлый труд или "
        "тренировки почти каждый день.",
    )


@registry.tool(
    "set_calorie_goal",
    """Задаёт дневную норму калорий или подбирает её. С kcal — ставит норму, которую назвал
    пользователь. Без kcal, но с полом, возрастом, ростом, весом и подвижностью — считает и
    возвращает варианты, ничего не меняя: назови их и спроси, какой поставить. Каких данных
    не хватает — спроси; известные из разговора не переспрашивай.""",
)
async def set_calorie_goal(ctx: ToolContext, args: GoalArgs) -> dict[str, Any]:
    user = ctx.user
    try:
        if args.remove:
            nutrition.set_goal(user, None)
            return {"status": "removed", "goal_kcal": None}
        if args.kcal is not None:
            nutrition.set_goal(user, args.kcal)
            result: dict[str, Any] = {"status": "set", "goal_kcal": args.kcal}
            sex = (user.body_profile or {}).get("sex")
            floor = nutrition.SAFE_MINIMUM.get(str(sex), min(nutrition.SAFE_MINIMUM.values()))
            if args.kcal < floor:
                result["note"] = (
                    f"Норма поставлена. Один раз спокойно заметь: это меньше {floor} ккал в "
                    "день — так мало обычно едят только по совету врача."
                )
            return result

        # Подбор: запоминаем, что уже известно, и считаем, когда данных хватает.
        profile = dict(user.body_profile or {})
        today = ctx.now.date()
        if args.sex is not None:
            profile["sex"] = args.sex
        if args.age is not None:
            profile["birth_year"] = today.year - args.age
        if args.height_cm is not None:
            profile["height_cm"] = args.height_cm
        if args.activity is not None:
            profile["activity"] = args.activity
        user.body_profile = profile
        if args.weight_kg is not None:
            await nutrition.set_weight(ctx.session, user.id, today, args.weight_kg)
        last = await nutrition.latest_weight(ctx.session, user.id)
        age = nutrition.age_from(profile, today)
        missing = [
            title
            for title, value in (
                ("пол", profile.get("sex")),
                ("возраст", age),
                ("рост", profile.get("height_cm")),
                ("вес", last),
                ("подвижность", profile.get("activity")),
            )
            if value is None
        ]
        if missing:
            raise AssistantError(f"для подбора нормы не хватает: {', '.join(missing)}")
        assert last is not None and age is not None
        suggestion = nutrition.suggest_goal(
            sex=profile["sex"],
            weight_kg=last.kg,
            height_cm=profile["height_cm"],
            age=age,
            activity=profile["activity"],
        )
    except NutritionError as exc:
        raise AssistantError(str(exc)) from exc
    return {
        "status": "suggested",
        # Модель называет, из чего считала: вес мог быть взят из прошлого взвешивания.
        "based_on": {
            "sex": profile["sex"],
            "age": age,
            "height_cm": profile["height_cm"],
            "weight_kg": last.kg,
            "activity": profile["activity"],
        },
        "to_keep_weight_kcal": suggestion.maintenance,
        "to_lose_slowly_kcal": suggestion.for_slow_loss,
        "to_gain_slowly_kcal": suggestion.for_slow_gain,
        "current_goal_kcal": user.calorie_goal,
        "note": "Норма не изменена. Назови три варианта как примерную оценку по формуле, скажи, "
        "из какого веса и роста считал, и спроси, какой поставить; поставишь повторным "
        "вызовом с kcal.",
    }
