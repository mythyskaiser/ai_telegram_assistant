"""Подставной 2ГИС: отвечает на поиск в том виде, в каком ответ описан в документации API."""

from __future__ import annotations

import itertools
from typing import Any

import httpx

from app.dgis import meters_between

KEY = "dgis-demo-key"
HOST = "catalog.api.2gis.com"
ALL_DAY = [{"from": "00:00", "to": "24:00"}]
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class FakeDgis:
    def __init__(self) -> None:
        self.key = KEY
        self.places: list[dict[str, Any]] = []
        self.requests: list[dict[str, str]] = []
        # Следующие ответы вместо обычных: (код в meta, текст ошибки).
        self.failures: list[tuple[int, str]] = []
        self.down = False
        self._ids = itertools.count(70000001000000001)

    def add(
        self, name: str, lat: float, lon: float, *, address: str = "ул. Ленина, 1",
        rating: float | None = 4.5, reviews: int = 120, rubric: str = "Кафе",
        hours: list[dict[str, str]] | None = None, is_24x7: bool = False,
        offset: int | None = 540, **extra: Any,
    ) -> str:  # fmt: skip
        """Добавляет организацию. `hours` — часы работы на каждый день; None — неизвестны."""
        place_id = str(next(self._ids))
        item: dict[str, Any] = {
            # Как у настоящего сервиса: к номеру приписан служебный хвост.
            "id": f"{place_id}_hashHASH", "type": "branch", "name": name,
            "address_name": address, "full_address_name": f"Токио, {address}",
            "point": {"lat": lat, "lon": lon}, "rubrics": [{"id": "1", "name": rubric}],
            **extra,
        }  # fmt: skip
        if rating is not None:
            item["reviews"] = {"general_rating": rating, "general_review_count": reviews}
        if is_24x7:
            item["schedule"] = {"is_24x7": True}
        elif hours is not None:
            item["schedule"] = {day: {"working_hours": hours} for day in _DAYS}
        if offset is not None:
            item["timezone_offset"] = offset
        self.places.append(item)
        return place_id

    def handle(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.requests.append(params)
        if self.down:
            raise httpx.ConnectError("сервис недоступен", request=request)
        if self.failures:
            code, message = self.failures.pop(0)
            body = {"meta": {"code": code, "error": {"message": message, "type": "error"}}}
            return httpx.Response(200, json=body)
        if params.get("key") != self.key:
            body = {"meta": {"code": 403, "error": {"message": "Authorization error"}}}
            return httpx.Response(200, json=body)
        lon, lat = (float(part) for part in params["point"].split(","))
        radius = int(params["radius"])
        words = params.get("q", "").casefold().split()
        found = []
        for item in self.places:
            text = f"{item['name']} {item['rubrics'][0]['name']}".casefold()
            distance = meters_between(lat, lon, item["point"]["lat"], item["point"]["lon"])
            if all(word[:4] in text for word in words) and distance <= radius:
                if params.get("work_time") == "now" and not item.get("schedule"):
                    continue
                found.append((distance, item))
        if params.get("sort") == "distance":
            found.sort(key=lambda pair: pair[0])
        elif params.get("sort") == "rating":
            found.sort(key=lambda pair: -pair[1].get("reviews", {}).get("general_rating", 0))
        if not found:
            body = {"meta": {"code": 404, "error": {"message": "Results not found"}}}
            return httpx.Response(200, json=body)
        items = [
            {**item, "context": {"distance": distance}}
            for distance, item in found[: int(params.get("page_size", 20))]
        ]
        body = {"meta": {"code": 200}, "result": {"items": items, "total": len(found)}}
        return httpx.Response(200, json=body)
