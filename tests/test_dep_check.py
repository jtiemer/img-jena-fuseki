"""Offline unit tests for local-first dependency and Moto image version/deprecation preflight checks."""

from pathlib import Path

from dep_check import (
    check_moto_version_warning,
    check_python_test_dependencies,
    resolve_moto_image_ref,
    resolve_previous_release_image,
)


def test_python_dep_check_clean_against_repo_environment() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assert check_python_test_dependencies(repo_root) == []


def test_python_dep_check_warns_on_missing_outdated_and_lock_drifted(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[project.optional-dependencies]
s3 = ["boto3>=1.35"]

[dependency-groups]
dev = ["pytest>=8.0", "pyyaml>=6.0", "boto3>=1.35"]
""",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        """
[[package]]
name = "pytest"
version = "9.2.0"

[[package]]
name = "pyyaml"
version = "6.0.5"

[[package]]
name = "boto3"
version = "1.45.6"

[[package]]
name = "botocore"
version = "1.45.6"
""",
        encoding="utf-8",
    )

    warnings = check_python_test_dependencies(
        tmp_path,
        installed_versions={
            "pytest": "8.4.0",  # satisfies >=8.0, but older than uv.lock 9.2.0
            "pyyaml": None,  # missing
            "boto3": "1.34.0",  # below >=1.35
            "botocore": "1.35.0",  # below >=1.36
        },
    )
    assert len(warnings) == 4
    assert any("pytest" in w and "older than uv.lock (9.2.0)" in w for w in warnings)
    assert any("pyyaml" in w and "not installed" in w for w in warnings)
    assert any("boto3" in w and "does not satisfy boto3>=1.35" in w for w in warnings)
    assert any("botocore" in w and "does not satisfy botocore>=1.36" in w for w in warnings)


def test_moto_image_resolution_and_version_warnings(tmp_path: Path) -> None:
    (tmp_path / "ci-tools.env").write_text("MOTO_VERSION=5.2.7\n", encoding="utf-8")

    ref, pinned = resolve_moto_image_ref(tmp_path, env={})
    assert ref == "docker.io/motoserver/moto:5.2.7"
    assert pinned == "5.2.7"

    override_ref, override_pinned = resolve_moto_image_ref(
        tmp_path, env={"PGFUSEKI_MOTO_IMAGE": "localhost/moto:custom"}
    )
    assert override_ref == "localhost/moto:custom"
    assert override_pinned == "5.2.7"

    # Matching release (including .dev suffix from Moto's container image) produces no warning.
    assert check_moto_version_warning("5.2.7", pinned_version="5.2.7") is None
    assert check_moto_version_warning("5.2.7.dev", pinned_version="5.2.7") is None
    assert check_moto_version_warning("5.3.0", pinned_version="5.2.7") is None

    # Older than pinned warns; below minimum 5.0.0 warns with minimum message.
    older_warn = check_moto_version_warning("5.1.0", pinned_version="5.2.7")
    assert older_warn is not None and "older than pinned 5.2.7" in older_warn

    too_old_warn = check_moto_version_warning("4.2.14", pinned_version="5.2.7")
    assert too_old_warn is not None and "below minimum supported 5.0.0" in too_old_warn

    missing_warn = check_moto_version_warning(None, pinned_version="5.2.7")
    assert missing_warn is not None and "Could not determine Moto version" in missing_warn


def test_resolve_previous_release_image(tmp_path: Path) -> None:
    # Explicit env override wins.
    ref, ver = resolve_previous_release_image(
        tmp_path,
        env={"PGFUSEKI_UPGRADE_FROM_IMAGE": "localhost/pgfuseki:0.2.0"},
    )
    assert ref == "localhost/pgfuseki:0.2.0" and ver is None

    # Exact release build (v0.3.0) picks strictly lower stable tag (0.2.0), ignoring prereleases.
    ref_rel, ver_rel = resolve_previous_release_image(
        tmp_path,
        env={},
        existing_tags=["v0.1.10", "v0.2.0", "v0.3.0-rc.1", "v0.3.0"],
        current_version="0.3.0",
        is_exact_release=True,
    )
    assert ref_rel == "ghcr.io/jtiemer/pgfuseki:0.2.0" and ver_rel == "0.2.0"

    # Unreleased dev commits after v0.3.0 pick latest published release (0.3.0).
    ref_dev, ver_dev = resolve_previous_release_image(
        tmp_path,
        env={},
        existing_tags=["v0.1.10", "v0.2.0", "v0.3.0"],
        current_version="0.3.0",
        is_exact_release=False,
    )
    assert ref_dev == "ghcr.io/jtiemer/pgfuseki:0.3.0" and ver_dev == "0.3.0"

    # No eligible prior tags -> (None, None).
    assert resolve_previous_release_image(
        tmp_path,
        env={},
        existing_tags=["v0.1.0-alpha.1"],
        current_version="0.1.0",
        is_exact_release=True,
    ) == (None, None)
