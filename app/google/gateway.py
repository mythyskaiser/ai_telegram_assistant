"""Точка входа в интеграции Google для остального приложения."""

from __future__ import annotations

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import GoogleAccount, User
from app.errors import CalendarsNotConfigured, GoogleNotConfigured, GoogleNotConnected
from app.google.calendar import CalendarService
from app.google.client import GoogleClient
from app.google.gmail import GmailService
from app.google.oauth import GoogleOAuth
from app.services.users import tz_of


class GoogleGateway:
    """Создаёт сервисы календаря и почты, привязанные к пользователю и сессии БД."""

    def __init__(self, oauth: GoogleOAuth, http: httpx.AsyncClient) -> None:
        self.oauth = oauth
        self._http = http

    @property
    def configured(self) -> bool:
        return self.oauth.configured

    async def account(self, session: AsyncSession, user_id: int) -> GoogleAccount | None:
        return await self.oauth.account(session, user_id)

    def client(self, session: AsyncSession, user_id: int) -> GoogleClient:
        if not self.configured:
            raise GoogleNotConfigured()

        async def get_token(force_refresh: bool) -> str:
            return await self.oauth.access_token(session, user_id, force_refresh=force_refresh)

        return GoogleClient(self._http, get_token)

    async def _require_account(self, session: AsyncSession, user_id: int) -> None:
        if not self.configured:
            raise GoogleNotConfigured()
        if await self.account(session, user_id) is None:
            raise GoogleNotConnected()

    async def calendar(
        self, session: AsyncSession, user: User, *, require_both: bool = True
    ) -> CalendarService:
        """Сервис календарей. По умолчанию требует, чтобы оба календаря были выбраны."""
        await self._require_account(session, user.id)
        calendars = user.calendars
        if require_both and len(calendars) < 2:
            raise CalendarsNotConfigured()
        return CalendarService(self.client(session, user.id), calendars, tz_of(user))

    async def gmail(self, session: AsyncSession, user: User) -> GmailService:
        await self._require_account(session, user.id)
        return GmailService(self.client(session, user.id), tz_of(user))
