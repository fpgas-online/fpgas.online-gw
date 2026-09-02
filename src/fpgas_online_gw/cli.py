"""The ``fpgas-gw`` entry point: load config, run uvicorn on 127.0.0.1:8090.

nginx sits in front (TLS, /live/, /wssh/, the per-board serial WS
locations); the service itself only ever binds loopback.
"""

from __future__ import annotations

import argparse
import logging
import sys

import uvicorn

from fpgas_online_gw import __version__
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import ConfigError, load_config, load_secrets

log = logging.getLogger(__name__)

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fpgas-gw", description="fpgas.online gateway board-access service")
    p.add_argument("--config", default="/etc/fpgas-online/gw.yaml", help="gateway config (YAML)")
    p.add_argument("--secrets", default="/etc/fpgas-online/gw-secrets.yaml", help="tokens/communities (YAML)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--log-level", default="INFO", choices=list(LOG_LEVELS))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        secrets = load_secrets(args.secrets)
    except ConfigError as exc:
        print(f"fpgas-gw: {exc}", file=sys.stderr)
        return 1
    log.info("fpgas-gw %s: site %s, %d token(s), poe %s", __version__, config.site.id, len(secrets.tokens),
             "configured" if config.poe_switches else "absent")
    app = create_app(config, secrets)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
    return 0
