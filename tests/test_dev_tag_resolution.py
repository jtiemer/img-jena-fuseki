"""Regression tests for `manage-container.sh create dev` tag resolution."""

import os
import stat
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def _install_fake_engine(bin_dir: Path, state_file: Path, log_file: Path) -> Path:
    """Create a stateful mock container engine binary (`docker`) in `bin_dir`."""
    script = bin_dir / "docker"
    script.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
STATE="{state_file}"
LOG="{log_file}"
printf '%s\\n' "$*" >> "$LOG"

cmd="${{1:-}}"
shift || true
case "$cmd" in
  ps|volume)
    if [[ "${{1:-}}" == "create" ]]; then
      exit 0
    fi
    exit 0
    ;;
  inspect)
    exit 1
    ;;
  image)
    if [[ "${{1:-}}" == "inspect" ]]; then
      target="${{2:-}}"
      if [[ -f "$STATE" ]] && grep -Fqx "$target" "$STATE"; then
        exit 0
      fi
      exit 1
    fi
    exit 0
    ;;
  build)
    tag=""
    while (($#)); do
      if [[ "$1" == "-t" ]]; then
        tag="$2"
        shift 2
      else
        shift
      fi
    done
    [[ -n "$tag" ]] && printf '%s\\n' "$tag" >> "$STATE"
    exit 0
    ;;
  tag)
    [[ -n "${{2:-}}" ]] && printf '%s\\n' "$2" >> "$STATE"
    exit 0
    ;;
  images)
    if [[ -f "$STATE" ]]; then
      while IFS= read -r ref; do
        [[ -z "$ref" ]] && continue
        name="${{ref%%:*}}"
        t="${{ref#*:}}"
        if [[ "$name" == "${{IMAGE_NAME:-pgfuseki}}" ]]; then
          printf '2026-12-21 00:00:00 +0000 UTC|%s\\n' "$t"
        fi
      done < "$STATE"
    fi
    exit 0
    ;;
  run)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def test_create_dev_resolves_tag_on_clean_machine(tmp_path: Path) -> None:
    """`manage-container.sh create dev` builds and resolves `<version>-<sha>` with no prior images."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_file = tmp_path / "images.state"
    log_file = tmp_path / "engine.log"
    _install_fake_engine(bin_dir, state_file, log_file)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["ENGINE"] = "docker"
    env["IMAGE_NAME"] = "pgfuseki"
    env["CONTAINER_NAME"] = "fuseki"
    env["FUSEKI_CONFIG_VOLUME"] = str(ROOT_DIR / "config")
    env["FUSEKI_VERSION"] = "6.4.0"
    env["JENA_CLI_TOOLS_VERSION"] = "6.4.0"
    env.pop("IMAGE_TAG", None)

    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts" / "manage-container.sh"), "create", "dev"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    built_images = state_file.read_text(encoding="utf-8").splitlines()
    assert any(ref.startswith("pgfuseki:") and not ref.endswith((":latest", "-test")) for ref in built_images)
    assert "created and started from pgfuseki:" in result.stdout
    assert "-test" not in result.stdout
