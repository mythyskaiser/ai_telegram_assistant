"""Инструмент настройки нижнего меню кнопок."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app import features, menu
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.menu import MenuError
from app.timeutils import utcnow

# Ключи кнопок из справочника app.menu; совпадение проверяет тест.
MenuKey = Literal[
    "today", "week", "mail", "shopping", "todo", "alarms", "habits", "news", "settings", "idea",
    "tomorrow", "evening", "summary", "notes", "dates", "memory", "contacts", "subscriptions",
    "features", "food", "friends", "waiting", "leisure", "rules", "bookings",
]  # fmt: skip
_KEYS = ", ".join(f"{button.key} — {button.title}" for button in menu.BUTTONS)


class CustomizeMenuArgs(ToolArgs):
    buttons: list[MenuKey] | None = Field(
        default=None,
        description=f"Стандартные кнопки, о которых идёт речь. Ключи: {_KEYS}.",
    )
    action: Literal["only", "add", "remove"] | None = Field(
        default=None,
        description="Что сделать с buttons: only — оставить в меню только их, в этом порядке "
        "(«оставь только Сегодня, Почту и Покупки»); add — добавить в конец; remove — убрать.",
    )
    per_row: Literal[1, 2, 3] | None = Field(
        default=None,
        description="Сколько кнопок в ряду: 1 — крупные, 2 — обычные (по умолчанию), 3 — мелкие. "
        "«Крупнее» — на одну меньше, чем сейчас; «мельче» — на одну больше.",
    )
    add_phrases: list[str] | None = Field(
        default=None,
        description="Свои кнопки-фразы: нажатие отправляет фразу ассистенту, как будто её "
        f"написал пользователь. Не больше {menu.MAX_PHRASES}, каждая до "
        f"{menu.MAX_PHRASE_LENGTH} знаков.",
    )
    remove_phrases: list[str] | None = Field(
        default=None, description="Убрать свои кнопки-фразы — по их тексту."
    )
    reset: bool | None = Field(default=None, description="true — вернуть меню как было.")


def menu_to_dict(ctx: ToolContext) -> dict[str, Any]:
    layout = menu.layout_of(ctx.user)
    active = features.active_keys(ctx.user, utcnow())
    shown, frozen = [], []
    for key in layout.keys:
        button = menu.BY_KEY[key]
        (shown if button.feature is None or button.feature in active else frozen).append(
            button.title
        )
    result: dict[str, Any] = {"per_row": layout.columns, "buttons": shown}
    if layout.phrases:
        result["own_buttons"] = list(layout.phrases)
    if frozen:
        result["not_shown_while_feature_is_frozen"] = frozen
    return result


@registry.tool(
    "customize_menu",
    """Настраивает нижнее меню кнопок: какие кнопки показывать и в каком порядке, сколько
    их в ряду (размер кнопок в Telegram зависит только от этого) и свои кнопки-фразы. «Оставь
    только Сегодня и Почту, по одной в ряд», «сделай кнопки крупнее», «добавь кнопку
    Заметки», «сделай кнопку „Курс доллара“», «верни меню как было». Передавай только то,
    что меняется; новое меню бот покажет сам.""",
)
async def customize_menu(ctx: ToolContext, args: CustomizeMenuArgs) -> dict[str, Any]:
    if all(getattr(args, name) is None for name in type(args).model_fields):
        raise AssistantError("не указано, что изменить в меню")
    user = ctx.user
    removed, missing = [], []
    try:
        if args.reset:
            menu.reset(user)
        if args.buttons is not None:
            if args.action == "add":
                menu.show(user, args.buttons)
            elif args.action == "remove":
                menu.hide(user, args.buttons)
            elif args.action == "only":
                menu.set_keys(user, args.buttons)
            else:
                raise AssistantError("вместе с buttons нужно передать action: only, add или remove")
        if args.per_row is not None:
            menu.set_columns(user, args.per_row)
        for phrase in args.remove_phrases or []:
            gone = menu.remove_phrase(user, phrase)
            (removed if gone else missing).append(gone or phrase)
        added = [menu.add_phrase(user, phrase) for phrase in args.add_phrases or []]
    except MenuError as exc:
        raise AssistantError(str(exc)) from exc
    await ctx.session.flush()
    result: dict[str, Any] = {"status": "updated", "menu": menu_to_dict(ctx)}
    if added:
        result["added_own_buttons"] = added
    if removed:
        result["removed_own_buttons"] = removed
    if missing:
        result["own_buttons_not_found"] = missing
    if not menu.rows(user, utcnow()):
        result["note"] = "в меню не осталось кнопок. Вернуть их можно словами или командой /menu."
    return result
