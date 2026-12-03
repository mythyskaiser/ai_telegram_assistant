"""Проверка связи с настоящим 2ГИС: ключ, поиск мест, рейтинг, часы работы.

Тратит один запрос из лимита ключа (у демо-ключа их 1 000). Показывает, что 2ГИС отдаёт на
самом деле: сколько мест нашлось и у скольких есть рейтинг, координаты и часы работы.

Запуск:
    python -m scripts.check_2gis Москва кофейня
    python -m scripts.check_2gis Якутск "суши"

Ключ берётся из DGIS_API_KEY в .env или из переменных окружения.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sys

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.dgis import API_URL, DgisClient, DgisError
from app.errors import AssistantError
from app.weather import WeatherService

RADIUS = 40_000


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    dgis_api_key: SecretStr = SecretStr("")
    dgis_api_url: str = API_URL


async def run(city: str, query: str) -> int:
    settings = Settings()
    key = settings.dgis_api_key.get_secret_value()
    if not key:
        print("✗ Не задан DGIS_API_KEY: добавь ключ 2ГИС в .env.")
        return 1
    async with httpx.AsyncClient() as http:
        try:
            town = await WeatherService(http).find_place(city)
        except AssistantError as exc:
            print(f"✗ Не удалось узнать координаты города: {exc}")
            return 1
        if town is None:
            print(f"✗ Не знаю города «{city}». Попробуй другое написание.")
            return 1
        print(f"✓ Город: {town.name} ({town.latitude:.4f}, {town.longitude:.4f})")
        client = DgisClient(http, key, settings.dgis_api_url)
        try:
            places = await client.search(
                query, lat=town.latitude, lon=town.longitude, radius=RADIUS,
                now=dt.datetime.now().astimezone(),
            )  # fmt: skip
        except DgisError as exc:
            print(f"✗ 2ГИС ответил отказом (код {exc.status}): {exc}")
            return 1
    if not places:
        print(f"• По запросу «{query}» в городе {town.name} ничего не нашлось — попробуй другой.")
        return 0
    print(f"✓ Найдено мест: {len(places)}")
    for number, place in enumerate(places[:5], 1):
        rating = f" ⭐ {place.rating} ({place.reviews})" if place.rating else ""
        print(f"  {number}. {place.name}{rating}")
        print(f"     {place.address or 'адрес не указан'} · {place.hours or 'часы не указаны'}")
        print(f"     {place.url}")
    total = len(places)
    print(
        f"✓ Что пришло от 2ГИС: рейтинг — у {sum(1 for p in places if p.rating)} из {total}, "
        f"координаты — у {sum(1 for p in places if p.lat is not None)} из {total}, часы работы — "
        f"у {sum(1 for p in places if p.hours)} из {total}, адрес — у "
        f"{sum(1 for p in places if p.address)} из {total}."
    )
    print("\nВсё в порядке: бот сможет искать места через 2ГИС.")
    return 0


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(1)
    raise SystemExit(asyncio.run(run(sys.argv[1], " ".join(sys.argv[2:]) or "кафе")))


if __name__ == "__main__":
    main()
