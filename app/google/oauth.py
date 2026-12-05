"""OAuth 2.0 для Google: получение, хранение и обновление токенов пользователей."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import logging
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import GoogleAccount, OAuthState
from app.errors import (
    AssistantError,
    GoogleAccessLost,
    GoogleNotConfigured,
    GoogleNotConnected,
)
from app.timeutils import utcnow

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"

SCOPE_CALENDAR = "https://www.googleapis.com/auth/calendar"
# Только чтение почты. Письма запрашиваются в формате metadata, тела не скачиваются вовсе.
SCOPE_GMAIL = "https://www.googleapis.com/auth/gmail.readonly"
SCOPES = (SCOPE_CALENDAR, SCOPE_GMAIL)

STATE_TTL = dt.timedelta(minutes=15)
# Токен обновляется заранее, чтобы не истечь посреди запроса.
EXPIRY_MARGIN = dt.timedelta(seconds=60)


class _TokenRejected(Exception):
    """Google отклонил код авторизации или refresh-токен."""

    def __init__(self, error: str) -> None:
        self.error = error
        super().__init__(error)


class AlreadyConnected(AssistantError):
    """Вход по этой ссылке уже завершён: адрес возврата запросили повторно."""

    def __init__(self, user_id: int) -> None:
        self.user_id = user_id
        super().__init__("Вход уже выполнен: Google подключён.")


class TokenCipher:
    """Шифрование токенов перед записью в БД."""

    def __init__(self, key: str) -> None:
        try:
            self._fernet = Fernet(key.encode())
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY должен быть ключом Fernet. Сгенерировать: "
                'python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            ) from exc

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        return self._fernet.decrypt(value.encode()).decode()


def parse_redirect(text: str | None) -> tuple[str, str] | None:
    """Достаёт (state, code) из адреса, на который Google вернул пользователя.

    Нужно для запасного сценария: если браузер пользователя не может открыть адрес
    возврата (бот запущен на другом компьютере), адрес можно прислать боту сообщением.
    """
    text = (text or "").strip()
    if not text.lower().startswith(("http://", "https://")) or " " in text:
        return None
    query = parse_qs(urlsplit(text).query)
    state, code = query.get("state", [""])[0], query.get("code", [""])[0]
    return (state, code) if state and code else None


class GoogleOAuth:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        http: httpx.AsyncClient,
        cipher: TokenCipher,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._http = http
        self._cipher = cipher
        # Завершения входа идут по одному: параллельный повтор того же запроса дождётся
        # первого и увидит, что вход уже выполнен, а не попытается обменять код второй раз.
        self._complete_lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._client_id and self._client_secret)

    async def begin(self, session: AsyncSession, user_id: int) -> str:
        """Создаёт одноразовый state и возвращает ссылку для входа в Google."""
        if not self.configured:
            raise GoogleNotConfigured()
        await session.execute(
            delete(OAuthState).where(
                (OAuthState.user_id == user_id) | (OAuthState.created_at < utcnow() - STATE_TTL)
            )
        )
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        session.add(OAuthState(state=state, user_id=user_id, code_verifier=verifier))
        await session.flush()
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        params = {
            "client_id": self._client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            # offline + consent: Google гарантированно выдаёт refresh-токен.
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def complete(
        self,
        session: AsyncSession,
        *,
        state: str,
        code: str,
        expected_user_id: int | None = None,
    ) -> GoogleAccount:
        """Меняет код авторизации на токены и сохраняет их для пользователя из state.

        Результат фиксируется в БД здесь же. Повторный вызов с тем же state поднимает
        `AlreadyConnected`.
        """
        if not self.configured:
            raise GoogleNotConfigured()
        async with self._complete_lock:
            row = await session.get(OAuthState, state)
            if row is None or utcnow() - row.created_at > STATE_TTL:
                raise AssistantError("Ссылка для входа устарела. Запроси новую командой /connect.")
            if expected_user_id is not None and row.user_id != expected_user_id:
                raise AssistantError("Эта ссылка была выдана другому пользователю.")
            if row.completed_at is not None:
                raise AlreadyConnected(row.user_id)
            account = await self._exchange(session, row.user_id, code, row.code_verifier)
            row.completed_at = utcnow()
            await session.commit()
            return account

    async def _exchange(
        self, session: AsyncSession, user_id: int, code: str, verifier: str
    ) -> GoogleAccount:
        try:
            payload = await self._token_request(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": verifier,
                }
            )
        except _TokenRejected as exc:
            raise AssistantError(
                f"Google не принял код авторизации ({exc.error}). Попробуй /connect ещё раз."
            ) from exc
        refresh_token = payload.get("refresh_token")
        if not refresh_token:
            raise AssistantError(
                "Google не выдал долгосрочный токен. Отзови доступ приложения на "
                "myaccount.google.com/permissions и повтори /connect."
            )

        access_token = payload["access_token"]
        account = await session.get(GoogleAccount, user_id)
        if account is None:
            account = GoogleAccount(user_id=user_id, refresh_token="")
            session.add(account)
        account.refresh_token = self._cipher.encrypt(refresh_token)
        account.access_token = self._cipher.encrypt(access_token)
        account.access_expires_at = utcnow() + dt.timedelta(
            seconds=int(payload.get("expires_in", 3600))
        )
        account.scopes = payload.get("scope", "")
        account.connected_at = utcnow()
        account.email = await self._fetch_email(access_token)
        await session.flush()
        return account

    async def account(self, session: AsyncSession, user_id: int) -> GoogleAccount | None:
        return await session.get(GoogleAccount, user_id)

    async def access_token(
        self, session: AsyncSession, user_id: int, *, force_refresh: bool = False
    ) -> str:
        """Действующий access-токен пользователя; при необходимости обновляет его."""
        if not self.configured:
            raise GoogleNotConfigured()
        account = await session.get(GoogleAccount, user_id)
        if account is None:
            raise GoogleNotConnected()
        try:
            fresh = (
                account.access_token is not None
                and account.access_expires_at is not None
                and account.access_expires_at - utcnow() > EXPIRY_MARGIN
            )
            if fresh and not force_refresh:
                return self._cipher.decrypt(account.access_token)  # type: ignore[arg-type]
            refresh_token = self._cipher.decrypt(account.refresh_token)
        except InvalidToken:
            await session.delete(account)
            await session.flush()
            raise GoogleAccessLost(
                "Сохранённые токены Google не удалось расшифровать (сменился ключ шифрования)."
            ) from None

        try:
            payload = await self._token_request(
                {"grant_type": "refresh_token", "refresh_token": refresh_token}
            )
        except _TokenRejected as exc:
            if exc.error != "invalid_grant":
                # Например, invalid_client: неверно настроен сам бот,
                # токены пользователя здесь ни при чём.
                raise AssistantError(f"Google отклонил обновление токена: {exc.error}.") from exc
            # invalid_grant: пользователь отозвал доступ либо токен истёк
            # (у приложений в статусе Testing он живёт 7 дней).
            await session.delete(account)
            await session.flush()
            raise GoogleAccessLost("Доступ к Google отозван или истёк.") from None
        account.access_token = self._cipher.encrypt(payload["access_token"])
        account.access_expires_at = utcnow() + dt.timedelta(
            seconds=int(payload.get("expires_in", 3600))
        )
        await session.flush()
        return payload["access_token"]

    async def disconnect(self, session: AsyncSession, user_id: int) -> bool:
        """Отзывает доступ в Google и удаляет токены. False, если аккаунт не был подключён."""
        account = await session.get(GoogleAccount, user_id)
        if account is None:
            return False
        try:
            token = self._cipher.decrypt(account.refresh_token)
            await self._http.post(REVOKE_URL, data={"token": token})
        except (InvalidToken, httpx.HTTPError) as exc:
            log.warning("не удалось отозвать токен Google у пользователя %s: %s", user_id, exc)
        await session.delete(account)
        await session.flush()
        return True

    async def _token_request(self, data: dict[str, str]) -> dict:
        try:
            response = await self._http.post(
                TOKEN_URL,
                data={
                    **data,
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
        except httpx.HTTPError as exc:
            raise AssistantError(f"Не удалось связаться с Google: {exc}") from exc
        if response.status_code in (400, 401):
            try:
                error = str(response.json().get("error", "unknown_error"))
            except ValueError:
                error = "unknown_error"
            log.info("Google отклонил запрос токена: %s", error)
            raise _TokenRejected(error)
        if response.status_code >= 400:
            raise AssistantError(f"Google вернул ошибку {response.status_code} при выдаче токена.")
        return response.json()

    async def _fetch_email(self, access_token: str) -> str | None:
        try:
            response = await self._http.get(
                GMAIL_PROFILE_URL, headers={"Authorization": f"Bearer {access_token}"}
            )
            if response.status_code == 200:
                return response.json().get("emailAddress")
        except httpx.HTTPError:
            pass
        return None
