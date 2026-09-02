"""Redis pub/sub event helpers.

Every event on channel ``fpgas-gw:events`` is one JSON object:
``{ts, site_id, hostname, slug?, kind, detail}`` — ``ts`` is ISO 8601 UTC,
``kind`` is the source (``pistat``, ``dhcp``, ``netconsole``, …), ``detail``
is source-specific (a string for pistat, a mapping for the hooks).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

CHANNEL = "fpgas-gw:events"


def make_event(
    site_id: str,
    kind: str,
    detail: object,
    *,
    hostname: str | None = None,
    slug: str | None = None,
    ts: str | None = None,
) -> dict:
    return {
        "ts": ts or datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "site_id": site_id,
        "hostname": hostname,
        "slug": slug,
        "kind": kind,
        "detail": detail,
    }


async def publish(redis, event: dict) -> None:
    await redis.publish(CHANNEL, json.dumps(event))


async def subscribe(redis):
    """Return a pubsub already subscribed to the events channel."""
    pubsub = redis.pubsub()
    await pubsub.subscribe(CHANNEL)
    return pubsub
