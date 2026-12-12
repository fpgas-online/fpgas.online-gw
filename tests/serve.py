"""python -m tests.serve <seconds> <fpgas-gw arguments>: the real service, with this pause between a cycle's "off" and
"on", so that a test on a slow machine can act within it."""

import sys

from fpgas_online_gw import cli, power

if __name__ == "__main__":
    power.OFF_SECONDS = float(sys.argv[1])
    sys.exit(cli.main(sys.argv[2:]))
