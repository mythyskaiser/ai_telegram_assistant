"""Инструмент прогноза погоды."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext
from app.weather import MAX_FORECAST_DAYS, DayForecast


def forecast_to_dict(forecast: DayForecast) -> dict[str, Any]:
    data: dict[str, Any] = {
        "date": forecast.day.isoformat(),
        "conditions": forecast.description,
        "temperature_min": round(forecast.t_min),
        "temperature_max": round(forecast.t_max),
    }
    if forecast.precipitation_probability is not None:
        data["precipitation_probability_percent"] = forecast.precipitation_probability
    if forecast.wind_max is not None:
        data["wind_max_m_s"] = round(forecast.wind_max)
    return data


class WeatherArgs(ToolArgs):
    days: int = Field(
        default=2,
        ge=1,
        le=MAX_FORECAST_DAYS,
        description="На сколько дней вперёд, считая сегодняшний: 1 — только сегодня.",
    )
    city: str | None = Field(
        default=None,
        description="Другой город, если пользователь спрашивает не про свой («погода в Сочи»). "
        "Обычно не нужен.",
    )


@registry.tool(
    "get_weather",
    """Возвращает прогноз погоды по дням: температура, осадки, ветер. По умолчанию — для
    города пользователя. Используй для вопросов «какая погода?», «брать ли зонт?», «что надеть
    завтра?».""",
)
async def get_weather(ctx: ToolContext, args: WeatherArgs) -> dict[str, Any]:
    user = ctx.user
    if args.city:
        place = await ctx.weather.find_place(args.city)
        if place is None:
            raise AssistantError(f"не нашёл город «{args.city}»")
        name, latitude, longitude = place.name, place.latitude, place.longitude
        timezone = place.timezone or user.timezone
    elif user.latitude is None or user.longitude is None:
        raise AssistantError(
            "город пользователя не задан. Спроси, в каком он городе, и сохрани через "
            "update_settings(city=...)."
        )
    else:
        name, latitude, longitude = user.city, user.latitude, user.longitude
        timezone = user.timezone
    forecast = await ctx.weather.forecast(latitude, longitude, timezone, args.days)
    return {"city": name, "forecast": [forecast_to_dict(day) for day in forecast]}
