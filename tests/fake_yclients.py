"""Подставной YCLIENTS: отвечает в том виде, в каком ответы описаны в документации API.

Хранит салоны, услуги, мастеров и свободное время; запись занимает время, отмена освобождает.
Нарочно повторяет неровности настоящего сервиса: часть номеров приходит строками.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
from typing import Any

import httpx

TOKEN = "partner-secret"
HOST = "api.yclients.ru"


def _fail(status: int, message: str, code: int | None = None) -> httpx.Response:
    errors = [{"code": code, "message": message}] if code else []
    body = {"success": False, "meta": {"message": message, "errors": errors}}
    return httpx.Response(status, json=body)


def _ok(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"success": True, "data": data, "meta": []})


# Города справочника: название → номер, как их отдаёт настоящий сервис.
CITIES = {"Москва": 2, "Якутск": 303}


class FakeYclients:
    def __init__(self) -> None:
        self.token = TOKEN
        self.requests: list[tuple[str, str, dict[str, Any]]] = []  # метод, путь, тело
        self.city_listings = 0  # сколько раз запрошен список салонов города
        self.salons: dict[int, dict[str, Any]] = {}
        self.forms: dict[int, dict[str, int]] = {}
        self.services: dict[int, list[dict[str, Any]]] = {}
        self.staff: dict[int, list[dict[str, Any]]] = {}
        # Свободное время: филиал → мастер → день → множество «ЧЧ:ММ».
        self.free: dict[int, dict[int, dict[str, set[str]]]] = {}
        self.records: dict[int, dict[str, Any]] = {}
        self.sms_code = "4815"
        self.sent_codes: list[tuple[int, str]] = []
        self.offset = "+03:00"
        # Следующие ответы на путь, начинающийся с ключа: (код ответа, тело).
        self.failures: dict[str, list[httpx.Response]] = {}
        # Карточку филиала сервис отдаёт только из общего списка (как при закрытом доступе).
        self.card_closed = False
        # Как у части настоящих салонов: время «у любого мастера» показывается, но запись
        # к нему не принимается — отказ приходит без кода, одним текстом.
        self.any_master_refused = False
        # Время сеансов без ведущего нуля: «9:00» вместо «09:00».
        self.short_times = False
        self.down = False
        self._ids = itertools.count(1000)

    # --- наполнение ---

    def add_salon(
        self, company_id: int, title: str, address: str = "ул. Ленина, 1", *, city: str = "Москва",
        form_id: int | None = None, group_id: int = 0, **extra: Any,
    ) -> int:  # fmt: skip
        self.salons[company_id] = {
            "id": company_id, "title": title, "address": address, "city": city,
            "phone": "+7 495 000-00-00", "timezone_name": "Europe/Moscow",
            "phone_confirmation": False, "booking_email_required": False,
            "allow_change_record": True, "allow_delete_record": True, "active": "1",
            "group_id": group_id, **extra,
        }  # fmt: skip
        self.services.setdefault(company_id, [])
        self.staff.setdefault(company_id, [])
        self.free.setdefault(company_id, {})
        if form_id is not None:
            self.forms[form_id] = {"company_id": company_id, "group_id": group_id}
        return company_id

    def add_service(
        self, company_id: int, title: str, price: int = 1500, minutes: int = 60,
        category: str = "Стрижки",
    ) -> int:  # fmt: skip
        service_id = next(self._ids)
        self.services[company_id].append(
            {
                "id": service_id,
                "title": title,
                "category": category,
                "price_min": price,
                "price_max": price,
                "seance_length": minutes * 60,
            }
        )
        return service_id

    def add_master(self, company_id: int, name: str, specialization: str = "Парикмахер") -> int:
        staff_id = next(self._ids)
        self.staff[company_id].append(
            {"id": staff_id, "name": name, "specialization": specialization}
        )
        self.free[company_id][staff_id] = {}
        return staff_id

    def open(self, company_id: int, staff_id: int, day: dt.date, *times: str) -> None:
        """Мастер свободен в этот день в эти часы."""
        self.free[company_id][staff_id].setdefault(day.isoformat(), set()).update(times)

    def fail_next(
        self, path_start: str, status: int, message: str, code: int | None = None
    ) -> None:
        self.failures.setdefault(path_start, []).append(_fail(status, message, code))

    def paths(self, method: str | None = None) -> list[str]:
        return [path for verb, path, _ in self.requests if method is None or verb == method]

    def bodies(self, path_start: str) -> list[dict[str, Any]]:
        return [body for _, path, body in self.requests if path.startswith(path_start)]

    # --- ответы ---

    def _times(self, company_id: int, staff_id: int, day: str) -> list[str]:
        masters = self.free.get(company_id, {})
        chosen = [staff_id] if staff_id else list(masters)
        found: set[str] = set()
        for master in chosen:
            found |= masters.get(master, {}).get(day, set())
        return sorted(found)

    def _master_for(self, company_id: int, staff_id: int, day: str, time: str) -> int | None:
        masters = self.free.get(company_id, {})
        for master in [staff_id] if staff_id else list(masters):
            if time in masters.get(master, {}).get(day, set()):
                return master
        return None

    @staticmethod
    def _split(raw: Any) -> tuple[str, str]:
        """Время сеанса из запроса → (день, «ЧЧ:ММ») по часам салона."""
        text = str(raw).replace(" ", "T")
        return text[:10], text[11:16]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, path, body))
        if self.down:
            raise httpx.ConnectError("сервис недоступен", request=request)
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return _fail(401, "Необходима авторизация партнера")
        if request.headers.get("Accept") != "application/vnd.yclients.v2+json":
            return _fail(400, "Не указана версия API")
        for start, queue in self.failures.items():
            if path.startswith(start) and queue:
                return queue.pop(0)
        params = request.url.params
        parts = path.strip("/").split("/")
        head = parts[0]
        if head == "bookform":
            form = self.forms.get(int(parts[1]))
            return _ok({**form, "phone_confirmation": False}) if form else _fail(404, "Не найдено")
        if head == "cities":
            return _ok(
                [
                    {"id": number, "country_id": 1, "title": title}
                    for title, number in CITIES.items()
                ]
            )
        if head == "companies":
            found = list(self.salons.values())
            if params.get("id"):
                found = [s for s in found if s["id"] == int(params["id"])]
            if params.get("group_id"):
                found = [s for s in found if s["group_id"] == int(params["group_id"])]
            if params.get("city_id"):
                # Список салонов города — постранично, как у настоящего сервиса.
                self.city_listings += 1
                found = [s for s in found if CITIES.get(s["city"]) == int(params["city_id"])]
                count, page = int(params.get("count", 20)), int(params.get("page", 1))
                found = found[(page - 1) * count : page * count]
            return _ok([{k: v for k, v in salon.items() if k != "group_id"} for salon in found])
        if head == "company":
            if self.card_closed:
                return _fail(403, "Нет прав на управление компанией")
            salon = self.salons.get(int(parts[1]))
            return _ok(salon) if salon else _fail(404, "Компания не найдена")
        if head == "user" and parts[1] == "records":
            return self._delete(int(parts[2]), parts[3])
        company_id = int(parts[1])
        if company_id not in self.salons:
            return _fail(404, "Компания не найдена")
        if head == "book_services":
            titles = dict.fromkeys(s["category"] for s in self.services[company_id])
            ids = {title: 500 + n for n, title in enumerate(titles)}
            return _ok(
                {
                    "events": [],
                    "services": [
                        {
                            **{k: v for k, v in s.items() if k != "category"},
                            "category_id": ids[s["category"]],
                        }
                        for s in self.services[company_id]
                    ],
                    "category": [{"id": n, "title": title} for title, n in ids.items()],
                }
            )
        if head == "book_staff":
            return _ok(
                [
                    # Номер мастера приходит строкой — как в примере из документации.
                    {
                        **master,
                        "id": str(master["id"]),
                        "bookable": bool(self.free[company_id].get(master["id"])),
                    }
                    for master in self.staff[company_id]
                ]
            )
        if head == "book_dates":
            staff_id = int(params.get("staff_id") or 0)
            masters = self.free[company_id]
            days = sorted(
                {
                    day
                    for master, by_day in masters.items()
                    if not staff_id or master == staff_id
                    for day, times in by_day.items()
                    if times
                }
            )
            return _ok({"booking_dates": days, "working_dates": days})
        if head == "book_times":
            staff_id, day = int(parts[2]), parts[3]
            length = max((s["seance_length"] for s in self.services[company_id]), default=3600)
            return _ok(
                [
                    {
                        "time": time.lstrip("0") if self.short_times else time,
                        "seance_length": length,
                        "sum_length": length,
                        "datetime": f"{day}T{time}:00{self.offset}",
                    }
                    for time in self._times(company_id, staff_id, day)
                ]
            )
        if head == "book_check":
            return self._check(company_id, body) or httpx.Response(
                201, json={"success": True, "meta": {"message": "Created"}}
            )
        if head == "book_code":
            self.sent_codes.append((company_id, body.get("phone", "")))
            return httpx.Response(201, json={"success": True, "meta": {"message": "Created"}})
        if head == "book_record" and request.method == "POST":
            return self._book(company_id, body)
        if head == "book_record" and request.method == "PUT":
            return self._move(company_id, int(parts[2]), body)
        if head == "book_record" and request.method == "GET":
            record = self.records.get(int(parts[2]))
            if record is None or record["hash"] != parts[3] or record["company_id"] != company_id:
                return httpx.Response(404, json={"errors": {"code": 404, "message": "Не найдено"}})
            return httpx.Response(200, json={"id": int(parts[2]), "deleted": record["deleted"]})
        return _fail(404, "Метод не найден")

    def _check(self, company_id: int, body: dict[str, Any]) -> httpx.Response | None:
        appointment = body["appointments"][0]
        known = {s["id"] for s in self.services[company_id]}
        if not set(appointment.get("services") or []) <= known or not appointment.get("services"):
            return _fail(422, "Нет записи на указанную услуги/акции", 438)
        day, time = self._split(appointment["datetime"])
        staff_id = int(appointment["staff_id"])
        if not staff_id and self.any_master_refused:
            return _fail(422, "Нет доступных для записи сотрудников")
        if self._master_for(company_id, staff_id, day, time) is None:
            if not staff_id:
                return _fail(422, "Нет доступных для записи сотрудников", 436)
            return _fail(422, "Выбранное время уже занято или является нерабочим.", 433)
        return None

    def _book(self, company_id: int, body: dict[str, Any]) -> httpx.Response:
        salon = self.salons[company_id]
        phone = str(body.get("phone", ""))
        if not phone.isdigit() or len(phone) < 11:
            return _fail(422, "Телефон в неправильном формате", 431)
        if not str(body.get("fullname", "")).strip():
            return _fail(422, "Не указано имя клиента", 435)
        if "email" not in body:
            return _fail(422, "Не указан email")
        if salon["booking_email_required"] and not body["email"]:
            return _fail(422, "Не указан email")
        if salon["phone_confirmation"] and str(body.get("code", "")) != self.sms_code:
            return _fail(422, "Неверный код подтверждения", 432)
        problem = self._check(company_id, body)
        if problem is not None:
            return problem
        appointment = body["appointments"][0]
        day, time = self._split(appointment["datetime"])
        staff_id = int(appointment["staff_id"])
        master = self._master_for(company_id, staff_id, day, time)
        assert master is not None
        self.free[company_id][master][day].discard(time)
        record_id = next(self._ids)
        self.records[record_id] = {
            "company_id": company_id, "hash": f"hash{record_id}", "master": master,
            "master_requested": bool(staff_id), "day": day, "time": time, "deleted": False,
            "services": appointment["services"], "phone": phone, "fullname": body["fullname"],
            "email": body["email"], "comment": body.get("comment", ""),
        }  # fmt: skip
        return _ok(
            [{"id": appointment["id"], "record_id": record_id, "record_hash": f"hash{record_id}"}],
            status=201,
        )

    def _move(self, company_id: int, record_id: int, body: dict[str, Any]) -> httpx.Response:
        record = self.records.get(record_id)
        if record is None or record["deleted"] or record["company_id"] != company_id:
            return _fail(404, "Запись не найдена")
        if not self.salons[company_id]["allow_change_record"]:
            return _fail(403, "Перенос записи запрещён")
        day, time = self._split(body["datetime"])
        wanted = record["master"] if record["master_requested"] else 0
        master = self._master_for(company_id, wanted, day, time)
        if master is None:
            return _fail(422, "Выбранное время уже занято или является нерабочим.", 433)
        self.free[company_id][record["master"]].setdefault(record["day"], set()).add(record["time"])
        self.free[company_id][master][day].discard(time)
        record.update(master=master, day=day, time=time)
        return _ok({"id": record_id, "date": f"{day} {time}:00"})

    def _delete(self, record_id: int, record_hash: str) -> httpx.Response:
        record = self.records.get(record_id)
        if record is None or record["hash"] != record_hash or record["deleted"]:
            return _fail(404, "Запись не найдена")
        if not self.salons[record["company_id"]]["allow_delete_record"]:
            return _fail(403, "Удаление записи запрещено")
        record["deleted"] = True
        free = self.free[record["company_id"]][record["master"]]
        free.setdefault(record["day"], set()).add(record["time"])
        return httpx.Response(204)
