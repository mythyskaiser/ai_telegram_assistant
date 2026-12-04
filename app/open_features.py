"""Разовое включение всех функций у тех, кто уже пользуется ботом.

На сервере, когда бот обновлён и запущен:

    docker compose exec bot python -m app.open_features

Функции «по желанию» — друзья, запись в салоны, калории и вес — включаются у всех, кто есть
в базе. То, что человек заморозил сам, остаётся как есть; с ключом --unfreeze включается и
это. Никому ничего не отправляется, повторный запуск ничего не меняет. Тем, кто придёт позже,
эти функции включаются сами — по первой просьбе.
"""

from __future__ import annotations

import argparse
import asyncio

from app.config import get_settings
from app.db.base import Database
from app.services import freezing
from app.services.freezing import Opened

UNFREEZE_HINT = "docker compose exec bot python -m app.open_features --unfreeze"


def report(result: Opened, *, unfreeze_too: bool) -> str:
    """Что сделано — одними числами: кто эти люди и что у них включено, не печатается."""
    lines = [
        f"Людей в базе: {result.people}.",
        f"Функции «по желанию» включены: у {result.enabled}.",
    ]
    if unfreeze_too:
        lines.append(f"Заморозки сняты: у {result.unfrozen}.")
    elif result.left_frozen:
        lines.append(
            f"Сами заморозили часть функций: {result.left_frozen} — у них это оставлено как есть."
        )
        lines.append(f"Включить и замороженное: {UNFREEZE_HINT}")
    else:
        lines.append("Замороженных функций ни у кого нет: теперь у всех включено всё.")
    return "\n".join(lines)


async def run(database_url: str, *, unfreeze_too: bool = False) -> Opened:
    db = Database(database_url)
    try:
        async with db.session() as session:
            result = await freezing.open_for_everyone(session, unfreeze_too=unfreeze_too)
            await session.commit()
        return result
    finally:
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Включает все функции у тех, кто уже есть в базе.")
    parser.add_argument(
        "--unfreeze",
        action="store_true",
        help="включить и то, что люди заморозили сами",
    )
    args = parser.parse_args()
    result = asyncio.run(run(get_settings().database_url, unfreeze_too=args.unfreeze))
    print(report(result, unfreeze_too=args.unfreeze))


if __name__ == "__main__":
    main()
