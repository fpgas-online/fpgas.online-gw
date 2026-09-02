# fpgas.online-gw

Gateway board-access service for [fpgas.online](https://fpgas.online) sites.

Runs on a site's gateway host and exposes everything a web front end (the
co-located site or a remote aggregator) needs to show and drive that site's
boards, so the web tier never touches the private Pi network, SNMP
credentials, or redis:

- board inventory with absolute stream / serial / API URLs (`/api/site`,
  `/api/boards`)
- per-board daemon pass-through (status, designs, bitstream upload, demo sync)
- PoE power control by board slug (SNMP stays on the gateway)
- a WebSocket event stream (`/api/events`) fed by the Pi `pistat` pings, the
  dnsmasq DHCP hook, and the netconsole listener

The slug → `10.21.<switch>.<port>` (and legacy `10.21.0.<100+port>`) address
derivation lives only here.

Design/contract: `tweed-split-design/docs/07-pr-contract.md` ("Gateway service
contract"); background in `tweed-split-design/data/site/ANALYSIS.md` §8. The
full API and configuration documentation lands with the implementation on the
`impl-api` branch.

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
```

Deployed by the `board-access` role in
[fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra):
uvicorn on `127.0.0.1:8090` behind nginx, config in
`/etc/fpgas-online/gw.yaml` + `/etc/fpgas-online/gw-secrets.yaml`.

## License

Apache 2.0.
