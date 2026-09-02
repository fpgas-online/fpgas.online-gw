"""Load and validate ``gw.yaml`` and ``gw-secrets.yaml``.

Schema (see README.md and the gateway service contract in
``tweed-split-design/docs/07-pr-contract.md``):

.. code-block:: yaml

   site: {id: welland, name: "Welland", location: "Welland, South Australia",
          timezone: "Australia/Adelaide"}
   public_base: https://gw.welland.fpgas.online
   pi_network: "10.21"
   boards_file: /etc/fpgas-online/tt-boards.yaml
   legacy_boards: []            # [{port: 3, model: "...", loc: "..."}]
   daemon_port: 8765
   redis_url: redis://127.0.0.1:6379/0
   poe:
     switches:                  # optional; absent -> power endpoints 503
       - {index: 1, model: gsm7252ps, mgmt_host: "10.1.5.23",
          poe_oid: "1.3.6.1.2.1.105.1.1.1.3.1"}

Secrets (0600, root:fpgas-gw group readable):

.. code-block:: yaml

   tokens: [{name: web, token: ...}]
   poe_communities: {1: ..., 2: ...}
   pi_password_b64: ...         # optional; used by /api/board/<slug>/shell-url

All validation failures raise :class:`ConfigError` with a message naming the
offending key, so a bad deploy fails loudly at service start, not at request
time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import yaml

PI_NETWORK_RE = re.compile(r"^\d{1,3}\.\d{1,3}$")
PUBLIC_BASE_RE = re.compile(r"^https?://[^/]+$")


class ConfigError(ValueError):
    """gw.yaml / gw-secrets.yaml is missing, unreadable, or invalid."""


@dataclass(frozen=True)
class SiteConfig:
    id: str
    name: str
    location: str = ""
    timezone: str = ""


@dataclass(frozen=True)
class SwitchConfig:
    index: int
    model: str
    mgmt_host: str
    poe_oid: str


@dataclass(frozen=True)
class LegacyBoard:
    port: int
    model: str = ""
    loc: str = ""


@dataclass(frozen=True)
class Config:
    site: SiteConfig
    public_base: str
    boards_file: str
    pi_network: str = "10.21"
    legacy_boards: tuple[LegacyBoard, ...] = ()
    daemon_port: int = 8765
    redis_url: str = "redis://127.0.0.1:6379/0"
    poe_switches: tuple[SwitchConfig, ...] = ()  # empty -> power endpoints 503

    def poe_switch(self, index: int) -> SwitchConfig | None:
        for sw in self.poe_switches:
            if sw.index == index:
                return sw
        return None


@dataclass(frozen=True)
class Secrets:
    tokens: dict[str, str] = field(default_factory=dict)  # name -> token
    poe_communities: dict[int, str] = field(default_factory=dict)  # switch index -> community
    pi_password_b64: str | None = None


def _load_yaml_mapping(path: str, what: str) -> dict:
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except OSError as exc:
        raise ConfigError(f"cannot read {what} {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {what} {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{what} {path}: top level must be a mapping")
    return data


def _require_str(data: dict, key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: '{key}' must be a non-empty string")
    return value


def _optional_str(data: dict, key: str, where: str, default: str = "") -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{where}: '{key}' must be a string")
    return value


def _require_int(data: dict, key: str, where: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{where}: '{key}' must be an integer")
    return value


def _parse_site(data: object) -> SiteConfig:
    if not isinstance(data, dict):
        raise ConfigError("gw.yaml: 'site' must be a mapping with at least id and name")
    return SiteConfig(
        id=_require_str(data, "id", "site"),
        name=_require_str(data, "name", "site"),
        location=_optional_str(data, "location", "site"),
        timezone=_optional_str(data, "timezone", "site"),
    )


def _parse_legacy_boards(data: object) -> tuple[LegacyBoard, ...]:
    if data is None:
        return ()
    if not isinstance(data, list):
        raise ConfigError("gw.yaml: 'legacy_boards' must be a list")
    out = []
    for i, entry in enumerate(data):
        where = f"legacy_boards[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: must be a mapping")
        out.append(
            LegacyBoard(
                port=_require_int(entry, "port", where),
                model=_optional_str(entry, "model", where),
                loc=_optional_str(entry, "loc", where),
            )
        )
    return tuple(out)


def _parse_poe(data: object) -> tuple[SwitchConfig, ...]:
    if data is None:
        return ()
    if not isinstance(data, dict):
        raise ConfigError("gw.yaml: 'poe' must be a mapping")
    switches = data.get("switches")
    if switches is None:
        return ()
    if not isinstance(switches, list):
        raise ConfigError("gw.yaml: 'poe.switches' must be a list")
    out = []
    seen: set[int] = set()
    for i, entry in enumerate(switches):
        where = f"poe.switches[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: must be a mapping")
        sw = SwitchConfig(
            index=_require_int(entry, "index", where),
            model=_require_str(entry, "model", where),
            mgmt_host=_require_str(entry, "mgmt_host", where),
            poe_oid=_require_str(entry, "poe_oid", where),
        )
        if sw.index in seen:
            raise ConfigError(f"{where}: duplicate switch index {sw.index}")
        seen.add(sw.index)
        out.append(sw)
    return tuple(out)


def load_config(path: str) -> Config:
    data = _load_yaml_mapping(path, "gw.yaml")

    public_base = _require_str(data, "public_base", "gw.yaml").rstrip("/")
    if not PUBLIC_BASE_RE.match(public_base):
        raise ConfigError(f"gw.yaml: 'public_base' must be http(s)://host[:port], got {public_base!r}")

    pi_network = _optional_str(data, "pi_network", "gw.yaml", "10.21")
    if not PI_NETWORK_RE.match(pi_network):
        raise ConfigError(f"gw.yaml: 'pi_network' must be the first two octets (e.g. \"10.21\"), got {pi_network!r}")

    daemon_port = data.get("daemon_port", 8765)
    if not isinstance(daemon_port, int) or isinstance(daemon_port, bool):
        raise ConfigError("gw.yaml: 'daemon_port' must be an integer")

    return Config(
        site=_parse_site(data.get("site")),
        public_base=public_base,
        boards_file=_require_str(data, "boards_file", "gw.yaml"),
        pi_network=pi_network,
        legacy_boards=_parse_legacy_boards(data.get("legacy_boards")),
        daemon_port=daemon_port,
        redis_url=_optional_str(data, "redis_url", "gw.yaml", "redis://127.0.0.1:6379/0"),
        poe_switches=_parse_poe(data.get("poe")),
    )


def load_secrets(path: str) -> Secrets:
    data = _load_yaml_mapping(path, "gw-secrets.yaml")

    tokens_data = data.get("tokens", [])
    if not isinstance(tokens_data, list):
        raise ConfigError("gw-secrets.yaml: 'tokens' must be a list of {name, token}")
    tokens: dict[str, str] = {}
    for i, entry in enumerate(tokens_data):
        where = f"tokens[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: must be a mapping")
        name = _require_str(entry, "name", where)
        if name in tokens:
            raise ConfigError(f"{where}: duplicate token name {name!r}")
        tokens[name] = _require_str(entry, "token", where)

    communities_data = data.get("poe_communities", {})
    if not isinstance(communities_data, dict):
        raise ConfigError("gw-secrets.yaml: 'poe_communities' must be a mapping of switch index -> community")
    communities: dict[int, str] = {}
    for key, value in communities_data.items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            raise ConfigError(f"gw-secrets.yaml: poe_communities key {key!r} is not a switch index") from None
        if not isinstance(value, str) or not value:
            raise ConfigError(f"gw-secrets.yaml: poe_communities[{key}] must be a non-empty string")
        communities[index] = value

    pi_password_b64 = data.get("pi_password_b64")
    if pi_password_b64 is not None and not isinstance(pi_password_b64, str):
        raise ConfigError("gw-secrets.yaml: 'pi_password_b64' must be a string")

    return Secrets(tokens=tokens, poe_communities=communities, pi_password_b64=pi_password_b64)
