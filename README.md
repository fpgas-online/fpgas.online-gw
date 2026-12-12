# fpgas.online-gw

The HTTP service on the gateway of an [fpgas.online](https://fpgas.online) site.

The gateway is the machine on the boards' network: it alone reaches the boards and the switches they get their power
from. This service gives a site's web server what it needs from there, so the web server can be another machine, with
no way into that network and no switch password.

It reads the ports, pings boards, gives their console lines, switches the power of a port, and sends files to boards.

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

### `POST /api/ports/<switch>/<port>/uploads/<name>`

Send a file to the board on this port. The body is the file, as it is: no form. It becomes `Uploads/<name>` in the home
directory of the board's user `pi`, and replaces a file of that name. The token needs the right `upload`.

```bash
curl -H "Authorization: Bearer $TOKEN" --data-binary @blink.bit http://127.0.0.1:8090/api/ports/1/4/uploads/blink.bit
```

The answer comes when the board has all of it:

```json
{"switch": 1, "port": 4, "name": "blink.bit", "bytes": 102400, "at": "2026-12-12T13:06:02.551930+10:30"}
```

`<name>` is percent-encoded UTF-8, and no `?` follows it. It is one file name: not empty, no dot at its start, no `/`, no
control character, and at most 200 bytes. It is never given to a shell.

**What can go wrong.** The error has a second key, `fault`, with one word for the caller's program:

| Status | `fault` | What happened |
|---|---|---|
| 400 | `refused` | `<name>` cannot be a file's name, or the body is not as long as its `Content-Length` says |
| 408 | `body-late` | nothing more of the body arrived for 10 seconds |
| 409 | `under-way` | the port is being sent another file. One at a time |
| 413 | `too-large` | the file has more than `max_bytes`. A `Content-Length` that says so is refused before the board is asked |
| 500 | `gateway` | the port's network interface is missing on the gateway |
| 502 | `no-answer` | the board did not answer: it is off, or still starting, or took more than 10 seconds for the login |
| 502 | `host-key` | the board showed a host key that is not in `known_hosts`, or there is none for it. No login was tried |
| 502 | `login` | the board refused the gateway's ssh key |
| 502 | `transfer` | the board let the gateway in, but the file did not get there whole, or the board was silent for 10 seconds. "No such file" with 0 bytes: the board has no directory `Uploads` |
| 503 | `not-set-up` | this gateway's configuration has no `uploads` |
| 504 | `too-long` | it had not ended after 45 seconds |

**The words in `(...)` of an error can be the board's own,** so a visitor's. They are one line of at most 200 characters,
without control characters, but a web page must still escape them.

A 503 without `fault` means that four uploads are running already: try again in a few seconds.

- **A half file never has the real name.** The service writes to a name of its own, `Uploads/.fpgas-gw-<random>`, asks the
  board for the size, and then renames it in one step. Until then a file that had the name before is as it was.
- **After a failure the part that was sent is removed,** if the board still answers within 5 seconds. The error says
  whether it was, and what is under the real name now. What the board did not remove then, the next upload to the port
  removes first, so an earlier upload whose renaming got stuck on the board does not replace a later file. The service
  forgets such a part when it ends, or when the board refuses to remove it. Then it stays until the board restarts.
- **A caller that hangs up** ends the upload, as a failure does.
- **The board is known by its host key.** The gateway logs in with its own ssh key, and only after the board has shown a
  key from `known_hosts`. A key that is not there is never learned.
- Every answer comes within 51 seconds, before nginx gives up on it (60). Whatever the board does, the port takes the
  next upload at most 1 second after the answer. A board may send 1 MiB in one upload, and 512 bytes more for each piece
  of the file that it is sent. It confirms one with about 100.
- The file goes to the board as it arrives. It is never whole in memory, and never on the gateway's disk. nginx in front
  would store it, so it needs `proxy_request_buffering off`, and a `client_max_body_size` of at least `max_bytes`.
- An error can come before the body has been read. The service reads on for at most 5 seconds and throws that away, so
  that the caller gets the error, and then closes the connection.

`never_switch` is about power only: such a port takes files.

### Errors

Every error is `{"error": "<reason>"}`.

| Status | Meaning |
|---|---|
| 400 | `<switch>`, `<port>` or `lines` is not a whole number in its range, there is no such switch, or the name of a file or the body is wrong |
| 401 | no token, or not a valid one |
| 403 | the port is not one a board can be on: a trunk, an uplink, or outside the switch's access ports |
| 403 | the token has not the right `power` or `upload` that the endpoint needs, or the port is in `never_switch` |
| 404 | no such endpoint |
| 405 | the endpoint does not take this method: `power` and `uploads` take only `POST`, the others only `GET` |
| 408 | `power`: the body had not arrived after 10 seconds. Nothing was sent. `uploads`: see there |
| 409, 413 | only from `uploads`: see there |
| 429 | only from `power`: see there |
| 502, 504 | from `power` and `uploads`: see there |
| 500 | the gateway could not do it: for example, ping could not be run |
| 503 | the gateway cannot do it now: too many pings or uploads, or no switch's reading ended in time. Try again in a few seconds |

### The log

One line for each request: method, path, status and the token's name, never the token. For `power` it has the action and
the result too: `on`, `off`, `held`, `not-confirmed`, `busy`, `under-way`, `refused`, `error` or `fault`.

```
INFO fpgas_online_gw.app: POST /api/ports/1/4/power 200 token=web action=cycle result=on
```

For `uploads` it has the file's name, the bytes that the board has confirmed, and the result: `stored`, or the `fault`
from above, or `busy`, or `hung-up` for a caller that did not wait.

```
INFO fpgas_online_gw.app: POST /api/ports/1/4/uploads/blink.bit 200 token=web file="blink.bit" bytes=102400 result=stored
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
  own 90 seconds could kill the service in the middle of a cycle. Uploads end meanwhile: they take at most 51.
- `Restart=on-failure` starts the service again after a crash, so that a noted port is not off for longer than needed.
  With the other two lines systemd tries every 10 seconds and never gives up, as it would after five quick failures.

An SNMP program that never ends would hold a stop for ever, so systemd's limit ends it. If that was in a cycle, the port
may be off until the next start, which finds its note and switches it on.

### The configuration file

Every key but `lease_release` and `uploads` is needed. An unknown key, or a key given twice, is an error.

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
# Sending files to boards. Leave the whole group out at a site that does not: each upload is then a 503.
uploads:
  # the private ssh key that the boards' user `pi` accepts: without a passphrase, and closed to all but
  # its owner and group
  key: /etc/fpgas-online/board-key
  # the boards' ssh host keys
  known_hosts: /etc/fpgas-online/boards-known-hosts
  # the largest file, in bytes: at most 1073741824 (1 GiB), but what a board cannot take in 45 seconds fails
  max_bytes: 67108864
# one for each web server; `fpgas-gw token <name>` makes the line
tokens:
  - {name: "web", sha256: "0000000000000000000000000000000000000000000000000000000000000000", rights: [read, power, upload]}
  - {name: "status-page", sha256: "1111111111111111111111111111111111111111111111111111111111111111", rights: [read]}
```

The files in `uploads` are read once, at the start. If one is missing or wrong, the service does not start. Restart it after
a change, for example when the boards have new host keys.

A line of `known_hosts` is one of OpenSSH's: addresses, the kind of key, and the key. `*` and `?` may stand in an address,
so one line is enough where all boards have the same key. Several keys for one address are all accepted.

```
10.21.*.* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA...
```

Each address must be one that a board can have: `board_network`, a switch from 1 to 19, and a port from 1 to 99. Anything
else is an error and stops the start, because it would never match: a host name, another network, `10.21.0.0/16`,
`10.21.1.04`. So are hashed names, markers as `@revoked`, names with `!`, and `[address]:port`. A byte order mark at the
start of the file is passed over.

A certificate beside the key (`board-key-cert.pub`) is read too, as `ssh` does. If it is broken, the service does not start.

### Setting up uploads for the first time

A board needs two things: the gateway's public key in the file `authorized_keys` of its user `pi`, and the directory
`Uploads` in the home directory of `pi`. The gateway needs the private key, and the boards' host key.

These steps are for boards that all start from one root file system, on the machine that has it. `/srv/boards/root` is an
example: put the place of yours there, in each command. In the examples, the service's user is `fpgas-gw`.

**1. Make the gateway's key.**

```bash
sudo ssh-keygen -t ed25519 -N "" -C fpgas-gw -f /etc/fpgas-online/board-key
sudo chown fpgas-gw /etc/fpgas-online/board-key
sudo ls -l /etc/fpgas-online/board-key
```

`-N ""` means: no passphrase. The last command shows that only the service's user may read the key:

```
-rw------- 1 fpgas-gw root 399 Dec 12 13:01 /etc/fpgas-online/board-key
```

**2. Let the key in on the boards, and make the directory.** First look up the number of the user `pi` there:

```bash
grep ^pi: /srv/boards/root/etc/passwd
```

```
pi:x:1000:1000:,,,:/home/pi:/bin/bash
```

The first number is the user, the second its group. If yours are not 1000, change them in these commands:

```bash
sudo install -d -o 1000 -g 1000 -m 700 /srv/boards/root/home/pi/.ssh
sudo install -d -o 1000 -g 1000 /srv/boards/root/home/pi/Uploads
sudo cat /etc/fpgas-online/board-key.pub | sudo tee -a /srv/boards/root/home/pi/.ssh/authorized_keys
sudo chown 1000:1000 /srv/boards/root/home/pi/.ssh/authorized_keys
sudo chmod 600 /srv/boards/root/home/pi/.ssh/authorized_keys
```

`tee` shows the line that it added:

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... fpgas-gw
```

Restart the boards, so that they have both.

**3. Write down the boards' host key.** `10.21` is the `board_network` of the example: put yours there.

```bash
echo "10.21.*.* $(cut -d ' ' -f 1,2 /srv/boards/root/etc/ssh/ssh_host_ed25519_key.pub)" |
    sudo tee /etc/fpgas-online/boards-known-hosts
```

It shows the line of the file. After the address there must be a kind and a key, as here. If there is nothing, the boards
have no such host key yet.

```
10.21.*.* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA...
```

**4. Try it without the service,** with a board that is on. This one is on switch 1, port 4:

```bash
echo "ls -l" | sudo -u fpgas-gw sftp -b - -i /etc/fpgas-online/board-key -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=none \
    -o UserKnownHostsFile=/etc/fpgas-online/boards-known-hosts pi@10.21.1.4
```

It shows the directory, and asks nothing:

```
sftp> ls -l
drwxr-xr-x    ? pi       pi           4096 Dec 12 13:09 Uploads
```

| It shows instead | What to do |
|---|---|
| `Host key verification failed` | step 3: the file has not the key of this board |
| `Permission denied (publickey...)` | step 2: the board does not know the gateway's key, or has not been restarted |
| `Connection timed out`, `No route to host` | the board is off, still starting, or not on this port |
| no `Uploads` | step 2: the directory |

**5. Tell the service.** Add the group `uploads` to its configuration file, as above. Make a token with
`fpgas-gw token --upload <name>`, put its line into the file, and restart the service. If something in the file is wrong, it
prints one line that says what, and stops. Then send a file:

```bash
echo hello > hello.txt
curl -H "Authorization: Bearer $TOKEN" --data-binary @hello.txt http://127.0.0.1:8090/api/ports/1/4/uploads/hello.txt
```

```json
{"switch": 1, "port": 4, "name": "hello.txt", "bytes": 6, "at": "2026-12-12T13:20:41.118204+10:30"}
```

**Boards that do not share a root file system** each have their own host key. In the place of step 2, do this on each
board, as its user `pi`. The line in quotes is the content of `/etc/fpgas-online/board-key.pub`:

```bash
mkdir -p ~/Uploads ~/.ssh
echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... fpgas-gw" >> ~/.ssh/authorized_keys
chmod 700 ~/.ssh
chmod 600 ~/.ssh/authorized_keys
```

In the place of step 3, ask the board at the gateway, and look at the board itself whether it is its key:

```bash
ssh-keyscan -t ed25519 10.21.1.4 | sudo tee -a /etc/fpgas-online/boards-known-hosts   # at the gateway
ssh-keygen -lf /etc/fpgas-online/boards-known-hosts                                   # at the gateway
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub                                      # at the board
```

The last two must show the same `SHA256:...` for this board. Give `ssh-keyscan` the address, never a name.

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

Every token has the right `read`. `power` is the right to switch ports, and `upload` the right to send files to boards:
`fpgas-gw token --power --upload <name>` prints a line with both. They stand in this order.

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
- **So is sending files.** A token that may switch ports cannot send a file, unless it has that right too.
- **The gateway has its own ssh key for the boards,** not the password that visitors get. It can be changed alone.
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
