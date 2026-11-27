"""Прогноз погоды через Open-Meteo — бесплатный сервис, которому не нужен ключ."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import httpx

from app.errors import AssistantError

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

MAX_FORECAST_DAYS = 7
RAIN_LIKELY = 50  # вероятность осадков, с которой стоит советовать зонт

# Коды погоды ВМО, которые отдаёт Open-Meteo.
_WMO: dict[int, tuple[str, str]] = {
    0: ("☀️", "ясно"),
    1: ("🌤", "малооблачно"),
    2: ("⛅", "переменная облачность"),
    3: ("☁️", "пасмурно"),
    45: ("🌫", "туман"),
    48: ("🌫", "изморозь"),
    51: ("🌦", "слабая морось"),
    53: ("🌦", "морось"),
    55: ("🌧", "сильная морось"),
    56: ("🌧", "ледяная морось"),
    57: ("🌧", "сильная ледяная морось"),
    61: ("🌦", "небольшой дождь"),
    63: ("🌧", "дождь"),
    65: ("🌧", "сильный дождь"),
    66: ("🌧", "ледяной дождь"),
    67: ("🌧", "сильный ледяной дождь"),
    71: ("🌨", "небольшой снег"),
    73: ("🌨", "снег"),
    75: ("❄️", "сильный снег"),
    77: ("🌨", "снежная крупа"),
    80: ("🌦", "небольшой ливень"),
    81: ("🌧", "ливень"),
    82: ("⛈", "сильный ливень"),
    85: ("🌨", "снегопад"),
    86: ("❄️", "сильный снегопад"),
    95: ("⛈", "гроза"),
    96: ("⛈", "гроза с градом"),
    99: ("⛈", "сильная гроза с градом"),
}


@dataclass(frozen=True)
class Place:
    name: str
    latitude: float
    longitude: float
    timezone: str | None = None
    country: str | None = None


@dataclass(frozen=True)
class DayForecast:
    day: dt.date
    code: int
    t_min: float
    t_max: float
    precipitation_probability: int | None = None
    wind_max: float | None = None  # м/с

    @property
    def emoji(self) -> str:
        return _WMO.get(self.code, ("🌡", ""))[0]

    @property
    def description(self) -> str:
        return _WMO.get(self.code, ("", "погода без описания"))[1]

    @property
    def rain_likely(self) -> bool:
        return (self.precipitation_probability or 0) >= RAIN_LIKELY

    def summary(self) -> str:
        """«+8…+15°, переменная облачность, осадки 20%, ветер до 5 м/с»."""
        parts = [f"{_signed(self.t_min)}…{_signed(self.t_max)}°", self.description]
        if self.precipitation_probability is not None:
            parts.append(f"осадки {self.precipitation_probability}%")
        if self.wind_max is not None:
            parts.append(f"ветер до {round(self.wind_max)} м/с")
        return ", ".join(parts)


def _signed(value: float) -> str:
    rounded = round(value)
    return f"+{rounded}" if rounded > 0 else str(rounded)


class WeatherService:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def _get(self, url: str, params: dict[str, object]) -> dict:
        try:
            response = await self._http.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AssistantError("Сервис погоды сейчас недоступен.") from exc

    async def find_place(self, name: str) -> Place | None:
        """Ищет город по названию на любом языке. None, если ничего не нашлось."""
        data = await self._get(
            GEOCODING_URL, {"name": name.strip(), "count": 1, "language": "ru", "format": "json"}
        )
        results = data.get("results") or []
        if not results:
            return None
        top = results[0]
        return Place(
            name=top["name"],
            latitude=float(top["latitude"]),
            longitude=float(top["longitude"]),
            timezone=top.get("timezone"),
            country=top.get("country"),
        )

    async def forecast(
        self, latitude: float, longitude: float, timezone: str, days: int = 2
    ) -> list[DayForecast]:
        """Прогноз по дням начиная с сегодняшнего в указанном часовом поясе."""
        data = await self._get(
            FORECAST_URL,
            {
                "latitude": latitude,
                "longitude": longitude,
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max,wind_speed_10m_max",
                "timezone": timezone,
                "forecast_days": max(1, min(days, MAX_FORECAST_DAYS)),
            },
        )
        daily = data.get("daily") or {}
        try:
            return [
                DayForecast(
                    day=dt.date.fromisoformat(day),
                    code=int(daily["weather_code"][i]),
                    t_min=float(daily["temperature_2m_min"][i]),
                    t_max=float(daily["temperature_2m_max"][i]),
                    precipitation_probability=_optional_int(
                        daily.get("precipitation_probability_max"), i
                    ),
                    wind_max=_kmh_to_ms(_optional_float(daily.get("wind_speed_10m_max"), i)),
                )
                for i, day in enumerate(daily["time"])
            ]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise AssistantError("Сервис погоды вернул непонятный ответ.") from exc


def _kmh_to_ms(value: float | None) -> float | None:
    """Open-Meteo по умолчанию отдаёт скорость ветра в км/ч."""
    return None if value is None else value / 3.6


def _optional_int(values: list | None, index: int) -> int | None:
    value = values[index] if values and index < len(values) else None
    return None if value is None else round(float(value))


def _optional_float(values: list | None, index: int) -> float | None:
    value = values[index] if values and index < len(values) else None
    return None if value is None else float(value)
