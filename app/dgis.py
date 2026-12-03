"""Поиск мест и организаций в справочнике 2ГИС (Places API).

Используется один метод — поиск объектов (https://docs.2gis.com, Places API, /3.0/items) — и
только поля, доступные обычному ключу: название, адрес, координаты, рейтинг, часы работы.
Телефоны и сайты 2ГИС отдаёт за отдельную плату, поэтому бот их не запрашивает, а даёт
ссылку на карточку организации в 2ГИС: там они видны бесплатно.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass
from typing import Any

import httpx

from app.errors import AssistantError

log = logging.getLogger(__name__)

API_URL = "https://catalog.api.2gis.com"
TIMEOUT = 15.0
# Дополнительные поля ответа. Контактов (items.contact_groups) здесь нет намеренно: без
# платного разрешения ключа 2ГИС их не отдаёт.
FIELDS = (
    "items.point,items.reviews,items.schedule,items.rubrics,items.full_address_name,"
    "items.timezone_offset,items.context,items.flags"
)
MAX_RADIUS = 50_000  # больше сервис не принимает
MAX_PAGE = 10  # демо-ключ отдаёт не больше десяти объектов на страницу
CARD_URL = "https://2gis.ru/firm/{id}"
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DAY = 24 * 60

Sort = str  # relevance | rating | distance


class DgisError(AssistantError):
    """2ГИС отказал или не ответил; текст — для человека."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        self.status = status
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class Place:
    id: str
    name: str
    address: str = ""
    lat: float | None = None
    lon: float | None = None
    rating: float | None = None
    reviews: int = 0
    rubric: str = ""
    # Расстояние от точки поиска в метрах.
    distance: int | None = None
    # Открыто ли сейчас (None — часы работы неизвестны) и это же словами: «до 23:00».
    is_open: bool | None = None
    hours: str = ""

    @property
    def url(self) -> str:
        """Карточка организации в 2ГИС: там телефон, сайт, отзывы и маршрут."""
        return CARD_URL.format(id=self.id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "address": self.address, "lat": self.lat,
            "lon": self.lon, "rating": self.rating, "reviews": self.reviews,
            "rubric": self.rubric, "distance": self.distance, "is_open": self.is_open,
            "hours": self.hours,
        }  # fmt: skip

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Place:
        known = {name: data.get(name) for name in cls.__dataclass_fields__ if name in data}
        return cls(**known)  # type: ignore[arg-type]


def meters_between(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Расстояние между двумя точками по поверхности Земли, метры."""
    radius = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    half_lat = math.radians(lat2 - lat1) / 2
    half_lon = math.radians(lon2 - lon1) / 2
    a = math.sin(half_lat) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(half_lon) ** 2
    return round(2 * radius * math.asin(math.sqrt(a)))


def _minutes(value: Any) -> int | None:
    """«09:30» → минуты от начала суток; «24:00» — конец суток."""
    try:
        hours, minutes = str(value).split(":")[:2]
        total = int(hours) * 60 + int(minutes)
    except (ValueError, TypeError):
        return None
    return total if 0 <= total <= _DAY else None


def _clock(minutes: int) -> str:
    minutes %= _DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _intervals(schedule: dict[str, Any], weekday: int) -> list[tuple[int, int]]:
    """Часы работы в этот день недели: пары минут; конец может уходить за полночь."""
    day = schedule.get(_DAYS[weekday % 7])
    result = []
    for span in (day.get("working_hours") or []) if isinstance(day, dict) else []:
        if not isinstance(span, dict):
            continue
        start, end = _minutes(span.get("from")), _minutes(span.get("to"))
        if start is None or end is None:
            continue
        # «22:00–02:00» и «00:00–00:00» (круглые сутки) заканчиваются на следующий день.
        result.append((start, end if end > start else end + _DAY))
    return sorted(result)


def opening(schedule: Any, now: dt.datetime) -> tuple[bool | None, str]:
    """Открыто ли место сейчас и это же словами. `now` — по часам самого места."""
    if not isinstance(schedule, dict) or not schedule:
        return None, ""
    if schedule.get("is_24x7"):
        return True, "круглосуточно"
    minute = now.hour * 60 + now.minute
    today = _intervals(schedule, now.weekday())
    # Вчерашняя смена могла закончиться уже сегодня, после полуночи.
    late = [(start - _DAY, end - _DAY) for start, end in _intervals(schedule, now.weekday() - 1)]
    for start, end in late + today:
        if start <= minute < end:
            if end - start >= _DAY:
                return True, "круглосуточно"
            return True, f"открыто до {_clock(end)}"
    for start, _ in today:
        if start > minute:
            return False, f"закрыто, откроется в {_clock(start)}"
    known = any(_intervals(schedule, day) for day in range(7))
    return (False, "сейчас закрыто") if known else (None, "")


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if isinstance(value, str | int | float) else ""


def parse_place(
    item: dict[str, Any], *, origin: tuple[float, float] | None, now: dt.datetime
) -> Place | None:
    """Объект из ответа 2ГИС. `origin` — точка поиска (широта, долгота), `now` — текущее время
    с часовым поясом пользователя: если 2ГИС не назвал пояс места, часы считаются по нему."""
    place_id = _text(item.get("id")).split("_")[0]
    name = _text(item.get("name"))
    if not place_id or not name:
        return None
    point = item.get("point") if isinstance(item.get("point"), dict) else {}
    lat, lon = _number(point.get("lat")), _number(point.get("lon"))
    reviews = item.get("reviews") if isinstance(item.get("reviews"), dict) else {}
    rating = _number(reviews.get("general_rating") or reviews.get("rating"))
    count = _number(reviews.get("general_review_count") or reviews.get("review_count")) or 0
    context = item.get("context") if isinstance(item.get("context"), dict) else {}
    distance = _number(context.get("distance"))
    if distance is None and origin is not None and lat is not None and lon is not None:
        distance = meters_between(origin[0], origin[1], lat, lon)
    offset = _number(item.get("timezone_offset"))
    local = now.astimezone(dt.timezone(dt.timedelta(minutes=offset))) if offset is not None else now
    is_open, hours = opening(item.get("schedule"), local)
    rubrics = item.get("rubrics") if isinstance(item.get("rubrics"), list) else []
    rubric = next((_text(r.get("name")) for r in rubrics if isinstance(r, dict)), "")
    address = _text(item.get("address_name")) or _text(item.get("full_address_name"))
    comment = _text(item.get("address_comment"))
    return Place(
        id=place_id,
        name=name,
        address=f"{address}, {comment}" if address and comment else address,
        lat=lat,
        lon=lon,
        rating=round(rating, 1) if rating else None,
        reviews=int(count),
        rubric=rubric,
        distance=round(distance) if distance is not None else None,
        is_open=is_open,
        hours=hours,
    )


class DgisClient:
    """Клиент поиска 2ГИС. Без ключа не настроен и ничего не запрашивает."""

    def __init__(self, http: httpx.AsyncClient, key: str, base_url: str = API_URL) -> None:
        self._http = http
        self._key = key.strip()
        self._url = base_url.rstrip("/") + "/3.0/items"

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def search(
        self,
        query: str,
        *,
        lat: float,
        lon: float,
        radius: int,
        now: dt.datetime,
        sort: Sort = "relevance",
        open_now: bool = False,
        limit: int = MAX_PAGE,
    ) -> list[Place]:
        """Организации по запросу в круге вокруг точки. Пустой список — ничего не нашлось."""
        if not self.configured:
            raise DgisError("поиск мест на этом боте не настроен")
        point = f"{lon:.6f},{lat:.6f}"  # 2ГИС ждёт сначала долготу, потом широту
        params: dict[str, Any] = {
            "q": query,
            "key": self._key,
            "type": "branch",
            "point": point,
            "location": point,
            "radius": max(1, min(int(radius), MAX_RADIUS)),
            "sort": sort if sort in ("relevance", "rating", "distance") else "relevance",
            "page_size": max(1, min(limit, MAX_PAGE)),
            "locale": "ru_RU",
            "fields": FIELDS,
        }
        if open_now:
            params["work_time"] = "now"
        try:
            response = await self._http.get(self._url, params=params, timeout=TIMEOUT)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("2ГИС не ответил на поиск: %s", type(exc).__name__)
            raise DgisError("2ГИС сейчас не отвечает — попробуй позже") from exc
        meta = body.get("meta") if isinstance(body, dict) else None
        code = int(meta.get("code", response.status_code)) if isinstance(meta, dict) else 0
        if code == 404:
            return []
        if code != 200:
            raise self._error(code or response.status_code, meta)
        result = body.get("result") if isinstance(body.get("result"), dict) else {}
        places = []
        for item in result.get("items") or []:
            place = (
                parse_place(item, origin=(lat, lon), now=now) if isinstance(item, dict) else None
            )
            if place is not None:
                places.append(place)
        return places

    @staticmethod
    def _error(code: int, meta: Any) -> DgisError:
        error = meta.get("error") if isinstance(meta, dict) else None
        said = _text(error.get("message")) if isinstance(error, dict) else ""
        if code in (401, 403):
            return DgisError(
                "2ГИС не принял ключ бота или лимит запросов исчерпан — об этом нужно сказать "
                "владельцу бота",
                status=code,
            )
        if code == 429:
            return DgisError("2ГИС просит подождать — попробуй через минуту", status=code)
        if code >= 500:
            return DgisError("2ГИС сейчас не отвечает — попробуй позже", status=code)
        text = f"2ГИС не принял запрос: {said[:160]}" if said else "2ГИС не принял запрос"
        return DgisError(text, status=code)
