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
    "lib/auth.sh",
    "lib/dataset.sh",
    "lib/tls.sh",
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
    "SECURITY.md",
    "LICENSE",
    "docs/FEATURES.md",
    "docs/architecture/overview.md",
    "docs/architecture/001-backup-and-dr.md",
    "docs/architecture/002-tls-and-identity.md",
    "docs/development/guide.md",
    "docs/operations/operations.md",
    "docs/operations/tls-and-proxy.md",
    "docs/operations/enterprise-identity.md",
    "docs/operations/runbook.md",
    "tests/capabilities.yaml",
]


def test_required_repository_files_exist() -> None:
    missing = [rel for rel in REQUIRED_FILES if not (ROOT_DIR / rel).is_file()]
    assert not missing, f"Missing required repository files: {missing}"


def test_only_entrypoint_is_shell_script_and_valid_posix_sh() -> None:
    shell_files = sorted(
        p.relative_to(ROOT_DIR).as_posix()
        for p in ROOT_DIR.rglob("*.sh")
        if not any(part in {".git", ".venv"} for part in p.parts)
    )
    assert shell_files == ["entrypoint.sh", "lib/auth.sh", "lib/dataset.sh", "lib/tls.sh"], (
        f"Unexpected shell scripts remain: {shell_files}"
    )
    for rel in shell_files:
        res = subprocess.run(["sh", "-n", str(ROOT_DIR / rel)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"{rel} POSIX sh syntax check failed: {res.stderr}"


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
    assert "text:uidField" in ttl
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


def test_dockerfile_uses_fully_qualified_digest_pinned_base_images() -> None:
    """Every FROM line in Dockerfile must be fully qualified and pinned to a 64-hex @sha256 digest."""
    import re

    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    from_lines = [line.strip() for line in dockerfile.splitlines() if line.strip().upper().startswith("FROM ")]
    assert from_lines, "Dockerfile must declare at least one FROM stage"
    for line in from_lines:
        image_ref = line.split()[1]
        registry = image_ref.split("/", 1)[0]
        assert "/" in image_ref and ("." in registry or ":" in registry), (
            f"Unqualified base image reference in Dockerfile (breaks Podman without registries.conf): {line!r}"
        )
        assert re.search(r"@sha256:[0-9a-f]{64}$", image_ref), (
            f"Base image in Dockerfile must pin a multi-arch @sha256 digest: {line!r}"
        )


def test_dockerfile_declares_oci_labels_healthcheck_and_container_jvm_defaults() -> None:
    """Dockerfile and entrypoint.sh must declare OCI labels, /$/ping HEALTHCHECK, and cgroup-aware JVM_ARGS."""
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = "\n".join(
        (ROOT_DIR / rel).read_text(encoding="utf-8")
        for rel in ("entrypoint.sh", "lib/dataset.sh", "lib/auth.sh", "lib/tls.sh")
    )

    for label in (
        'org.opencontainers.image.title="perfectly-good-fuseki"',
        'org.opencontainers.image.source="${IMAGE_SOURCE}"',
        'org.opencontainers.image.licenses="Apache-2.0"',
        'org.opencontainers.image.version="${IMAGE_VERSION}"',
        'org.opencontainers.image.revision="${IMAGE_REVISION}"',
        'io.github.jtiemer.fuseki.version="${FUSEKI_VERSION}"',
    ):
        assert label in dockerfile, f"Missing expected OCI label in Dockerfile: {label}"

    assert "HEALTHCHECK " in dockerfile and "/$/ping" in dockerfile
    assert "DATASET_NAME=default" in dockerfile
    assert "FUSEKI_BACKUPS=/fuseki/data/backups" in dockerfile
    assert "Invalid DATASET_NAME" in entrypoint
    assert "SHIPPED_BACKUP_USER_HASH" in entrypoint
    assert 'ln -sfn "$FUSEKI_BACKUPS" "$FUSEKI_BASE/backups"' in entrypoint
    shiro = (ROOT_DIR / "config" / "shiro.ini").read_text(encoding="utf-8")
    assert "backup_user =" in shiro and "backup = gsp:read" in shiro
    assert "--compress=zip-6" in dockerfile and "--compress=2" not in dockerfile
    assert "--multi-release 21" not in dockerfile
    assert "java.desktop" not in dockerfile
    for text in (dockerfile, entrypoint):
        assert "-XX:InitialRAMPercentage=25.0" in text
        assert "-XX:MaxRAMPercentage=75.0" in text
        assert "-Xms512m" not in text and "-Xmx1g" not in text


def test_ci_tools_env_pins_amd64_and_arm64_checksums() -> None:
    """ci-tools.env must pin valid 64-hex SHA-256 digests for Hadolint and both Trivy Linux arches."""
    import re

    from perfectly_good_fuseki.common import load_dotenv_file

    tools = load_dotenv_file(ROOT_DIR / "ci-tools.env")
    for key in ("HADOLINT_LINUX_X86_64_SHA256", "TRIVY_LINUX_64BIT_SHA256", "TRIVY_LINUX_ARM64_SHA256"):
        digest = tools.get(key, "")
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"invalid or missing SHA-256 for {key} in ci-tools.env"


def test_release_workflow_enforces_immutable_multiarch_ghcr_publish_and_least_privilege() -> None:
    """release.yml must gate GHCR push + SLSA attestation behind both native arch checks with least privilege."""
    raw = (ROOT_DIR / ".github/workflows/release.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw)
    jobs = workflow["jobs"]

    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in jobs["container-matrix"]

    publish = jobs["publish-release"]
    assert set(publish["needs"]) == {"prepare-release", "container-matrix"}
    assert publish["concurrency"] == {"group": "release-publish", "cancel-in-progress": False}
    assert publish["permissions"] == {
        "contents": "write",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert "compute_release_floating_tags" in raw
    assert "refusing to overwrite" in raw
    assert "docker buildx imagetools create" in raw
    assert "docker buildx imagetools inspect --format '{{.Manifest.Digest}}'" in raw
    assert "index .RepoDigests 0" not in raw
    assert "actions/attest-build-provenance@" in raw
    assert "actions/attest-sbom@" in raw
    assert "--format cyclonedx" in raw
    assert "release-sbom-amd64" in raw and "release-sbom-arm64" in raw
    assert "docker/login-action@" in raw
    assert '--title "pgfuseki ${TAG}"' in raw


def test_pyproject_declares_complete_azure_and_yaml_extras() -> None:
    pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert any(dep.startswith("azure-storage-blob") for dep in extras["azure"])
    assert any(dep.startswith("azure-identity") for dep in extras["azure"])
    assert any(dep.startswith("pyyaml") for dep in extras["yaml"])
    dev_deps = pyproject["dependency-groups"]["dev"]
    assert any(dep.startswith("azure-identity") for dep in dev_deps)


def test_compute_release_floating_tags_is_monotonic() -> None:
    import pytest

    from perfectly_good_fuseki.version import compute_release_floating_tags

    # Normal newest 0.x release -> minor + latest (no major tag for 0.x).
    assert compute_release_floating_tags("0.3.0", ["v0.1.0", "v0.2.0", "v0.2.1"]) == ["0.3", "latest"]
    # Normal newest >=1.0 release -> minor + major + latest.
    assert compute_release_floating_tags("1.2.0", ["v0.3.0", "v1.1.0"]) == ["1.2", "1", "latest"]
    # Prerelease never moves floating tags.
    assert compute_release_floating_tags("0.4.0-rc.1", ["v0.3.0"]) == []
    # Backport on older minor line (0.2.2 while 0.3.0 exists) moves :0.2 ONLY, never regresses :latest.
    assert compute_release_floating_tags("0.2.2", ["v0.2.0", "v0.2.1", "v0.3.0"]) == ["0.2"]
    # Rerun of an already-superseded patch (0.2.0 while 0.2.1 exists) moves no floating tags.
    assert compute_release_floating_tags("0.2.0", ["v0.2.0", "v0.2.1", "v0.3.0"]) == []
    # Backport on older major line (1.4.2 while 2.0.0 exists) moves :1.4 and :1, never :latest.
    assert compute_release_floating_tags("1.4.2", ["v1.4.1", "v2.0.0"]) == ["1.4", "1"]
    # Prerelease tags in history do not block stable promotion.
    assert compute_release_floating_tags("0.3.0", ["v0.4.0-rc.1", "v0.2.0"]) == ["0.3", "latest"]

    with pytest.raises(ValueError, match="invalid SemVer"):
        compute_release_floating_tags("not-a-version", [])
