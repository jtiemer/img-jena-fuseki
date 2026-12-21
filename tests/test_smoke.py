"""Baseline repository metadata and package smoke tests."""

import tomllib
import xml.etree.ElementTree as ET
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


def test_log4j2_console_json_encodes_throwables() -> None:
    """ConsoleJson must suppress raw trailing stack traces and JSON-encode %throwable."""
    tree = ET.parse(ROOT_DIR / "config" / "log4j2.xml")  # noqa: S314
    console_json = tree.find(".//Console[@name='ConsoleJson']/PatternLayout")
    assert console_json is not None
    assert console_json.attrib.get("alwaysWriteExceptions") == "false"
    pattern = console_json.attrib.get("pattern", "")
    assert '"exception":"%enc{%throwable}{JSON}"' in pattern
