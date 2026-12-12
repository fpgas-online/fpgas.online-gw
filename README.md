# fpgas.online-gw

The HTTP service on the gateway of an [fpgas.online](https://fpgas.online) site.

The gateway is the machine on the boards' network: it alone reaches the boards and the switches they get their power
from. This service gives a site's web server what it needs from there, so the web server can be another machine, with
no way into that network and no switch password.

This version only reads. It cannot switch or change anything.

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
one. A caller waits at most 20 seconds: after that, a switch whose reading has not ended is an error on its ports. When
no switch's reading has ended, the answer is 503.

One limit is missing: the SNMP programs wait at most 5 seconds for each answer of a switch, but nothing limits a whole
reading. A switch that answers very slowly can keep its reading going. No second one is started, callers get the error
above, and the other switches are not held up. After one caller has waited 20 seconds in vain, the next ones get the
error at once, until that reading ends.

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

### Errors

Every error is `{"error": "<reason>"}`.

| Status | Meaning |
|---|---|
| 400 | `<switch>`, `<port>` or `lines` is not a whole number in its range, or there is no such switch |
| 401 | no token, or not a valid one |
| 403 | the port is not one a board can be on: a trunk, an uplink, or outside the switch's access ports |
| 404 | no such endpoint |
| 405 | the endpoint does not take this method: all take only `GET` |
| 500 | the gateway could not do it: for example, ping could not be run |
| 503 | the gateway cannot do it now: too many pings, or no switch's reading ended in time. Try again in a few seconds |

## Running it

It needs Python 3.11 or later and the programs `ip`, `ping`, `snmpget` and `snmpbulkwalk` (Debian packages `iproute2`,
`iputils-ping` and `snmp`). It needs no special rights.

```bash
fpgas-gw serve                         # reads /etc/fpgas-online/gw.yaml
fpgas-gw serve --config other.yaml
```

It listens on 127.0.0.1 only, and that is not a setting. nginx gives it TLS and its outside address.

If anything in the configuration is missing or wrong, it prints one line that says what, and stops with status 1.
That includes a machine with no address in the boards' network, so start it after the network is up.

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
| `FPGAS_SWITCH_COMMUNITY_<index>` | the SNMP community of switch `<index>` |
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
