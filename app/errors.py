"""Ошибки предметной области.

Текст `AssistantError` пишется для человека: его видит пользователь в ответе бота
и получает LLM как результат инструмента, чтобы объяснить, что пошло не так.
"""

from __future__ import annotations


class AssistantError(Exception):
    """Ожидаемая ошибка с понятным текстом."""


class GoogleNotConfigured(AssistantError):
    def __init__(self) -> None:
        super().__init__(
            "Интеграция с Google не настроена на сервере бота (нет GOOGLE_CLIENT_ID). "
            "Календари и почта недоступны."
        )


class GoogleNotConnected(AssistantError):
    def __init__(self, reason: str | None = None) -> None:
        text = "Google-аккаунт не подключён. Подключить: команда /connect."
        if reason:
            text = f"{reason} Подключить заново: команда /connect."
        super().__init__(text)


class GoogleAccessLost(GoogleNotConnected):
    """Подключение было, но больше не работает: доступ отозван, истёк или токены не читаются.

    К моменту ошибки токены уже удалены из сессии; тот, кто её поймал, решает, фиксировать ли
    удаление. Фоновые задания фиксируют и один раз сообщают об этом человеку.
    """


class CalendarsNotConfigured(AssistantError):
    def __init__(self) -> None:
        super().__init__("Не выбраны рабочий и семейный календари. Выбрать: команда /calendars.")


class GoogleApiError(AssistantError):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message
        super().__init__(f"Ошибка Google API ({status}): {message}")


class LLMError(AssistantError):
    """LLM недоступна или вернула некорректный ответ."""
