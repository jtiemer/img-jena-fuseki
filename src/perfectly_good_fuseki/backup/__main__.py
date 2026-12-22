"""Standalone CLI entrypoint (`python -m perfectly_good_fuseki.backup`) for CronJobs & sidecars."""

import sys

from perfectly_good_fuseki.cli import main

if __name__ == "__main__":
    # Delegate to `pgfuseki data <subcommand> ...` so standalone runners share one exact CLI contract.
    sys.exit(main(["data", *sys.argv[1:]]))
