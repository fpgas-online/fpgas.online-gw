"""Board inventory and the slug -> address rules.

Reads the existing ``tt-boards.yaml`` (unchanged format, templated by
fpgas.online-infra) plus the optional ``legacy_boards`` list from ``gw.yaml``.

The private-address derivation lives ONLY here (the web tier never sees it):

- VLAN scheme:  ``<pi_network>.<switch>.<port>``   (e.g. ``10.21.1.7``)
- legacy:       ``<pi_network>.0.<100 + port>``    (e.g. ``10.21.0.103``)

ssh DNAT ports on the gateway's uplink IP:

- VLAN scheme:  ``<switch><port:02d>22``  (sw1 p7 -> 10722, sw2 p33 -> 23322)
- legacy:       ``<100 + port>22``        (p3 -> 10322)
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

import yaml

from fpgas_online_gw.config import Config, ConfigError


@dataclass(frozen=True)
class Board:
    slug: str
    kind: str
    switch: int | None
    port: int | None
    hostname: str | None
    title: str
    blurb: str
    description: str
    links: tuple[dict, ...]
    enabled: bool
    legacy: bool
    sort_order: int

    @property
    def live(self) -> bool:
        """Live = a Pi we may talk to: enabled with a real port assignment."""
        if not self.enabled or self.port is None:
            return False
        return self.legacy or self.switch is not None


def address(board: Board, pi_network: str) -> str | None:
    """The board's private IP, or None for boards with no port."""
    if board.port is None:
        return None
    if board.legacy:
        return f"{pi_network}.0.{100 + board.port}"
    return f"{pi_network}.{board.switch}.{board.port}"


def ssh_port(board: Board) -> int | None:
    """The DNAT ssh port on the gateway's uplink IP, or None for no port."""
    if board.port is None:
        return None
    if board.legacy:
        return int(f"{100 + board.port}22")
    return int(f"{board.switch}{board.port:02d}22")


def _hostname(switch: int | None, port: int | None) -> str | None:
    if port is None:
        return None
    return f"pi-sw{switch}-p{port}"


def _parse_entry(entry: object, i: int) -> Board:
    where = f"tt_boards[{i}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where}: must be a mapping")
    slug = entry.get("slug")
    if not isinstance(slug, str) or not slug:
        raise ConfigError(f"{where}: 'slug' must be a non-empty string")
    port = entry.get("port")
    if port is not None and (not isinstance(port, int) or isinstance(port, bool)):
        raise ConfigError(f"{where}: 'port' must be an integer or null")
    switch = entry.get("switch", 1)
    if not isinstance(switch, int) or isinstance(switch, bool):
        raise ConfigError(f"{where}: 'switch' must be an integer")
    links = entry.get("links", [])
    if not isinstance(links, list):
        raise ConfigError(f"{where}: 'links' must be a list")
    return Board(
        slug=slug,
        kind=str(entry.get("kind", "asic")),
        switch=switch,
        port=port,
        hostname=_hostname(switch, port),
        title=str(entry.get("title") or slug),
        blurb=str(entry.get("blurb", "")),
        description=str(entry.get("description", "")),
        links=tuple(links),
        enabled=bool(entry.get("enabled", True)),
        legacy=False,
        sort_order=int(entry.get("sort_order", 0)),
    )


def load_boards(config: Config) -> list[Board]:
    """tt-boards.yaml boards + legacy_boards, sorted by (sort_order, slug)."""
    try:
        with open(config.boards_file) as f:
            data = yaml.safe_load(f)
    except OSError as exc:
        raise ConfigError(f"cannot read boards file {config.boards_file}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in boards file {config.boards_file}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tt_boards"), list):
        raise ConfigError(f"boards file {config.boards_file}: expected a top-level 'tt_boards' list")

    boards = [_parse_entry(entry, i) for i, entry in enumerate(data["tt_boards"])]
    for legacy in config.legacy_boards:
        boards.append(
            Board(
                slug=f"pi{legacy.port}",
                kind="legacy",
                switch=None,
                port=legacy.port,
                hostname=f"pi{legacy.port}",
                title=legacy.model or f"pi{legacy.port}",
                blurb=legacy.loc,
                description="",
                links=(),
                enabled=True,
                legacy=True,
                sort_order=100 + legacy.port,  # legacy boards list after the catalogue
            )
        )

    seen: set[str] = set()
    for board in boards:
        if board.slug in seen:
            raise ConfigError(f"duplicate board slug {board.slug!r}")
        seen.add(board.slug)
    boards.sort(key=lambda b: (b.sort_order, b.slug))
    return boards


def public_entry(board: Board, config: Config) -> dict:
    """One /api/boards item: contract fields only, absolute URLs, no IPs."""
    parts = urlsplit(config.public_base)
    ws_scheme = "wss" if parts.scheme == "https" else "ws"
    live = board.live
    return {
        "site_id": config.site.id,
        "slug": board.slug,
        "kind": board.kind,
        "switch": board.switch,
        "port": board.port,
        "hostname": board.hostname,
        "ip_hidden": True,
        "title": board.title,
        "blurb": board.blurb,
        "description": board.description,
        "links": list(board.links),
        "enabled": board.enabled,
        "live": live,
        "stream_url": f"{config.public_base}/live/{board.hostname}.m3u8" if live else None,
        "serial_ws_url": f"{ws_scheme}://{parts.netloc}/ws/board/{board.slug}/serial" if live else None,
        "api_base": f"{config.public_base}/api/board/{board.slug}",
        "ssh": {"host": parts.hostname, "port": ssh_port(board)} if live else None,
    }
