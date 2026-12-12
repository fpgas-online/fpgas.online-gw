"""The HTTP service. A board is named by its switch and port, never by an address; the README lists the endpoints."""

import logging
import re
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from snmp_switch.switches import PoeNotABoardPort, PoeRequestError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException

from fpgas_online_gw import auth, console, ports, reach
from fpgas_online_gw.errors import GatewayError

log = logging.getLogger(__name__)

OPEN_PATH = "/healthz"
MOST_LINES = 1000
_WHOLE = re.compile(r"[1-9][0-9]{0,3}")


class TokenGuard:
    """Lets nothing but /healthz through without a token, whatever else is added to the service, and logs one line for
    each request: the token's name, never a header or a query."""

    def __init__(self, app, tokens):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        name = auth.name_of([v.encode("latin-1") for v in Headers(scope=scope).getlist("authorization")], self.tokens)
        if scope["type"] != "http":
            if name is None:
                return await send({"type": "websocket.close", "code": 1008})
            return await self.app(scope, receive, send)
        status = 500  # what the caller gets when the code below raises

        async def send_and_note(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        app = self.app
        if name is None and scope["path"] != OPEN_PATH:
            app = JSONResponse({"error": "a token is needed: Authorization: Bearer <token>"}, 401,
                               {"WWW-Authenticate": "Bearer"})
        try:
            await app(scope, receive, send_and_note)
        finally:
            # raw_path: as it was sent, still percent-encoded, so it cannot hold a line end
            log.info("%s %s %s token=%s", scope["method"], scope["raw_path"].decode("latin-1"), status, name)


def _lines(text):
    if not _WHOLE.fullmatch(text) or int(text) > MOST_LINES:
        raise HTTPException(400, f"'lines' must be a whole number from 1 to {MOST_LINES}")
    return int(text)


def _answer(status):
    """A handler that gives the exception's message as {"error": ...}."""
    async def handler(request: Request, exc: Exception):
        if status >= 500:
            log.error("%s: %s", request.scope["raw_path"].decode("latin-1"), exc)
        return JSONResponse({"error": str(exc)}, status)
    return handler


async def _http_exception(request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, exc.status_code, exc.headers)


def create_app(config):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TokenGuard, tokens=config.tokens)
    app.add_exception_handler(HTTPException, _http_exception)
    app.add_exception_handler(PoeRequestError, _answer(400))
    app.add_exception_handler(PoeNotABoardPort, _answer(403))
    app.add_exception_handler(GatewayError, _answer(500))
    readings = ports.Readings()

    @app.get(OPEN_PATH)
    def healthz():
        return {"ok": True}

    @app.get("/api/ports")
    def every_port():
        return {"ports": readings.all()}

    @app.get("/api/ports/{switch}/{port}/reachable")
    def reachable(switch: str, port: str):
        board = ports.board_port(switch, port, config.board_network)
        return {"switch": board.switch, "port": board.port, "reachable": reach.answers(board.address),
                "at": datetime.now().astimezone().isoformat()}

    @app.get("/api/ports/{switch}/{port}/console")
    def console_lines(switch: str, port: str, lines: str = "300"):
        board = ports.board_port(switch, port, config.board_network)
        found = console.newest(config.netconsole_dir, board.address, _lines(lines))
        return {"switch": board.switch, "port": board.port, "state": found.state, "lines": found.lines,
                "older": found.older}

    return app
