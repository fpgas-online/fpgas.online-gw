"""Shared fixtures: a Config pointing at the fixture boards file, secrets,
a stub daemon behind httpx.MockTransport, and a fakeredis client.

The stub daemon answers for tt07 (10.21.1.7) and fpga-1 (10.21.2.33); every
other address raises ConnectError, standing in for an unreachable Pi.
"""

from __future__ import annotations

import json
from pathlib import Path

import fakeredis
import httpx
import pytest

from fpgas_online_gw.config import Config, LegacyBoard, Secrets, SiteConfig, SwitchConfig

DATA_DIR = Path(__file__).parent / "data"
BOARDS_FILE = str(DATA_DIR / "tt-boards.yaml")

TOKEN = "web-token"

POE_SWITCHES = (
    SwitchConfig(index=1, model="gsm7252ps", mgmt_host="10.1.5.23", poe_oid="1.3.6.1.2.1.105.1.1.1.3.1"),
    SwitchConfig(index=2, model="s3300", mgmt_host="10.1.5.11", poe_oid="1.3.6.1.2.1.105.1.1.1.3.1"),
)


def make_config(**overrides) -> Config:
    kwargs = dict(
        site=SiteConfig(id="welland", name="Welland", location="Welland, South Australia",
                        timezone="Australia/Adelaide"),
        public_base="https://gw.welland.fpgas.online",
        boards_file=BOARDS_FILE,
        pi_network="10.21",
        legacy_boards=(LegacyBoard(port=3, model="Arty A7-35T", loc="shelf 2"),),
        daemon_port=8765,
    )
    kwargs.update(overrides)
    return Config(**kwargs)


@pytest.fixture
def config() -> Config:
    """No poe.switches: power endpoints must 503."""
    return make_config()


@pytest.fixture
def config_poe() -> Config:
    return make_config(poe_switches=POE_SWITCHES)


@pytest.fixture
def secrets() -> Secrets:
    return Secrets(tokens={"web": TOKEN}, poe_communities={1: "comm1", 2: "comm2"}, pi_password_b64="cGFzcw==")


class StubDaemon:
    """The fpgas-tt daemon's wire shapes, keyed by the Pi address the gateway
    derived — which is itself an assertion of the slug->address rules."""

    ADDRESSES = {"10.21.1.7": "tt07", "10.21.2.33": "fpga-1"}

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.health_calls = 0

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        slug = self.ADDRESSES.get(request.url.host)
        if slug is None:
            raise httpx.ConnectError("unreachable", request=request)
        assert request.url.port == 8765
        path = request.url.path
        if path == "/health":
            self.health_calls += 1
            return httpx.Response(200, json={"board": {"present": True}, "slug": slug, "clients": 0})
        if path == "/designs":
            return httpx.Response(200, json={"designs": [{"name": "demo_blinky", "enabled": True}]})
        if path.startswith("/designs/") and path.endswith("/enable"):
            name = path.split("/")[2]
            body = json.loads(request.content) if request.content else {}
            return httpx.Response(200, json={"enabled": name, "clock_hz": body.get("clock_hz")})
        if path == "/bitstream":
            return httpx.Response(200, json={"uploaded": len(request.content)})
        if path == "/demos/sync":
            return httpx.Response(200, json={"synced": True})
        return httpx.Response(404, json={"error": "no such route"})


@pytest.fixture
def daemon() -> StubDaemon:
    return StubDaemon()


@pytest.fixture
def redis_client():
    return fakeredis.FakeAsyncRedis()
