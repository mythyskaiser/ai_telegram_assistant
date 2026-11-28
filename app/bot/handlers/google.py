"""Подключение Google-аккаунта и выбор двух календарей."""

from __future__ import annotations

import contextlib
import logging
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import CalendarPickCb, calendar_pick_keyboard, connect_keyboard
from app.bot.sending import drop_keyboard, edit_or_ignore
from app.db.models import GoogleAccount, User
from app.deps import Deps
from app.errors import AssistantError
from app.google.calendar import CALENDAR_EMOJI
from app.google.oauth import SCOPE_CALENDAR, SCOPE_GMAIL, AlreadyConnected, parse_redirect
from app.services import actions

log = logging.getLogger(__name__)
router = Router(name="google")

ROLE_ADJECTIVE = {"work": "рабочим", "family": "семейным"}
ROLE_TITLE = {"work": "Рабочий", "family": "Семейный"}
NEW_CALENDAR_NAME = {"work": "Работа", "family": "Семья"}
MAX_CALENDAR_CHOICES = 20

NOT_CONFIGURED = (
    "Интеграция с Google на этом сервере не настроена: администратору бота нужно задать "
    "GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET. Списки, будильники и заметки работают и без неё."
)


@router.message(Command("connect"))
async def cmd_connect(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    if not deps.google.configured:
        await message.answer(NOT_CONFIGURED)
        return
    await send_connect_link(deps, session, user)


async def send_connect_link(deps: Deps, session: AsyncSession, user: User) -> None:
    account = await deps.google.account(session, user.id)
    url = await deps.google.oauth.begin(session, user.id)
    lines = ["<b>Подключение Google</b>"]
    if account is not None:
        lines.append(
            f"Сейчас подключён {esc(account.email or 'аккаунт')}. Повторный вход заменит его."
        )
    lines += [
        "1. Нажми кнопку ниже и разреши доступ к календарю и чтению почты.\n"
        "2. Я сам напишу сюда, когда всё получится.",
    ]
    if "ngrok" in (urlsplit(deps.google.oauth.redirect_uri).hostname or ""):
        lines.append(
            "⚠️ После входа откроется страница-предупреждение сервиса ngrok с кодом "
            "ERR_NGROK_6024. Это не ошибка: нажми на ней <b>Visit Site</b>, и подключение "
            "завершится."
        )
    lines += [
        "Если после входа браузер покажет, что страница не открывается, — скопируй адрес из "
        "адресной строки целиком и пришли его мне сообщением.",
        "<i>Письма я не читаю целиком: беру только отправителя, тему и короткий фрагмент. "
        "Отключить доступ можно в любой момент — /disconnect.</i>",
    ]
    await deps.bot.send_message(user.id, "\n\n".join(lines), reply_markup=connect_keyboard(url))


async def finish_google_connect(
    deps: Deps,
    session: AsyncSession,
    *,
    state: str,
    code: str,
    expected_user_id: int | None = None,
) -> User:
    """Завершает вход: сохраняет токены, сообщает пользователю и запускает выбор календарей.

    Вызывается и веб-обработчиком OAuth, и обработчиком присланного вручную адреса.
    """
    account = await deps.google.oauth.complete(
        session, state=state, code=code, expected_user_id=expected_user_id
    )
    user = await session.get(User, account.user_id)
    assert user is not None
    try:
        await _announce_connected(deps, session, user, account)
    except TelegramAPIError as exc:
        # Вход уже состоялся и сохранён; не дошедшее сообщение не делает его неудачным.
        log.warning("не удалось сообщить пользователю %s о подключении Google: %s", user.id, exc)
    return user


async def _announce_connected(
    deps: Deps, session: AsyncSession, user: User, account: GoogleAccount
) -> None:
    text = f"✅ Google подключён: <b>{esc(account.email or 'аккаунт')}</b>"
    granted = set(account.scopes.split())
    if granted and SCOPE_GMAIL not in granted:
        text += "\n⚠️ Доступ к почте не выдан — письма показать не смогу."
    if granted and SCOPE_CALENDAR not in granted:
        text += "\n⚠️ Доступ к календарю не выдан — повтори /connect и отметь оба разрешения."
        await deps.bot.send_message(user.id, text)
        return
    await deps.bot.send_message(user.id, text)
    try:
        await ask_calendar(deps, session, user, "work")
    except AssistantError as exc:
        await deps.bot.send_message(
            user.id, f"Не удалось получить список календарей: {esc(exc)}\nПопробуй /calendars."
        )


async def ask_calendar(deps: Deps, session: AsyncSession, user: User, role: str) -> None:
    """Предлагает выбрать календарь на роль `role` («work» или «family»)."""
    service = await deps.google.calendar(session, user, require_both=False)
    calendars = await service.list_calendars()
    if role == "family":
        calendars = [c for c in calendars if c["id"] != user.work_calendar_id]
    calendars = calendars[:MAX_CALENDAR_CHOICES]
    action = await actions.create(
        session, user.id, "pick_calendar", {"role": role, "calendars": calendars}
    )
    step = 1 if role == "work" else 2
    text = (
        f"{CALENDAR_EMOJI[role]} <b>Шаг {step} из 2.</b> Какой календарь считать "
        f"{ROLE_ADJECTIVE[role]}?"
    )
    if role == "work":
        text += "\n\n<i>Календарей должно быть два разных: рабочий и семейный.</i>"
    await deps.bot.send_message(
        user.id,
        text,
        reply_markup=calendar_pick_keyboard(action.id, calendars, NEW_CALENDAR_NAME[role]),
    )


@router.message(Command("calendars"))
async def cmd_calendars(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    try:
        await ask_calendar(deps, session, user, "work")
    except AssistantError as exc:
        await message.answer(esc(exc))


@router.callback_query(CalendarPickCb.filter())
async def on_calendar_pick(
    query: CallbackQuery,
    callback_data: CalendarPickCb,
    deps: Deps,
    session: AsyncSession,
    user: User,
) -> None:
    action = await actions.pop(session, callback_data.action_id, user.id, "pick_calendar")
    if action is None:
        await drop_keyboard(query)
        await query.answer("Кнопки устарели. Начни заново: /calendars", show_alert=True)
        return
    role: str = action.payload["role"]
    choices: list[dict] = action.payload["calendars"]
    try:
        if callback_data.index == -1:
            service = await deps.google.calendar(session, user, require_both=False)
            chosen = await service.create_calendar(NEW_CALENDAR_NAME[role])
        elif 0 <= callback_data.index < len(choices):
            chosen = choices[callback_data.index]
        else:
            await query.answer("Не нашёл такой календарь", show_alert=True)
            return
    except AssistantError as exc:
        await query.answer(str(exc)[:200], show_alert=True)
        return

    if role == "work":
        user.work_calendar_id, user.work_calendar_name = chosen["id"], chosen["name"]
        # Семейный выбирается заново следующим шагом: он не может совпадать с рабочим.
        user.family_calendar_id = user.family_calendar_name = None
    else:
        user.family_calendar_id, user.family_calendar_name = chosen["id"], chosen["name"]
    await session.flush()
    await edit_or_ignore(
        query, f"{CALENDAR_EMOJI[role]} {ROLE_TITLE[role]} календарь: <b>{esc(chosen['name'])}</b>"
    )
    await query.answer()

    if role == "work":
        try:
            await ask_calendar(deps, session, user, "family")
        except AssistantError as exc:
            await deps.bot.send_message(user.id, esc(exc))
    else:
        await deps.bot.send_message(
            user.id,
            "🎉 Готово! Теперь можно спрашивать: «что у меня сегодня?», «есть новые письма?» "
            "или записывать события: «запиши ужин с семьёй в пятницу в 19:00».\n\n"
            "За 30 минут до каждого события я пришлю напоминание — изменить можно в /settings.",
        )


@router.message(Command("disconnect"))
async def cmd_disconnect(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    removed = await disconnect_google(deps, session, user)
    await message.answer(
        "🔌 Google отключён, токены удалены. Подключить снова — /connect."
        if removed
        else "Google и так не подключён. Подключить — /connect."
    )


async def disconnect_google(deps: Deps, session: AsyncSession, user: User) -> bool:
    removed = await deps.google.oauth.disconnect(session, user.id)
    user.work_calendar_id = user.work_calendar_name = None
    user.family_calendar_id = user.family_calendar_name = None
    return removed


@router.message(F.text.func(lambda text: parse_redirect(text) is not None))
async def on_redirect_pasted(
    message: Message, deps: Deps, session: AsyncSession, user: User
) -> None:
    """Запасной путь входа: пользователь прислал адрес, на который его вернул Google."""
    parsed = parse_redirect(message.text or "")
    assert parsed is not None
    state, code = parsed
    # Код авторизации одноразовый, но в переписке ему всё равно не место.
    with contextlib.suppress(TelegramAPIError):
        await message.delete()
    try:
        await finish_google_connect(deps, session, state=state, code=code, expected_user_id=user.id)
    except AlreadyConnected:
        await message.answer("✅ Google уже подключён, повторять не нужно.")
    except AssistantError as exc:
        await message.answer(esc(exc))
