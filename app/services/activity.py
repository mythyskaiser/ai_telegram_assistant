"""Учёт использования бота: кто и что делал, без текстов сообщений.

По этим счётчикам разработчик видит, сколько людей пользуется ботом и какие функции нужны
чаще. Запоминается только вид действия и его название — команда или инструмент.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass

from aiogram.types import Update
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app import features, menu
from app.db.models import Activity, ErrorLog, LlmCall, User

MESSAGE_KINDS = ("text", "voice", "photo", "file")


def classify(update: Update) -> tuple[str, str] | None:
    """Вид действия и его название: («command», «today»), («voice», «»), («button», «ls»).

    Нажатие стандартной кнопки нижнего меню — это («menu», «shopping»), а не текст: человек
    открыл экран, а не написал сообщение.
    """
    if update.callback_query is not None:
        prefix = (update.callback_query.data or "").split(":", 1)[0]
        return "button", prefix[:64]
    message = update.message
    if message is None:
        return None
    if message.text and message.text.startswith("/"):
        return "command", message.text[1:].split()[0].split("@")[0].lower()[:64]
    if message.voice or message.video_note or message.audio:
        return "voice", ""
    if message.photo:
        return "photo", ""
    if message.document:
        return "file", ""
    if message.text in menu.BY_LABEL:
        return "menu", menu.BY_LABEL[message.text].key
    if message.text:
        return "text", ""
    return None


def describe(update: Update) -> str:
    """Что делал человек, словами — для сообщения об ошибке. Без содержимого сообщения."""
    found = classify(update)
    if found is None:
        return "неизвестное действие"
    kind, name = found
    titles = {
        "command": f"команда /{name}",
        "button": f"кнопка «{name}»",
        "menu": f"кнопка меню «{name}»",
        "voice": "голосовое сообщение",
        "photo": "фото",
        "file": "документ",
        "text": "текстовое сообщение",
    }
    return titles[kind]


async def record(
    session: AsyncSession, user_id: int, day: dt.date, kind: str, name: str = "", times: int = 1
) -> None:
    """Прибавляет к счётчику действия за день.

    Одной операцией «вставить или прибавить»: сообщения одного человека обрабатываются
    одновременно (фото из альбома), и раздельные «проверить» и «вставить» сталкивались бы.
    """
    dialect = session.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    stmt = insert(Activity).values(user_id=user_id, day=day, kind=kind, name=name, count=times)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["user_id", "day", "kind", "name"],
            set_={"count": Activity.count + times},
        )
    )


async def purge_old(session: AsyncSession, before_day: dt.date, before: dt.datetime) -> None:
    await session.execute(delete(Activity).where(Activity.day < before_day))
    await session.execute(delete(LlmCall).where(LlmCall.created_at < before))
    await session.execute(delete(ErrorLog).where(ErrorLog.created_at < before))


async def model_spending(session: AsyncSession, since: dt.datetime) -> tuple[int, float]:
    """Сколько раз бот обращался к основной модели с момента `since` и что это стоило."""
    count, cost = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(LlmCall.cost), 0.0)).where(
                LlmCall.created_at >= since
            )
        )
    ).one()
    return int(count), float(cost)


@dataclass(frozen=True)
class Summary:
    """Цифры для разработчика: сегодня и за последние семь дней. Без имён и текстов."""

    users_total: int
    users_new: int
    active_today: int
    active_week: int
    messages_today: int
    messages_week: int
    by_kind: dict[str, int]  # сообщения по видам: текст, голос, фото, файлы
    by_feature: list[tuple[str, int]]  # функции по убыванию использования
    replies: int  # ответов ассистента
    calls: int  # обращений к модели (в одном ответе их обычно два)
    seconds: float
    cost: float
    prompt_tokens: int
    cached_tokens: int
    replies_without_tools: int
    errors: int
    hints_shown: int = 0  # кнопок следующего шага показано под ответами
    hints_clicked: int = 0


async def summary(session: AsyncSession, today: dt.date, now: dt.datetime) -> Summary:
    week_start = today - dt.timedelta(days=6)
    week_ago = now - dt.timedelta(days=7)

    users_total = await session.scalar(select(func.count()).select_from(User)) or 0
    users_new = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.created_at >= week_ago)
        )
        or 0
    )

    rows = (
        await session.execute(
            select(
                Activity.user_id, Activity.day, Activity.kind, Activity.name, Activity.count
            ).where(Activity.day >= week_start)
        )
    ).all()
    by_kind: Counter[str] = Counter()
    by_feature: Counter[str] = Counter()
    hints: Counter[str] = Counter()
    for row in rows:
        if row.kind in ("hint", "hint_click"):
            hints[row.kind] += row.count
        if row.kind in MESSAGE_KINDS:
            by_kind[row.kind] += row.count
        owner = None
        if row.kind == "tool":
            owner = features.owner_of(row.name)
        elif row.kind == "command":
            owner = features.stats_owner_of_command(row.name)
        elif row.kind == "menu":
            # Кнопка меню открывает тот же экран, что и команда: «Сегодня» — это /today.
            button = menu.BY_KEY.get(row.name)
            owner = features.BY_KEY.get(button.feature or "") if button else None
            owner = owner or features.stats_owner_of_command(row.name)
        if owner is not None:
            by_feature[owner.key] += row.count

    calls = (
        await session.execute(
            select(
                LlmCall.step,
                LlmCall.prompt_tokens,
                LlmCall.cached_tokens,
                LlmCall.cost,
                LlmCall.seconds,
                LlmCall.tools,
            ).where(LlmCall.created_at >= week_ago)
        )
    ).all()
    errors = (
        await session.scalar(
            select(func.count()).select_from(ErrorLog).where(ErrorLog.created_at >= week_ago)
        )
        or 0
    )
    return Summary(
        users_total=users_total,
        users_new=users_new,
        active_today=len({r.user_id for r in rows if r.day == today}),
        active_week=len({r.user_id for r in rows}),
        messages_today=sum(r.count for r in rows if r.day == today and r.kind in MESSAGE_KINDS),
        messages_week=sum(by_kind.values()),
        by_kind=dict(by_kind),
        by_feature=by_feature.most_common(),
        replies=sum(1 for c in calls if c.step == 1),
        calls=len(calls),
        seconds=sum(c.seconds for c in calls),
        cost=sum(c.cost or 0 for c in calls),
        prompt_tokens=sum(c.prompt_tokens for c in calls),
        cached_tokens=sum(c.cached_tokens for c in calls),
        replies_without_tools=sum(1 for c in calls if c.step == 1 and not c.tools),
        errors=errors,
        hints_shown=hints["hint"],
        hints_clicked=hints["hint_click"],
    )
