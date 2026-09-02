"""``fpgas-gw-dhcp-script``: dnsmasq ``dhcp-script=`` hook -> POST /internal/event.

dnsmasq invokes it as ``<script> add|old|del <mac> <ip> [hostname]`` with
extra context in ``DNSMASQ_*`` environment variables. dnsmasq runs the hook
synchronously and serially, so this must NEVER block or fail: stdlib-only
(no Django, no app imports), a 2 s timeout, and every error path logs to
stderr and still exits 0.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

GATEWAY_URL = "http://127.0.0.1:8090"
TIMEOUT_S = 2.0


def build_event(argv: list[str], env: dict[str, str]) -> dict:
    action, mac, ip = argv[0], argv[1], argv[2]
    hostname = argv[3] if len(argv) > 3 else None
    detail = {"action": action, "mac": mac, "ip": ip, "hostname": hostname}
    detail.update({k.lower(): v for k, v in sorted(env.items()) if k.startswith("DNSMASQ_")})
    return {"kind": "dhcp", "hostname": hostname, "detail": detail}


def post_event(event: dict, gateway_url: str = GATEWAY_URL) -> None:
    request = urllib.request.Request(
        f"{gateway_url}/internal/event",
        data=json.dumps(event).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_S):
        pass


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) < 3:
            print(f"fpgas-gw-dhcp-script: expected add|old|del <mac> <ip> [hostname], got {argv!r}",
                  file=sys.stderr)
            return 0
        post_event(build_event(argv, dict(os.environ)), os.environ.get("FPGAS_GW_URL", GATEWAY_URL))
    except Exception as exc:  # fail-silent: dnsmasq must never be blocked
        print(f"fpgas-gw-dhcp-script: dropping event ({exc.__class__.__name__}: {exc})", file=sys.stderr)
    return 0
