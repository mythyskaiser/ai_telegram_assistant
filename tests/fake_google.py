"""Имитация Google OAuth, Calendar и Gmail поверх httpx.MockTransport.

Вынесена в отдельный модуль без зависимости от pytest: ею пользуются и тесты,
и скрипт проверки LLM на сценариях из ТЗ (scripts/check_llm.py).
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
from typing import Any
from urllib.parse import parse_qs

import httpx

from app.google.oauth import SCOPES
from app.timeutils import UTC, utcnow


class FakeGoogle:
    """Имитация Google OAuth, Calendar и Gmail поверх httpx.MockTransport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.calendars: dict[str, dict[str, Any]] = {
            "me@gmail.com": {"summary": "Иван", "primary": True},
            "work@group": {"summary": "Работа"},
            "family@group": {"summary": "Семья"},
        }
        self.events: dict[str, dict[str, dict[str, Any]]] = {cid: {} for cid in self.calendars}
        self.messages: dict[str, dict[str, Any]] = {}
        self.token_error: str | None = None
        self.grant_refresh_token = True
        self._ids = itertools.count(1)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # наполнение

    def add_event(
        self,
        calendar_id: str,
        title: str,
        start: dt.datetime | dt.date,
        end: dt.datetime | dt.date,
        **extra: Any,
    ) -> str:
        event_id = f"ev{next(self._ids)}"
        key = "dateTime" if isinstance(start, dt.datetime) else "date"
        self.events[calendar_id][event_id] = {
            "id": event_id,
            "status": "confirmed",
            "summary": title,
            "start": {key: start.isoformat()},
            "end": {key: end.isoformat()},
            **extra,
        }
        return event_id

    def add_message(
        self,
        sender: str,
        subject: str,
        snippet: str,
        *,
        body: str = "ПОЛНЫЙ ТЕКСТ ПИСЬМА",
        date: dt.datetime | None = None,
        important: bool = False,
        unread: bool = True,
    ) -> str:
        message_id = f"m{next(self._ids)}"
        labels = ["INBOX"] + (["UNREAD"] if unread else []) + (["IMPORTANT"] if important else [])
        self.messages[message_id] = {
            "id": message_id,
            "labelIds": labels,
            "snippet": snippet,
            "internalDate": str(int((date or utcnow()).timestamp() * 1000)),
            "headers": {"From": sender, "Subject": subject, "Date": "ignored"},
            "body": body,
        }
        return message_id

    def paths(self, method: str | None = None) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests if method in (None, r.method)]

    # маршрутизация

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "oauth2.googleapis.com":
            return self._oauth(request, path)
        if request.headers.get("authorization", "").removeprefix("Bearer ") == "":
            return httpx.Response(401, json={"error": {"message": "no token"}})
        if host == "gmail.googleapis.com":
            return self._gmail(request, path.removeprefix("/gmail/v1/users/me"))
        if host == "www.googleapis.com" and path.startswith("/calendar/v3"):
            return self._calendar(request, path.removeprefix("/calendar/v3"))
        return httpx.Response(404, json={"error": {"message": f"unexpected {host}{path}"}})

    def _oauth(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/revoke":
            return httpx.Response(200, json={})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if self.token_error:
            return httpx.Response(400, json={"error": self.token_error})
        payload: dict[str, Any] = {
            "access_token": f"access-{next(self._ids)}",
            "expires_in": 3600,
            "scope": " ".join(SCOPES),
            "token_type": "Bearer",
        }
        if form["grant_type"] == "authorization_code" and self.grant_refresh_token:
            payload["refresh_token"] = "refresh-secret"
        return httpx.Response(200, json=payload)

    def _gmail(self, request: httpx.Request, path: str) -> httpx.Response:
        params = request.url.params
        unread = sorted(
            (m for m in self.messages.values() if "UNREAD" in m["labelIds"]),
            key=lambda m: int(m["internalDate"]),
            reverse=True,
        )
        if path == "/profile":
            return httpx.Response(200, json={"emailAddress": "me@gmail.com"})
        if path == "/labels/INBOX":
            return httpx.Response(200, json={"id": "INBOX", "messagesUnread": len(unread)})
        if path == "/messages":
            if "is:important" in params.get("q", ""):
                unread = [m for m in unread if "IMPORTANT" in m["labelIds"]]
            senders = re.search(r"from:\(([^)]*)\)", params.get("q", ""))
            if senders:
                # Настоящий поиск Gmail нестрогий: адрес совпадает и как часть более длинного.
                wanted = [a.lower() for a in senders.group(1).split(" OR ")]
                unread = [
                    m for m in unread if any(a in m["headers"]["From"].lower() for a in wanted)
                ]
            limit = int(params.get("maxResults", 100))
            return httpx.Response(200, json={"messages": [{"id": m["id"]} for m in unread[:limit]]})
        message = self.messages.get(path.removeprefix("/messages/"))
        if message is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        result: dict[str, Any] = {
            "id": message["id"],
            "labelIds": message["labelIds"],
            "snippet": message["snippet"],
            "internalDate": message["internalDate"],
            "payload": {
                "headers": [{"name": k, "value": v} for k, v in message["headers"].items()]
            },
        }
        if params.get("format") != "metadata":
            # Настоящий Gmail в остальных форматах отдаёт тело письма.
            result["payload"]["body"] = {"data": message["body"]}
        return httpx.Response(200, json=result)

    def _calendar(self, request: httpx.Request, path: str) -> httpx.Response:
        method = request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/users/me/calendarList":
            items = [
                {"id": cid, "summary": c["summary"], "primary": c.get("primary", False)}
                for cid, c in self.calendars.items()
            ]
            return httpx.Response(200, json={"items": items})
        if path == "/calendars" and method == "POST":
            calendar_id = f"new{next(self._ids)}@group"
            self.calendars[calendar_id] = {"summary": body["summary"]}
            self.events[calendar_id] = {}
            return httpx.Response(200, json={"id": calendar_id, "summary": body["summary"]})

        parts = path.strip("/").split("/")  # calendars/{id}/events[/{event_id}[/move]]
        if len(parts) < 3 or parts[0] != "calendars" or parts[2] != "events":
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        events = self.events.get(parts[1])
        if events is None:
            return httpx.Response(404, json={"error": {"message": "Calendar not found"}})

        if len(parts) == 3:
            if method == "POST":
                event_id = f"ev{next(self._ids)}"
                events[event_id] = {"id": event_id, "status": "confirmed", **body}
                return httpx.Response(200, json=events[event_id])
            time_min = dt.datetime.fromisoformat(request.url.params["timeMin"])
            time_max = dt.datetime.fromisoformat(request.url.params["timeMax"])
            items = [e for e in events.values() if _overlaps(e, time_min, time_max)]
            return httpx.Response(200, json={"items": sorted(items, key=_start)})

        event = events.get(parts[3])
        if event is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if len(parts) == 5 and parts[4] == "move":
            destination = request.url.params["destination"]
            self.events[destination][event["id"]] = events.pop(event["id"])
            return httpx.Response(200, json=event)
        if method == "PATCH":
            event.update(body)
        elif method == "DELETE":
            del events[event["id"]]
            return httpx.Response(204)
        return httpx.Response(200, json=event)


def _start(event: dict[str, Any]) -> dt.datetime:
    raw = event["start"]
    if "dateTime" in raw:
        return dt.datetime.fromisoformat(raw["dateTime"]).astimezone(UTC)
    return dt.datetime.combine(dt.date.fromisoformat(raw["date"]), dt.time.min, UTC)


def _overlaps(event: dict[str, Any], time_min: dt.datetime, time_max: dt.datetime) -> bool:
    raw = event["end"]
    if "dateTime" in raw:
        end = dt.datetime.fromisoformat(raw["dateTime"]).astimezone(UTC)
    else:
        end = dt.datetime.combine(dt.date.fromisoformat(raw["date"]), dt.time.min, UTC)
    return _start(event) < time_max and end > time_min
