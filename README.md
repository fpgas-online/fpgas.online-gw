# fpgas.online-gw

Gateway board-access service for [fpgas.online](https://fpgas.online) sites.

Runs on a site's gateway host and exposes everything a web front end (the
co-located site or a remote aggregator) needs to show and drive that site's
boards, so the web tier never touches the private Pi network, SNMP
credentials, or redis. The slug → private address derivation
(`10.21.<switch>.<port>`, legacy `10.21.0.<100+port>`) lives only here and
never leaves the API (`ip_hidden: true`).

Contract: `tweed-split-design/docs/07-pr-contract.md` ("Gateway service
contract"); background: `tweed-split-design/data/site/ANALYSIS.md` §8.
Deployed by the `board-access` role in
[fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra).

## Configuration

`/etc/fpgas-online/gw.yaml`:

```yaml
site: {id: welland, name: "Welland", location: "Welland, South Australia", timezone: "Australia/Adelaide"}
public_base: https://gw.welland.fpgas.online     # used to build absolute URLs
pi_network: "10.21"                              # 10.21.<switch>.<port>
boards_file: /etc/fpgas-online/tt-boards.yaml    # existing format, unchanged
legacy_boards: []                                # optional: [{port: 3, model: "...", loc: "..."}]
                                                 #   → slug pi<N>, ip 10.21.0.<100+port>
daemon_port: 8765
redis_url: redis://127.0.0.1:6379/0
poe:
  switches:                                      # optional; absent → power endpoints return 503
    - {index: 1, model: gsm7252ps, mgmt_host: "10.1.5.23", poe_oid: "1.3.6.1.2.1.105.1.1.1.3.1"}
    - {index: 2, model: s3300,     mgmt_host: "10.1.5.11", poe_oid: "1.3.6.1.2.1.105.1.1.1.3.1"}
```

`/etc/fpgas-online/gw-secrets.yaml` (mode 0600, `root:fpgas-gw` group
readable):

```yaml
tokens:                       # bearer tokens; any listed token is accepted
  - {name: web, token: "..."}
  - {name: all, token: "..."}
poe_communities: {1: "...", 2: "..."}   # SNMP v2c write community per switch index
pi_password_b64: "..."        # optional; used only by /api/board/<slug>/shell-url
```

Any schema violation raises a clear `ConfigError` at service start.

## HTTP API

All JSON unless noted. **GETs are public**; POSTs, `WS /api/events` and
`GET /api/board/<slug>/shell-url` require `Authorization: Bearer <token>`
(bad/absent token → 401). Errors are always `{"error": "..."}`.

Unknown slug → **404**. A board with `port: null` or `enabled: false` appears
in `/api/boards` with `live: false` but never causes a daemon or SNMP call:
its per-board endpoints return **503 `not-live`**.

### Inventory

- `GET /api/site` →
  `{site: {id, name, location, timezone}, public_base, version}`
- `GET /api/boards` → `{boards: [...]}`, each entry:

  ```json
  {"site_id": "welland", "slug": "tt07", "kind": "asic", "switch": 1, "port": 7,
   "hostname": "pi-sw1-p7", "ip_hidden": true,
   "title": "Tiny Tapeout 7", "blurb": "...", "description": "...", "links": [],
   "enabled": true, "live": true,
   "stream_url": "https://gw.welland.fpgas.online/live/pi-sw1-p7.m3u8",
   "serial_ws_url": "wss://gw.welland.fpgas.online/ws/board/tt07/serial",
   "api_base": "https://gw.welland.fpgas.online/api/board/tt07",
   "ssh": {"host": "gw.welland.fpgas.online", "port": 10722}}
  ```

  URLs are absolute (built from `public_base`) so an aggregator can embed
  them cross-origin. `ssh.port` is the gateway's DNAT port:
  `<switch><port:02d>22` (sw1 p7 → 10722, sw2 p33 → 23322), legacy
  `<100+port>22` (p3 → 10322). Non-live boards have `stream_url`,
  `serial_ws_url` and `ssh` as `null`.

### Per-board: daemon (fpgas-tt on the Pi, `:8765`)

- `GET /api/board/<slug>/status` — daemon `/health` pass-through plus
  `{"reachable": true}`; `{"reachable": false}` when the Pi is down.
  Cached for 5 s per board.
- `GET /api/board/<slug>/designs` — pass-through of daemon `/designs`.
- `POST /api/board/<slug>/designs/<name>/enable` — pass-through (JSON body,
  e.g. `{"clock_hz": 10000000}`).
- `POST /api/board/<slug>/bitstream` — pass-through (multipart), body capped
  at **256 KiB** (413 above that, before the daemon is touched).
- `POST /api/board/<slug>/demos/sync` — pass-through.

Pass-throughs return the daemon's status/body verbatim; an unreachable
daemon is a 502. Timeouts are short (5 s total / 2 s connect; status 2 s/1 s)
so a dead Pi never holds a web-tier request open.

### Per-board: power (SNMP, gateway-side only)

- `GET /api/board/<slug>/power` →
  `{slug, switch, port, power: "on"|"off"}`
- `POST /api/board/<slug>/power` with `{"action": "on"|"off"|"cycle"}` →
  `{slug, switch, port, action, power}` — sets `pethPsePortAdminEnable` via
  SNMP v2c on the board's owning switch (`cycle` = off, wait, on), then
  **re-reads the admin state** and returns it (cycles have been observed to
  leave ports disabled; callers get the real state).
- With no `poe.switches` in `gw.yaml` both return **503
  `poe-unconfigured`**. SNMP failure → 502.

### Per-board: shell

- `GET /api/board/<slug>/shell-url` (token) →
  `{"url": "/wssh/?hostname=...&username=pi&password=..."}` — relative to the
  gateway vhost; the browser never sees the Pi's IP or password in page
  content. `password` is included only when `pi_password_b64` is configured.

### Events

- `WS /api/events` (token via `?token=` or `Authorization` header) — every
  event published on the redis channel `fpgas-gw:events`, one JSON object
  per message: `{ts, site_id, hostname, slug?, kind, detail}` (`ts` ISO 8601
  UTC; `kind` = `pistat` | `dhcp` | `netconsole` | ...). Bad token → close
  1008.
- `GET /pistat/stat/<hostname>/<word>/` — **no auth**, path-compatible with
  what the Pis call today; publishes `{kind: "pistat", detail: "<word>"}`
  with `slug` resolved from the hostname. Always 200; a redis hiccup is
  logged, never returned to the Pi.
- `POST /internal/event` — **localhost only** (403 otherwise), no auth; raw
  event `{kind, detail, hostname?, slug?, ts?}`. Used by the hooks below.

## Hooks (console scripts, no Django imports)

- `fpgas-gw-dhcp-script` — for dnsmasq `dhcp-script=`; turns
  `add|old|del <mac> <ip> [hostname]` + `DNSMASQ_*` env into a
  `{kind: "dhcp"}` event via `POST /internal/event`. Stdlib-only, 2 s
  timeout, **fail-silent** (logs to stderr, always exits 0) so dnsmasq is
  never blocked.
- `fpgas-gw-netconsole` — asyncio UDP `:6666` listener; each kernel
  netconsole datagram becomes a `{kind: "netconsole"}` event, with the
  source IP mapped back to the board hostname through the same address
  derivation the API uses. Bounded queue; drops rather than grows when the
  API is down.

## Deployment expectations (infra `board-access` role)

- venv at `/srv/gw/venv`, user `fpgas-gw`; config as above.
- `fpgas-gw.service` runs `fpgas-gw` (uvicorn on **127.0.0.1:8090** — the
  service never binds a public address); `fpgas-gw-netconsole.service` runs
  the netconsole listener.
- dnsmasq drop-in: `dhcp-script=/srv/gw/venv/bin/fpgas-gw-dhcp-script`
  (replaces the old `send_stat.conf` hook).
- redis on `127.0.0.1:6379` (events only; nothing durable).
- nginx vhost `gw.<domain>` in front:
  - `/api/` and `/pistat/` → `127.0.0.1:8090`, with WebSocket upgrade
    headers on `/api/events`
  - `/ws/board/<slug>/serial` → `10.21.<s>.<p>:8765/serial` (locations
    generated from the same boards file; no Python involved)
  - `/live/` → HLS alias with `Access-Control-Allow-Origin *`
  - `/wssh/` → webssh on `127.0.0.1:8889`
- ssh DNAT on the gateway uplink: `<s><pp>22` → `10.21.<s>.<p>:22`, legacy
  `<100+p>22` → `10.21.0.<100+p>:22` (matches `ssh.port` in `/api/boards`).

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
uv run fpgas-gw --config tests/data/gw.yaml --secrets tests/data/gw-secrets.yaml
```

Tests need no network, redis, SNMP, or hardware: the Pi daemon is a stub
behind `httpx.MockTransport`, redis is fakeredis, and SNMP is mocked at the
`poe.py` module boundary (the only SNMP-speaking module, so the library can
be swapped).

## License

Apache 2.0.
