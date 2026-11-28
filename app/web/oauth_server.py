"""Небольшой веб-сервер, который принимает возврат пользователя из Google после входа."""

from __future__ import annotations

import html
import logging
from urllib.parse import urlsplit

from aiohttp import web

from app.bot.handlers.google import finish_google_connect
from app.deps import Deps
from app.errors import AssistantError
from app.google.oauth import AlreadyConnected

log = logging.getLogger(__name__)

DEPS_KEY = web.AppKey("deps", Deps)

_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #f4f5f7; color: #1f2328;
         display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  main {{ background: #fff; padding: 2rem 2.5rem; border-radius: 16px; max-width: 26rem;
          box-shadow: 0 4px 24px rgba(0,0,0,.08); text-align: center; }}
  h1 {{ font-size: 1.4rem; }} a {{ color: #2481cc; }}
</style></head>
<body><main><h1>{title}</h1><p>{body}</p>{link}</main></body></html>"""


def _page(deps: Deps, title: str, body: str, status: int = 200) -> web.Response:
    link = ""
    if deps.bot_username:
        link = f'<p><a href="https://t.me/{deps.bot_username}">Вернуться в Telegram</a></p>'
    text = _PAGE.format(title=html.escape(title), body=html.escape(body), link=link)
    return web.Response(text=text, content_type="text/html", status=status)


async def oauth_callback(request: web.Request) -> web.Response:
    deps = request.app[DEPS_KEY]
    if request.query.get("error"):
        return _page(
            deps, "Доступ не выдан", "Вход в Google отменён. Вернись в бот и повтори /connect.", 400
        )
    state, code = request.query.get("state", ""), request.query.get("code", "")
    if not state or not code:
        return _page(deps, "Некорректный запрос", "В адресе нет кода авторизации.", 400)
    async with deps.db.session() as session:
        try:
            await finish_google_connect(deps, session, state=state, code=code)
            await session.commit()
        except AlreadyConnected:
            # Страницу открыли повторно (обновление, возврат назад): вход уже выполнен.
            await session.rollback()
        except AssistantError as exc:
            await session.rollback()
            return _page(deps, "Не получилось", str(exc), 400)
        except Exception:
            await session.rollback()
            log.exception("ошибка при завершении входа в Google")
            return _page(deps, "Не получилось", "Внутренняя ошибка. Повтори /connect в боте.", 500)
    return _page(deps, "Google подключён ✅", "Можно закрыть эту вкладку и вернуться в бот.")


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


def create_app(deps: Deps) -> web.Application:
    app = web.Application()
    app[DEPS_KEY] = deps
    # Путь берётся из OAUTH_REDIRECT_URI, чтобы адрес в настройках Google и здесь совпадал.
    path = urlsplit(deps.settings.oauth_redirect_uri).path or "/oauth/google/callback"
    app.router.add_get(path, oauth_callback)
    app.router.add_get("/healthz", health)
    return app


async def start_web_server(deps: Deps) -> web.AppRunner:
    runner = web.AppRunner(create_app(deps), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, deps.settings.web_host, deps.settings.web_port)
    await site.start()
    log.info("веб-сервер OAuth слушает %s:%s", deps.settings.web_host, deps.settings.web_port)
    return runner
