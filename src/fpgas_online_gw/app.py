"""The gateway's HTTP/WS API (FastAPI).

Routes (see README.md for the full contract):

- ``GET  /api/site``                                    public
- ``GET  /api/boards``                                  public
- ``GET  /api/board/<slug>/status``                     public, 5 s cache
- ``GET  /api/board/<slug>/designs``                    public, daemon pass-through
- ``POST /api/board/<slug>/designs/<name>/enable``      token, daemon pass-through
- ``POST /api/board/<slug>/bitstream``                  token, daemon pass-through, <=256 KiB
- ``POST /api/board/<slug>/demos/sync``                 token, daemon pass-through
- ``GET/POST /api/board/<slug>/power``                  GET public / POST token, SNMP via poe.py
- ``GET  /api/board/<slug>/shell-url``                  token
- ``WS   /api/events``                                  token (?token= or header), redis fan-out
- ``GET  /pistat/stat/<hostname>/<word>/``              no auth (Pi-compatible), publishes event
- ``POST /internal/event``                              localhost only, no auth (hooks)

Errors are always ``{"error": "..."}`` JSON. Unknown slug is 404; a board
with ``port: null`` or ``enabled: false`` is 503 ``not-live`` and never causes
a daemon or SNMP call; power endpoints are 503 ``poe-unconfigured`` when
``poe.switches`` is absent from gw.yaml.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from fpgas_online_gw import __version__, auth, boards, events, poe
from fpgas_online_gw.config import Config, Secrets

log = logging.getLogger(__name__)

STATUS_CACHE_TTL = 5.0
MAX_BODY_BYTES = 256 * 1024
# Short timeouts: an unreachable Pi must not hold a web-tier request open.
DAEMON_TIMEOUT = httpx.Timeout(5.0, connect=2.0)
STATUS_TIMEOUT = httpx.Timeout(2.0, connect=1.0)
POWER_CYCLE_DELAY_S = 3.0
LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
WS_POLL_S = 1.0


def _error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status)


def create_app(
    config: Config,
    secrets: Secrets,
    *,
    daemon_transport: httpx.AsyncBaseTransport | None = None,
    redis_client=None,
) -> FastAPI:
    """Build the app. ``daemon_transport``/``redis_client`` exist for tests
    (httpx.MockTransport, fakeredis); production uses real ones."""
    board_list = boards.load_boards(config)
    by_slug = {b.slug: b for b in board_list}
    by_hostname = {b.hostname: b for b in board_list if b.hostname}

    http = httpx.AsyncClient(transport=daemon_transport, timeout=DAEMON_TIMEOUT)
    redis = redis_client if redis_client is not None else aioredis.from_url(config.redis_url)
    status_cache: dict[str, tuple[float, dict]] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await http.aclose()
        with contextlib.suppress(Exception):
            await redis.aclose()

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)

    @app.exception_handler(HTTPException)
    async def http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    # -- helpers -----------------------------------------------------------

    def require_token(request: Request) -> None:
        if not auth.header_ok(secrets, request.headers.get("authorization")):
            raise HTTPException(401, "missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"})

    def board_or_404(slug: str) -> boards.Board:
        board = by_slug.get(slug)
        if board is None:
            raise HTTPException(404, f"unknown board {slug!r}")
        return board

    def live_board_or_503(slug: str) -> boards.Board:
        board = board_or_404(slug)
        if not board.live:
            raise HTTPException(503, "not-live")
        return board

    def daemon_base(board: boards.Board) -> str:
        addr = boards.address(board, config.pi_network)
        return f"http://{addr}:{config.daemon_port}"

    async def capped_body(request: Request) -> bytes:
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
            raise HTTPException(413, f"body too large (limit {MAX_BODY_BYTES} bytes)")
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, f"body too large (limit {MAX_BODY_BYTES} bytes)")
        return body

    async def daemon_passthrough(request: Request, board: boards.Board, path: str) -> Response:
        body = await capped_body(request)
        headers = {}
        if content_type := request.headers.get("content-type"):
            headers["content-type"] = content_type
        try:
            resp = await http.request(request.method, daemon_base(board) + path, content=body, headers=headers)
        except httpx.HTTPError as exc:
            return _error(502, f"daemon unreachable: {exc.__class__.__name__}")
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def publish_event(kind: str, detail: object, hostname: str | None, slug: str | None,
                            ts: str | None = None) -> None:
        if slug is None and hostname is not None and (board := by_hostname.get(hostname)):
            slug = board.slug
        event = events.make_event(config.site.id, kind, detail, hostname=hostname, slug=slug, ts=ts)
        await events.publish(redis, event)

    def poe_target(board: boards.Board):
        """(switch config, community, snmp port) for the board's owning switch."""
        if not config.poe_switches:
            raise HTTPException(503, "poe-unconfigured")
        # Legacy Pis hang off switch 1 (the /snmp/toggle behaviour today).
        index = 1 if board.legacy else board.switch
        switch = config.poe_switch(index)
        if switch is None:
            raise HTTPException(503, f"poe-unconfigured: no switch {index} in poe.switches")
        community = secrets.poe_communities.get(index)
        if not community:
            raise HTTPException(503, f"poe-unconfigured: no SNMP community for switch {index}")
        return switch, community, board.port

    # -- inventory ---------------------------------------------------------

    @app.get("/api/site")
    async def api_site() -> dict:
        return {
            "site": {
                "id": config.site.id,
                "name": config.site.name,
                "location": config.site.location,
                "timezone": config.site.timezone,
            },
            "public_base": config.public_base,
            "version": __version__,
        }

    @app.get("/api/boards")
    async def api_boards() -> dict:
        return {"boards": [boards.public_entry(b, config) for b in board_list]}

    # -- per-board: daemon -------------------------------------------------

    @app.get("/api/board/{slug}/status")
    async def board_status(slug: str) -> JSONResponse:
        board = live_board_or_503(slug)
        now = time.monotonic()
        if cached := status_cache.get(slug):
            at, payload = cached
            if now - at < STATUS_CACHE_TTL:
                return JSONResponse(payload)
        try:
            resp = await http.get(daemon_base(board) + "/health", timeout=STATUS_TIMEOUT)
            resp.raise_for_status()
            payload = {**resp.json(), "reachable": True}
        except (httpx.HTTPError, ValueError):
            payload = {"reachable": False}
        status_cache[slug] = (now, payload)
        return JSONResponse(payload)

    @app.get("/api/board/{slug}/designs")
    async def board_designs(slug: str, request: Request) -> Response:
        return await daemon_passthrough(request, live_board_or_503(slug), "/designs")

    @app.post("/api/board/{slug}/designs/{name}/enable")
    async def board_design_enable(slug: str, name: str, request: Request) -> Response:
        require_token(request)
        return await daemon_passthrough(request, live_board_or_503(slug), f"/designs/{name}/enable")

    @app.post("/api/board/{slug}/bitstream")
    async def board_bitstream(slug: str, request: Request) -> Response:
        require_token(request)
        return await daemon_passthrough(request, live_board_or_503(slug), "/bitstream")

    @app.post("/api/board/{slug}/demos/sync")
    async def board_demos_sync(slug: str, request: Request) -> Response:
        require_token(request)
        return await daemon_passthrough(request, live_board_or_503(slug), "/demos/sync")

    # -- per-board: power (SNMP) -------------------------------------------

    @app.get("/api/board/{slug}/power")
    async def board_power_get(slug: str) -> dict:
        board = live_board_or_503(slug)
        switch, community, port = poe_target(board)
        try:
            state = await poe.get_admin_state(switch.mgmt_host, community, switch.poe_oid, port)
        except poe.PoeError as exc:
            raise HTTPException(502, f"snmp: {exc}") from exc
        return {"slug": slug, "switch": switch.index, "port": port, "power": state}

    @app.post("/api/board/{slug}/power")
    async def board_power_post(slug: str, request: Request) -> dict:
        require_token(request)
        board = live_board_or_503(slug)
        switch, community, port = poe_target(board)
        try:
            action = (await request.json()).get("action")
        except (json.JSONDecodeError, UnicodeDecodeError):
            action = None
        if action not in ("on", "off", "cycle"):
            raise HTTPException(400, "body must be {\"action\": \"on\"|\"off\"|\"cycle\"}")
        try:
            if action == "cycle":
                await poe.set_admin_state(switch.mgmt_host, community, switch.poe_oid, port, on=False)
                await asyncio.sleep(POWER_CYCLE_DELAY_S)
                await poe.set_admin_state(switch.mgmt_host, community, switch.poe_oid, port, on=True)
            else:
                await poe.set_admin_state(switch.mgmt_host, community, switch.poe_oid, port, on=(action == "on"))
            # Re-read the admin state after the set: cycles have been seen to
            # leave the port disabled, and the caller needs the real state.
            state = await poe.get_admin_state(switch.mgmt_host, community, switch.poe_oid, port)
        except poe.PoeError as exc:
            raise HTTPException(502, f"snmp: {exc}") from exc
        return {"slug": slug, "switch": switch.index, "port": port, "action": action, "power": state}

    # -- per-board: shell --------------------------------------------------

    @app.get("/api/board/{slug}/shell-url")
    async def board_shell_url(slug: str, request: Request) -> dict:
        require_token(request)
        board = live_board_or_503(slug)
        params = {"hostname": boards.address(board, config.pi_network), "username": "pi"}
        if secrets.pi_password_b64:
            params["password"] = secrets.pi_password_b64
        return {"url": "/wssh/?" + urlencode(params)}

    # -- events ------------------------------------------------------------

    @app.websocket("/api/events")
    async def events_ws(websocket: WebSocket) -> None:
        token = websocket.query_params.get("token") or auth.bearer_token(websocket.headers.get("authorization"))
        if not auth.token_ok(secrets, token):
            await websocket.close(code=1008, reason="missing or invalid bearer token")
            return
        await websocket.accept()
        pubsub = await events.subscribe(redis)
        receive = asyncio.create_task(websocket.receive())
        get_message = None
        try:
            while True:
                get_message = asyncio.create_task(
                    pubsub.get_message(ignore_subscribe_messages=True, timeout=WS_POLL_S)
                )
                done, _ = await asyncio.wait({receive, get_message}, return_when=asyncio.FIRST_COMPLETED)
                if receive in done:
                    message = receive.result()  # raises on hard disconnect
                    if message.get("type") == "websocket.disconnect":
                        return
                    receive = asyncio.create_task(websocket.receive())  # ignore client frames
                message = await get_message
                if message is not None:
                    data = message["data"]
                    await websocket.send_text(data.decode() if isinstance(data, bytes) else data)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for task in (receive, get_message):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                        await task
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(events.CHANNEL)
                await pubsub.aclose()

    # Path-compatible with what the Pis call today; unauthenticated by design.
    @app.get("/pistat/stat/{hostname}/{word}/")
    async def pistat_stat(hostname: str, word: str) -> dict:
        try:
            await publish_event("pistat", word, hostname, None)
        except Exception as exc:  # ingest must never fail the Pi's request
            log.warning("pistat: dropping event for %s (%s: %s)", hostname, exc.__class__.__name__, exc)
        return {"ok": True}

    @app.post("/internal/event")
    async def internal_event(request: Request) -> dict:
        client = request.client
        if client is not None and client.host not in LOCAL_HOSTS:
            raise HTTPException(403, "localhost only")
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(400, "body must be a JSON object") from exc
        if not isinstance(body, dict) or not isinstance(body.get("kind"), str) or not body["kind"]:
            raise HTTPException(400, "'kind' is required")
        try:
            await publish_event(
                body["kind"], body.get("detail"), body.get("hostname"), body.get("slug"), ts=body.get("ts")
            )
        except Exception as exc:
            raise HTTPException(503, f"event publish failed: {exc.__class__.__name__}") from exc
        return {"ok": True}

    return app
