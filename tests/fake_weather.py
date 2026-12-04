"""Имитация Open-Meteo: поиск города и прогноз по дням.

Формат ответов повторяет настоящий сервис, включая скорость ветра в км/ч.
Используется тестами и скриптом проверки LLM (scripts/check_llm.py).
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from tests.fake_dgis import HOST as DGIS_HOST
from tests.fake_dgis import FakeDgis
from tests.fake_google import FakeGoogle
from tests.fake_telegram_web import FakeChannels, FakeTelegraph
from tests.fake_yclients import HOST as YCLIENTS_HOST
from tests.fake_yclients import FakeYclients

PLACES: dict[str, dict[str, Any]] = {
    "токио": {"name": "Токио", "latitude": 35.6895, "longitude": 139.69171,
              "timezone": "Asia/Tokyo", "country": "Япония"},
    "tokyo": {"name": "Токио", "latitude": 35.6895, "longitude": 139.69171,
              "timezone": "Asia/Tokyo", "country": "Япония"},
    "москва": {"name": "Москва", "latitude": 55.75204, "longitude": 37.61781,
               "timezone": "Europe/Moscow", "country": "Россия"},
    "moscow": {"name": "Москва", "latitude": 55.75204, "longitude": 37.61781,
               "timezone": "Europe/Moscow", "country": "Россия"},
    "сочи": {"name": "Сочи", "latitude": 43.59917, "longitude": 39.72569,
             "timezone": "Europe/Moscow", "country": "Россия"},
    "якутск": {"name": "Якутск", "latitude": 62.03389, "longitude": 129.73306,
               "timezone": "Asia/Yakutsk", "country": "Россия"},
}  # fmt: skip

# Погода по дням начиная с сегодняшнего: код ВМО, минимум, максимум, осадки %, ветер км/ч.
DEFAULT_DAYS: list[tuple[int, float, float, int, float]] = [
    (2, 8.4, 15.2, 20, 18.0),
    (63, 6.0, 11.0, 80, 25.2),
    (0, 3.1, 12.7, 0, 7.2),
    (3, 4.0, 9.0, 10, 10.8),
    (71, -2.0, 1.0, 60, 14.4),
    (1, -4.0, 2.0, 5, 3.6),
    (45, 0.0, 5.0, 15, 3.6),
]


class FakeWeather:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.days = list(DEFAULT_DAYS)
        # Код ответа, если сервис «лежит» или исчерпан лимит запросов.
        self.fail_with: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with, json={"error": True, "reason": "limit"})
        params = request.url.params
        if request.url.host.startswith("geocoding-api."):
            place = PLACES.get(params.get("name", "").strip().lower())
            return httpx.Response(200, json={"results": [place]} if place else {})
        today = dt.datetime.now(ZoneInfo(params.get("timezone", "UTC"))).date()
        days = self.days[: int(params.get("forecast_days", 7))]
        return httpx.Response(
            200,
            json={
                "latitude": float(params["latitude"]),
                "longitude": float(params["longitude"]),
                "timezone": params.get("timezone"),
                "daily_units": {"wind_speed_10m_max": "km/h"},
                "daily": {
                    "time": [(today + dt.timedelta(days=i)).isoformat() for i in range(len(days))],
                    "weather_code": [d[0] for d in days],
                    "temperature_2m_min": [d[1] for d in days],
                    "temperature_2m_max": [d[2] for d in days],
                    "precipitation_probability_max": [d[3] for d in days],
                    "wind_speed_10m_max": [d[4] for d in days],
                },
            },
        )


def fake_internet(
    google: FakeGoogle,
    weather: FakeWeather,
    channels: FakeChannels | None = None,
    telegraph: FakeTelegraph | None = None,
    yclients: FakeYclients | None = None,
    dgis: FakeDgis | None = None,
) -> httpx.MockTransport:
    """Транспорт, который раздаёт запросы подставным Google, погоде, каналам и Telegraph."""

    def route(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host.endswith("open-meteo.com"):
            return weather.handle(request)
        if host == "t.me" and channels is not None:
            return channels.handle(request)
        if host in ("api.telegra.ph", "api.graph.org") and telegraph is not None:
            return telegraph.handle(request)
        if host == YCLIENTS_HOST and yclients is not None:
            return yclients.handle(request)
        if host == DGIS_HOST and dgis is not None:
            return dgis.handle(request)
        return google._handle(request)

    return httpx.MockTransport(route)
