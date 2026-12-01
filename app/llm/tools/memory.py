"""Инструменты памяти о пользователе.

Факты отличаются от заметок: они всегда лежат в контексте модели, поэтому ассистент
учитывает их без поиска. Сохраняет он их сам, а бот каждый раз показывает, что запомнено.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import NoArgs, SavedFact, ToolArgs, ToolContext, plain_if
from app.services import facts
from app.services.facts import MAX_FACT_LENGTH, MAX_FACTS, MemoryFull


class RememberArgs(ToolArgs):
    fact: str = Field(
        min_length=3,
        max_length=MAX_FACT_LENGTH,
        description="Один факт короткой самодостаточной фразой в третьем лице: «Сестру зовут "
        "Маша», «Не ест мясо», «По средам в 19:00 ходит в спортзал», «Учится в НГУ на физфаке».",
    )


@registry.tool(
    "remember_fact",
    """Запоминает устойчивый факт о пользователе, чтобы учитывать его во всех будущих
    разговорах. Вызывай сам, без просьбы, когда пользователь сообщает о себе что-то
    долговременное: имена близких, предпочтения и ограничения, постоянное расписание, работу,
    учёбу, цели. Один вызов — один факт. Не сохраняй: разовые события и задачи; то, что ты в
    этом же ответе записываешь в календарь, список, привычки или важные даты (дублировать не
    нужно); то, что уже есть среди известных фактов; пароли, коды и номера карт.""",
    plain=plain_if({"status", "fact"}, status="saved"),
)
async def remember_fact(ctx: ToolContext, args: RememberArgs) -> dict[str, Any]:
    try:
        fact, created = await facts.add(ctx.session, ctx.user.id, args.fact)
    except MemoryFull as exc:
        raise AssistantError(
            f"память заполнена ({MAX_FACTS} фактов). Предложи пользователю удалить лишнее "
            "командой /me."
        ) from exc
    if created:
        ctx.saved_facts.append(SavedFact(fact.id, fact.text))
    return {
        "status": "saved" if created else "already_known",
        "fact": {"id": fact.id, "text": fact.text},
    }


class ForgetArgs(ToolArgs):
    fact_id: int = Field(description="id факта из раздела «Что ты знаешь о пользователе».")


@registry.tool(
    "forget_fact",
    """Удаляет факт о пользователе: когда он просит что-то забыть или факт устарел («я
    переехал», «больше не работаю там»). Устаревший факт сначала удали, затем сохрани новый.""",
    plain=plain_if({"status", "fact"}, status="forgotten"),
)
async def forget_fact(ctx: ToolContext, args: ForgetArgs) -> dict[str, Any]:
    fact = await facts.remove(ctx.session, ctx.user.id, args.fact_id)
    if fact is None:
        raise AssistantError("факт с таким id не найден")
    return {"status": "forgotten", "fact": {"id": fact.id, "text": fact.text}}


@registry.tool(
    "forget_conversation",
    """Стирает историю текущего разговора — то же, что команда /reset. Используй, когда
    пользователь просит забыть, о чём вы сейчас говорили, или начать с чистого листа. Факты
    о пользователе, списки, будильники и заметки при этом остаются.""",
)
async def forget_conversation(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    ctx.forget_conversation = True
    return {
        "status": "will_be_cleared",
        "note": "История разговора будет стёрта после этого ответа. Долговременная память "
        "(факты, списки, заметки) не затронута.",
    }
