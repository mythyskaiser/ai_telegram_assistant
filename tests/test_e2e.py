"""Сквозная проверка: настоящий процесс бота против локальных заглушек Telegram и LLM.

В отличие от остальных тестов здесь работают настоящие сетевые клиенты — aiogram с
long polling и OpenAI SDK, — а также точка входа, планировщик и веб-сервер OAuth.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import httpx
from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "123456:E2E-TOKEN"
CHAT_ID = 777
BOT_FLAGS = (
    "can_join_groups", "can_read_all_group_messages", "supports_inline_queries",
    "can_connect_to_business", "has_main_web_app", "has_topics_enabled",
    "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
    "needs_inline_query_location", "supports_guest_queries", "supports_join_request_queries",
)  # fmt: skip


class TelegramStub:
    """Минимальный Bot API: отдаёт заранее заданные обновления и запоминает ответы бота."""

    def __init__(self, texts: list[str]) -> None:
        self.pending = [
            {
                "update_id": index,
                "message": {
                    "message_id": index,
                    "date": 1_800_000_000,
                    "chat": {"id": CHAT_ID, "type": "private"},
                    "from": {"id": CHAT_ID, "is_bot": False, "first_name": "Иван"},
                    "text": text,
                },
            }
            for index, text in enumerate(texts, start=1)
        ]
        self.sent: list[dict[str, Any]] = []
        self.methods: list[str] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post(f"/bot{TOKEN}/{{method}}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        self.methods.append(method)
        data = dict(await request.post())
        result: Any = True
        if method == "getMe":
            result = {"id": 42, "is_bot": True, "first_name": "Bot", "username": "e2e_bot"}
            # Для самого бота Bot API всегда возвращает набор признаков возможностей.
            result.update(dict.fromkeys(BOT_FLAGS, False))
        elif method == "getUpdates":
            if self.pending:
                result, self.pending = self.pending, []
            else:
                await asyncio.sleep(0.3)
                result = []
        elif method == "sendMessage":
            self.sent.append(data)
            result = {
                "message_id": 1000 + len(self.sent),
                "date": 1_800_000_000,
                "chat": {"id": CHAT_ID, "type": "private"},
                "text": data.get("text", ""),
            }
        return web.json_response({"ok": True, "result": result})


class LLMStub:
    """OpenAI-совместимый /chat/completions: сначала вызов инструмента, затем ответ."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.auth: list[str] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)
        self.auth.append(request.headers.get("Authorization", ""))
        if not any(message["role"] == "tool" for message in body["messages"]):
            arguments = json.dumps({"items": [{"title": "молоко", "quantity": "2 л"}]})
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "add_to_shopping_list", "arguments": arguments},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "Добавил молоко (2 л) в список покупок."}
            finish = "stop"
        return web.json_response(
            {
                "id": "chatcmpl-e2e",
                "object": "chat.completion",
                "created": 1_800_000_000,
                "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        )


async def test_real_process_handles_a_message_end_to_end(tmp_path: Path) -> None:
    telegram, llm = TelegramStub(["добавь молоко 2 литра"]), LLMStub()
    web_port = unused_port()
    database = tmp_path / "e2e.db"
    async with TestServer(telegram.app()) as tg_server, TestServer(llm.app()) as llm_server:
        env = {
            **os.environ,
            "BOT_TOKEN": TOKEN,
            "TELEGRAM_API_URL": f"http://127.0.0.1:{tg_server.port}",
            "LLM_BASE_URL": f"http://127.0.0.1:{llm_server.port}/v1",
            "LLM_API_KEY": "e2e-key",
            "LLM_MODEL": "openai/gpt-6-luna-pro",
            "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
            "GOOGLE_CLIENT_ID": "client-id",
            "GOOGLE_CLIENT_SECRET": "client-secret",
            "WEB_HOST": "127.0.0.1",
            "WEB_PORT": str(web_port),
            "STT_BACKEND": "none",
            "ALLOWED_USER_IDS": f"{CHAT_ID}, 12345",
            # Локальные заглушки не должны идти через системный прокси.
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.main",
            cwd=tmp_path,  # в пустом каталоге нет .env, настройки берутся только из окружения
            env={**env, "PYTHONPATH": str(ROOT)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        try:
            for _ in range(200):
                if telegram.sent or process.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            health: dict[str, Any] | None = None
            if process.returncode is None:
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.get(f"http://127.0.0.1:{web_port}/healthz")
                    health = response.json()
        finally:
            if process.returncode is None:
                process.terminate()
            output = (await process.communicate())[0].decode()

    assert telegram.sent, f"бот не ответил. Вывод процесса:\n{output}"
    assert telegram.sent[0]["chat_id"] == str(CHAT_ID)
    assert telegram.sent[0]["text"] == "Добавил молоко (2 л) в список покупок."
    assert telegram.sent[0]["parse_mode"] == "HTML"
    assert {"getMe", "setMyCommands", "getUpdates", "sendChatAction"} <= set(telegram.methods)
    assert health == {"status": "ok"}

    first, second = llm.requests
    assert llm.auth == ["Bearer e2e-key"] * 2
    assert first["model"] == "openai/gpt-6-luna-pro"
    assert len(first["tools"]) >= 20 and first["tool_choice"] == "auto"
    # Реплика пользователя, а за ней — контекст запроса.
    assert first["messages"][-2] == {"role": "user", "content": "добавь молоко 2 литра"}
    assert first["messages"][-1]["role"] == "system"
    tool_message = second["messages"][-1]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "call_1"
    assert json.loads(tool_message["content"])["added"][0]["title"] == "Молоко"

    with sqlite3.connect(database) as connection:
        rows = connection.execute("SELECT user_id, title, quantity FROM shopping_list").fetchall()
        timezone = connection.execute("SELECT timezone FROM users").fetchone()
    assert rows == [(CHAT_ID, "Молоко", "2 л")]
    assert timezone == ("Asia/Tokyo",)
    assert TOKEN not in output, "токен бота не должен попадать в журнал"
