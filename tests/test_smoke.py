"""Baseline repository metadata and package smoke tests."""

import tomllib
from pathlib import Path

import perfectly_good_fuseki

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_version_matches_metadata() -> None:
    pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    cz_config = tomllib.loads((ROOT_DIR / ".cz.toml").read_text(encoding="utf-8"))

    pyproject_version = pyproject["project"]["version"]
    cz_version = cz_config["tool"]["commitizen"]["version"]

    assert pyproject_version == cz_version
    assert perfectly_good_fuseki.__version__ == pyproject_version
