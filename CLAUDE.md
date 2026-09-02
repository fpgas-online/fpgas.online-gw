## Background

This repo is part of the [fpgas.online](https://fpgas.online) FPGA-as-a-Service
platform. It provides the gateway board-access service: a FastAPI app on the
site gateway that gives the web tier (co-located site or remote aggregator) an
authenticated HTTP/WS API for board inventory, daemon pass-through, PoE power
and events — so nothing outside the gateway needs the private Pi network,
SNMP credentials, or redis. Contract:
`tweed-split-design/docs/07-pr-contract.md` ("Gateway service contract").

## Repository Overview

- `src/fpgas_online_gw/config.py` — `gw.yaml` + `gw-secrets.yaml` loading/validation
- `src/fpgas_online_gw/boards.py` — `tt-boards.yaml` + legacy boards; the ONLY home of slug→address
- `src/fpgas_online_gw/app.py` — FastAPI app (`/api/*`, `/pistat/*`, `/internal/event`)
- `src/fpgas_online_gw/auth.py`, `events.py`, `poe.py` — bearer tokens, redis pub/sub, SNMP (swappable)
- `src/fpgas_online_gw/cli.py`, `dhcp_script.py`, `netconsole.py` — `fpgas-gw` + hook console scripts
- `tests/` — pytest; stub daemon via httpx MockTransport, fakeredis, mocked `poe`

Invariants: address derivation (`10.21.<switch>.<port>`, legacy
`10.21.0.<100+port>`) lives only in `boards.py`; IPs never leave the API
(`ip_hidden: true`); GETs are public, POSTs + `/api/events` + `shell-url`
need a bearer token; hooks are fail-silent and must never block dnsmasq.

## Conventions

- **Python**: Use `uv` for all Python commands (`uv run`, `uv pip`). Never use bare `python` or `pip`.
- **Dates**: ISO 8601 (YYYY-MM-DD) or day-first. Never month-first.
- **Commits**: small, discrete commits; every change via PR; CI green before merge.
- **License**: Apache 2.0.
- **Linting**: ruff (blocking). Tests: pytest (blocking).
- **No force push**.

## Related Repos

| Repo | Purpose |
|------|---------|
| [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) | Ansible; `board-access` role deploys this service |
| [fpgas.online-tt](https://github.com/fpgas-online/fpgas.online-tt) | Pi-side daemon this service proxies to (`:8765`) |
| [fpgas.online-site](https://github.com/fpgas-online/fpgas.online-site) | Django site; consumes this API via `FPGAS_GATEWAYS` |
| [fpgas.online-poe](https://github.com/fpgas-online/fpgas.online-poe) | Switch VLAN/PoE tooling; same SNMP approach |
