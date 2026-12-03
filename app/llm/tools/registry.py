"""Реестр инструментов LLM.

Инструмент — асинхронная функция `(ctx, args)`, где `args` — модель pydantic. Из модели
строится JSON-схема для LLM, по ней же проверяются аргументы, которые прислала модель.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any, get_type_hints
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels import ChannelReader
from app.db.models import User
from app.dgis import DgisClient
from app.errors import AssistantError
from app.google.gateway import GoogleGateway
from app.services.users import now_for, tz_of
from app.weather import WeatherService
from app.yclients import YclientsClient

log = logging.getLogger(__name__)


class ToolArgs(BaseModel):
    """Базовый класс аргументов: лишние поля от модели отклоняются."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _blank_is_missing(cls, data: Any) -> Any:
        """Модели, обязанные заполнить каждое поле, шлют «» там, где сказать нечего."""
        if isinstance(data, dict):
            return {
                k: (None if isinstance(v, str) and not v.strip() else v) for k, v in data.items()
            }
        return data


class NoArgs(ToolArgs):
    pass


@dataclass(frozen=True)
class Confirmation:
    """Запрос подтверждения, который бот покажет пользователю кнопками."""

    action_id: str
    text: str
    yes_label: str = "🗑 Да, отменить"
    no_label: str = "Нет, оставить"


@dataclass(frozen=True)
class PortionQuestion:
    """Вопрос «какую часть блюда записать»: бот покажет его с кнопками выбора."""

    action_id: str
    text: str


@dataclass(frozen=True)
class SavedFact:
    """Факт, который ассистент только что запомнил: бот сообщит об этом и даст кнопку «Забыть»."""

    fact_id: int
    text: str


@dataclass(frozen=True)
class ToolLimits:
    """Ограничения, заданные владельцем бота в настройках."""

    web_search_enabled: bool = True
    web_search_daily_limit: int = 20
    web_subscription_limit: int = 3
    news_enabled: bool = True
    news_channel_limit: int = 6
    news_daily_limit: int = 3
    places_daily_limit: int = 30


@dataclass
class ToolContext:
    """Всё, что нужно инструменту для работы от имени пользователя."""

    session: AsyncSession
    user: User
    google: GoogleGateway
    weather: WeatherService
    # Чтение публичных каналов; None — новости на этом боте выключены.
    channels: ChannelReader | None = None
    # Поиск мест в 2ГИС; None или «не настроен» — на этом боте его нет.
    places: DgisClient | None = None
    # Онлайн-запись в салоны; None или «не настроен» — на этом боте её нет.
    salons: YclientsClient | None = None
    limits: ToolLimits = field(default_factory=ToolLimits)
    confirmations: list[Confirmation] = field(default_factory=list)
    saved_facts: list[SavedFact] = field(default_factory=list)
    portion_questions: list[PortionQuestion] = field(default_factory=list)
    # Экраны, которые бот пришлёт после ответа, и просьба забыть текущий разговор.
    screens: list[str] = field(default_factory=list)
    forget_conversation: bool = False
    # Обращения к разработчикам, которые бот перешлёт им после ответа.
    feedback_ids: list[int] = field(default_factory=list)
    # Пользователь попросил сводку новостей: бот подготовит её в фоне после ответа.
    news_digest: bool = False
    # Вопросы, по которым ассистент сам запустил поиск в интернете: бот выполнит его после
    # ответа и пришлёт найденное отдельным сообщением.
    web_queries: list[str] = field(default_factory=list)
    # В этом ходе добавлены каналы для новостей: платная сводка следом сама не запускается.
    news_channels_added: bool = False
    # Найденные места: бот пришлёт их отдельными сообщениями со списком и кнопками.
    place_cards: list[str] = field(default_factory=list)
    # Для поиска «рядом со мной» нужна геопозиция: бот покажет кнопку отправки.
    location_request: bool = False
    # Для записи в салон нужен телефон: бот покажет кнопку «Поделиться номером».
    contact_request: bool = False
    # В этом ходе функцию заморозили или вернули: набор инструментов нужно собрать заново.
    features_changed: bool = False

    @property
    def tz(self) -> ZoneInfo:
        return tz_of(self.user)

    @property
    def now(self) -> dt.datetime:
        return now_for(self.user)


ToolHandler = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]
# Проверка результата инструмента: True — обычный успех, о котором нечего добавить.
PlainCheck = Callable[[dict[str, Any]], bool]

# «Ответ вместе с действием». Простым действиям бот добавляет два параметра: модель сразу
# помечает, закончена ли просьба, и пишет ответ пользователю. Если всё прошло обычным образом,
# бот отправляет этот ответ и не обращается к модели второй раз. Проверено на живой модели
# 1 декабря 2026 года: обе модели верно пометили конец в 9 просьбах из 9, включая цепочки,
# где после первого действия нужно второе. Действует только для просьбы из одного шага:
# итог просьбы из нескольких шагов модель пишет сама, видя всё сделанное.
FINISHED = "finished"
REPLY = "reply"
QUICK_PARAMS: dict[str, dict[str, Any]] = {
    FINISHED: {
        "type": "boolean",
        "description": "true — после вызовов этого шага просьба выполнена полностью; false — "
        "понадобятся ещё вызовы инструментов или уточнение у пользователя.",
    },
    REPLY: {
        "type": "string",
        "description": "Короткий ответ пользователю на случай, если вызов пройдёт успешно, — "
        "так, как будто действие уже выполнено. Нужен, только когда finished = true.",
    },
}


def plain_if(
    keys: Collection[str], *, status: str | None = None, filled: str | None = None
) -> PlainCheck:
    """Обычный успех — это результат только из ожидаемых полей.

    Любое другое поле (предупреждение, «уже было в списке», «не найдено», подсказка) значит,
    что пользователю нужно сказать больше, чем модель могла знать заранее. `status` —
    значение поля status, `filled` — поле, которое не должно быть пустым.
    """
    allowed = frozenset(keys)

    def check(result: dict[str, Any]) -> bool:
        if status is not None and result.get("status") != status:
            return False
        if not set(result) <= allowed:
            return False
        return filled is None or bool(result.get(filled))

    return check


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[ToolArgs]
    handler: ToolHandler
    # Задана — инструмент годится для «ответа вместе с действием».
    plain: PlainCheck | None = None

    def schema(self, *, quick: bool = False) -> dict[str, Any]:
        parameters = simplify_schema(self.args_model.model_json_schema())
        if quick and self.plain is not None:
            parameters = {
                **parameters,
                "properties": {**parameters.get("properties", {}), **QUICK_PARAMS},
                "required": [*parameters.get("required", []), FINISHED],
            }
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def tool(
        self, name: str, description: str, *, plain: PlainCheck | None = None
    ) -> Callable[[ToolHandler], ToolHandler]:
        """Декоратор регистрации. Модель аргументов берётся из аннотации параметра `args`.

        `plain` — проверка «обычного успеха»: с ней инструмент участвует в «ответе вместе с
        действием» (см. QUICK_PARAMS).
        """

        def decorator(handler: ToolHandler) -> ToolHandler:
            args_model = get_type_hints(handler).get("args", NoArgs)
            if name in self._tools:
                raise ValueError(f"инструмент {name} уже зарегистрирован")
            self._tools[name] = Tool(
                name, " ".join(description.split()), args_model, handler, plain
            )
            return handler

        return decorator

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def plain_check(self, name: str) -> PlainCheck | None:
        """Проверка «обычного успеха» инструмента; None — он всегда требует второго обращения."""
        tool = self._tools.get(name)
        return tool.plain if tool is not None else None

    def schemas(
        self, allowed: Collection[str] | None = None, *, quick: bool = False
    ) -> list[dict[str, Any]]:
        """Описания инструментов для модели в порядке регистрации.

        `allowed` — названия инструментов включённых функций; None — все. Порядок от набора
        не зависит: он влияет на поведение модели и на кеш запроса у провайдера. `quick` —
        добавить простым действиям параметры «ответа вместе с действием».
        """
        return [
            tool.schema(quick=quick)
            for tool in self._tools.values()
            if allowed is None or tool.name in allowed
        ]

    async def execute(
        self,
        name: str,
        raw_arguments: str | None,
        ctx: ToolContext,
        allowed: Collection[str] | None = None,
    ) -> str:
        """Выполняет инструмент и возвращает JSON-строку для LLM.

        Ошибки не пробрасываются, а возвращаются в поле `error`: модель сама объяснит
        пользователю, что случилось, или исправит аргументы и повторит вызов.
        """
        tool = self._tools.get(name)
        if tool is None:
            return _dump({"error": f"неизвестный инструмент: {name}"})
        if allowed is not None and name not in allowed:
            # Модель не получала этот инструмент, но могла вспомнить его из истории диалога.
            return _dump({"error": "эта функция сейчас выключена у пользователя"})
        try:
            raw = json.loads(raw_arguments or "{}")
            if isinstance(raw, dict):
                # Параметры «ответа вместе с действием» читает агент, инструменту они не нужны.
                raw = {key: value for key, value in raw.items() if key not in QUICK_PARAMS}
            args = tool.args_model.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return _dump({"error": f"некорректные аргументы: {_validation_text(exc)}"})

        started = time.monotonic()
        try:
            result = await tool.handler(ctx, args)
        except AssistantError as exc:
            log.info("инструмент %s: %s", name, exc)
            return _dump({"error": str(exc)})
        except Exception:
            log.exception("инструмент %s завершился с ошибкой", name)
            return _dump({"error": "внутренняя ошибка при выполнении инструмента"})
        log.info("инструмент %s выполнен за %.2f с", name, time.monotonic() - started)
        return _dump(result)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _validation_text(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'аргументы'}: {e['msg']}" for e in exc.errors()
        )
    return str(exc)


def simplify_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Приводит схему pydantic к компактному виду, который понимают все провайдеры.

    Подставляет `$ref` на место, убирает служебные `title`, а `anyOf: [X, null]` у
    необязательных полей сворачивает в `X` с типом `[..., "null"]`. Допустимость null важна:
    модели в строгом режиме заполняют каждое поле, и без неё им пришлось бы выдумывать
    значение — например, срок дела, которого пользователь не называл.
    """
    defs = schema.get("$defs", {})

    def walk(node: Any, *, is_property_map: bool = False) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        if is_property_map:
            # Здесь ключи — имена полей, а не ключевые слова схемы.
            return {name: walk(sub) for name, sub in node.items()}
        if "$ref" in node:
            target = defs[node["$ref"].rsplit("/", 1)[-1]]
            return walk({**target, **{k: v for k, v in node.items() if k != "$ref"}})
        variants = node.get("anyOf")
        if isinstance(variants, list):
            non_null = [v for v in variants if v != {"type": "null"}]
            if len(non_null) == 1 and len(non_null) < len(variants):
                rest = {k: v for k, v in node.items() if k not in ("anyOf", "default")}
                return _nullable(walk({**non_null[0], **rest}))
        result: dict[str, Any] = {}
        for key, value in node.items():
            if key in ("title", "$defs"):
                continue
            if key == "default" and value is None:
                continue
            if key == "format" and value == "date-time":
                # Время передаётся местным, без смещения. Формат date-time подталкивает
                # модель дописывать «Z», и время уезжает на разницу с UTC.
                continue
            result[key] = walk(value, is_property_map=key == "properties")
        return result

    return walk(schema)


def _nullable(node: dict[str, Any]) -> dict[str, Any]:
    kind = node.get("type")
    if isinstance(kind, str):
        node = {**node, "type": [kind, "null"]}
        if "enum" in node:
            node["enum"] = [*node["enum"], None]
    return node
