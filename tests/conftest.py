"""Shared pytest fixtures and capability coverage reporting."""

import os
import uuid
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from dep_check import (
    check_azurite_version_warning,
    check_caddy_version_warning,
    check_moto_version_warning,
    check_python_test_dependencies,
    resolve_azurite_image_ref,
    resolve_caddy_image_ref,
    resolve_moto_image_ref,
)
from ephemeral import ephemeral_label_args, sweep_stale_ephemeral_resources, teardown_ephemeral
from perfectly_good_fuseki.common import DEFAULT_HOST, DEFAULT_IMAGE_NAME, find_repo_root, run_cmd
from perfectly_good_fuseki.container import detect_runtime, find_free_port, image_exists
from perfectly_good_fuseki.http_client import wait_for_healthy
from perfectly_good_fuseki.image import build_image
from perfectly_good_fuseki.version import read_project_version

ROOT_DIR = find_repo_root()


@dataclass(frozen=True)
class FusekiInstance:
    """Handle for a live ephemeral integration test container."""

    runtime: str
    container: str
    volume: str
    host: str
    port: int
    image: str


_PASSED_CAPS: set[str] = set()
_FAILED_CAPS: set[str] = set()
_DEP_WARNINGS: list[str] = []


def pytest_configure(config: pytest.Config) -> None:
    _ = config
    _DEP_WARNINGS.clear()
    _DEP_WARNINGS.extend(check_python_test_dependencies(ROOT_DIR))
    for msg in _DEP_WARNINGS:
        warnings.warn(msg, pytest.PytestWarning, stacklevel=1)


def pytest_report_header(config: pytest.Config) -> list[str]:
    _ = config
    if not _DEP_WARNINGS:
        return []
    return [f"dep-check warning: {msg}" for msg in _DEP_WARNINGS]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Iterator[None]:
    outcome = yield
    report = outcome.get_result()
    if report.when != "call":
        return
    for mark in item.iter_markers(name="capability"):
        for cap in mark.args:
            if report.passed:
                _PASSED_CAPS.add(str(cap))
            elif report.failed:
                _FAILED_CAPS.add(str(cap))


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    if not (_PASSED_CAPS or _FAILED_CAPS):
        return
    caps_path = ROOT_DIR / "tests" / "capabilities.yaml"
    if not caps_path.is_file():
        return
    registry: dict[str, str] = yaml.safe_load(caps_path.read_text(encoding="utf-8")).get("capabilities", {})
    if not registry:
        return

    passed_count = sum(1 for cap in registry if cap in _PASSED_CAPS and cap not in _FAILED_CAPS)
    total = len(registry)
    pct = (passed_count / total) * 100.0

    terminalreporter.write_sep("=", f"Image Capability Coverage: {passed_count}/{total} ({pct:.0f}%)")
    rows: list[str] = [
        f"## Image Capability Coverage: {passed_count}/{total} ({pct:.0f}%)",
        "",
        "| Capability | Status | Description |",
        "|---|---|---|",
    ]
    for cap, desc in registry.items():
        if cap in _FAILED_CAPS:
            status = "FAIL"
        elif cap in _PASSED_CAPS:
            status = "PASS"
        else:
            status = "SKIP"
        terminalreporter.write_line(f"  [{status:4s}] {cap}: {desc}")
        rows.append(f"| `{cap}` | {status} | {desc} |")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(rows) + "\n")


@pytest.fixture(scope="session")
def runtime() -> Iterator[str]:
    rt = detect_runtime()
    sweep_stale_ephemeral_resources(rt)
    try:
        yield rt
    finally:
        sweep_stale_ephemeral_resources(rt, include_pid=os.getpid())


@pytest.fixture(scope="session")
def test_image(runtime: str) -> str:
    """Resolve `PGFUSEKI_TEST_IMAGE`, or build `<image>:<version>-test` if absent."""
    explicit = os.environ.get("PGFUSEKI_TEST_IMAGE")
    if explicit:
        if not image_exists(explicit, runtime=runtime):
            pytest.fail(f"PGFUSEKI_TEST_IMAGE={explicit!r} not found in {runtime}")
        return explicit

    image_name = os.environ.get("IMAGE_NAME", DEFAULT_IMAGE_NAME)
    tag = os.environ.get("IMAGE_TAG") or f"{read_project_version(ROOT_DIR)}-test"
    ref = f"{image_name}:{tag}"
    if not image_exists(ref, runtime=runtime):
        build_image(repo_root=ROOT_DIR, image_name=image_name, tag=tag, for_tests=True, runtime=runtime)
    return ref


@pytest.fixture(scope="session")
def moto_image(runtime: str) -> str:
    """Resolve pinned Moto S3 image: check local store first, pull only if absent, warn if outdated."""
    ref, pinned_version = resolve_moto_image_ref(ROOT_DIR)
    if not image_exists(ref, runtime=runtime):
        run_cmd([runtime, "pull", ref], capture=True)

    probe = run_cmd(
        [runtime, "run", "--rm", "--entrypoint", "python", ref, "-c", "import moto; print(moto.__version__)"],
        check=False,
        capture=True,
    )
    detected = probe.stdout.strip() if probe.returncode == 0 else None
    warn_msg = check_moto_version_warning(detected, pinned_version=pinned_version)
    if warn_msg:
        warnings.warn(warn_msg, pytest.PytestWarning, stacklevel=1)
    return ref


@pytest.fixture(scope="session")
def azurite_image(runtime: str) -> str:
    """Resolve pinned Azurite image: check local store first, pull only if absent, warn if outdated."""
    ref, pinned_version = resolve_azurite_image_ref(ROOT_DIR)
    if not image_exists(ref, runtime=runtime):
        run_cmd([runtime, "pull", ref], capture=True)

    probe = run_cmd([runtime, "run", "--rm", ref, "azurite", "--version"], check=False, capture=True)
    detected = probe.stdout.strip().splitlines()[-1].strip() if probe.returncode == 0 and probe.stdout.strip() else None
    warn_msg = check_azurite_version_warning(detected, pinned_version=pinned_version)
    if warn_msg:
        warnings.warn(warn_msg, pytest.PytestWarning, stacklevel=1)
    return ref


@pytest.fixture(scope="session")
def caddy_image(runtime: str) -> str:
    """Resolve pinned Caddy reverse-proxy image: check local store first, pull only if absent, warn if outdated."""
    ref, pinned_version = resolve_caddy_image_ref(ROOT_DIR)
    if not image_exists(ref, runtime=runtime):
        run_cmd([runtime, "pull", ref], capture=True)

    probe = run_cmd([runtime, "run", "--rm", ref, "caddy", "version"], check=False, capture=True)
    detected = probe.stdout.strip().splitlines()[0].strip() if probe.returncode == 0 and probe.stdout.strip() else None
    warn_msg = check_caddy_version_warning(detected, pinned_version=pinned_version)
    if warn_msg:
        warnings.warn(warn_msg, pytest.PytestWarning, stacklevel=1)
    return ref


@pytest.fixture(scope="module")
def fuseki_instance(runtime: str, test_image: str) -> Iterator[FusekiInstance]:
    """Spin up an isolated read-only Fuseki container + named volume and tear both down cleanly."""
    suffix = uuid.uuid4().hex[:10]
    container = f"pgfuseki-it-{suffix}"
    volume = f"pgfuseki-it-data-{suffix}"
    port = find_free_port(DEFAULT_HOST, 3030)

    labels = ephemeral_label_args()
    run_cmd([runtime, "volume", "create", *labels, volume], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                container,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-p",
                f"{port}:3030",
                "-e",
                "REQUIRE_LUCENE=true",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-v",
                f"{volume}:/fuseki/data",
                "-v",
                f"{ROOT_DIR / 'config'}:/fuseki/config:ro",
                test_image,
            ],
            capture=True,
        )
        stamp = wait_for_healthy(DEFAULT_HOST, port, timeout=45.0)
        if stamp is None:
            logs = run_cmd([runtime, "logs", container], capture=True, check=False)
            pytest.fail(f"Fuseki container '{container}' failed health check:\n{logs.stdout}\n{logs.stderr}")
        yield FusekiInstance(
            runtime=runtime,
            container=container,
            volume=volume,
            host=DEFAULT_HOST,
            port=port,
            image=test_image,
        )
    finally:
        teardown_ephemeral(runtime, container=container, volume=volume)
