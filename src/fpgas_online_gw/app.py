"""The HTTP service. A board is named by its switch and port, never by an address; the README lists the endpoints."""

import asyncio
import contextlib
import json
import logging
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from snmp_switch.switches import PoeNotABoardPort, PoeRequestError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from fpgas_online_gw import auth, console, ports, reach
from fpgas_online_gw.errors import (
    BusyError,
    GatewayError,
    HeldError,
    NotConfirmedError,
    RefusedError,
    UnderWayError,
)
from fpgas_online_gw.power import HOLDS, Power

log = logging.getLogger(__name__)

OPEN_PATH = "/healthz"
MOST_LINES = 1000
_WHOLE = re.compile(r"[1-9][0-9]{0,3}")

# The most seconds a caller waits for a port to be switched. A switch that answers nothing takes 82 for a cycle (one
# "off" and three "on", 20 seconds each, and the pauses), after at most 30 for the switch's other ports.
POWER_WAIT = 120
MOST_BODY = 1000
BODY_WAIT = 10  # the most seconds for a body to arrive: a stop of the service waits for open requests
WRONG_BODY = 'the body must be {"action": "on"}, {"action": "off"} or {"action": "cycle"}, and no more'

# the names of two entries of a request's scope: its token's name, and what its log line says besides
TOKEN = "fpgas_gw.token"
NOTES = "fpgas_gw.notes"

# the word in the log line for each fault; any other of the gateway's is "error"
_RESULTS = {HTTPException: "refused", PoeRequestError: "refused", PoeNotABoardPort: "refused", RefusedError: "refused",
            HeldError: "held", BusyError: "busy", NotConfirmedError: "not-confirmed", UnderWayError: "under-way",
            GatewayError: "error"}


class TokenGuard:
    """Lets nothing but /healthz through without a token, whatever else is added to the service, and logs one line for
    each request: the token's name, never a header or a query. It puts the name in the scope; what a token may do
    besides reading is for the endpoint to check."""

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
        scope[TOKEN], scope[NOTES] = name, {}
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
            log.info("%s %s %s token=%s%s", scope["method"], scope["raw_path"].decode("latin-1"), status, name,
                     "".join(f" {key}={value}" for key, value in scope[NOTES].items()))


def _lines(text):
    if not _WHOLE.fullmatch(text) or int(text) > MOST_LINES:
        raise HTTPException(400, f"'lines' must be a whole number from 1 to {MOST_LINES}")
    return int(text)


async def _action(request):
    """The action that the request's body names: exactly one, and nothing else in the body."""
    body = b""
    try:
        async with asyncio.timeout(BODY_WAIT):
            async for part in request.stream():
                body += part
                if len(body) > MOST_BODY:
                    raise HTTPException(400, WRONG_BODY)
    except TimeoutError:
        raise HTTPException(408, f"the body did not arrive within {BODY_WAIT} seconds",
                            {"Connection": "close"}) from None
    except ClientDisconnect:  # nobody gets this answer, but the request's log line is an ordinary one
        raise HTTPException(400, "the caller hung up before its body had arrived") from None
    try:
        pairs = json.loads(body, object_pairs_hook=list)  # a list of tuples, so a key given twice is seen
    except (ValueError, RecursionError):
        pairs = None
    for action in HOLDS:
        if pairs == [("action", action)]:
            return action
    raise HTTPException(400, WRONG_BODY)


async def _ended(future, board, action):
    """The result of a power.Power future, or UnderWayError after POWER_WAIT. It waits without a thread, and nothing
    that happens to the caller ends the work."""
    waiting = asyncio.wrap_future(future)
    await asyncio.wait({waiting}, timeout=POWER_WAIT)
    if waiting.done():
        return waiting.result()
    waiting.cancel()  # this wait only: `future` runs, so it cannot be cancelled

    def late(future):
        log.warning("switch %s port %s: the %s nobody waited for has ended: %s", board.switch, board.port, action,
                    future.exception() or future.result().state)

    future.add_done_callback(late)
    off = "" if action == "on" else "; the port may be off"
    raise UnderWayError(f"switch {board.switch} did not end it within {POWER_WAIT} seconds. It goes on, and how it "
                        f"ends is not known{off}. Look at a later reading of /api/ports")


def _answer(status):
    """A handler that gives the exception's message as {"error": ...}."""
    async def handler(request: Request, exc: Exception):
        if status >= 500:
            log.error("%s: %s", request.scope["raw_path"].decode("latin-1"), exc)
        return JSONResponse({"error": str(exc)}, status)
    return handler


async def _http_exception(request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, exc.status_code, exc.headers)


async def _held(request: Request, exc: HeldError):
    return JSONResponse({"error": str(exc)}, 429, {"Retry-After": str(exc.wait)})


async def _not_a_board_port(request: Request, exc: PoeNotABoardPort):
    return JSONResponse({"error": f"{exc} is not a port a board can be on: it is a trunk, an uplink, or outside the "
                                  "switch's access ports"}, 403)


async def _unexpected(request: Request, exc: Exception):
    # starlette raises the exception again after this answer, so the log gets it
    return JSONResponse({"error": "a fault in the gateway's service; its log says more"}, 500)


def create_app(config):
    readings = ports.Readings()
    pings = reach.Pings()
    power = Power(config, readings)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        power.recover()
        yield
        await asyncio.to_thread(power.finish)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TokenGuard, tokens=config.tokens)
    app.add_exception_handler(HTTPException, _http_exception)
    app.add_exception_handler(PoeRequestError, _answer(400))
    app.add_exception_handler(PoeNotABoardPort, _not_a_board_port)
    app.add_exception_handler(GatewayError, _answer(500))
    app.add_exception_handler(BusyError, _answer(503))
    app.add_exception_handler(RefusedError, _answer(403))
    app.add_exception_handler(HeldError, _held)
    app.add_exception_handler(NotConfirmedError, _answer(502))
    app.add_exception_handler(UnderWayError, _answer(504))
    app.add_exception_handler(Exception, _unexpected)

    @app.get(OPEN_PATH)
    async def healthz():  # async: it needs no thread, so it answers while every thread is busy
        return {"ok": True}

    @app.get("/api/ports")
    def every_port():
        return {"ports": readings.all()}

    @app.get("/api/ports/{switch}/{port}/reachable")
    def reachable(switch: str, port: str):
        board = ports.board_port(switch, port, config.board_network)
        answered, began = pings.answers(board)
        return {"switch": board.switch, "port": board.port, "reachable": answered, "at": began.isoformat()}

    @app.get("/api/ports/{switch}/{port}/console")
    def console_lines(switch: str, port: str, lines: str = "300"):
        board = ports.board_port(switch, port, config.board_network)
        found = console.newest(config.netconsole_dir, board.address, _lines(lines))
        return {"switch": board.switch, "port": board.port, "state": found.state, "lines": found.lines,
                "older": found.older}

    @app.post("/api/ports/{switch}/{port}/power")
    async def switch_power(request: Request, switch: str, port: str):
        notes = request.scope[NOTES]
        notes |= {"action": "-", "result": "fault"}
        try:
            if request.scope[TOKEN] not in config.power_tokens:
                raise RefusedError("this token may only read; to switch a port it needs the right 'power'")
            action = notes["action"] = await _action(request)
            board = ports.board_port(switch, port, config.board_network)
            done = await _ended(await asyncio.to_thread(power.start, board, action), board, action)
        except Exception as exc:
            notes["result"] = next((_RESULTS[kind] for kind in type(exc).__mro__ if kind in _RESULTS), "fault")
            raise
        notes["result"] = done.state
        return {"switch": board.switch, "port": board.port, "action": action, "state": done.state, "at": done.at,
                "next_in": done.next_in}

    return app
