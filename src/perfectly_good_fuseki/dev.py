"""Development container lifecycle (`pgfuseki dev`) and lock-safe TDB2 CLI wrappers (`pgfuseki data`)."""

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from perfectly_good_fuseki.common import (
    DEFAULT_CONTAINER_NAME,
    DEFAULT_HEALTH_ENDPOINT,
    DEFAULT_HOST,
    DEFAULT_IMAGE_NAME,
    DEFAULT_PORT,
    die,
    find_repo_root,
    format_cmd,
    merge_env_with_dotenv,
    parse_env_port,
    run_cmd,
)
from perfectly_good_fuseki.container import (
    container_exists,
    container_info,
    container_running,
    detect_runtime,
    find_free_port,
    host_ports_from_info,
    image_exists,
    probe_tcp_port,
    volume_exists,
    wait_for_port_free,
)
from perfectly_good_fuseki.http_client import ping_fuseki, wait_for_healthy
from perfectly_good_fuseki.image import build_image
from perfectly_good_fuseki.style import bold, cyan, status_badge


@dataclass(frozen=True)
class DevConfig:
    """Resolved settings for the local development container."""

    repo_root: Path
    container_base: str
    image_name: str
    host: str
    port: int
    config_volume: str
    health_endpoint: str
    require_lucene: str
    allow_default_credentials: str
    jvm_args: str | None
    logging: str | None
    env_image_tag: str | None

    @property
    def container_name(self) -> str:
        return f"{self.container_base}-dev"

    @property
    def data_volume(self) -> str:
        return f"{self.container_base}-dev-data"


def load_dev_config(
    *,
    repo_root: Path | None = None,
    port: int | None = None,
    image_name: str | None = None,
    config_volume: str | None = None,
) -> DevConfig:
    """Resolve `DevConfig` from `.env.run` overlaid by caller env and CLI flags."""
    root = repo_root if repo_root is not None else find_repo_root()
    env = merge_env_with_dotenv(root / ".env.run", os.environ)

    base = env.get("CONTAINER_NAME") or DEFAULT_CONTAINER_NAME
    eff_image = image_name or env.get("IMAGE_NAME") or DEFAULT_IMAGE_NAME
    eff_port = port if port is not None else parse_env_port("FUSEKI_PORT", DEFAULT_PORT, env)
    eff_config = config_volume or env.get("FUSEKI_CONFIG_VOLUME") or str(root / "config")
    # Default ALLOW_DEFAULT_CREDENTIALS=true for dev when mounting repo's own config/ directory.
    allow_default = env.get("ALLOW_DEFAULT_CREDENTIALS")
    if allow_default is None:
        allow_default = "true" if Path(eff_config).resolve() == (root / "config").resolve() else "false"

    return DevConfig(
        repo_root=root,
        container_base=base,
        image_name=eff_image,
        host=env.get("FUSEKI_HOST") or DEFAULT_HOST,
        port=eff_port,
        config_volume=eff_config,
        health_endpoint=env.get("FUSEKI_ENDPOINT_HEALTH") or DEFAULT_HEALTH_ENDPOINT,
        require_lucene=env.get("REQUIRE_LUCENE") or "true",
        allow_default_credentials=allow_default,
        jvm_args=env.get("JVM_ARGS") or None,
        logging=env.get("LOGGING") or None,
        env_image_tag=env.get("IMAGE_TAG") or None,
    )


def latest_dev_tag(image_name: str, *, runtime: str | None = None) -> str | None:
    """Return the newest local non-test build tag for `image_name`, or `None`."""
    rt = detect_runtime(runtime)
    res = run_cmd(
        [rt, "images", "--format", "{{.CreatedAt}}|{{.Tag}}", "--filter", f"reference={image_name}:*"],
        capture=True,
        check=False,
    )
    candidates: list[tuple[str, str]] = []
    for raw in (res.stdout or "").splitlines():
        if "|" not in raw:
            continue
        created, tag = raw.split("|", 1)
        tag = tag.strip()
        if not tag or tag in {"<none>", "latest"} or tag.endswith("-test"):
            continue
        candidates.append((created.strip(), tag))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_dev_image(
    cfg: DevConfig,
    *,
    tag: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> str:
    """Resolve `image:tag` for the dev container, building locally if missing."""
    rt = detect_runtime(runtime)
    explicit_tag = tag or cfg.env_image_tag
    if explicit_tag:
        ref = f"{cfg.image_name}:{explicit_tag}"
        if not image_exists(ref, runtime=rt):
            print(f"[dev] Image '{ref}' not found locally; building it...")
            build_image(
                repo_root=cfg.repo_root,
                image_name=cfg.image_name,
                tag=explicit_tag,
                runtime=rt,
                dry_run=dry_run,
            )
        return ref

    found = latest_dev_tag(cfg.image_name, runtime=rt)
    if found:
        return f"{cfg.image_name}:{found}"

    print(f"[dev] No local dev image found for '{cfg.image_name}'; building one...")
    return build_image(
        repo_root=cfg.repo_root,
        image_name=cfg.image_name,
        runtime=rt,
        dry_run=dry_run,
    )


def _probe_host(bind_host: str) -> str:
    """Return local loopback probe address when binding wildcard interfaces."""
    return DEFAULT_HOST if bind_host in {"", "0.0.0.0", "::"} else bind_host  # noqa: S104 - bind wildcard check


def build_dev_container_args(cfg: DevConfig, image_ref: str, *, port: int) -> list[str]:
    """Assemble `run` / `create` flags for the hardened read-only dev container."""
    args = [
        "--name",
        cfg.container_name,
        "--read-only",
        "--tmpfs",
        "/fuseki/run:mode=1777",
        "--tmpfs",
        "/tmp:mode=1777",  # noqa: S108 - container tmpfs mountpoint
        "-p",
        f"{cfg.host}:{port}:3030",
        "-e",
        f"REQUIRE_LUCENE={cfg.require_lucene}",
        "-e",
        f"ALLOW_DEFAULT_CREDENTIALS={cfg.allow_default_credentials}",
    ]
    if cfg.jvm_args:
        args.extend(["-e", f"JVM_ARGS={cfg.jvm_args}"])
    if cfg.logging:
        args.extend(["-e", f"LOGGING={cfg.logging}"])
    args.extend(
        [
            "-v",
            f"{cfg.data_volume}:/fuseki/data",
            "-v",
            f"{cfg.config_volume}:/fuseki/config:ro",
            image_ref,
        ]
    )
    return args


def _choose_dev_port(host: str, requested_port: int) -> int:
    probe_host = _probe_host(host)
    state = probe_tcp_port(probe_host, requested_port)
    if state == "time_wait" and wait_for_port_free(probe_host, requested_port, time_wait_timeout=15.0):
        return requested_port
    if state == "free":
        return requested_port
    free_port = find_free_port(probe_host, requested_port)
    if free_port != requested_port:
        print(f"[dev] Port {requested_port} is in use; using {free_port} instead.", file=sys.stderr)
    return free_port


def _wait_health_or_warn(cfg: DevConfig, port: int, *, wait: bool, timeout: float = 40.0) -> None:
    if not wait:
        return
    probe_host = _probe_host(cfg.host)
    stamp = wait_for_healthy(probe_host, port, path=cfg.health_endpoint, timeout=timeout)
    if stamp is not None:
        print(f"[dev] {status_badge('healthy')} http://{probe_host}:{port}{cfg.health_endpoint} ({stamp})")
    else:
        die(
            f"container '{cfg.container_name}' did not become healthy on "
            f"http://{probe_host}:{port}{cfg.health_endpoint} within {timeout:.0f}s"
        )


def dev_create(
    *,
    tag: str | None = None,
    port: int | None = None,
    config_volume: str | None = None,
    upgrade_if_exists: bool = False,
    wait: bool = True,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Create and start the persistent local dev container."""
    cfg = load_dev_config(port=port, config_volume=config_volume)
    rt = detect_runtime(runtime)

    if container_exists(cfg.container_name, runtime=rt):
        if upgrade_if_exists:
            return dev_upgrade(tag=tag, port=port, config_volume=config_volume, wait=wait, runtime=rt, dry_run=dry_run)
        print(
            f"[dev] Container '{cfg.container_name}' already exists. "
            "Run `uv run pgfuseki dev upgrade` or pass `--upgrade` to recreate it in place."
        )
        return 0

    image_ref = resolve_dev_image(cfg, tag=tag, runtime=rt, dry_run=dry_run)
    eff_port = cfg.port if dry_run else _choose_dev_port(cfg.host, cfg.port)
    vol_cmd = [rt, "volume", "create", cfg.data_volume]
    run_args = [rt, "run", "-d", *build_dev_container_args(cfg, image_ref, port=eff_port)]

    if dry_run:
        print(f"[dry-run] {format_cmd(vol_cmd)}")
        print(f"[dry-run] {format_cmd(run_args)}")
        return 0

    run_cmd(vol_cmd, capture=True)
    run_cmd(run_args)
    print(f"[dev] Container '{cfg.container_name}' created and started from {image_ref}.")
    print(f"[dev] Endpoint: http://{cfg.host}:{eff_port}{cfg.health_endpoint}")
    _wait_health_or_warn(cfg, eff_port, wait=wait)
    return 0


def dev_start(*, wait: bool = True, runtime: str | None = None, dry_run: bool = False) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    cmd = [rt, "start", cfg.container_name]
    if dry_run:
        print(f"[dry-run] {format_cmd(cmd)}")
        return 0
    if not container_exists(cfg.container_name, runtime=rt):
        die(f"container '{cfg.container_name}' does not exist; run `uv run pgfuseki dev create` first")
    run_cmd(cmd)
    print(f"[dev] Container '{cfg.container_name}' started.")
    info = container_info(cfg.container_name, runtime=rt)
    ports = host_ports_from_info(info) if info else []
    _wait_health_or_warn(cfg, ports[0] if ports else cfg.port, wait=wait)
    return 0


def dev_stop(*, runtime: str | None = None, dry_run: bool = False) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    cmd = [rt, "stop", cfg.container_name]
    if dry_run:
        print(f"[dry-run] {format_cmd(cmd)}")
        return 0
    if not container_exists(cfg.container_name, runtime=rt):
        print(f"[dev] Container '{cfg.container_name}' does not exist.")
        return 0
    run_cmd(cmd)
    print(f"[dev] Container '{cfg.container_name}' stopped.")
    return 0


def dev_restart(*, wait: bool = True, runtime: str | None = None, dry_run: bool = False) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    if dry_run:
        print(f"[dry-run] {format_cmd([rt, 'stop', cfg.container_name])}")
        print(f"[dry-run] {format_cmd([rt, 'start', cfg.container_name])}")
        return 0
    info = container_info(cfg.container_name, runtime=rt)
    if info is None:
        die(f"container '{cfg.container_name}' does not exist; run `uv run pgfuseki dev create` first")
    ports = host_ports_from_info(info)
    target_port = ports[0] if ports else cfg.port
    run_cmd([rt, "stop", cfg.container_name])
    wait_for_port_free(cfg.host, target_port, time_wait_timeout=15.0)
    run_cmd([rt, "start", cfg.container_name])
    print(f"[dev] Container '{cfg.container_name}' restarted.")
    _wait_health_or_warn(cfg, target_port, wait=wait)
    return 0


def dev_upgrade(
    *,
    tag: str | None = None,
    port: int | None = None,
    config_volume: str | None = None,
    wait: bool = True,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Recreate the dev container against a new image tag, preserving running/stopped state."""
    cfg = load_dev_config(port=port, config_volume=config_volume)
    rt = detect_runtime(runtime)
    info = container_info(cfg.container_name, runtime=rt)
    if info is None:
        print(f"[dev] Container '{cfg.container_name}' does not exist. Nothing to upgrade.")
        return 0

    was_running = bool((info.get("State") or {}).get("Running"))
    prior_ports = host_ports_from_info(info)
    desired_port = port if port is not None else (prior_ports[0] if prior_ports else cfg.port)
    image_ref = resolve_dev_image(cfg, tag=tag, runtime=rt, dry_run=dry_run)

    rm_cmd = [rt, "rm", "-f", cfg.container_name]
    if dry_run:
        subcmd = ["run", "-d"] if was_running else ["create"]
        recreate_cmd = [rt, *subcmd, *build_dev_container_args(cfg, image_ref, port=desired_port)]
        print(f"[dry-run] {format_cmd(rm_cmd)}")
        print(f"[dry-run] {format_cmd(recreate_cmd)}")
        return 0

    print(f"[dev] Upgrading '{cfg.container_name}' (running={was_running}) to {image_ref}...")
    run_cmd(rm_cmd)
    eff_port = _choose_dev_port(cfg.host, desired_port)
    if was_running:
        run_cmd([rt, "run", "-d", *build_dev_container_args(cfg, image_ref, port=eff_port)])
        print(f"[dev] Container '{cfg.container_name}' upgraded and started.")
        _wait_health_or_warn(cfg, eff_port, wait=wait)
    else:
        run_cmd([rt, "create", *build_dev_container_args(cfg, image_ref, port=eff_port)])
        print(f"[dev] Container '{cfg.container_name}' upgraded in stopped state.")
    return 0


def dev_delete(*, purge_volume: bool = False, runtime: str | None = None, dry_run: bool = False) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    rm_cmd = [rt, "rm", "-f", cfg.container_name]
    vol_cmd = [rt, "volume", "rm", "-f", cfg.data_volume]
    if dry_run:
        print(f"[dry-run] {format_cmd(rm_cmd)}")
        if purge_volume:
            print(f"[dry-run] {format_cmd(vol_cmd)}")
        return 0

    if container_exists(cfg.container_name, runtime=rt):
        run_cmd(rm_cmd)
        print(f"[dev] Container '{cfg.container_name}' deleted.")
    else:
        print(f"[dev] Container '{cfg.container_name}' does not exist; nothing to delete.")

    if purge_volume:
        if volume_exists(cfg.data_volume, runtime=rt):
            run_cmd(vol_cmd)
            print(f"[dev] Data volume '{cfg.data_volume}' deleted.")
        else:
            print(f"[dev] Data volume '{cfg.data_volume}' does not exist.")
    else:
        print(f"[dev] Data volume '{cfg.data_volume}' preserved (pass --purge-volume to remove).")
    return 0


def dev_status(*, as_json: bool = False, runtime: str | None = None) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    info = container_info(cfg.container_name, runtime=rt)
    has_volume = volume_exists(cfg.data_volume, runtime=rt)

    state = "missing"
    image_ref: str | None = None
    ports: list[int] = []
    ping_ts: str | None = None

    if info is not None:
        state_obj = info.get("State") or {}
        state = str(state_obj.get("Status") or ("running" if state_obj.get("Running") else "stopped"))
        image_ref = str(info.get("ImageName") or (info.get("Config") or {}).get("Image") or "")
        ports = host_ports_from_info(info)
        if state_obj.get("Running"):
            ping_ts = ping_fuseki(_probe_host(cfg.host), ports[0] if ports else cfg.port, path=cfg.health_endpoint)

    payload: dict[str, Any] = {
        "runtime": rt,
        "container": cfg.container_name,
        "state": state,
        "image": image_ref,
        "ports": ports,
        "healthy": ping_ts is not None,
        "ping_timestamp": ping_ts,
        "data_volume": cfg.data_volume,
        "data_volume_exists": has_volume,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"{bold(cfg.container_name)}  {status_badge(state)}  ({cyan(rt)})")
    if image_ref:
        print(f"  image:  {image_ref}")
    if ports:
        health_label = status_badge("healthy") if ping_ts else status_badge("unreachable")
        print(f"  port:   {cfg.host}:{ports[0]}  {health_label}")
    print(f"  volume: {cfg.data_volume} ({'present' if has_volume else 'missing'})")
    return 0


def dev_logs(*, tail: int = 50, follow: bool = False, runtime: str | None = None) -> int:
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    if not container_exists(cfg.container_name, runtime=rt):
        die(f"container '{cfg.container_name}' does not exist")
    cmd = [rt, "logs", "--tail", str(tail)]
    if follow:
        cmd.append("-f")
    cmd.append(cfg.container_name)
    run_cmd(cmd)
    return 0


def _run_offline_tdb2(
    tool: str,
    tool_args: list[str],
    *,
    extra_mounts: list[str] | None = None,
    tag: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Run an offline `tdb2.*` CLI tool safely by stopping a running dev container first."""
    cfg = load_dev_config()
    rt = detect_runtime(runtime)
    image_ref = resolve_dev_image(cfg, tag=tag, runtime=rt, dry_run=dry_run)
    was_running = False if dry_run else container_running(cfg.container_name, runtime=rt)

    cmd = [
        rt,
        "run",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp:mode=1777",  # noqa: S108 - container tmpfs mountpoint
        "--entrypoint",
        tool,
        "-v",
        f"{cfg.data_volume}:/fuseki/data",
        *(extra_mounts or []),
        image_ref,
        *tool_args,
    ]
    if dry_run:
        print(f"[dry-run] {format_cmd(cmd)}")
        return 0

    if not volume_exists(cfg.data_volume, runtime=rt):
        die(f"data volume '{cfg.data_volume}' does not exist; create the dev container first")

    if was_running:
        print(f"[data] Stopping '{cfg.container_name}' to release TDB2's exclusive JVM lock...")
        run_cmd([rt, "stop", cfg.container_name])

    try:
        run_cmd(cmd)
    finally:
        if was_running:
            print(f"[data] Restarting '{cfg.container_name}'...")
            run_cmd([rt, "start", cfg.container_name])
    return 0


def data_query(
    sparql: str,
    *,
    dataset: str = "default",
    tag: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Run offline `tdb2.tdbquery` against the dev TDB2 dataset."""
    return _run_offline_tdb2(
        "tdb2.tdbquery",
        [f"--loc=/fuseki/data/{dataset}", sparql],
        tag=tag,
        runtime=runtime,
        dry_run=dry_run,
    )


_OFFLINE_LOAD_AND_REINDEX_SCRIPT = r"""set -eu
DS="$1"
INPUT_FILE="$2"
TDB_DIR="/fuseki/data/${DS}"
LUCENE_DIR="/fuseki/data/${DS}-lucene"
CFG_TMP="/tmp/load-config.ttl"

tdb2.tdbloader --loc="${TDB_DIR}" "${INPUT_FILE}"

if [ -f /fuseki/config/config.ttl ]; then
    ASM_OUT=$("${JAVA_HOME:-/custom-jre}/bin/java" \
        -cp /fuseki/app/pgfuseki-shiro-auth.jar:/fuseki/app/fuseki-server.jar \
        io.github.jtiemer.pgfuseki.config.AssemblerStagingTool \
        --config /fuseki/config/config.ttl \
        --dataset "${DS}" \
        --tdb-dir "${TDB_DIR}" \
        --lucene-dir "${LUCENE_DIR}" \
        --out "${CFG_TMP}")
    if printf '%s\n' "${ASM_OUT}" | grep -qx 'HAS_LUCENE=true'; then
        rm -rf "${LUCENE_DIR}"
        mkdir -p "${LUCENE_DIR}"
        "${JAVA_HOME:-/custom-jre}/bin/java" \
            -cp /fuseki/app/fuseki-server.jar jena.textindexer --desc="${CFG_TMP}"
    fi
fi
rm -f "${CFG_TMP}"
"""


def data_load(
    rdf_file: Path,
    *,
    dataset: str = "default",
    reindex: bool = True,
    tag: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Bulk-load an RDF file via offline `tdb2.tdbloader` and rebuild Lucene when configured (#178)."""
    resolved = rdf_file.resolve()
    if not dry_run and not resolved.is_file():
        die(f"RDF input file not found: {resolved}")
    container_input = f"/import/{resolved.name}"
    if not reindex:
        return _run_offline_tdb2(
            "tdb2.tdbloader",
            [f"--loc=/fuseki/data/{dataset}", container_input],
            extra_mounts=["-v", f"{resolved}:{container_input}:ro"],
            tag=tag,
            runtime=runtime,
            dry_run=dry_run,
        )

    cfg = load_dev_config()
    extra_mounts = [
        "-v",
        f"{resolved}:{container_input}:ro",
        "-v",
        f"{cfg.config_volume}:/fuseki/config:ro",
    ]
    return _run_offline_tdb2(
        "sh",
        ["-c", _OFFLINE_LOAD_AND_REINDEX_SCRIPT, "_", dataset, container_input],
        extra_mounts=extra_mounts,
        tag=tag,
        runtime=runtime,
        dry_run=dry_run,
    )


def data_compact(
    *,
    dataset: str = "default",
    tag: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> int:
    """Compact the dev TDB2 dataset offline via `tdb2.tdbcompact`."""
    return _run_offline_tdb2(
        "tdb2.tdbcompact",
        [f"--loc=/fuseki/data/{dataset}"],
        tag=tag,
        runtime=runtime,
        dry_run=dry_run,
    )
