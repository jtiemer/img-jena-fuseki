"""Module entry point for `python -m perfectly_good_fuseki`."""

from __future__ import annotations

import sys

from perfectly_good_fuseki.cli import main

if __name__ == "__main__":
    sys.exit(main())
