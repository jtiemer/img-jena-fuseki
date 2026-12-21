"""Operational tooling for the perfectly-good-fuseki container image."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("perfectly-good-fuseki")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
