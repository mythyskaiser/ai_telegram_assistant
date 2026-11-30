"""Списки покупок и дел.

Обе таблицы устроены одинаково, поэтому логика общая, а вид списка задаётся параметром `kind`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ShoppingItem, TodoItem
from app.timeutils import utcnow

ListKind = Literal["shopping", "todo"]
Item = ShoppingItem | TodoItem

_MODELS: dict[str, type[ShoppingItem] | type[TodoItem]] = {
    "shopping": ShoppingItem,
    "todo": TodoItem,
}


@dataclass(frozen=True)
class NewItem:
    title: str
    quantity: str | None = None  # только для покупок
    due_date: dt.date | None = None  # только для дел


@dataclass
class AddResult:
    added: list[Item] = field(default_factory=list)
    existing: list[Item] = field(default_factory=list)


@dataclass
class Resolution:
    """Результат поиска позиций по id и названиям."""

    found: list[Item] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    ambiguous: dict[str, list[Item]] = field(default_factory=dict)


def normalize(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def clean_title(text: str) -> str:
    text = " ".join(text.split())
    return text[:1].upper() + text[1:]


def _stem(word: str) -> str:
    """Грубо отбрасывает окончание, чтобы «хлеба» находило «хлеб», а «яйца» — «яйцо»."""
    if len(word) > 5:
        return word[:-2]
    if len(word) > 3:
        return word[:-1]
    return word


def matches_title(query: str, title: str) -> bool:
    title_words = title.split()
    return all(any(tw.startswith(_stem(qw)) for tw in title_words) for qw in query.split())


async def get_items(
    session: AsyncSession,
    user_id: int,
    kind: ListKind,
    *,
    include_done: bool = False,
    include_hidden: bool = False,
) -> list[Item]:
    """Сначала невыполненные в порядке добавления, затем выполненные.

    `include_hidden` — вместе с отмеченными позициями, которые человек уже убрал из списка:
    они нужны только итогам дня и недели.
    """
    model = _MODELS[kind]
    stmt = select(model).where(model.user_id == user_id)
    if not include_done:
        stmt = stmt.where(model.is_done.is_(False))
    if not include_hidden:
        stmt = stmt.where(model.hidden.is_(False))
    stmt = stmt.order_by(model.is_done, model.id)
    return list((await session.scalars(stmt)).all())


async def add_items(
    session: AsyncSession, user_id: int, kind: ListKind, items: Sequence[NewItem]
) -> AddResult:
    """Добавляет позиции. Уже имеющиеся невыполненные не дублируются, а уточняются."""
    model = _MODELS[kind]
    open_items = {normalize(i.title): i for i in await get_items(session, user_id, kind)}
    result = AddResult()
    for new in items:
        title = clean_title(new.title)
        if not title:
            continue
        key = normalize(title)
        current = open_items.get(key)
        if current is not None:
            if isinstance(current, ShoppingItem) and new.quantity:
                current.quantity = new.quantity.strip()
            if isinstance(current, TodoItem) and new.due_date:
                current.due_date = new.due_date
            if current not in result.added and current not in result.existing:
                result.existing.append(current)
            continue
        if model is ShoppingItem:
            item: Item = ShoppingItem(
                user_id=user_id, title=title[:255], quantity=(new.quantity or "").strip() or None
            )
        else:
            item = TodoItem(user_id=user_id, title=title[:255], due_date=new.due_date)
        session.add(item)
        open_items[key] = item
        result.added.append(item)
    await session.flush()
    return result


async def resolve(
    session: AsyncSession,
    user_id: int,
    kind: ListKind,
    *,
    ids: Iterable[int] = (),
    names: Iterable[str] = (),
    include_done: bool = False,
) -> Resolution:
    """Находит позиции по id и/или названиям.

    Название сопоставляется сначала точно, затем по началу слов без окончаний. Если под
    название подходит несколько позиций, оно попадает в `ambiguous` и ничего не выбирается.
    """
    items = await get_items(session, user_id, kind, include_done=include_done)
    by_id = {item.id: item for item in items}
    result = Resolution()

    def take(item: Item) -> None:
        if item not in result.found:
            result.found.append(item)

    for item_id in ids:
        if item_id in by_id:
            take(by_id[item_id])
        else:
            result.missing.append(f"id={item_id}")

    for name in names:
        query = normalize(name)
        if not query:
            continue
        exact = [i for i in items if normalize(i.title) == query]
        candidates = exact or [i for i in items if matches_title(query, normalize(i.title))]
        if len(candidates) == 1:
            take(candidates[0])
        elif candidates:
            result.ambiguous[name] = candidates
        else:
            result.missing.append(name)
    return result


def set_done(items: Iterable[Item], done: bool = True) -> None:
    for item in items:
        item.is_done = done
        item.done_at = utcnow() if done else None


async def toggle(session: AsyncSession, user_id: int, kind: ListKind, item_id: int) -> Item | None:
    item = await session.get(_MODELS[kind], item_id)
    if item is None or item.user_id != user_id:
        return None
    set_done([item], not item.is_done)
    return item


async def remove(session: AsyncSession, items: Iterable[Item]) -> None:
    for item in items:
        await session.delete(item)
    await session.flush()


async def clear_done(session: AsyncSession, user_id: int, kind: ListKind) -> int:
    """Убирает отмеченные позиции из списка. Возвращает их число.

    Позиции не удаляются, а прячутся: по ним считаются итоги дня и недели. Насовсем их
    убирает ежедневная уборка, когда им исполняется месяц.
    """
    model = _MODELS[kind]
    result = await session.execute(
        update(model)
        .where(model.user_id == user_id, model.is_done.is_(True), model.hidden.is_(False))
        .values(hidden=True)
    )
    return result.rowcount or 0


async def purge_old_done(session: AsyncSession, older_than: dt.datetime) -> int:
    """Удаляет давно выполненные позиции у всех пользователей."""
    total = 0
    for model in _MODELS.values():
        result = await session.execute(
            delete(model).where(model.is_done.is_(True), model.done_at < older_than)
        )
        total += result.rowcount or 0
    return total
