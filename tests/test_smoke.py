"""Fast offline smoke tests verifying repository scaffolding, configs, and metadata."""

import configparser
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

import perfectly_good_fuseki

ROOT_DIR = Path(__file__).resolve().parent.parent

REQUIRED_FILES = [
    "README.md",
    "Dockerfile",
    "entrypoint.sh",
    "config/config.ttl",
    "config/shiro.ini",
    "config/log4j2.xml",
    "ci-tools.env",
    "fuseki-versions.env",
    "pyproject.toml",
    "uv.lock",
    ".cz.toml",
    ".pre-commit-config.yaml",
    ".editorconfig",
    ".github/workflows/ci.yml",
    ".github/workflows/jena-update-check.yml",
    ".github/workflows/release.yml",
    ".github/dependabot.yml",
    ".github/CODEOWNERS",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "docs/ROADMAP.md",
    "docs/architecture/overview.md",
    "docs/development/guide.md",
    "docs/operations/operations.md",
    "docs/operations/runbook.md",
    "tests/capabilities.yaml",
]


def test_required_repository_files_exist() -> None:
    missing = [rel for rel in REQUIRED_FILES if not (ROOT_DIR / rel).is_file()]
    assert not missing, f"Missing required repository files: {missing}"


def test_only_entrypoint_is_shell_script_and_valid_posix_sh() -> None:
    shell_files = [
        p.relative_to(ROOT_DIR).as_posix()
        for p in ROOT_DIR.rglob("*.sh")
        if not any(part in {".git", ".venv"} for part in p.parts)
    ]
    assert shell_files == ["entrypoint.sh"], f"Unexpected shell scripts remain: {shell_files}"
    res = subprocess.run(["sh", "-n", str(ROOT_DIR / "entrypoint.sh")], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"entrypoint.sh syntax check failed: {res.stderr}"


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


def test_config_files_are_well_formed() -> None:
    # shiro.ini structure
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ROOT_DIR / "config" / "shiro.ini", encoding="utf-8")
    for section in ("main", "users", "roles", "urls"):
        assert parser.has_section(section), f"config/shiro.ini missing [{section}]"

    # config.ttl key declarations
    ttl = (ROOT_DIR / "config" / "config.ttl").read_text(encoding="utf-8")
    assert "text:TextDataset" in ttl
    assert 'fuseki:name "get"' in ttl
    assert 'fuseki:name "data"' in ttl

    # YAML configs parse cleanly
    for rel in (
        ".pre-commit-config.yaml",
        ".github/dependabot.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/jena-update-check.yml",
        ".github/workflows/release.yml",
        "tests/capabilities.yaml",
    ):
        loaded = yaml.safe_load((ROOT_DIR / rel).read_text(encoding="utf-8"))
        assert isinstance(loaded, dict), f"{rel} did not parse as a YAML mapping"


def test_fuseki_versions_env_matches_dockerfile_defaults() -> None:
    """Pinned FUSEKI_VERSION and SHA-512 checksums must stay identical in fuseki-versions.env and Dockerfile."""
    from perfectly_good_fuseki.jena import read_pinned_fuseki

    pinned = read_pinned_fuseki(ROOT_DIR)
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert f"ARG FUSEKI_VERSION={pinned.version}" in dockerfile
    assert f"ARG FUSEKI_SHA512={pinned.fuseki_sha512}" in dockerfile
    assert f"ARG JENA_CLI_SHA512={pinned.jena_cli_sha512}" in dockerfile


def test_dockerfile_uses_fully_qualified_base_images() -> None:
    """Every FROM line in Dockerfile must specify a registry domain (Podman short-name safety)."""
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    from_lines = [line.strip() for line in dockerfile.splitlines() if line.strip().upper().startswith("FROM ")]
    assert from_lines, "Dockerfile must declare at least one FROM stage"
    for line in from_lines:
        image_ref = line.split()[1]
        registry = image_ref.split("/", 1)[0]
        assert "/" in image_ref and ("." in registry or ":" in registry), (
            f"Unqualified base image reference in Dockerfile (breaks Podman without registries.conf): {line!r}"
        )


def test_ci_tools_env_pins_amd64_and_arm64_checksums() -> None:
    """ci-tools.env must pin valid 64-hex SHA-256 digests for Hadolint and both Trivy Linux arches."""
    import re

    from perfectly_good_fuseki.common import load_dotenv_file

    tools = load_dotenv_file(ROOT_DIR / "ci-tools.env")
    for key in ("HADOLINT_LINUX_X86_64_SHA256", "TRIVY_LINUX_64BIT_SHA256", "TRIVY_LINUX_ARM64_SHA256"):
        digest = tools.get(key, "")
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"invalid or missing SHA-256 for {key} in ci-tools.env"
