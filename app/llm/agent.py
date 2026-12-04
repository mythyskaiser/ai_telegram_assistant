"""Агентный цикл: LLM выбирает инструменты, код их выполняет, LLM формулирует ответ."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import openai
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.channels import ChannelReader
from app.db.models import LlmCall, User
from app.dgis import DgisClient
from app.errors import LLMError
from app.files import Attachment
from app.google.gateway import GoogleGateway
from app.llm import providers, routing
from app.llm.prompts import SYSTEM_RULES, build_context
from app.llm.tier import ServiceTier
from app.llm.tools.registry import (
    FINISHED,
    QUICK_PARAMS,
    REPLY,
    Confirmation,
    PortionQuestion,
    SavedFact,
    ToolContext,
    ToolLimits,
    ToolRegistry,
)
from app.llm.usage import Step, ToolTrace, read_usage, readable_json, refused, shorten
from app.services import (
    booking,
    contacts,
    facts,
    freezing,
    friends,
    history,
    leisure,
    news,
    nutrition,
    rules,
    waiting,
)
from app.services.users import now_for
from app.timeutils import utcnow
from app.weather import WeatherService
from app.yclients import YclientsClient

log = logging.getLogger(__name__)

# Инструменты, которым нужен ключ 2ГИС.
PLACES_TOOLS = frozenset({"find_places"})

EMPTY_REPLY = "Не получилось сформулировать ответ. Попробуй переформулировать запрос."
REFUSED_REPLY = (
    "Модель отказалась отвечать: сработал её фильтр содержания. Попробуй спросить иначе. "
    "Если так теперь заканчивается любой вопрос, начни разговор заново командой /reset."
)
LLM_ATTEMPTS = 2


@dataclass(frozen=True)
class ToolCall:
    """Выполненный вызов инструмента целиком: по нему бот предлагает кнопки следующего шага."""

    name: str
    arguments: dict[str, Any]
    result: dict[str, Any]


def _as_dict(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _own_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Аргументы самого инструмента — без пометок «ответа вместе с действием»."""
    return {key: value for key, value in arguments.items() if key not in QUICK_PARAMS}


@dataclass
class AgentReply:
    text: str
    # Подтверждения, которые бот должен показать пользователю кнопками.
    confirmations: list[Confirmation] = field(default_factory=list)
    # Факты, которые ассистент запомнил в этом ходе: бот покажет их с кнопкой «Забыть».
    saved_facts: list[SavedFact] = field(default_factory=list)
    # Вопросы «какую часть блюда записать» — с кнопками выбора.
    portion_questions: list[PortionQuestion] = field(default_factory=list)
    # Готовые экраны бота, которые нужно прислать вслед за ответом.
    screens: list[str] = field(default_factory=list)
    # Обращения к разработчикам, которые нужно переслать им.
    feedback_ids: list[int] = field(default_factory=list)
    # Нужно подготовить и прислать сводку новостей из каналов.
    news_digest: bool = False
    # Вопросы, по которым нужно сразу поискать в интернете и прислать найденное.
    web_queries: list[str] = field(default_factory=list)
    # Для записи в салон не хватает телефона: нужно показать кнопку «Поделиться номером».
    contact_request: bool = False
    # Сохранённые результаты поиска мест, которые нужно показать списком с кнопками.
    place_cards: list[str] = field(default_factory=list)
    # Для поиска «рядом со мной» нужна геопозиция: нужно показать кнопку её отправки.
    location_request: bool = False
    tools_used: list[str] = field(default_factory=list)
    # Что именно сделали инструменты — с аргументами и результатами.
    calls: list[ToolCall] = field(default_factory=list)
    # Обращения к модели, из которых сложился ответ: токены, стоимость, выбранные инструменты.
    steps: list[Step] = field(default_factory=list)


NO_CAPTION = (
    "Пользователь прислал это без пояснений. Коротко скажи, что здесь, и предложи, что с этим "
    "можно сделать: добавить в календарь, в список дел или покупок, запомнить. Ничего не "
    "меняй, пока он не попросит."
)


# То же для человека с включённым дневником калорий: еду на фото записываем сразу — так
# договорено, а оценку легко поправить или убрать кнопкой под ответом.
NO_CAPTION_FOOD = (
    "Пользователь прислал это без пояснений. Если на изображении еда — оцени её и сразу запиши "
    "в дневник калорий через log_food. Иначе коротко скажи, что здесь, и предложи, что с этим "
    "можно сделать: добавить в календарь, в список дел или покупок, запомнить, — и ничего не "
    "меняй, пока он не попросит."
)


def user_content(
    text: str, attachments: Sequence[Attachment], *, food_diary: bool = False
) -> str | list[dict[str, Any]]:
    """Реплика пользователя для модели: текст и, если есть, части с изображениями и файлами.

    `food_diary` — у человека включён дневник калорий: от этого зависит, что делать с фото
    без подписи.
    """
    if not attachments:
        return text
    blocks = [text.strip() or (NO_CAPTION_FOOD if food_diary else NO_CAPTION)]
    blocks += [doc for a in attachments if (doc := a.as_text())]
    parts: list[dict[str, Any]] = [{"type": "text", "text": "\n\n".join(blocks)}]
    parts += [part for a in attachments if (part := a.content_part())]
    # Если всё содержимое текстовое, отправляем обычную строку: так поймёт любая модель.
    return parts if len(parts) > 1 else parts[0]["text"]


def user_text_for_history(text: str, attachments: Sequence[Attachment]) -> str:
    notes = [a.history_note() for a in attachments]
    return "\n\n".join([text.strip(), *notes]).strip() if notes else text


def create_llm_client(*, base_url: str, api_key: str, timeout: float) -> AsyncOpenAI:
    """Клиент для любого OpenAI-совместимого API (по умолчанию RouterAI)."""
    return AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=1)


class Agent:
    def __init__(
        self,
        client: AsyncOpenAI,
        *,
        model: str,
        registry: ToolRegistry,
        google: GoogleGateway,
        weather: WeatherService,
        channels: ChannelReader | None = None,
        salons: YclientsClient | None = None,
        places: DgisClient | None = None,
        limits: ToolLimits | None = None,
        max_tool_rounds: int = 6,
        request_timeout: float = 45.0,
        history_max_messages: int = 30,
        history_max_age: dt.timedelta = dt.timedelta(hours=3),
        strong_model: str = "",
        service_tier: ServiceTier | None = None,
        repeat_after: float = 0.0,
        quick_replies: bool = False,
        backup: providers.Backup | None = None,
    ) -> None:
        """`strong_model` — модель для сложных просьб (см. app.llm.routing); пусто — всё делает
        основная. `service_tier` — тариф провайдера. `repeat_after` — через сколько секунд
        без ответа отправить тот же запрос ещё раз; 0 — не отправлять. `quick_replies` —
        «ответ вместе с действием» (см. app.llm.tools.registry.QUICK_PARAMS). `backup` —
        запасной сервис моделей (см. app.llm.providers).
        """
        self._client = client
        self._backup = backup
        self._model = model
        self._strong_model = strong_model if strong_model and strong_model != model else ""
        self._tier = service_tier or ServiceTier()
        self._repeat_after = repeat_after
        self._quick_replies = quick_replies
        self._registry = registry
        self._google = google
        self._weather = weather
        self._channels = channels
        self._salons = salons
        self._places = places
        self._limits = limits or ToolLimits()
        self._max_tool_rounds = max_tool_rounds
        self._request_timeout = request_timeout
        self._history_max_messages = history_max_messages
        self._history_max_age = history_max_age

    @staticmethod
    async def _last_weight(session: AsyncSession, user: User) -> float | None:
        """Последний записанный вес — только тем, у кого включён дневник калорий."""
        if not features.is_on(user, "calories"):
            return None
        entry = await nutrition.latest_weight(session, user.id)
        return entry.kg if entry is not None else None

    def _allowed_tools(self, user: User) -> set[str]:
        """Инструменты включённых у человека функций — кроме тех, что на этом боте не настроены.

        Поиск мест без ключа 2ГИС модели не даётся вовсе: тогда вопросы о местах она, как и
        раньше, отправляет в поиск в интернете.
        """
        allowed = features.allowed_tools(user, utcnow())
        if self._places is None or not self._places.configured:
            allowed -= PLACES_TOOLS
        return allowed

    def _asked_to_enable(self, user: User, text: str) -> list[str]:
        """Функции «по желанию», которые человек ещё не включал, а этой просьбой попросил."""
        never = features.not_enabled(user)
        asked = []
        # Записать в салон бот может, только если у него есть ключ сервиса записи.
        can_book = self._salons is not None and self._salons.configured
        if "booking" in never and can_book and booking.is_request(text):
            asked.append("booking")
        if "calories" in never and nutrition.is_request(text):
            asked.append("calories")
        if "friends" in never and friends.is_request(text):
            asked.append("friends")
        return asked

    async def run(
        self,
        session: AsyncSession,
        user: User,
        text: str,
        attachments: Sequence[Attachment] = (),
    ) -> AgentReply:
        """Обрабатывает одну реплику пользователя и возвращает ответ ассистента.

        `attachments` — присланные вместе с репликой фото и документы.
        """
        asked = self._asked_to_enable(user, text)
        if asked:
            # Просьба, для которой нужна функция «по желанию», — это и есть согласие её
            # включить (правило 20). Модели попроще этот шаг пропускают — вместо записи в
            # салон ищут его в интернете, — поэтому функцию включает код: её инструменты есть
            # у модели с первого шага, и новому человеку ничего включать не нужно.
            await freezing.apply(session, user, unfreeze=asked)
        ctx = ToolContext(
            session=session,
            user=user,
            google=self._google,
            weather=self._weather,
            channels=self._channels,
            salons=self._salons,
            places=self._places,
            limits=self._limits,
        )
        account = await self._google.account(session, user.id)
        context = build_context(
            user,
            now_for(user),
            account,
            google_configured=self._google.configured,
            known_facts=await facts.list_all(session, user.id),
            news_channels=await news.list_channels(session, user.id),
            mail_contacts=await contacts.list_contacts(session, user.id),
            friends=await friends.list_friends(session, user.id),
            waitings=await waiting.list_open(session, user.id),
            leisure_items=await leisure.list_open(session, user.id),
            rules=await rules.list_active(session, user.id),
            salons=await booking.salons(session, user.id),
            bookings=await booking.upcoming(session, user.id),
            weight_kg=await self._last_weight(session, user),
        )
        if asked:
            # Модель видит функцию уже включённой и иначе ответила бы «она у тебя уже есть».
            titles = ", ".join(f"«{features.BY_KEY[key].title}»" for key in asked)
            context += f"\nТолько что, по этой просьбе, включено: {titles}."
        past = await history.load(
            session,
            user.id,
            max_messages=self._history_max_messages,
            max_age=self._history_max_age,
        )
        # В модель реплика уходит вместе с вложениями, а в историю — только текстом: картинки
        # и длинные документы в БД не хранятся.
        turn: list[dict[str, Any]] = [
            {"role": "user", "content": user_text_for_history(text, attachments)}
        ]
        request = {
            "role": "user",
            "content": user_content(
                text, attachments, food_diary=features.is_on(user, "calories", utcnow())
            ),
        }
        # Правила неизменны, а контекст (время, настройки, факты) идёт последним, после
        # реплики пользователя: так начало запроса совпадает у всех и всегда, и провайдер
        # берёт его из кеша. Ставить контекст сразу за правилами нельзя — см. app.llm.prompts.
        messages = [
            {"role": "system", "content": SYSTEM_RULES},
            *past,
            request,
            {"role": "system", "content": context},
        ]
        # Модель получает инструменты только тех функций, которые у человека включены.
        allowed = self._allowed_tools(user)
        tools = self._registry.schemas(allowed, quick=self._quick_replies)
        tools_used: list[str] = []
        done: list[ToolCall] = []
        steps: list[Step] = []
        # Чтение истории завершено; не держим транзакцию открытой, пока отвечает LLM.
        await session.commit()

        # Просьбу с фото или файлом сразу получает старшая модель; остальное начинает основная.
        model = self._strong_model if attachments and self._strong_model else self._model
        acted: set[str] = set()  # области, в которых в этом ходе уже что-то изменено
        answer: str | None = None
        answered = False
        rounds = 0
        while rounds < self._max_tool_rounds:
            message, step = await self._complete(
                messages, tools, number=len(steps) + 1, model=model
            )
            steps.append(step)
            calls = [c for c in (message.tool_calls or []) if getattr(c, "function", None)]
            if not calls and step.refused:
                if self._strong_model and model != self._strong_model:
                    # Фильтр у каждой модели свой: тот же шаг заново решает старшая,
                    # и до конца хода отвечает уже она.
                    step.handed_over = routing.REFUSED
                    model = self._strong_model
                    continue
                log.warning(
                    "пользователь %s: модель %s отказалась отвечать (фильтр содержания)",
                    user.id, model,
                )  # fmt: skip
                answer = REFUSED_REPLY
                answered = True
                break
            if not calls:
                answer = message.content
                answered = True
                break
            names = [call.function.name for call in calls]
            if self._strong_model and model != self._strong_model:
                reason = routing.why_strong(names, acted)
                if reason is not None:
                    # Ничего из предложенного не выполнено: шаг заново решает старшая модель,
                    # и до конца хода отвечает уже она.
                    step.proposed = names
                    step.handed_over = reason
                    model = self._strong_model
                    continue
            rounds += 1

            assistant: dict[str, Any] = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments or "{}",
                        },
                    }
                    for call in calls
                ],
            }
            if message.content:
                assistant["content"] = message.content
            asked_before = len(ctx.confirmations) + len(ctx.portion_questions)
            results = []
            executed: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
            for call in calls:
                tools_used.append(call.function.name)
                output = await self._registry.execute(
                    call.function.name, call.function.arguments, ctx, allowed
                )
                results.append({"role": "tool", "tool_call_id": call.id, "content": output})
                arguments, result = _as_dict(call.function.arguments), _as_dict(output)
                executed.append((call.function.name, arguments, result))
                done.append(ToolCall(call.function.name, _own_arguments(arguments), result))
                step.calls.append(
                    ToolTrace(
                        call.function.name,
                        shorten(readable_json(call.function.arguments)),
                        shorten(output),
                    )
                )
            acted |= routing.action_areas(names)
            # Изменения инструментов фиксируются сразу, чтобы блокировка записи в SQLite
            # не висела всё время следующего запроса к LLM.
            await session.commit()
            for item in (assistant, *results):
                messages.append(item)
                turn.append(item)
            # Только на первом выполненном шаге: если до него в этом ходе уже что-то читалось
            # или делалось, готовый ответ описал бы один последний шаг, а не всю просьбу.
            quick = self._answer_with_action(executed, ctx, asked_before) if rounds == 1 else None
            if quick is not None:
                # Ответ пришёл вместе с действием, и оно прошло обычным образом: второе
                # обращение к модели не нужно.
                step.answered_with_action = True
                answer = quick
                answered = True
                break
            if ctx.features_changed:
                # Функцию заморозили или вернули прямо в этом ходе: дальше модель работает
                # уже с новым набором инструментов («включи календарь и покажи завтра»).
                ctx.features_changed = False
                allowed = self._allowed_tools(user)
                tools = self._registry.schemas(allowed, quick=self._quick_replies)
        if not answered:
            # Лимит шагов исчерпан: просим итог без новых вызовов инструментов.
            log.warning("пользователь %s: исчерпан лимит вызовов инструментов", user.id)
            message, step = await self._complete(
                messages, tools, tool_choice="none", number=len(steps) + 1, model=model
            )
            steps.append(step)
            answer = message.content

        answer = (answer or "").strip() or EMPTY_REPLY
        turn.append({"role": "assistant", "content": answer})
        if ctx.forget_conversation:
            # Пользователь попросил забыть разговор: стираем историю вместе с этой репликой.
            await history.clear(session, user.id)
        else:
            await history.append(session, user.id, turn)
        for step in steps:
            session.add(
                LlmCall(
                    user_id=user.id,
                    model=step.model or self._model,
                    step=step.number,
                    prompt_tokens=step.usage.prompt_tokens,
                    cached_tokens=step.usage.cached_tokens,
                    completion_tokens=step.usage.completion_tokens,
                    reasoning_tokens=step.usage.reasoning_tokens,
                    cost=step.usage.cost,
                    seconds=round(step.seconds, 2),
                    tools=[call.name for call in step.calls] or None,
                )
            )
        await session.commit()
        return AgentReply(
            text=answer,
            confirmations=ctx.confirmations,
            saved_facts=ctx.saved_facts,
            portion_questions=ctx.portion_questions,
            screens=ctx.screens,
            feedback_ids=ctx.feedback_ids,
            news_digest=ctx.news_digest,
            web_queries=ctx.web_queries,
            contact_request=ctx.contact_request,
            place_cards=ctx.place_cards,
            location_request=ctx.location_request,
            tools_used=tools_used,
            calls=done,
            steps=steps,
        )

    def _answer_with_action(
        self,
        executed: Sequence[tuple[str, dict[str, Any], dict[str, Any]]],
        ctx: ToolContext,
        asked_before: int,
    ) -> str | None:
        """Готовый ответ пользователю, если шаг целиком состоит из простых удачных действий.

        Каждый вызов должен быть помечен моделью как завершающий, нести текст ответа и пройти
        обычным образом (см. plain_if). Иначе возвращается None, и ответ напишет модель
        вторым обращением, уже видя результаты. Вызывается только для первого шага хода:
        просьбу из нескольких шагов модель подытоживает сама, иначе в ответ попал бы один
        последний шаг — «перенёс событие» вместо «записал четыре встречи и перенёс событие».
        То же, если в этом шаге появились кнопки с
        вопросом к пользователю (`asked_before` — сколько их было до шага), сменился набор
        функций или попросили забыть разговор: обо всём этом модель заранее знать не могла.
        """
        if not self._quick_replies or ctx.features_changed or ctx.forget_conversation:
            return None
        if len(ctx.confirmations) + len(ctx.portion_questions) > asked_before:
            return None
        replies: list[str] = []
        for name, arguments, result in executed:
            plain = self._registry.plain_check(name)
            reply = arguments.get(REPLY)
            if plain is None or arguments.get(FINISHED) is not True:
                return None
            if not isinstance(reply, str) or not reply.strip():
                return None
            if "error" in result or not plain(result):
                return None
            if reply.strip() not in replies:
                replies.append(reply.strip())
        return "\n".join(replies) if replies else None

    def _service(self, model: str) -> tuple[AsyncOpenAI, ServiceTier]:
        """Через какой сервис идёт запрос к модели: основной — только для основной модели."""
        if self._backup is not None and model != self._model:
            return self._backup.client, self._backup.tier
        return self._client, self._tier

    async def _ask(
        self, service: tuple[AsyncOpenAI, ServiceTier], model: str,
        messages: list[dict[str, Any]], tools: list[dict[str, Any]], tool_choice: str,
    ) -> tuple[Any, bool]:  # fmt: skip
        """Запрос к модели со страховкой от зависания. Возвращает ответ и признак повтора.

        Изредка одно обращение зависает на десятки секунд, хотя обычно занимает 2–5. Если
        ответа нет `repeat_after` секунд, тот же запрос уходит ещё раз, и берётся ответ,
        пришедший первым. Выполняется при этом только он, так что действие не повторится.
        """

        client, tier = service

        def send() -> Any:
            return tier.create(
                client, model=model, messages=messages, tools=tools, tool_choice=tool_choice
            )

        if self._repeat_after <= 0:
            return await send(), False
        pending: set[asyncio.Task[Any]] = {asyncio.ensure_future(send())}
        repeated = False
        try:
            done, pending = await asyncio.wait(pending, timeout=self._repeat_after)
            if not done:
                log.warning(
                    "LLM (%s) молчит %.0f с: отправляю запрос ещё раз и беру первый ответ",
                    model, self._repeat_after,
                )  # fmt: skip
                repeated = True
                pending.add(asyncio.ensure_future(send()))
            error: BaseException | None = None
            while True:
                for task in done:
                    failure = task.exception()
                    if failure is None:
                        return task.result(), repeated
                    error = failure
                if not pending:
                    assert error is not None
                    raise error
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in pending:
                task.cancel()

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
        *,
        number: int = 1,
        model: str | None = None,
    ) -> tuple[Any, Step]:
        """Один шаг ответа: запрос к модели и учёт этого шага — время, токены, стоимость.

        Шаг основной модели при отказе основного сервиса выполняет запасная модель через
        запасной сервис, если он задан (см. app.llm.providers).
        """
        model = model or self._model
        started = time.monotonic()
        backup = self._backup
        if backup is None or model != self._model:
            return await self._request(
                self._service(model), model, messages, tools, tool_choice,
                number=number, started=started,
            )  # fmt: skip
        reason = providers.RESTING
        if not backup.main_down:
            try:
                if backup.probe_due and not await providers.alive(self._client, model):
                    raise LLMError(providers.PROBE_FAILED)
                # Когда есть запасной сервис, основной не ждут дважды: так ответ придёт раньше.
                result = await self._request(
                    (self._client, self._tier), model, messages, tools, tool_choice,
                    number=number, started=started, attempts=1,
                )  # fmt: skip
            except LLMError as exc:
                reason = str(exc).rstrip(".")
                # О первом отказе разработчик узнаёт сразу; повторные — уже не новость.
                log.log(
                    logging.ERROR if backup.main_failed() else logging.WARNING,
                    "основной сервис моделей отказал (%s): %s диалог ведёт запасная модель %s",
                    reason, backup.rest, backup.model,
                )  # fmt: skip
            else:
                backup.main_answered()
                return result
        message, step = await self._request(
            (backup.client, backup.tier), backup.model, messages, tools, tool_choice,
            number=number, started=started,
        )  # fmt: skip
        step.fallback = reason
        return message, step

    async def _request(
        self,
        service: tuple[AsyncOpenAI, ServiceTier],
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str,
        *,
        number: int,
        started: float,
        attempts: int = LLM_ATTEMPTS,
    ) -> tuple[Any, Step]:
        """Один запрос к модели с жёстким пределом ожидания и одним повтором.

        Таймаут HTTP-клиента ограничивает паузу между порциями данных, а не весь запрос,
        поэтому зависшее соединение могло бы держать пользователя минутами. Здесь попытка
        обрывается целиком, а повтор идёт уже по новому соединению.
        """
        for attempt in range(1, attempts + 1):
            try:
                async with asyncio.timeout(self._request_timeout):
                    response, repeated = await self._ask(
                        service, model, messages, tools, tool_choice
                    )
            except (TimeoutError, openai.APITimeoutError) as exc:
                log.warning(
                    "LLM (%s) не ответила за %.0f с (попытка %d из %d)",
                    model, self._request_timeout, attempt, attempts,
                )  # fmt: skip
                if attempt == attempts:
                    raise LLMError("LLM не ответила вовремя.") from exc
                continue
            except openai.AuthenticationError as exc:
                raise LLMError("LLM отклонила ключ API. Проверь LLM_API_KEY.") from exc
            except openai.APIConnectionError as exc:
                raise LLMError("Не удалось связаться с LLM.") from exc
            except openai.APIStatusError as exc:
                # 5xx и 429 — трудности провайдера: о затяжном отказе разработчик узнает
                # отдельно. Остальные коды значат, что запрос составил неправильно сам бот.
                provider_trouble = exc.status_code >= 500 or exc.status_code == 429
                log.log(
                    logging.WARNING if provider_trouble else logging.ERROR,
                    "LLM вернула ошибку %s: %s",
                    exc.status_code,
                    exc.message,
                )
                raise LLMError(f"LLM вернула ошибку {exc.status_code}.") from exc
            if not response.choices:
                raise LLMError("LLM вернула пустой ответ.")
            step = Step(
                number=number,
                seconds=time.monotonic() - started,
                usage=read_usage(response),
                tools_offered=len(tools),
                model=model,
                repeated=repeated,
                refused=refused(response),
            )
            return response.choices[0].message, step
        raise LLMError("LLM не ответила вовремя.")  # недостижимо, нужно для проверки типов
