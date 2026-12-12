## Background

This repo is part of the [fpgas.online](https://fpgas.online) FPGA-as-a-Service platform. It is the HTTP service on a
site's gateway: the site's web server asks it about the switch ports and the boards on them, so the web server needs no
access to the boards' network and no SNMP community. The README has the endpoints, the configuration and the reasons.

It only reads so far. Power, uploads, live events, the terminal and video are not in it yet.

## Repository Overview

- `src/fpgas_online_gw/cli.py`: `fpgas-gw serve` and `fpgas-gw token <name>`; every check before the start
- `src/fpgas_online_gw/config.py`: reads and checks `gw.yaml`
- `src/fpgas_online_gw/auth.py`: makes tokens and checks them
- `src/fpgas_online_gw/app.py`: the endpoints, the token guard around all of them, errors, the request log
- `src/fpgas_online_gw/ports.py`: the only module that knows switches and addresses; uses the poe package for both
- `src/fpgas_online_gw/reach.py`: ping, and whether this machine is on the boards' network
- `src/fpgas_online_gw/shared.py`: one job at a time for each switch or port, shared by the callers that come meanwhile
- `src/fpgas_online_gw/console.py`: the netconsole receiver's files
- `tests/`: pytest. Fake switches are given to the poe package's real reader; `ping` is a script

## Invariants

- No list of boards. Everything is addressed by `<switch>/<port>`; only the site knows which board is on a port.
- A caller never names an address, a file or a host. `ports.board_port` is the only way from a request to an address.
- The token guard wraps the whole application, so a new endpoint needs a token without anything being added to it.
  `/healthz` is the only exception.
- A token is never stored, logged or repeated in a message.
- The service listens on 127.0.0.1 only.
- A wrong configuration stops the service with one line. A failure is an error with its reason, never "off", "down",
  "not reachable" or an empty console.
- No request waits without a limit, and none starts work without one: `shared.Shared` for pings and switch readings.
- A time in an answer is the start of the reading or ping, so no value is older than its time.
- A ping is bound to the port's interface. The gateway's address would not do: every port's interface has the same one.
- The poe package is pinned to a commit. Move the pin in a pull request of its own.
- SNMP is the poe package's (`snmp_switch`). Do not write a second reader here: change that package instead.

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
| [fpgas.online-poe](https://github.com/fpgas-online/fpgas.online-poe) | Reads the switches and says which ports are board ports; a dependency of this service |
| [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) | Ansible: the switches file and the netconsole receiver; the role that installs this service comes later |
| [fpgas.online-site](https://github.com/fpgas-online/fpgas.online-site) | The Django site, which will call this service |
