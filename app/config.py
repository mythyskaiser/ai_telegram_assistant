"""Настройки приложения: читаются из переменных окружения и файла .env."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Telegram ---
    bot_token: SecretStr
    # Пустой список — бот открыт для всех. Иначе отвечает только перечисленным Telegram ID.
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    # Telegram ID разработчиков: им приходят идеи пользователей, они могут на них отвечать.
    admin_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    # Адрес своего сервера Bot API, если он используется вместо api.telegram.org.
    telegram_api_url: str = ""

    # --- LLM (любой OpenAI-совместимый API; по умолчанию RouterAI) ---
    llm_base_url: str = "https://routerai.ru/api/v1"
    llm_api_key: SecretStr
    # Основная модель: отвечает на всё, кроме сложного. Замеры — в README, «Скорость ответа».
    llm_model: str = "openai/gpt-6-luna"
    # Старшая модель для сложных просьб: с фото или файлом, с действиями сразу в нескольких
    # областях, с действием, где ошибка дорого стоит (перенос и отмена событий, план дня,
    # предложение встречи другу). Пусто — всё делает основная.
    llm_strong_model: str = "openai/gpt-6-luna-pro"
    # Тариф обработки у провайдера. priority — ускоренный: та же модель отвечает в полтора
    # раза быстрее и ровнее. Пусто — обычный. Если провайдер тариф не принимает, бот сам
    # переходит на обычный.
    llm_service_tier: str = "priority"
    # Страховка от зависаний: если ответа нет столько секунд, тот же запрос уходит ещё раз и
    # берётся ответ, пришедший первым. 0 — не отправлять.
    llm_repeat_after: float = 20.0
    # «Ответ вместе с действием»: на простое действие («добавь молоко») модель сразу пишет
    # ответ, и бот не обращается к ней второй раз. false — всегда два обращения, как раньше.
    llm_quick_replies: bool = True
    # Предел ожидания одного ответа модели в секундах; после него запрос повторяется один раз.
    llm_timeout: float = 45.0
    # --- Запасной сервис моделей (необязательно; см. app.llm.providers) ---
    # Нужен, когда у основного сервиса ограниченная квота или в нём нет нужных моделей. Если
    # он задан, основной сервис отвечает только в диалоге моделью LLM_MODEL, а через запасной
    # идут старшая модель, сводка новостей, поиск в интернете и разбор писем для правил.
    # Когда основной отказывает (кончилась квота, сервис недоступен), диалог десять минут
    # ведёт LLM_BACKUP_MODEL, потом бот пробует основной снова.
    llm_backup_base_url: str = ""
    llm_backup_api_key: SecretStr = SecretStr("")
    llm_backup_model: str = ""
    # Тариф обработки у запасного сервиса; смысл тот же, что у LLM_SERVICE_TIER.
    llm_backup_service_tier: str = ""
    # Через сколько минут после отказа снова пробовать основной сервис. 0 — не пробовать до
    # перезапуска бота: так спокойнее, если сервис списывает квоту и за неудачные запросы.
    llm_backup_retry_minutes: float = 10.0
    # Проверочный запрос: если основной сервис не отвечал дольше стольких секунд, перед
    # настоящим запросом ему уходит крошечный. Нужен сервисам, которые после простоя отвечают
    # ошибкой и списывают квоту за неудачные запросы: отказ крошечного запроса почти ничего
    # не стоит. 0 — выключено. Работает только вместе с запасным сервисом.
    llm_probe_after: float = 0.0
    llm_max_tool_rounds: int = 6
    history_max_messages: int = 30
    history_max_age_minutes: int = 180

    # --- Поиск в интернете (платный: каждый запрос оплачивается с баланса LLM_API_KEY) ---
    web_search_enabled: bool = True
    # Модель со встроенным поиском. Для остальных моделей включается поисковый плагин
    # RouterAI, который на порядок дороже (около 2,2 ₽ за запрос против 0,2 ₽).
    web_search_model: str = "perplexity/sonar"
    # Сколько поисков пользователь может получить за сутки — и по кнопке, и тех, что ассистент
    # запустил сам, когда из вопроса было ясно, что нужен интернет.
    web_search_daily_limit: int = 20
    # Сколько подписок на ежедневные сводки из интернета может быть у пользователя.
    web_subscription_limit: int = 3

    # --- Новости из публичных Telegram-каналов (сводка платная: её пишет модель) ---
    news_enabled: bool = True
    # Сводке не нужны инструменты, поэтому хватает обычной модели: она втрое дешевле «pro»
    # и вдвое быстрее (замер 28.11.2026: 0,57 ₽ и 55 с на 136 постов против 1,73 ₽ и 104 с).
    # Если задан запасной сервис моделей, сводку пишет он; чтобы её писал основной сервис,
    # укажи здесь ту же модель, что в LLM_MODEL.
    news_model: str = "openai/gpt-6-luna"
    # Сколько постов отдавать модели за один запрос; 0 — все сразу. Нужно моделям с коротким
    # ответом: GigaChat на 40 постов пишет около 6 000 токенов, а сервис может обрезать ответ.
    # Части сводки пишутся одновременно и потом складываются.
    news_posts_per_request: int = 0
    # Сколько каналов может выбрать один пользователь.
    news_channel_limit: int = 6
    # Сколько сводок по запросу доступно пользователю в сутки (сводка по расписанию не в счёт).
    news_daily_limit: int = 3
    # Предел ожидания ответа модели на сводку, секунды.
    news_timeout: float = 180.0
    # Сколько самых важных сюжетов идёт в раздел «Главное»; остальные — пока хватает страницы.
    news_main_stories: int = 25
    # Сколько постов со всех каналов уходит в модель за один раз.
    news_max_posts: int = 240
    # Прокси для публикации статей (http://адрес:порт), если из сети бота не отвечают ни
    # telegra.ph, ни его зеркало graph.org. Пусто — без прокси.
    telegraph_proxy: str = ""

    # --- Поиск мест через 2ГИС (Places API). Без ключа вопросы о местах идут в поиск в сети. ---
    # Демо-ключ бесплатный: 30 дней и 1 000 запросов; выдаётся в кабинете
    # https://platform.2gis.ru. Дальше — подписка от 6 700 ₽ в месяц.
    dgis_api_key: SecretStr = SecretStr("")
    dgis_api_url: str = "https://catalog.api.2gis.com"
    # Сколько поисков мест доступно одному пользователю в сутки: бережёт лимит ключа.
    places_daily_limit: int = 30

    # --- Запись в салоны через YCLIENTS. Без ключа партнёра функция не работает. ---
    # Ключ партнёра выдаётся бесплатно после регистрации разработчика в маркетплейсе
    # интеграций YCLIENTS: https://yclients.ru/appstore/developers → «Настройки аккаунта».
    yclients_partner_token: SecretStr = SecretStr("")
    yclients_api_url: str = "https://api.yclients.ru"

    # --- Google (календари и Gmail). Без client_id интеграция выключена. ---
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    oauth_redirect_uri: str = "http://localhost:8080/oauth/google/callback"
    web_host: str = "0.0.0.0"
    web_port: int = 8080

    # Ключ Fernet для шифрования OAuth-токенов в БД.
    token_encryption_key: SecretStr

    # --- Данные ---
    database_url: str = "sqlite+aiosqlite:///data/assistant.db"
    default_timezone: str = "Asia/Tokyo"

    # --- Распознавание речи ---
    stt_backend: Literal["faster_whisper", "none"] = "faster_whisper"
    stt_model: str = "large-v3-turbo"
    stt_device: str = "cpu"
    stt_compute_type: str = "int8"
    # Язык речи: код ("ru", "en", "ja") или "auto" для автоопределения.
    stt_language: str = "ru"
    stt_max_duration_seconds: int = 600

    log_level: str = "INFO"

    @field_validator("allowed_user_ids", "admin_user_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        ids = []
        for part in value.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if not part.isdigit():
                # Чаще всего сюда пишут @имя. Оно не годится: имя можно сменить, и тогда его
                # займёт кто-то другой, а числовой ID у человека один навсегда.
                raise ValueError(
                    f"«{part}» — не число. Нужен числовой Telegram ID, а не @имя. Чтобы узнать "
                    "свой ID, оставь это значение пустым, запусти бота и напиши ему /id"
                )
            ids.append(int(part))
        return ids

    @field_validator("default_timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"неизвестный часовой пояс: {value}") from exc
        return value

    @field_validator("token_encryption_key")
    @classmethod
    def _check_encryption_key(cls, value: SecretStr) -> SecretStr:
        try:
            Fernet(value.get_secret_value().encode())
        except (ValueError, TypeError) as exc:
            raise ValueError(
                'нужен ключ Fernet; сгенерировать: python -c "from cryptography.fernet '
                'import Fernet; print(Fernet.generate_key().decode())"'
            ) from exc
        return value

    @model_validator(mode="after")
    def _check_backup(self) -> Settings:
        given = (
            bool(self.llm_backup_base_url),
            bool(self.llm_backup_api_key.get_secret_value()),
            bool(self.llm_backup_model),
        )
        if any(given) and not all(given):
            raise ValueError(
                "запасной сервис моделей задан не полностью: нужны все три настройки — "
                "LLM_BACKUP_BASE_URL, LLM_BACKUP_API_KEY и LLM_BACKUP_MODEL"
            )
        return self

    @property
    def backup_configured(self) -> bool:
        return bool(self.llm_backup_base_url)

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
