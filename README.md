# fpgas.online-gw

The HTTP service on the gateway of an [fpgas.online](https://fpgas.online) site.

The gateway is the machine on the boards' network: it alone reaches the boards and the switches they get their power
from. This service gives a site's web server what it needs from there, so the web server can be another machine, with
no way into that network and no switch password.

It reads the ports, pings boards, gives their console lines, and switches the power of a port.

## Endpoints

Every endpoint but `/healthz` needs a token, in the header `Authorization: Bearer <token>`. Every answer is JSON.

### `GET /healthz`

The service is running. It says nothing about the switches. It answers even while every other request is waiting.

```json
{"ok": true}
```

### `GET /api/ports`

Every port a board can be on, on every switch.

```json
{"ports": [
  {"switch": 1, "port": 1, "power": "on", "power_state": "delivering", "power_watts": 3.4,
   "link": "up", "read_at": "2026-12-12T13:05:11.204518+10:30", "error": null},
  {"switch": 2, "port": 1, "power": null, "power_state": null, "power_watts": null,
   "link": null, "read_at": "2026-12-12T13:05:14.881240+10:30", "error": "switch 2: not answering"}
]}
```

| Key | Meaning |
|---|---|
| `power` | `on` or `off`: whether the switch is set to give the port power |
| `power_state` | what the port does now: `delivering`, `searching`, `disabled`, `fault` or `other` |
| `power_watts` | the power it gives now |
| `link` | `up`, `down`, or `fault` when the switch says neither |
| `read_at` | when the reading of the switch began, or when it was tried. A value may be newer than this, never older |
| `error` | why a value is missing, else null. A missing value is null, never `off` or `down` |

**Look at `error` of each port.** The answer is 200 even when a switch fails, because the other switches' ports are good.

A reading takes a few seconds. It is kept for 15 seconds after it ends, and callers that come while it runs get the same
one. Once a port of a switch has been switched, no reading of that switch from before is given any more: the next caller
waits for a new one. A caller waits at most 20 seconds in all: after that, a switch whose reading has not ended is an
error on its ports. When no switch's reading has ended, the answer is 503.

One limit is missing: the SNMP programs wait at most 5 seconds for each answer of a switch, but nothing limits a whole
reading. A switch that answers very slowly can keep its reading going. No second one is started. A switch that hangs
delays an answer by at most 20 seconds and is then an error on its own ports only. After one caller has waited 20
seconds in vain, the next ones get the error at once, until that reading ends.

### `GET /api/ports/<switch>/<port>/reachable`

Does the computer on this port answer a ping?

```json
{"switch": 1, "port": 4, "reachable": true, "at": "2026-12-12T13:05:20.117302+10:30"}
```

`at` is when the ping began. A port has one ping at a time: callers that come while it runs get its answer, and no
answer is kept after it. At most 8 ports are pinged at once; one more is a 503.

The ping leaves through the port's own network interface, `v<VLAN>` (`v2104` for switch 1, port 4), which the
`vlan_ports` role of fpgas.online-infra makes. If that interface is missing, the answer is an error, never `false`.

### `GET /api/ports/<switch>/<port>/console?lines=<number>`

The newest kernel console lines received from this port, oldest first: 300, or `lines` (1 to 1000).

```json
{"switch": 1, "port": 4, "state": "received", "older": true, "lines": [
  {"received": "2026-12-12T13:04:02.118842+10:30", "text": "Booting Linux on physical CPU 0x0"}
]}
```

| `state` | Meaning |
|---|---|
| `received` | here are the lines. `older` is true when the gateway holds older ones |
| `nothing_received` | the gateway has no line from this port |
| `not_set_up` | this gateway does not receive console lines; `lines` is null |

Lines that are there but cannot be read are an error (500). The lines may be of a computer that was on this port
before: compare `received` with the time the present one started. At most the last 1 MiB is read, so there can be
fewer lines than asked for, with `older` true.

### `POST /api/ports/<switch>/<port>/power`

Switch the port `on` or `off`, or `cycle` it: off, half a second, and on again. The token needs the right `power`.

```json
{"action": "cycle"}
```

The body holds this one key and nothing else. The answer comes when the switch has confirmed it, after a few seconds:

```json
{"switch": 1, "port": 4, "action": "cycle", "state": "on", "at": "2026-12-12T13:05:31.402113+10:30", "next_in": 60}
```

| Key | Meaning |
|---|---|
| `state` | `on` or `off`: what the switch said when it was asked after the write |
| `at` | when the switch had said so. A reading of `/api/ports` shows the change when its `read_at` is later |
| `next_in` | the seconds until the port may be switched again: 10 after `off`, 60 after `on` and `cycle` |

**What can go wrong**

| Status | What happened | Is the port held? |
|---|---|---|
| 429 | The port was switched a moment ago, or is being switched. Nothing was sent. `Retry-After` has the seconds to wait | as before |
| 502 | The switch did not confirm it. The reason says what is known | no: try again at once |
| 503 | The switch was busy with its other ports for 30 seconds, or the service is stopping. Nothing was sent | no |
| 504 | The switch has not ended it after 120 seconds. It goes on, and how it ends is not known | yes, until it ends |

- **A switch that does not confirm is never a success.** The answer is 200 only when the switch was asked after the
  write and said what was wanted.
- **One lost answer does not leave a port off after a cycle.** It tries `on` three times, also when `off` was not
  confirmed. If all three fail, the 502 says at once that the port may be off, and the service goes on trying by itself,
  as below.
- **A caller that hangs up stops nothing.** The 502 for a switch that answers nothing takes up to 112 seconds, so give
  the caller, and nginx, more than 120.
- A switch gets one such request at a time, and the others wait. Different switches do not wait for each other, and
  readings go on meanwhile.

With `lease_release: true`, a confirmed `off` (a cycle's too) is followed by
`sudo -n /usr/local/sbin/fpgas-release-port-lease v<VLAN> --cause <power-off or power-cycle>`, in the background, so the
board takes its address afresh. Its failure is logged and changes no answer. The script and its sudo rule are
fpgas.online-infra's. Without the key, or with `false`, nothing is called.

#### A stop or a kill in the middle

Before a port is sent a `cycle` or an `on`, it is noted in `switch-on.json` in `state_dir`. It is struck off when the
switch has confirmed `on`, or a later `off`. As long as a port is noted and no request is at it, the service tries to
switch it on every 10 seconds. A request goes before: it is never refused because of such a try, and a confirmed `off`
ends them. An `off` that the switch did not confirm changes nothing: the service still
tries to switch a noted port on, and the 502 says so.

The log has the first such try that fails, then at most one line in ten minutes for each port, and one when it is on.

| What happens | How it ends |
|---|---|
| the service is stopped (SIGTERM) | it finishes what is under way, gives the answers, and then stops |
| it is stopped while it tries to switch a port on again | it stops trying; the port stays noted, and the next start goes on |
| it is killed, or the machine fails | the next start goes on with the ports that are noted, at once and in the background |
| an `off` is killed | it is not repeated: the port is on or off |

**When the file cannot be written**, for example because the disk is full, a `cycle` is refused with a 500 and nothing is
sent. An `on` is sent all the same: to refuse it would leave the port off. The running service goes by the list in its
memory. It writes the file again every 10 seconds, with each change, and once more at a stop, until that succeeds, and
the log says so at once and then at most every ten minutes. Only when the service ends before that, the next start goes
by an old list: it may switch on a port that was switched off, or not know of one whose `on` was not confirmed.

The next start first waits for an `snmpset` that outlived the last run, so that no old `off` comes after its `on`.
The holds are in memory only: after a restart a port can be switched at once, except one that the service has switched on since.

### Errors

Every error is `{"error": "<reason>"}`.

| Status | Meaning |
|---|---|
| 400 | `<switch>`, `<port>` or `lines` is not a whole number in its range, there is no such switch, or the body is wrong |
| 401 | no token, or not a valid one |
| 403 | the port is not one a board can be on: a trunk, an uplink, or outside the switch's access ports |
| 403 | to switch a port: the token may only read, or the port is in `never_switch` |
| 404 | no such endpoint |
| 405 | the endpoint does not take this method: `power` takes only `POST`, the others only `GET` |
| 408 | `power`: the body had not arrived after 10 seconds. Nothing was sent |
| 429, 502, 504 | only from `power`: see there |
| 500 | the gateway could not do it: for example, ping could not be run |
| 503 | the gateway cannot do it now: too many pings, or no switch's reading ended in time. Try again in a few seconds |

### The log

One line for each request: method, path, status and the token's name, never the token. For `power` it has the action and
the result too: `on`, `off`, `held`, `not-confirmed`, `busy`, `under-way`, `refused`, `error` or `fault`.

```
INFO fpgas_online_gw.app: POST /api/ports/1/4/power 200 token=web action=cycle result=on
```

A fault has further lines that say more, such as each write that a switch did not confirm. The service does
not know the visitor behind a request: the site logs that itself.

## Running it

It needs Python 3.11 or later and the programs `ip`, `ping`, `snmpget`, `snmpbulkwalk` and `snmpset` (Debian packages
`iproute2`, `iputils-ping` and `snmp`). It needs no special rights, only the sudo rule for `lease_release` if that is on.

```bash
fpgas-gw serve                         # reads /etc/fpgas-online/gw.yaml
fpgas-gw serve --config other.yaml
```

It listens on 127.0.0.1 only, and that is not a setting. nginx gives it TLS and its outside address.

If anything in the configuration is missing or wrong, it prints one line that says what, and stops with status 1.
That includes a machine with no address in the boards' network, so start it after the network is up.

Only one service can run with a `state_dir`, and only it may switch the ports: the holds and the order of the writes are
in its memory. Under systemd, the unit needs these:

```ini
[Unit]
StartLimitIntervalSec=0

[Service]
KillMode=mixed
TimeoutStopSec=240
Restart=on-failure
RestartSec=10
```

- `KillMode=mixed` lets a cycle that is under way end undisturbed at a stop. With the default, systemd ends its `snmpset`
  too, and the caller may get a 502.
- `TimeoutStopSec=240`: a stop finishes what is under way. With a switch that does not answer that can take 197 seconds:
  10 for the request's body, 30 for the switch's other ports, 82 for the cycle, and 75 for the lease release. systemd's
  own 90 seconds could kill the service in the middle of a cycle.
- `Restart=on-failure` starts the service again after a crash, so that a noted port is not off for longer than needed.
  With the other two lines systemd tries every 10 seconds and never gives up, as it would after five quick failures.

An SNMP program that never ends would hold a stop for ever, so systemd's limit ends it. If that was in a cycle, the port
may be off until the next start, which finds its note and switches it on.

### The configuration file

Every key but `lease_release` is needed. An unknown key, or a key given twice, is an error.

```yaml
# the TCP port on 127.0.0.1
port: 8090
# The first two numbers of the boards' addresses, in quotes. The board on switch 1, port 4 has 10.21.1.4.
board_network: "10.21"
# where the netconsole receiver stores its files: a directory that the service's user can read.
# null when the gateway has no receiver
netconsole_dir: /var/log/netconsole
# A directory of this service's own, that its user can write and that outlives a restart of the machine.
# It holds the list of ports that the service still has to switch on.
state_dir: /var/lib/fpgas-gw
# [switch, port]: access ports that the service refuses to switch. [] for none.
never_switch:
  - [1, 12]
# true: release the port's DHCP leases when a port was switched off. Without this key nothing is called.
lease_release: true
# one for each web server; `fpgas-gw token <name>` makes the line
tokens:
  - {name: "web", sha256: "0000000000000000000000000000000000000000000000000000000000000000", rights: [read, power]}
  - {name: "status-page", sha256: "1111111111111111111111111111111111111111111111111111111111111111", rights: [read]}
```

### The switches

These are environment variables, the ones the
[fpgas.online-poe](https://github.com/fpgas-online/fpgas.online-poe) package reads everywhere:

| Variable | Meaning |
|---|---|
| `FPGAS_SWITCHES_CONFIG` | the switches file, `/etc/fpgas/switches.yml` |
| `FPGAS_SWITCH_COMMUNITY_<index>` | the SNMP community of switch `<index>`; it must be one that may write |
| `FPGAS_SWITCH_COMMUNITY` | the community of every switch without its own |

A site whose switch is not in such a file (the older single-switch setup) cannot use this service.

### Tokens

`fpgas-gw token <name>` prints a new token once, and the line for `tokens`. The token goes to the web server, the line
into the gateway's file. To take one web server's token back, remove its line. Restart the service after either.

A token has the rights `[read]` or `[read, power]`. Only the second can switch a port: `fpgas-gw token --power <name>`
prints such a line.

## Why it is like this

- **No list of boards here.** The site knows which board is on which port, because the boards register with it. A second
  list would go wrong. Here everything is a switch and a port.
- **A caller cannot name an address, a file or a host.** It gives two whole numbers. They are checked against the
  switches file, and the gateway works out the address itself. A trunk or an uplink is refused.
- **Reading needs a token too.** Each web server has its own, so one can be taken back alone. The file holds only the
  SHA-256 of each, so the file does not give a token away. Only the web server calls the gateway: a token never goes to
  a browser. The log has the token's name, never the token.
- **It fails loudly.** "The switch did not answer" and "the power is off" are different answers.
- **Switching is a right of its own.** Most callers only look, so their token cannot take a board's power away.
- **The site decides which ports are its boards.** The gateway knows only which ports can have one, and `never_switch`.

## The poe package is pinned

`pyproject.toml` names one commit of [fpgas.online-poe](https://github.com/fpgas-online/fpgas.online-poe). Its version
number never changes, so an installer cannot tell an old one from a new one, and would keep whatever is there. The pin
is moved on purpose, in a pull request, never by itself. At the start the service checks that the installed package has
what it uses, and stops if not.

**Install the service into a Python environment of its own.** fpgas.online-site asks for the same package without a
commit, and pip refuses the two together (`ResolutionImpossible`).

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
```

The tests need no switch, board or network.

## License

Apache 2.0.
