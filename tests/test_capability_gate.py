"""Offline tests verifying capability registry integrity and strict capability gate enforcement (#184)."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import yaml

from conftest import evaluate_capability_gate

ROOT_DIR = Path(__file__).resolve().parent.parent


def _declared_capabilities() -> dict[str, str]:
    data = yaml.safe_load((ROOT_DIR / "tests" / "capabilities.yaml").read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in (data.get("capabilities") or {}).items()}


def _referenced_integration_capabilities() -> set[str]:
    found: set[str] = set()
    for path in sorted((ROOT_DIR / "tests" / "integration").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "capability":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        found.add(arg.value)
    return found


def test_all_declared_capabilities_have_integration_tests_and_no_unknown_ids() -> None:
    registry = _declared_capabilities()
    referenced = _referenced_integration_capabilities()

    assert registry, "tests/capabilities.yaml must declare at least one capability"
    missing = sorted(set(registry) - referenced)
    unknown = sorted(referenced - set(registry))
    assert not missing, f"declared capabilities with no integration test: {missing}"
    assert not unknown, f"integration tests referencing undeclared capabilities: {unknown}"


def test_capability_gate_allows_focused_runs_when_non_strict() -> None:
    registry = {"cap_a": "A", "cap_b": "B"}
    errors = evaluate_capability_gate(
        registry,
        seen_caps={"cap_a"},
        passed_caps={"cap_a"},
        failed_caps=set(),
        skipped_caps=set(),
        require_all=False,
    )
    assert errors == []


def test_capability_gate_rejects_unknown_id_even_when_non_strict() -> None:
    registry = {"cap_a": "A"}
    errors = evaluate_capability_gate(
        registry,
        seen_caps={"cap_a", "typo_cap"},
        passed_caps={"cap_a"},
        failed_caps=set(),
        skipped_caps=set(),
        require_all=False,
    )
    assert len(errors) == 1
    assert "typo_cap" in errors[0]


def test_strict_capability_gate_fails_on_missing_skipped_or_failed_capability() -> None:
    registry = {"cap_ok": "ok", "cap_skip": "skip", "cap_miss": "miss", "cap_fail": "fail"}
    errors = evaluate_capability_gate(
        registry,
        seen_caps={"cap_ok", "cap_skip", "cap_fail"},
        passed_caps={"cap_ok", "cap_fail"},
        failed_caps={"cap_fail"},
        skipped_caps={"cap_skip"},
        require_all=True,
    )
    assert len(errors) == 1
    msg = errors[0]
    assert "cap_fail (FAIL)" in msg
    assert "cap_skip (SKIP)" in msg
    assert "cap_miss (MISSING)" in msg
    assert "cap_ok" not in msg


def test_strict_capability_gate_passes_only_when_every_capability_passes() -> None:
    registry = {"cap_a": "A", "cap_b": "B"}
    errors = evaluate_capability_gate(
        registry,
        seen_caps={"cap_a", "cap_b"},
        passed_caps={"cap_a", "cap_b"},
        failed_caps=set(),
        skipped_caps=set(),
        require_all=True,
    )
    assert errors == []


def test_pytest_cli_strict_capability_gate_fails_partial_run() -> None:
    """Running pytest with --require-all-capabilities on a subset must fail with non-zero exit code."""
    env = {k: v for k, v in os.environ.items() if k != "PGFUSEKI_REQUIRE_ALL_CAPABILITIES"}
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--require-all-capabilities",
            "tests/test_smoke.py",
            "-k",
            "test_readme_and_docs_exist",
            "-q",
        ],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, f"expected strict capability gate to fail partial run:\n{res.stdout}\n{res.stderr}"
    assert "Capability Coverage Gate FAILED" in res.stdout
    assert "MISSING" in res.stdout


def test_ci_and_release_workflows_wire_java_pr_gate_and_strict_capabilities() -> None:
    ci_raw = (ROOT_DIR / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    rel_raw = (ROOT_DIR / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "shiro-auth-java:" in ci_raw
    assert "tests/shiro_auth/run_java_tests.py" in ci_raw
    assert 'PGFUSEKI_REQUIRE_ALL_CAPABILITIES: "true"' in ci_raw
    assert 'PGFUSEKI_REQUIRE_ALL_CAPABILITIES: "true"' in rel_raw
