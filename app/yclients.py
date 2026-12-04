"""Онлайн-запись в салоны через YCLIENTS: услуги, свободное время, запись, перенос, отмена.

Используются только методы онлайн-записи из официального описания API
(https://developers.yclients.com): им достаточно ключа партнёра, а записью потом управляет
тот, у кого есть её номер и секретный хеш, — то есть бот от имени клиента. Данных салона
(клиентская база, журнал) бот не видит и не запрашивает.

Ответы сервиса неоднородны: номера приходят то числами, то строками, время — то строкой
ISO 8601, то числом секунд. Поэтому разбор здесь терпим к форме, а всё, что нужно вернуть
сервису как есть (время сеанса), хранится в исходном виде.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.errors import AssistantError

log = logging.getLogger(__name__)

API_URL = "https://api.yclients.ru"
ACCEPT = "application/vnd.yclients.v2+json"
TIMEOUT = 20.0
# «Любой свободный мастер» в методах онлайн-записи.
ANY_MASTER = 0

# Коды ошибок онлайн-записи из описания API → что сказать человеку.
_BOOKING_ERRORS = {
    431: "салон не принял номер телефона — проверь, верно ли он записан",
    432: "код из SMS не подошёл",
    433: "это время уже занято",
    434: "салон не принимает онлайн-запись с этого номера — лучше позвонить в салон",
    435: "салону нужно имя клиента",
    436: "на это время нет свободных мастеров",
    437: "это время пересекается с другой твоей записью в этом салоне",
    438: "салон больше не записывает на эту услугу онлайн",
}
WRONG_CODE = 432
NO_FREE_MASTER = 436
# Те же отказы, когда сервис присылает их без кода — только словами.
_SPOKEN_ERRORS = (
    ("нет доступных для записи сотрудников", 436),
    ("время уже занято", 433),
)
# Скольких мастеров перебрать, когда салон не записывает «к любому свободному».
MASTERS_TO_TRY = 12
TIME_TAKEN = (433, 436, 437)

# Ссылка на онлайн-запись: n12345.yclients.com/company/678/… Буква и цифры в начале адреса —
# номер формы записи, число после /company/ — номер филиала.
_FORM_RE = re.compile(r"(?<![a-z0-9.-])[a-z](\d{2,12})\.yclients\.(?:com|ru)\b", re.IGNORECASE)
_COMPANY_RE = re.compile(r"yclients\.(?:com|ru)/\S*?company/(\d{1,12})", re.IGNORECASE)


class YclientsError(AssistantError):
    """Сервис записи отказал; текст — для человека."""

    def __init__(self, message: str, *, status: int = 0, code: int | None = None) -> None:
        self.status = status
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class LinkRef:
    """Что удалось понять из ссылки на онлайн-запись."""

    form_id: int | None = None
    company_id: int | None = None


@dataclass(frozen=True, slots=True)
class Salon:
    id: int
    title: str
    address: str = ""
    city: str = ""
    phone: str = ""
    timezone: str = ""
    # Салон просит подтвердить телефон кодом из SMS перед записью.
    phone_confirmation: bool = False
    email_required: bool = False
    allow_change: bool = True
    allow_delete: bool = True
    # За сколько секунд до визита салон перестаёт принимать перенос и отмену онлайн.
    change_delay: int = 0
    delete_delay: int = 0

    @property
    def place(self) -> str:
        """Город и адрес одной строкой; город не повторяется, если он уже есть в адресе."""
        if self.city and self.city.casefold() in self.address.casefold():
            return self.address
        return ", ".join(part for part in (self.city, self.address) if part)

    def tz(self, fallback: dt.tzinfo) -> dt.tzinfo:
        """Часовой пояс салона; если сервис его не назвал — пояс пользователя."""
        try:
            return ZoneInfo(self.timezone) if self.timezone else fallback
        except (ZoneInfoNotFoundError, ValueError):
            return fallback


@dataclass(frozen=True, slots=True)
class Service:
    id: int
    title: str
    category: str = ""
    price_min: float = 0
    price_max: float = 0
    seconds: int | None = None

    @property
    def price(self) -> str:
        """Цена словами: «1 500 ₽», «от 1 500 до 2 000 ₽» или пусто, если салон её не указал."""
        low, high = self.price_min, self.price_max or self.price_min

        def money(value: float) -> str:
            return f"{int(value):,}".replace(",", " ")

        if not low and not high:
            return ""
        if low and high and low != high:
            return f"от {money(low)} до {money(high)} ₽"
        return f"{money(high or low)} ₽"


@dataclass(frozen=True, slots=True)
class Master:
    id: int
    name: str
    specialization: str = ""
    bookable: bool = True


@dataclass(frozen=True, slots=True)
class Slot:
    """Свободное время. `raw` — время в том виде, в каком его прислал сервис: его же он ждёт
    обратно при записи."""

    time: str  # «15:00» по часам салона
    start: dt.datetime
    seconds: int
    raw: Any


@dataclass(frozen=True, slots=True)
class Record:
    """Созданная запись: по номеру и хешу её можно посмотреть и отменить."""

    record_id: int
    record_hash: str


def parse_link(text: str) -> LinkRef | None:
    """Достаёт из текста номер формы записи и номер филиала. None — ссылки YCLIENTS нет."""
    form = _FORM_RE.search(text)
    company = _COMPANY_RE.search(text)
    if form is None and company is None:
        return None
    return LinkRef(
        form_id=int(form.group(1)) if form else None,
        company_id=int(company.group(1)) if company else None,
    )


def normalize_phone(text: str) -> str | None:
    """Телефон цифрами, как его ждёт сервис: «79161502239». None — на номер не похоже."""
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]  # российская запись через восьмёрку
    if len(digits) == 10 and digits[0] == "9":
        digits = "7" + digits
    return digits if 11 <= len(digits) <= 15 else None


def mask_phone(phone: str) -> str:
    """«+7 916 •••-••-39»: номер узнаваем для владельца, но не раскрыт целиком.

    Звёздочки здесь не годятся: в ответах ассистента они означают выделение текста.
    """
    if len(phone) < 7:
        return "+" + phone
    return f"+{phone[:-10]} {phone[-10:-7]} •••-••-{phone[-2:]}"


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _text(value: Any) -> str:
    """Строка из ответа сервиса. Названия приходят с HTML-кодами: «head&#039;s shave»."""
    if not isinstance(value, str | int | float):
        return ""
    return " ".join(html.unescape(str(value)).split())


def _clock(value: Any) -> str:
    """Время сеанса в виде «ЧЧ:ММ»: сервис присылает его и как «9:00», и как «09:00»."""
    found = re.match(r"\s*(\d{1,2}):(\d{2})", str(value))
    return f"{int(found.group(1)):02d}:{found.group(2)}" if found else ""


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false")
    return bool(value)


def _moment(raw: Any, day: dt.date, time: str, tz: dt.tzinfo) -> dt.datetime:
    """Начало сеанса. Сервис присылает его строкой ISO или числом секунд; если разобрать не
    удалось, время собирается из дня и «ЧЧ:ММ» по часам салона."""
    if isinstance(raw, int | float) and raw > 0:
        return dt.datetime.fromtimestamp(raw, dt.UTC).astimezone(tz)
    if isinstance(raw, str):
        try:
            parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return parsed.astimezone(tz) if parsed.tzinfo else parsed.replace(tzinfo=tz)
        except ValueError:
            pass
    hours, _, minutes = time.partition(":")
    return dt.datetime.combine(day, dt.time(_int(hours), _int(minutes)), tz)


def _salon(data: dict[str, Any]) -> Salon:
    phones = data.get("phones")
    phone = _text(data.get("phone")) or (
        _text(phones[0]) if isinstance(phones, list) and phones else ""
    )
    return Salon(
        id=_int(data.get("id")),
        title=_text(data.get("title")) or "Салон",
        address=_text(data.get("address")),
        city=_text(data.get("city")),
        phone=phone,
        timezone=_text(data.get("timezone_name")),
        phone_confirmation=_flag(data.get("phone_confirmation")),
        email_required=_flag(data.get("booking_email_required")),
        allow_change=_flag(data.get("allow_change_record"), True),
        allow_delete=_flag(data.get("allow_delete_record"), True),
        change_delay=max(0, _int(data.get("allow_change_record_delay_step"))),
        delete_delay=max(0, _int(data.get("allow_delete_record_delay_step"))),
    )


# --- поиск салона по названию ---
#
# Искать по названию YCLIENTS не умеет: фильтр по имени он не принимает. Зато отдаёт список
# салонов города. Бот читает его целиком и ищет сам, поэтому поиск работает только там, где
# салонов не тысячи: в Якутске их полторы сотни и список приходит за пять секунд, а в Москве —
# больше шести тысяч, и там по-прежнему нужна ссылка на онлайн-запись.
CITY_PAGE = 300
CITY_PAGES = 2
# Столько секунд список салонов города считается свежим.
DIRECTORY_TTL = 6 * 3600.0
RUSSIA = 1
# Слова, которые человек добавляет к названию, а в самом названии их может не быть.
_GENERIC = frozenset(
    [
        "салон",
        "салона",
        "красоты",
        "барбершоп",
        "барбершопа",
        "barbershop",
        "парикмахерская",
        "парикмахерской",
        "студия",
        "студии",
        "клиника",
        "клиники",
        "центр",
        "центра",
        "beauty",
        "salon",
        "studio",
        "в",
        "на",
    ]
)
_LATIN = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s",
    "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}  # fmt: skip


def _plain(text: str) -> str:
    """Название без регистра, кавычек и знаков: так его сравнивают."""
    text = re.sub(r"[^\w\s]", " ", text.casefold().replace("ё", "е"))
    return " ".join(text.split())


def city_name(text: str) -> str:
    """Название города для сравнения: без регистра, знаков и «г.» в начале."""
    return _plain(text).removeprefix("г ").removeprefix("город ")


def _latin(text: str) -> str:
    """Те же слова латиницей: «Кедр-Барбер» и «Kedr-Barber» — одно и то же название."""
    return "".join(_LATIN.get(char, char) for char in text)


# Латинские буквы, которые по-русски на слух не различаются.
_SOUND = str.maketrans({"w": "v", "c": "k", "q": "k", "x": "ks", "z": "s"})
_VOWELS = frozenset("aeiouy")
# Короче этого согласные названия совпадают слишком часто, чтобы на них полагаться.
MIN_SKELETON = 4


def _comparable(text: str, town: str) -> str:
    """Название для сравнения: латиницей и без города — «Sunrise Якутск» это «Sunrise»."""
    words = _latin(_plain(text)).split()
    # Город узнаётся и в падеже: «в Якутске», «из Москвы» — по началу слова.
    stems = [word[: max(4, len(word) - 1)] for word in _latin(city_name(town)).split()]
    kept = [word for word in words if not any(word.startswith(stem) for stem in stems)]
    return " ".join(kept or words)


def _skeleton(text: str) -> str:
    """Согласные названия подряд: «санрайз» и «Sunrise» на слух одно и то же — «snrs»."""
    letters = text.replace("ph", "f").replace("ck", "k").translate(_SOUND)
    kept = [char for char in letters if char.isalpha() and char not in _VOWELS]
    # Сдвоенные согласные на слух не отличаются от одиночных.
    return "".join(char for index, char in enumerate(kept) if not index or char != kept[index - 1])


def match_salons(
    salons: Sequence[Salon], name: str, limit: int = 12, town: str = ""
) -> list[Salon]:
    """Салоны, название которых подходит под сказанное человеком; лучшие совпадения — первыми.

    Точное совпадение вытесняет остальные: если салон «Аура» есть, «Аура эстетики» не нужна.
    `town` — город поиска: его часто называют вместе с салоном, а в самом названии его нет.
    """
    wanted = _comparable(name, town)
    if not wanted:
        return []
    words = [word for word in wanted.split() if word not in {_latin(g) for g in _GENERIC}]
    words = words or wanted.split()
    core = " ".join(words)
    ranked: list[tuple[int, str, Salon]] = []
    for salon in salons:
        title = _comparable(salon.title, town)
        if title in (wanted, core):
            rank = 0
        elif core in title:
            rank = 1
        elif all(word in title for word in words):
            rank = 2
        elif SequenceMatcher(None, core, title).ratio() >= 0.8:
            rank = 3
        else:
            continue
        ranked.append((rank, salon.title, salon))
    if not ranked:
        return []
    best = min(rank for rank, _, _ in ranked)
    # Точное совпадение — только оно; иначе всё, что подошло, лучшее первым.
    kept = [item for item in ranked if item[0] == best] if best == 0 else ranked
    return [salon for _, _, salon in sorted(kept, key=lambda item: item[:2])][:limit]


def sound_alike(salons: Sequence[Salon], name: str, limit: int = 3, town: str = "") -> list[Salon]:
    """Салоны, название которых звучит как сказанное: «санрайз» — это Sunrise.

    Латинское название часто пишут и диктуют русскими буквами, и гласные при этом гуляют.
    Сравниваются только согласные, поэтому совпадение не точное: такой салон нужно предложить
    человеку, а не выбирать за него.
    """
    words = [w for w in _comparable(name, town).split() if w not in {_latin(g) for g in _GENERIC}]
    wanted = _skeleton(" ".join(words))
    if len(wanted) < MIN_SKELETON:
        return []
    found = [s for s in salons if _skeleton(_comparable(s.title, town)) == wanted]
    return sorted(found, key=lambda salon: salon.title)[:limit]


def _error(status: int, body: Any) -> YclientsError:
    """Ответ сервиса с ошибкой → исключение с текстом для человека."""
    meta = body.get("meta") if isinstance(body, dict) else None
    raw_errors = body.get("errors") if isinstance(body, dict) else None
    errors: list[Any] = []
    if isinstance(meta, dict) and isinstance(meta.get("errors"), list):
        errors += meta["errors"]
    if isinstance(raw_errors, dict):
        errors.append(raw_errors)
    elif isinstance(raw_errors, list):
        errors += raw_errors
    codes = [_int(item.get("code")) for item in errors if isinstance(item, dict)]
    for code in codes:
        if code in _BOOKING_ERRORS:
            return YclientsError(_BOOKING_ERRORS[code], status=status, code=code)
    # На деле сервис нередко отказывает без кода, одним текстом: узнаём отказ по словам.
    spoken = _text(meta.get("message")).casefold() if isinstance(meta, dict) else ""
    for words, code in _SPOKEN_ERRORS:
        if words in spoken:
            return YclientsError(_BOOKING_ERRORS[code], status=status, code=code)
    if status == 401:
        return YclientsError(
            "сервис записи не принял ключ бота — об этом нужно сказать владельцу бота",
            status=status,
        )
    if status == 403:
        return YclientsError(
            "салон не разрешает это действие через сторонние приложения — лучше позвонить в салон",
            status=status,
        )
    if status == 404:
        return YclientsError("такого салона или записи в YCLIENTS нет", status=status)
    if status == 429:
        return YclientsError(
            "сервис записи просит подождать — попробуй через минуту", status=status
        )
    if status >= 500:
        return YclientsError("сервис записи сейчас не отвечает — попробуй позже", status=status)
    said = ""
    for item in errors:
        if isinstance(item, dict) and _text(item.get("message")):
            said = _text(item["message"])
            break
    if not said and isinstance(meta, dict):
        said = _text(meta.get("message"))
    return YclientsError(
        f"сервис записи отказал: {said[:200]}" if said else "сервис записи отказал",
        status=status,
        code=codes[0] if codes else None,
    )


class YclientsClient:
    """Клиент онлайн-записи YCLIENTS. Без ключа партнёра не настроен и ничего не запрашивает."""

    def __init__(self, http: httpx.AsyncClient, token: str, base_url: str = API_URL) -> None:
        self._http = http
        self._token = token.strip()
        self._base = base_url.rstrip("/") + "/api/v1"
        # Города справочника и салоны уже просмотренных городов: они меняются редко.
        self._cities: dict[str, int] | None = None
        self._directory: dict[int, tuple[float, list[Salon] | None]] = {}

    @property
    def configured(self) -> bool:
        return bool(self._token)

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, Any]] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        if not self.configured:
            raise YclientsError("запись в салоны на этом боте не настроена")
        headers = {
            "Accept": ACCEPT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._token}",
        }
        try:
            response = await self._http.request(
                method, f"{self._base}/{path}", params=params, json=json, headers=headers,
                timeout=TIMEOUT,
            )  # fmt: skip
        except httpx.HTTPError as exc:
            log.warning("YCLIENTS не ответил на %s %s: %s", method, path, exc)
            raise YclientsError("сервис записи сейчас не отвечает — попробуй позже") from exc
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        failed = isinstance(body, dict) and body.get("success") is False
        if response.status_code >= 400 or failed:
            raise _error(response.status_code, body)
        return body.get("data", body) if isinstance(body, dict) else body

    # --- салоны ---

    async def form(self, form_id: int) -> tuple[int, int]:
        """Форма онлайн-записи → (номер филиала, номер сети; 0 — салон не сетевой)."""
        data = await self._call("GET", f"bookform/{form_id}")
        if not isinstance(data, dict):
            raise YclientsError("такого салона или записи в YCLIENTS нет", status=404)
        return _int(data.get("company_id")), _int(data.get("group_id"))

    async def salon(self, company_id: int) -> Salon:
        try:
            data = await self._call("GET", f"company/{company_id}/")
        except YclientsError as exc:
            if exc.status not in (401, 403):
                raise
            # Карточка филиала закрыта для ключа партнёра — берём её из общего списка.
            found = await self._call("GET", "companies", params=[("id", company_id)])
            data = found[0] if isinstance(found, list) and found else None
        if not isinstance(data, dict) or not _int(data.get("id")):
            raise YclientsError("такого салона или записи в YCLIENTS нет", status=404)
        return _salon(data)

    async def branches(self, group_id: int, limit: int = 30) -> list[Salon]:
        """Филиалы сети, в которые можно записаться."""
        params = [("group_id", group_id), ("active", 1), ("count", limit), ("page", 1)]
        data = await self._call("GET", "companies", params=params)
        return (
            [_salon(item) for item in data if isinstance(item, dict)]
            if isinstance(data, list)
            else []
        )

    # --- поиск салона по названию ---

    async def city_id(self, name: str) -> int | None:
        """Номер города в справочнике YCLIENTS; None — такого города там нет."""
        if self._cities is None:
            data = await self._call("GET", "cities", params=[("country_id", RUSSIA)])
            self._cities = {
                _plain(_text(item.get("title"))): _int(item.get("id"))
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
            }
        return self._cities.get(city_name(name)) or None

    async def city_salons(self, city_id: int) -> list[Salon] | None:
        """Салоны города, в которые можно записаться онлайн.

        None — город слишком большой, чтобы читать его список целиком: там нужна ссылка.
        """
        cached = self._directory.get(city_id)
        if cached is not None and time.monotonic() - cached[0] < DIRECTORY_TTL:
            return cached[1]
        salons: list[Salon] | None = []
        for page in range(1, CITY_PAGES + 1):
            params = [
                ("city_id", city_id), ("active", 1), ("count", CITY_PAGE), ("page", page),
            ]  # fmt: skip
            data = await self._call("GET", "companies", params=params)
            items = (
                [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
            )
            assert salons is not None
            salons += [_salon(item) for item in items if _int(item.get("id"))]
            if len(items) < CITY_PAGE:
                break
        else:
            salons = None  # и последняя страница полна: город больше, чем бот готов читать
        self._directory[city_id] = (time.monotonic(), salons)
        return salons

    # --- что и когда свободно ---

    async def services(self, company_id: int, staff_id: int = ANY_MASTER) -> list[Service]:
        params = [("staff_id", staff_id)] if staff_id else None
        data = await self._call("GET", f"book_services/{company_id}", params=params)
        if not isinstance(data, dict):
            return []
        raw_categories = data.get("category") or data.get("categories") or []
        categories = {
            _int(item.get("id")): _text(item.get("title"))
            for item in raw_categories
            if isinstance(item, dict)
        }
        result = []
        for item in data.get("services") or []:
            if not isinstance(item, dict) or not _int(item.get("id")):
                continue
            seconds = _int(item.get("seance_length"))
            result.append(
                Service(
                    id=_int(item["id"]),
                    title=_text(item.get("title")),
                    category=categories.get(_int(item.get("category_id")), ""),
                    price_min=_float(item.get("price_min")),
                    price_max=_float(item.get("price_max")),
                    seconds=seconds or None,
                )
            )
        return result

    async def masters(self, company_id: int, service_ids: list[int]) -> list[Master]:
        params = [("service_ids[]", service_id) for service_id in service_ids]
        data = await self._call("GET", f"book_staff/{company_id}", params=params)
        return [
            Master(
                id=_int(item.get("id")),
                name=_text(item.get("name")),
                specialization=_text(item.get("specialization")),
                bookable=_flag(item.get("bookable"), True),
            )
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and _int(item.get("id"))
        ]

    async def days(
        self, company_id: int, service_ids: list[int], staff_id: int, tz: dt.tzinfo
    ) -> list[dt.date]:
        """Ближайшие дни, в которые есть свободное время."""
        params: list[tuple[str, Any]] = [("service_ids[]", sid) for sid in service_ids]
        if staff_id:
            params.append(("staff_id", staff_id))
        data = await self._call("GET", f"book_dates/{company_id}", params=params)
        found: set[dt.date] = set()
        for raw in (data.get("booking_dates") or []) if isinstance(data, dict) else []:
            if isinstance(raw, int | float):
                found.add(dt.datetime.fromtimestamp(raw, dt.UTC).astimezone(tz).date())
            elif isinstance(raw, str):
                try:
                    found.add(dt.date.fromisoformat(raw[:10]))
                except ValueError:
                    continue
        return sorted(found)

    async def times(
        self, company_id: int, staff_id: int, day: dt.date, service_ids: list[int], tz: dt.tzinfo
    ) -> list[Slot]:
        """Свободное время в этот день; `staff_id` 0 — у любого мастера."""
        params = [("service_ids[]", service_id) for service_id in service_ids]
        path = f"book_times/{company_id}/{staff_id}/{day.isoformat()}"
        data = await self._call("GET", path, params=params)
        slots = []
        for item in data if isinstance(data, list) else []:
            time = _clock(item.get("time")) if isinstance(item, dict) else ""
            if not time:
                continue
            raw = item.get("datetime")
            slots.append(
                Slot(
                    time=time,
                    start=_moment(raw, day, time, tz),
                    seconds=_int(item.get("seance_length")),
                    raw=raw if raw not in (None, "") else f"{day.isoformat()}T{time}:00",
                )
            )
        return sorted(slots, key=lambda slot: slot.start)

    async def free_master(
        self, company_id: int, service_ids: list[int], wanted: Slot, tz: dt.tzinfo
    ) -> tuple[Master, Slot] | None:
        """Мастер, свободный в это время. Нужен, когда салон не записывает «к любому».

        Свободное время «у любого мастера» такие салоны показывают, а саму запись принимают
        только к конкретному — поэтому бот сам находит того, кто свободен.
        """
        day = wanted.start.astimezone(tz).date()
        masters = [m for m in await self.masters(company_id, service_ids) if m.bookable]
        for master in masters[:MASTERS_TO_TRY]:
            for slot in await self.times(company_id, master.id, day, service_ids, tz):
                if slot.start == wanted.start:
                    return master, slot
        return None

    # --- запись ---

    @staticmethod
    def _appointment(service_ids: list[int], staff_id: int, raw_time: Any) -> dict[str, Any]:
        return {"id": 1, "services": service_ids, "staff_id": staff_id, "datetime": raw_time}

    async def check(
        self, company_id: int, service_ids: list[int], staff_id: int, raw_time: Any
    ) -> None:
        """Проверяет, что на это время ещё можно записаться; иначе — ошибка с причиной."""
        body = {"appointments": [self._appointment(service_ids, staff_id, raw_time)]}
        await self._call("POST", f"book_check/{company_id}", json=body)

    async def send_code(self, company_id: int, phone: str, name: str) -> None:
        """Просит сервис отправить на телефон SMS с кодом подтверждения."""
        body = {"phone": phone, "fullname": name}
        await self._call("POST", f"book_code/{company_id}", json=body)

    async def book(
        self,
        company_id: int,
        *,
        phone: str,
        name: str,
        email: str,
        service_ids: list[int],
        staff_id: int,
        raw_time: Any,
        code: str | None = None,
        comment: str = "",
    ) -> Record:
        body: dict[str, Any] = {
            "phone": phone,
            "fullname": name,
            "email": email,
            "comment": comment,
            "appointments": [self._appointment(service_ids, staff_id, raw_time)],
        }
        if code:
            body["code"] = code
        data = await self._call("POST", f"book_record/{company_id}", json=body)
        first = data[0] if isinstance(data, list) and data else None
        if not isinstance(first, dict) or not _int(first.get("record_id")):
            raise YclientsError("сервис записи не подтвердил запись — проверь её в салоне")
        return Record(_int(first["record_id"]), _text(first.get("record_hash")))

    async def move(self, company_id: int, record_id: int, raw_time: Any) -> None:
        """Переносит запись на другое свободное время (в том виде, как его прислал сервис)."""
        body = {"datetime": raw_time}
        await self._call("PUT", f"book_record/{company_id}/{record_id}", json=body)

    async def cancel(self, record_id: int, record_hash: str) -> None:
        await self._call("DELETE", f"user/records/{record_id}/{record_hash}")
