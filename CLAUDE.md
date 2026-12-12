## Background

This repo is part of the [fpgas.online](https://fpgas.online) FPGA-as-a-Service platform. It is the HTTP service on a
site's gateway: the site's web server asks it about the switch ports and the boards on them, so the web server needs no
access to the boards' network and no SNMP community. The README has the endpoints, the configuration and the reasons.

It reads, it switches the power of ports, and it sends files to boards. Live events, the terminal and video are not in it
yet.

## Repository Overview

- `src/fpgas_online_gw/cli.py`: `fpgas-gw serve` and `fpgas-gw token <name>`; every check before the start
- `src/fpgas_online_gw/config.py`: reads and checks `gw.yaml`
- `src/fpgas_online_gw/auth.py`: makes tokens and checks them
- `src/fpgas_online_gw/app.py`: the endpoints, the token guard around all of them, errors, the request log
- `src/fpgas_online_gw/ports.py`: the only module that knows switches and addresses; uses the poe package for both
- `src/fpgas_online_gw/reach.py`: ping, and whether this machine is on the boards' network
- `src/fpgas_online_gw/power.py`: on, off and cycle: the holds, the retries, one write per switch, the lease release
- `src/fpgas_online_gw/upload.py`: a visitor's file to a board over ssh: the name, the host key, the steps and their limits
- `src/fpgas_online_gw/state.py`: what outlives a restart: the ports to switch on, the lock, an earlier run's `snmpset`
- `src/fpgas_online_gw/shared.py`: one job at a time for each switch or port, shared by the callers that come meanwhile
- `src/fpgas_online_gw/console.py`: the netconsole receiver's files
- `tests/`: pytest. Fake switches are given to the poe package's real reader; `ping` is a script.
  `board.py` is a real ssh server on this machine with a directory as a board's files; it can fail in each way.
  `test_restart.py` runs the real service and stops and kills it; there the SNMP programs are scripts

## Invariants

- No list of boards. Everything is addressed by `<switch>/<port>`; only the site knows which board is on a port.
- A caller never names an address, a file or a host. `ports.board_port` is the only way from a request to an address.
- The token guard wraps the whole application, so a new endpoint needs a token without anything being added to it.
  `/healthz` is the only exception.
- A token is never stored, logged or repeated in a message.
- The service listens on 127.0.0.1 only.
- A wrong configuration stops the service with one line. A failure is an error with its reason, never "off", "down",
  "not reachable" or an empty console.
- No request waits without a limit. `shared.Shared` limits the pings and readings that run; a port's hold and its
  switch's lock limit the writes.
- A time in an answer is the start of the reading or ping, so no value is older than its time. The `at` of `power` is
  when the switch had confirmed the write.
- A token may read; anything else is a right of its own, checked in the endpoint (`config.power_tokens`,
  `config.upload_tokens`).
- A file has its real name on a board only when the board has all of it. `upload._Link.rename` is the only step that
  uses that name, and it comes after the check of the size.
- Nothing is sent to a board, no login either, before it has shown a pinned host key. A key is never learned.
- The name of a file comes from a visitor. `upload.check_name` is the only way in, it is one component of a path, and
  nothing on a board or here is run with it.
- The steps of an upload run in its one thread, and the event loop has every limit. A new step at the board goes through
  `_Upload._run`. WHOLE_WAIT + REMOVE_WAIT + CLOSE_WAIT stays below the 60 seconds of the caller's nginx.
- A visitor may be root on a board. `upload._at_board` cuts and cleans what a board says, in the upload's thread; no
  exception of paramiko's gets past it. `_LimitedSocket` limits how much a board may send. After `_Link.cut` nothing that
  has arrived is worked off, so the thread ends whatever the board does.
- What an upload may have left on a board is removed by the next one to that port, before it writes (`Uploads._left`).
- The body of an upload is asked for part by part, the next when the board has confirmed the last.
- A port that must end on is noted in `state_dir` before anything is sent, and struck off only when the switch has
  confirmed. No change may open a moment in which a killed service leaves a port off without a note.
- The list in memory is what counts. A state file that cannot be written is out of date, and is written again until that
  succeeds. Then a `cycle` is refused, but never an `on`.
- A noted port is tried again in the background by one piece of code, `power._switch_on`, after a failed request and
  after a restart. A request always goes before it, and a confirmed "off" ends it.
- A write that the switch did not confirm is an error. `power._write` is the only place that writes.
- After every write, also a failed one, `Readings.written` is called, so no reading from before it is given after it.
- A ping and an upload are bound to the port's interface. The gateway's address would not do: every port's interface
  has the same one.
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
