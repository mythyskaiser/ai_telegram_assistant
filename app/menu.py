"""Нижнее меню: какие кнопки бывают и как человек собирает из них своё.

Кнопка нижнего меню отправляет боту свой текст обычным сообщением. Стандартные кнопки
открывают экраны бота, а «свои» — это фразы, которые уходят ассистенту так, будто человек
набрал их сам: «Что у меня завтра?», «Курс доллара».

Размер кнопки в Telegram задать нельзя: он зависит от того, сколько кнопок в ряду. Одна в
ряду — крупная, три — мелкие. Поэтому «размер» здесь — это число кнопок в ряду.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass

from app import features
from app.db.models import User


@dataclass(frozen=True)
class MenuButton:
    key: str
    label: str  # текст кнопки: по нему бот узнаёт нажатие
    feature: str | None = None  # функция, которой принадлежит кнопка: у замороженной её нет
    screen: str | None = None  # экран, который открывает кнопка без собственного обработчика

    @property
    def title(self) -> str:
        """Название без значка — так кнопку называют в тексте: «Сегодня»."""
        return self.label.split(" ", 1)[1]


BUTTONS: tuple[MenuButton, ...] = (
    MenuButton("today", "📅 Сегодня"),
    MenuButton("week", "🗓 Неделя", "calendar"),
    MenuButton("mail", "📬 Почта", "mail"),
    MenuButton("shopping", "🛒 Покупки", "shopping"),
    MenuButton("todo", "✅ Дела", "todo"),
    MenuButton("alarms", "⏰ Будильники", "alarms"),
    MenuButton("habits", "🔥 Привычки", "habits"),
    MenuButton("news", "📰 Новости", "news"),
    MenuButton("settings", "⚙️ Настройки"),
    MenuButton("idea", "💡 Идея"),
    # Этих кнопок в меню по умолчанию нет — человек добавляет их сам.
    MenuButton("tomorrow", "🌅 Завтра", screen="tomorrow"),
    MenuButton("evening", "🌙 Итоги дня", screen="evening"),
    MenuButton("summary", "📊 Итоги недели", screen="summary"),
    MenuButton("notes", "📝 Заметки", "notes", screen="notes"),
    MenuButton("dates", "🎂 Даты", "dates", screen="dates"),
    MenuButton("memory", "🧠 Обо мне", "memory", screen="memory"),
    MenuButton("contacts", "✉️ Отправители", "contacts", screen="contacts"),
    MenuButton("subscriptions", "🔎 Сводки", "web", screen="subscriptions"),
    MenuButton("features", "🧩 Функции", screen="features"),
    MenuButton("food", "🍽 Калории", "calories", screen="food"),
    MenuButton("friends", "🤝 Друзья", "friends", screen="friends"),
    MenuButton("waiting", "⏳ Жду ответа", "waiting", screen="waiting"),
    MenuButton("leisure", "🛋 Чем заняться", "leisure", screen="leisure"),
    MenuButton("rules", "⚡ Правила", "rules", screen="rules"),
    MenuButton("bookings", "💈 Мои записи", "booking", screen="bookings"),
)
BY_KEY: dict[str, MenuButton] = {button.key: button for button in BUTTONS}
BY_LABEL: dict[str, MenuButton] = {button.label: button for button in BUTTONS}

DEFAULT_KEYS: tuple[str, ...] = (
    "today", "week", "mail", "shopping", "todo", "alarms", "habits", "news", "settings", "idea",
)  # fmt: skip
DEFAULT_COLUMNS = 2
COLUMN_CHOICES = (1, 2, 3)
# Своих кнопок-фраз немного: каждая занимает место в меню, которое всегда на экране.
MAX_PHRASES = 4
MAX_PHRASE_LENGTH = 40


class MenuError(ValueError):
    """Меню нельзя изменить так, как просят; текст ошибки — для человека."""


@dataclass(frozen=True)
class Layout:
    """Меню человека: стандартные кнопки по порядку, число кнопок в ряду и свои фразы."""

    keys: tuple[str, ...] = DEFAULT_KEYS
    columns: int = DEFAULT_COLUMNS
    phrases: tuple[str, ...] = ()

    @property
    def is_default(self) -> bool:
        return self == Layout()


def layout_of(user: User) -> Layout:
    stored = user.menu_layout
    if not stored:
        return Layout()
    columns = stored.get("columns")
    return Layout(
        keys=tuple(key for key in stored.get("keys", DEFAULT_KEYS) if key in BY_KEY),
        columns=columns if columns in COLUMN_CHOICES else DEFAULT_COLUMNS,
        phrases=tuple(stored.get("phrases", ()))[:MAX_PHRASES],
    )


def _store(user: User, layout: Layout) -> None:
    # Меню по умолчанию не хранится: новые стандартные кнопки появятся у таких людей сами.
    user.menu_layout = (
        None
        if layout.is_default
        else {
            "keys": list(layout.keys),
            "columns": layout.columns,
            "phrases": list(layout.phrases),
        }
    )


def _checked(keys: Iterable[str]) -> list[str]:
    result: list[str] = []
    for key in keys:
        if key not in BY_KEY:
            raise MenuError(f"нет такой кнопки: {key}")
        if key not in result:
            result.append(key)
    return result


def set_keys(user: User, keys: Iterable[str]) -> None:
    """Оставляет в меню только эти стандартные кнопки, в этом порядке."""
    layout = layout_of(user)
    _store(user, Layout(tuple(_checked(keys)), layout.columns, layout.phrases))


def show(user: User, keys: Iterable[str]) -> None:
    """Добавляет стандартные кнопки в конец меню."""
    layout = layout_of(user)
    added = [key for key in _checked(keys) if key not in layout.keys]
    _store(user, Layout((*layout.keys, *added), layout.columns, layout.phrases))


def hide(user: User, keys: Iterable[str]) -> None:
    layout = layout_of(user)
    gone = set(_checked(keys))
    kept = tuple(key for key in layout.keys if key not in gone)
    _store(user, Layout(kept, layout.columns, layout.phrases))


def set_columns(user: User, columns: int) -> None:
    if columns not in COLUMN_CHOICES:
        raise MenuError("в ряду может быть одна, две или три кнопки")
    layout = layout_of(user)
    _store(user, Layout(layout.keys, columns, layout.phrases))


def _same(left: str, right: str) -> bool:
    return left.casefold().replace("ё", "е") == right.casefold().replace("ё", "е")


def add_phrase(user: User, text: str) -> str:
    """Добавляет свою кнопку-фразу и возвращает её в том виде, в каком она сохранена."""
    phrase = " ".join(text.split()).strip("«»\"'„“")
    if not phrase:
        raise MenuError("пустая фраза для кнопки")
    if len(phrase) > MAX_PHRASE_LENGTH:
        raise MenuError(
            f"фраза для кнопки длиннее {MAX_PHRASE_LENGTH} знаков — на кнопке она не поместится"
        )
    for button in BUTTONS:
        if _same(phrase, button.label) or _same(phrase, button.title):
            raise MenuError(
                f"кнопка «{button.title}» есть среди стандартных — её можно просто добавить в меню"
            )
    layout = layout_of(user)
    if any(_same(phrase, existing) for existing in layout.phrases):
        raise MenuError(f"кнопка «{phrase}» уже есть")
    if len(layout.phrases) >= MAX_PHRASES:
        raise MenuError(f"своих кнопок может быть не больше {MAX_PHRASES} — сначала убери лишнюю")
    _store(user, Layout(layout.keys, layout.columns, (*layout.phrases, phrase)))
    return phrase


def remove_phrase(user: User, text: str) -> str | None:
    """Убирает свою кнопку по её тексту. Возвращает убранную фразу или None, если такой нет."""
    wanted = " ".join(text.split()).strip("«»\"'„“")
    layout = layout_of(user)
    for phrase in layout.phrases:
        if _same(phrase, wanted):
            kept = tuple(item for item in layout.phrases if item != phrase)
            _store(user, Layout(layout.keys, layout.columns, kept))
            return phrase
    return None


def reset(user: User) -> None:
    """Возвращает меню по умолчанию."""
    user.menu_layout = None


def labels(user: User, now: dt.datetime) -> list[str]:
    """Тексты кнопок меню по порядку. Кнопки замороженных функций в меню не попадают."""
    layout = layout_of(user)
    active = features.active_keys(user, now)
    shown = [
        BY_KEY[key].label
        for key in layout.keys
        if BY_KEY[key].feature is None or BY_KEY[key].feature in active
    ]
    return [*shown, *layout.phrases]


def rows(user: User, now: dt.datetime) -> list[list[str]]:
    """Ряды кнопок меню. Пустой список — человек убрал все кнопки."""
    shown = labels(user, now)
    columns = layout_of(user).columns
    return [shown[index : index + columns] for index in range(0, len(shown), columns)]
