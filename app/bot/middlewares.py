"""Промежуточный слой: сессия БД, пользователь и проверка доступа для каждого обновления."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from app.deps import Deps
from app.services import users

log = logging.getLogger(__name__)

ACCESS_DENIED = "Этот бот работает только для приглашённых пользователей."


class ContextMiddleware(BaseMiddleware):
    """Кладёт в обработчики `session`, `user` и `deps`.

    Пользователь создаётся при первом обращении. Изменения обработчика фиксируются после
    его успешного завершения и откатываются при ошибке.
    """

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = data.get("event_from_user")
        if tg_user is None or tg_user.is_bot:
            return None

        settings = self._deps.settings
        allowed = settings.allowed_user_ids
        # Разработчики проходят всегда: иначе они не смогли бы отвечать на идеи пользователей.
        if allowed and tg_user.id not in allowed and tg_user.id not in settings.admin_user_ids:
            await _deny(event, tg_user.id)
            return None

        async with self._deps.db.session() as session:
            user, created = await users.get_or_create(
                session,
                tg_user.id,
                first_name=tg_user.first_name,
                username=tg_user.username,
                default_timezone=self._deps.settings.default_timezone,
            )
            await session.commit()
            if created:
                log.info("новый пользователь %s", tg_user.id)
            data.update(session=session, user=user, deps=self._deps)
            try:
                result = await handler(event, data)
            except Exception:
                await session.rollback()
                raise
            await session.commit()
            return result


async def _deny(event: TelegramObject, user_id: int) -> None:
    if not isinstance(event, Update):
        return
    if isinstance(event.message, Message):
        # С ID владельцу бота проще добавить человека в список приглашённых.
        await event.message.answer(f"{ACCESS_DENIED}\n\nТвой Telegram ID: <code>{user_id}</code>")
    elif isinstance(event.callback_query, CallbackQuery):
        await event.callback_query.answer(ACCESS_DENIED, show_alert=True)
