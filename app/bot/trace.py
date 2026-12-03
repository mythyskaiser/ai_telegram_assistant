"""След ответа: из каких шагов он сложился.

Показывается в режиме /debug. Текст своих рассуждений модель не отдаёт, поэтому видно то,
что можно проверить: какие инструменты она выбрала, с какими аргументами, что получила в
ответ и сколько токенов, времени и денег ушло на каждый шаг.
"""

from __future__ import annotations

import html
from collections.abc import Sequence

from app.llm.usage import Step, total_cost


def _esc(text: str) -> str:
    """Экранирует текст для сообщения Telegram: опасны только <, > и &."""
    return html.escape(text, quote=False)


# Сколько знаков аргументов и результата инструмента показывать в сообщении.
TEXT_LIMIT = 220


def _number(value: int) -> str:
    """12345 → «12 345»: длинные числа читаются легче с пробелами."""
    return f"{value:,}".replace(",", " ")


def _clip(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…"


def short_model(model: str) -> str:
    """«openai/gpt-6-luna» → «gpt-6-luna»: поставщик в следе не нужен."""
    return model.rsplit("/", 1)[-1]


def format_trace(steps: Sequence[Step]) -> str:
    seconds = sum(step.seconds for step in steps)
    cost = total_cost(list(steps))
    head = f"🔍 <b>Как я отвечал</b> · {seconds:.1f} с"
    if cost is not None:
        head += f" · {cost:.2f} ₽"
    blocks = [head]
    for step in steps:
        usage = step.usage
        line = f"<b>Шаг {step.number}</b>"
        if step.model:
            line += f" · {_esc(short_model(step.model))}"
        line += f" · {step.seconds:.1f} с"
        if usage.prompt_tokens:
            line += f" · запрос {_number(usage.prompt_tokens)} ток."
            if usage.cached_tokens:
                line += f" (из кеша {_number(usage.cached_tokens)})"
            line += f", ответ {_number(usage.completion_tokens)}"
            if usage.reasoning_tokens:
                line += f" (размышления {_number(usage.reasoning_tokens)})"
        if usage.cost is not None:
            line += f" · {usage.cost:.3f} ₽"
        lines = [line]
        if step.fallback:
            lines.append(
                f"Основной сервис моделей не сработал ({_esc(step.fallback)}): шаг выполнила "
                "запасная модель."
            )
        if step.repeated:
            lines.append("Ответа долго не было: запрос отправлен ещё раз, взят первый ответ.")
        if step.handed_over and step.proposed:
            # Основная модель предложила вызовы, но выполнять их бот не стал.
            lines.append(
                f"Предложил: <code>{_esc(', '.join(step.proposed))}</code> — не выполнено. "
                f"Решение передано старшей модели: {_esc(step.handed_over)}."
            )
        elif step.handed_over:
            lines.append(f"Решение передано старшей модели: {_esc(step.handed_over)}.")
        elif step.refused:
            lines.append("Модель отказалась отвечать: сработал её фильтр содержания.")
        elif step.calls:
            lines.append(f"Выбрал из {step.tools_offered} инструментов:")
            for call in step.calls:
                arguments = "" if call.arguments in ("{}", "") else _clip(call.arguments)
                lines.append(f"• <code>{_esc(call.name)}({_esc(arguments)})</code>")
                lines.append(f"  получил: {_esc(_clip(call.result))}")
            if step.answered_with_action:
                lines.append("Ответ написан сразу, вместе с действием: второго обращения не было.")
        else:
            lines.append("Инструменты не понадобились — ответил пользователю.")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
