"""fpgas-gw: run the service, or make a token for a web server."""

import argparse
import logging
import shutil
import sys
from pathlib import Path

import uvicorn
from snmp_switch import release

from fpgas_online_gw import auth, ports, reach, state
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import TOKEN_NAME, load_config
from fpgas_online_gw.errors import ConfigError

CONFIG = "/etc/fpgas-online/gw.yaml"
HOST = "127.0.0.1"  # not a setting: nginx gives the service its outside address and TLS
PROGRAMS = ("ip", "ping", "snmpget", "snmpbulkwalk", "snmpset")


def _check_programs():
    if missing := [program for program in PROGRAMS if shutil.which(program) is None]:
        raise ConfigError(f"not installed: {', '.join(missing)} (Debian packages iproute2, iputils-ping and snmp)")


def _check_lease_release(config):
    if config.lease_release and (missing := [p for p in (release.SUDO, release.SCRIPT) if not Path(p).is_file()]):
        raise ConfigError(f"'lease_release' is true, but not installed: {', '.join(missing)}")


def serve(path):
    try:
        config = load_config(path)
        ports.check(config.never_switch)
        _check_programs()
        _check_lease_release(config)
        reach.check_network(config.board_network)
        with state.only_one(config.state_dir):
            state.wait_for_earlier_writes()
            app = create_app(config)
            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
            # no access log of uvicorn's: it writes the query too, where a caller may have put a token by mistake
            uvicorn.run(app, host=HOST, port=config.port, access_log=False)
    except ConfigError as exc:
        print(f"fpgas-gw: {exc}", file=sys.stderr)
        return 1
    return 0


def token(name, power, upload):
    if not TOKEN_NAME.fullmatch(name):
        print("fpgas-gw: the name must be small letters, digits and '-'", file=sys.stderr)
        return 1
    new, digest = auth.new_token()
    print(f"The token, for the web server. It is shown only now:\n\n  {new}\n")
    rights = "read" + (", power" if power else "") + (", upload" if upload else "")
    print("The line for 'tokens' in the gateway's file:\n")
    print(f"""  - {{name: "{name}", sha256: "{digest}", rights: [{rights}]}}\n""")
    print("Restart the service after changing the file.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fpgas-gw", description="The gateway's HTTP service for fpgas.online.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve", help="run the service on 127.0.0.1")
    run.add_argument("--config", default=CONFIG, help=f"the configuration file (default {CONFIG})")
    make = commands.add_parser("token", help="make a token for one web server, and print it once")
    make.add_argument("name", help="the web server's name: small letters, digits and '-'")
    make.add_argument("--power", action="store_true", help="the token may also switch the power of ports")
    make.add_argument("--upload", action="store_true", help="the token may also send files to boards")
    args = parser.parse_args(argv)
    return serve(args.config) if args.command == "serve" else token(args.name, args.power, args.upload)


if __name__ == "__main__":
    sys.exit(main())
