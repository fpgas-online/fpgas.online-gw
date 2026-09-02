"""``fpgas-gw-netconsole``: UDP :6666 netconsole listener -> POST /internal/event.

The Pis' kernels send netconsole lines to the gateway on UDP 6666. Each
datagram becomes one ``{kind: "netconsole"}`` event; the source IP is mapped
back to the board hostname through the same address derivation the API uses
(boards.address), so consumers get ``hostname``/``slug`` keys for free.

Datagrams are queued and posted by one worker; when the queue is full (the
gateway API is down and the kernel is chatty) datagrams are dropped — a
netconsole listener must never grow without bound.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import httpx

from fpgas_online_gw import boards
from fpgas_online_gw.config import ConfigError, load_config

log = logging.getLogger(__name__)

QUEUE_MAX = 1000
POST_TIMEOUT_S = 2.0


def build_event(src_ip: str, data: bytes, addr_to_hostname: dict[str, str]) -> dict:
    return {
        "kind": "netconsole",
        "hostname": addr_to_hostname.get(src_ip),
        "detail": {"src": src_ip, "line": data.decode("utf-8", "replace").rstrip("\r\n")},
    }


class NetconsoleProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue):
        self.queue = queue

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            self.queue.put_nowait((addr[0], data))
        except asyncio.QueueFull:
            log.warning("netconsole: queue full, dropping datagram from %s", addr[0])


async def run(config, listen_host: str, listen_port: int, gateway_url: str) -> None:
    addr_to_hostname = {}
    for board in boards.load_boards(config):
        if (addr := boards.address(board, config.pi_network)) and board.hostname:
            addr_to_hostname[addr] = board.hostname

    queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: NetconsoleProtocol(queue), local_addr=(listen_host, listen_port)
    )
    log.info("netconsole: listening on %s:%d, %d known boards", listen_host, listen_port, len(addr_to_hostname))
    try:
        async with httpx.AsyncClient(timeout=POST_TIMEOUT_S) as client:
            while True:
                src_ip, data = await queue.get()
                event = build_event(src_ip, data, addr_to_hostname)
                try:
                    await client.post(f"{gateway_url}/internal/event", json=event)
                except httpx.HTTPError as exc:
                    log.warning("netconsole: dropping event from %s (%s)", src_ip, exc.__class__.__name__)
    finally:
        transport.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fpgas-gw-netconsole", description="netconsole -> gateway event bridge")
    p.add_argument("--config", default="/etc/fpgas-online/gw.yaml", help="gateway config (YAML)")
    p.add_argument("--listen-host", default="0.0.0.0")
    p.add_argument("--listen-port", type=int, default=6666)
    p.add_argument("--gateway-url", default="http://127.0.0.1:8090")
    p.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"fpgas-gw-netconsole: {exc}", file=sys.stderr)
        return 1
    try:
        asyncio.run(run(config, args.listen_host, args.listen_port, args.gateway_url))
    except KeyboardInterrupt:
        pass
    return 0
