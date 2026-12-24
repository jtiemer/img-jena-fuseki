"""Repo-local Python development CLI (`uv run pgfuseki`)."""

import argparse
import contextlib
import getpass
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from perfectly_good_fuseki.auth import DEFAULT_SHIRO1_ITERATIONS, format_shiro_user_entry, shiro1_sha256_hash
from perfectly_good_fuseki.backup import (
    AzureBlobTargetConfig,
    BackupConfigError,
    BackupSourceError,
    CryptoError,
    IntegrityError,
    ManifestError,
    PipelineError,
    RestoreError,
    SecretRef,
    TargetError,
    generate_azure_lifecycle_policy,
    generate_s3_lifecycle_policy,
    list_backups,
    load_backup_config,
    prune_backups,
    run_backup,
    run_restore,
    verify_backup,
)
from perfectly_good_fuseki.common import (
    DEFAULT_HEALTH_ENDPOINT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    die,
    find_repo_root,
)
from perfectly_good_fuseki.container import set_runtime_override
from perfectly_good_fuseki.dev import (
    data_compact,
    data_load,
    data_query,
    dev_create,
    dev_delete,
    dev_logs,
    dev_restart,
    dev_start,
    dev_status,
    dev_stop,
    dev_upgrade,
)
from perfectly_good_fuseki.http_client import ping_fuseki, wait_for_healthy
from perfectly_good_fuseki.image import build_image, prune_images, resolve_latest_fuseki_version
from perfectly_good_fuseki.jena import bump_fuseki_version, check_jena_status, maybe_notify_update
from perfectly_good_fuseki.style import bold, cyan, dim, green, red, status_badge, yellow
from perfectly_good_fuseki.version import format_version, get_version_info


def _cmd_version(args: argparse.Namespace) -> int:
    try:
        repo_root = find_repo_root()
    except SystemExit:
        repo_root = None
    info = get_version_info(repo_root)
    if args.json:
        print(json.dumps(info.as_dict(), indent=2))
    else:
        print(format_version(info))
    return 0


def _cmd_ping(args: argparse.Namespace) -> int:
    if args.wait is not None:
        stamp = wait_for_healthy(args.host, args.port, path=args.path, timeout=args.wait)
    else:
        stamp = ping_fuseki(args.host, args.port, path=args.path)

    reachable = stamp is not None
    if args.json:
        print(
            json.dumps(
                {
                    "host": args.host,
                    "port": args.port,
                    "path": args.path,
                    "healthy": reachable,
                    "timestamp": stamp,
                },
                indent=2,
            )
        )
    elif reachable:
        print(f"{status_badge('healthy')} http://{args.host}:{args.port}{args.path} ({stamp})")
    else:
        print(f"{status_badge('unreachable')} http://{args.host}:{args.port}{args.path}", file=sys.stderr)
    return 0 if reachable else 1


def _cmd_auth_hash_password(args: argparse.Namespace) -> int:
    password = sys.stdin.read().rstrip("\r\n") if args.password_stdin else getpass.getpass("Password: ")
    if not password:
        die("password must not be empty")

    if args.user:
        print(format_shiro_user_entry(args.user, password, roles=args.roles, iterations=args.iterations))
    else:
        print(f'"{shiro1_sha256_hash(password, iterations=args.iterations)}"')
    return 0


def _cmd_image_build(args: argparse.Namespace) -> int:
    build_image(
        image_name=args.image_name,
        tag=args.tag,
        release=args.release,
        for_tests=args.for_tests,
        fuseki_version=args.fuseki_version,
        jena_cli_version=args.jena_cli_version,
        runtime=args.runtime,
        dry_run=args.dry_run,
    )
    return 0


def _cmd_image_prune(args: argparse.Namespace) -> int:
    prune_images(runtime=args.runtime, dry_run=args.dry_run)
    return 0


def _cmd_image_resolve_version(_args: argparse.Namespace) -> int:
    print(resolve_latest_fuseki_version())
    return 0


def _cmd_dev_create(args: argparse.Namespace) -> int:
    return dev_create(
        tag=args.tag,
        port=args.port,
        config_volume=args.config_dir,
        upgrade_if_exists=args.upgrade,
        wait=not args.no_wait,
        runtime=args.runtime,
        dry_run=args.dry_run,
    )


def _cmd_dev_start(args: argparse.Namespace) -> int:
    return dev_start(wait=not args.no_wait, runtime=args.runtime, dry_run=args.dry_run)


def _cmd_dev_stop(args: argparse.Namespace) -> int:
    return dev_stop(runtime=args.runtime, dry_run=args.dry_run)


def _cmd_dev_restart(args: argparse.Namespace) -> int:
    return dev_restart(wait=not args.no_wait, runtime=args.runtime, dry_run=args.dry_run)


def _cmd_dev_upgrade(args: argparse.Namespace) -> int:
    return dev_upgrade(
        tag=args.tag,
        port=args.port,
        config_volume=args.config_dir,
        wait=not args.no_wait,
        runtime=args.runtime,
        dry_run=args.dry_run,
    )


def _cmd_dev_delete(args: argparse.Namespace) -> int:
    return dev_delete(purge_volume=args.purge_volume, runtime=args.runtime, dry_run=args.dry_run)


def _cmd_dev_status(args: argparse.Namespace) -> int:
    return dev_status(as_json=args.json, runtime=args.runtime)


def _cmd_dev_logs(args: argparse.Namespace) -> int:
    return dev_logs(tail=args.tail, follow=args.follow, runtime=args.runtime)


def _cmd_data_query(args: argparse.Namespace) -> int:
    return data_query(args.sparql, dataset=args.dataset, tag=args.tag, runtime=args.runtime, dry_run=args.dry_run)


def _cmd_data_load(args: argparse.Namespace) -> int:
    return data_load(
        Path(args.file),
        dataset=args.dataset,
        reindex=not args.no_reindex,
        tag=args.tag,
        runtime=args.runtime,
        dry_run=args.dry_run,
    )


def _cmd_data_compact(args: argparse.Namespace) -> int:
    return data_compact(dataset=args.dataset, tag=args.tag, runtime=args.runtime, dry_run=args.dry_run)


def _backup_cli_overrides(args: argparse.Namespace) -> dict[str, object]:
    overrides: dict[str, object] = {}
    for attr, key in (
        ("source_host", "source_host"),
        ("source_mode", "source_mode"),
        ("url", "url"),
        ("username", "username"),
        ("password_ref", "password_ref"),
        ("admin_username", "admin_username"),
        ("admin_password_ref", "admin_password_ref"),
        ("timeout", "timeout_seconds"),
        ("ca_bundle", "ca_bundle"),
        ("volume", "data_volume"),
        ("data_dir", "data_dir"),
        ("image", "image"),
        ("config_dir", "config_dir"),
        ("encryption", "encryption"),
        ("x25519_public_key", "x25519_public_key"),
        ("x25519_private_key_ref", "x25519_private_key_ref"),  # gitleaks:allow
        ("kms_key_id", "kms_key_id"),
        ("kms_region", "kms_region"),
        ("kms_endpoint", "kms_endpoint_url"),
        ("compression", "compression"),
        ("compression_level", "compression_level"),
        ("target_type", "target_type"),
        ("target_dir", "target_dir"),
        ("target_prefix", "target_prefix"),
        ("s3_bucket", "s3_bucket"),
        ("s3_region", "s3_region"),
        ("s3_endpoint", "s3_endpoint_url"),
        ("s3_addressing_style", "s3_addressing_style"),
        ("s3_sse", "s3_sse"),
        ("s3_kms_key_id", "s3_kms_key_id"),
        ("s3_access_key_id_ref", "s3_access_key_id_ref"),
        ("s3_secret_access_key_ref", "s3_secret_access_key_ref"),
        ("s3_session_token_ref", "s3_session_token_ref"),
        ("s3_multipart_chunk_size_mb", "s3_multipart_chunk_size_mb"),
        ("s3_ca_bundle", "s3_ca_bundle"),
        ("azure_container", "azure_container"),
        ("azure_account_name", "azure_account_name"),
        ("azure_account_url", "azure_account_url"),
        ("azure_account_key_ref", "azure_account_key_ref"),  # gitleaks:allow
        ("azure_sas_token_ref", "azure_sas_token_ref"),  # gitleaks:allow
        ("azure_connection_string_ref", "azure_connection_string_ref"),  # gitleaks:allow
        ("azure_block_size_mb", "azure_block_size_mb"),
        ("azure_access_tier", "azure_access_tier"),
        ("azure_encryption_scope", "azure_encryption_scope"),
        ("azure_ca_bundle", "azure_ca_bundle"),
        ("log_format", "log_format"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            overrides[key] = val
    ds_val = getattr(args, "dataset", None)
    if ds_val:
        overrides["datasets"] = [ds_val] if isinstance(ds_val, str) else list(ds_val)
    if getattr(args, "all_datasets", False):
        overrides["all_datasets"] = True
    if getattr(args, "insecure", False):
        overrides["verify_tls"] = False
    if getattr(args, "s3_insecure", False):
        overrides["s3_verify_tls"] = False
    if getattr(args, "azure_insecure", False):
        overrides["azure_verify_tls"] = False
    return overrides


def _resolve_dev_backup_defaults(
    *,
    use_dev: bool,
    runtime: str | None,
    dry_run: bool,
) -> tuple[str | None, str | None, str | None, Path | None]:
    if not use_dev:
        return None, None, None, None
    from perfectly_good_fuseki.dev import load_dev_config, resolve_dev_image

    dev_cfg = load_dev_config()
    image_ref = resolve_dev_image(dev_cfg, runtime=runtime, dry_run=dry_run)
    return dev_cfg.container_name, dev_cfg.data_volume, image_ref, Path(dev_cfg.config_volume)


def _cmd_data_backup(args: argparse.Namespace) -> int:
    try:
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=_backup_cli_overrides(args),
        )
        _, dev_vol, dev_img, dev_cfg_dir = _resolve_dev_backup_defaults(
            use_dev=bool(args.dev),
            runtime=args.runtime,
            dry_run=args.dry_run,
        )
        if args.dev:
            overrides = _backup_cli_overrides(args)
            if dev_vol and not overrides.get("data_volume") and not overrides.get("data_dir"):
                overrides["data_volume"] = dev_vol
            if dev_img and not overrides.get("image"):
                overrides["image"] = dev_img
            if dev_cfg_dir and not overrides.get("config_dir"):
                overrides["config_dir"] = dev_cfg_dir
            cfg = load_backup_config(
                config_path=Path(args.config) if args.config else None,
                cli_overrides=overrides,
            )
        results = run_backup(
            cfg,
            explicit_tier=args.tier,
            runtime=args.runtime,
            image=args.image or dev_img,
            dry_run=args.dry_run,
        )
    except (BackupConfigError, BackupSourceError, CryptoError, PipelineError, ManifestError, TargetError) as exc:
        die(str(exc))

    if args.json:
        print(json.dumps([r.as_dict() for r in results], indent=2))
    else:
        prefix = f"{dim('[dry-run]')} " if args.dry_run else ""
        for res in results:
            m = res.manifest
            print(
                f"{prefix}{green('Backed up')} dataset={cyan(res.dataset)} tier={yellow(m.tier)} "
                f"quads={m.quad_count} bytes={m.plaintext_bytes}->{m.payload_bytes} "
                f"key={dim(res.payload_key)}"
            )
    return 0


def _cmd_data_list(args: argparse.Namespace) -> int:
    try:
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=_backup_cli_overrides(args),
        )
        entries = list_backups(cfg, dataset=args.dataset)
    except (BackupConfigError, ManifestError, TargetError) as exc:
        die(str(exc))

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "manifest_key": e.manifest_key,
                        "payload_key": e.payload_key,
                        "manifest": e.manifest.as_dict(),
                    }
                    for e in entries
                ],
                indent=2,
            )
        )
    elif not entries:
        print("No backups found.")
    else:
        for entry in entries:
            m = entry.manifest
            print(
                f"{cyan(m.created_at)}  dataset={bold(m.dataset)}  tier={yellow(m.tier):<8}  "
                f"quads={m.quad_count}  {m.compression}({m.payload_bytes}B)  {dim(entry.manifest_key)}"
            )
    return 0


def _cmd_data_verify(args: argparse.Namespace) -> int:
    try:
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=_backup_cli_overrides(args),
        )
        res = verify_backup(cfg, manifest_key=args.manifest, dataset=args.dataset)
    except (BackupConfigError, CryptoError, IntegrityError, PipelineError, ManifestError, TargetError) as exc:
        die(str(exc))

    if args.json:
        print(json.dumps(res.as_dict(), indent=2))
    else:
        print(
            f"{green('Verified')} {cyan(res.manifest_key)} "
            f"(dataset={res.manifest.dataset}, quads={res.manifest.quad_count}, "
            f"sha256={dim(res.stats.plaintext_sha256[:16])}...)"
        )
    return 0


def _cmd_data_restore(args: argparse.Namespace) -> int:
    try:
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=_backup_cli_overrides(args),
        )
        dev_container, dev_vol, dev_img, dev_cfg_dir = _resolve_dev_backup_defaults(
            use_dev=bool(args.dev),
            runtime=args.runtime,
            dry_run=args.dry_run,
        )
        live_pw_ref = (
            SecretRef.parse(args.password_ref, allow_direct=False, field_name="--password-ref")
            if args.password_ref
            else None
        )
        res = run_restore(
            cfg,
            manifest_key=args.manifest,
            dataset=args.dataset,
            target_dataset=args.target_dataset,
            mode=args.mode,
            allow_stale_lucene=bool(args.allow_stale_lucene),
            data_volume=args.volume or dev_vol,
            data_dir=Path(args.data_dir) if args.data_dir else None,
            config_dir=Path(args.config_dir) if args.config_dir else dev_cfg_dir,
            container_name=args.container or dev_container,
            image=args.image or dev_img,
            live_username=args.username,
            live_password_ref=live_pw_ref,
            runtime=args.runtime,
            dry_run=args.dry_run,
        )
    except (
        BackupConfigError,
        BackupSourceError,
        CryptoError,
        IntegrityError,
        PipelineError,
        ManifestError,
        TargetError,
        RestoreError,
    ) as exc:
        die(str(exc))

    if args.json:
        print(json.dumps(res.as_dict(), indent=2))
    else:
        prefix = f"{dim('[dry-run]')} " if res.dry_run else ""
        lucene_note = "lucene=rebuilt" if res.lucene_rebuilt else "lucene=not-rebuilt"
        print(
            f"{prefix}{green('Restored')} ({res.mode}) {cyan(res.source_dataset)}->{cyan(res.target_dataset)} "
            f"bytes={res.stats.plaintext_bytes} {lucene_note} from {dim(res.manifest_key)}"
        )
    return 0


def _cmd_data_prune(args: argparse.Namespace) -> int:
    try:
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=_backup_cli_overrides(args),
        )
        res = prune_backups(cfg, dataset=args.dataset, dry_run=bool(args.dry_run), verify=bool(args.verify))
    except (BackupConfigError, ManifestError, TargetError) as exc:
        die(str(exc))

    if args.json:
        print(json.dumps(res.as_dict(), indent=2))
    else:
        prefix = f"{dim('[dry-run]')} " if res.dry_run else ""
        verb = "Would prune" if res.dry_run else "Pruned"
        print(
            f"{prefix}{green(verb)} {len(res.pruned)} backup(s) "
            f"(kept={len(res.kept)}, reclaimed={res.bytes_reclaimed}B)."
        )
        for decision in res.pruned:
            m = decision.entry.manifest
            print(
                f"  - {cyan(m.dataset)} [{yellow(m.tier)}] {m.created_at} "
                f"({decision.reason}) {dim(decision.entry.manifest_key)}"
            )
    return 0


def _cmd_data_lifecycle_policy(args: argparse.Namespace) -> int:
    try:
        lc_overrides: dict[str, object] = {}
        if args.target_prefix is not None:
            lc_overrides["target_prefix"] = args.target_prefix
        cfg = load_backup_config(
            config_path=Path(args.config) if args.config else None,
            cli_overrides=lc_overrides,
        )
        if args.provider == "azure":
            default_container = cfg.target.container if isinstance(cfg.target, AzureBlobTargetConfig) else "backups"
            policy = generate_azure_lifecycle_policy(
                cfg.retention,
                container=args.azure_container or default_container,
                prefix=cfg.target.prefix,
            )
            label = "Azure Blob Management Policy"
        else:
            policy = generate_s3_lifecycle_policy(
                cfg.retention,
                prefix=cfg.target.prefix,
                abort_incomplete_multipart_days=args.abort_multipart_days,
            )
            label = "S3 Lifecycle policy"
    except (BackupConfigError, ValueError) as exc:
        die(str(exc))

    rendered = json.dumps(policy, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(f"{green('Wrote')} {label} JSON to {cyan(str(out_path))}")
    else:
        print(rendered, end="")
    return 0


def _cmd_jena_check(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    result = check_jena_status(repo_root, timeout=args.timeout, write_cache=True)
    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return 0

    print(f"{bold('Pinned FUSEKI_VERSION:')} {cyan(result.pinned_version)}")
    if result.latest_version:
        state = yellow("update available") if result.update_available else green("up to date")
        print(f"{bold('Latest official release:')} {cyan(result.latest_version)} ({state})")
    else:
        print(f"{bold('Latest official release:')} {yellow('unavailable (offline or slow network)')}")

    if result.advisories:
        print(red(f"Security advisories ({len(result.advisories)}):"))
        for adv in result.advisories:
            label = adv.aliases[0] if adv.aliases else adv.id
            fixed = f", fixed in {adv.fixed_version}" if adv.fixed_version else ""
            print(f"  - {red(label)} [{yellow(adv.severity)}{fixed}]: {adv.summary} {dim(f'({adv.url})')}")
    elif result.network_ok:
        print(f"{bold('Security advisories:')} {green('none reported by OSV.dev')}")

    if result.error:
        print(f"{yellow('Note:', stream=sys.stderr)} {result.error}", file=sys.stderr)
    elif result.update_available:
        print(f"Run `{cyan('pgf jena bump latest')}` to update to {cyan(result.latest_version or '')}.")
    return 0


def _cmd_jena_bump(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    new_pin, source_url, advisories = bump_fuseki_version(
        repo_root,
        target=args.target,
        dry_run=args.dry_run,
        timeout=args.timeout,
    )
    prefix = f"{dim('[dry-run]')} " if args.dry_run else ""
    print(f"{prefix}{green('Pinned')} FUSEKI_VERSION={cyan(new_pin.version)} {dim(f'(verified via {source_url})')}")
    print(f"{prefix}{dim('FUSEKI_SHA512=')}{new_pin.fuseki_sha512}")
    print(f"{prefix}{dim('JENA_CLI_SHA512=')}{new_pin.jena_cli_sha512}")
    if advisories:
        ids = ", ".join((a.aliases[0] if a.aliases else a.id) for a in advisories)
        print(
            f"{yellow('Warning:', stream=sys.stderr)} OSV.dev reports security advisories for {new_pin.version}: {ids}",
            file=sys.stderr,
        )
    return 0


def _cmd_jena_refresh_cache(args: argparse.Namespace) -> int:
    try:
        repo_root = find_repo_root()
    except SystemExit:
        return 0
    check_jena_status(repo_root, timeout=args.timeout, write_cache=True)
    return 0


def detect_pgf_alias_collision(
    *,
    path_env: str | None = None,
    venv_bin: Path | None = None,
) -> Path | None:
    """Return the first external `pgf` executable on PATH outside this venv, or `None`."""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    # Resolve the parent directory WITHOUT resolving the python binary symlink itself
    # (`.venv/bin/python -> /usr/bin/python3`), so `.venv/bin` is recognized as our own bin dir.
    own_bin = (Path(sys.executable).parent if venv_bin is None else venv_bin).resolve()
    own_targets: set[Path] = set()
    with contextlib.suppress(OSError):
        own_targets.add((own_bin / "pgf").resolve())
    if sys.argv and sys.argv[0]:
        with contextlib.suppress(OSError):
            own_targets.add(Path(sys.argv[0]).resolve())

    for raw_dir in raw_path.split(os.pathsep):
        if not raw_dir:
            continue
        candidate_dir = Path(raw_dir)
        with contextlib.suppress(OSError):
            if candidate_dir.resolve() == own_bin:
                continue
        candidate = candidate_dir / "pgf"
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        with contextlib.suppress(OSError):
            if candidate.resolve() in own_targets:
                continue
        return candidate
    return None


def format_overview_help(*, collision: Path | None = None) -> str:
    """Format the top-level overview shown for bare `pgfuseki`/`pgf` and `pgf help`."""
    if collision is not None:
        alias_line = (
            f"{bold('Alias:')} {yellow('pgf')} "
            f"({yellow(f'note: external {chr(39)}pgf{chr(39)} found at {collision}')}; "
            "use 'pgfuseki' or activate .venv to avoid shadowing)"
        )
    else:
        alias_hint = (
            "(installed in .venv/bin alongside pgfuseki via `uv sync --group dev`; "
            "run `source .venv/bin/activate` to invoke without `uv run`)"
        )
        alias_line = f"{bold('Alias:')} {green('pgf')} {dim(alias_hint)}"

    commands = [
        ("version", "Show version, exact image tag parity, and git release distance"),
        ("ping", "Probe the Fuseki /$/ping health endpoint"),
        ("auth", "Generate salted Shiro1 SHA-256 password hashes"),
        ("jena", "Check upstream Apache Jena/Fuseki releases & OSV advisories, or bump pin"),
        ("image", "Build, prune, or resolve container images"),
        ("dev", "Manage the persistent local development Fuseki container"),
        ("data", "Run TDB2 offline CLI tools and streaming backup, verify, list, & restore"),
        ("help", "Show this overview or detailed help for a command (`pgf help <command>`)"),
    ]
    command_lines = [f"  {cyan(f'{name:<10}')}{desc}" for name, desc in commands]

    return "\n".join(
        [
            f"{bold('pgfuseki')} {dim('—')} Repository-local development CLI for perfectly-good-fuseki",
            alias_line,
            "",
            bold("Usage:"),
            f"  {cyan('pgfuseki')} [--runtime {{auto,podman,docker}}] <command> [options]",
            f"  {cyan('pgf')}      [--runtime {{auto,podman,docker}}] <command> [options]",
            "",
            bold("Commands:"),
            *command_lines,
            "",
            bold("Quick start:"),
            f"  {cyan('source .venv/bin/activate')}   {dim('# enables `pgf` and `pgfuseki` in this shell')}",
            f"  {cyan('pgf version')}                 {dim('# check commit & release provenance')}",
            f"  {cyan('pgf jena check')}              {dim('# check pinned Fuseki version & OSV advisories')}",
            f"  {cyan('pgf image build')}             {dim('# build deterministic local container image')}",
            f"  {cyan('pgf dev create')}              {dim('# start local persistent dev container')}",
            "",
            f"Run `{cyan('pgf help <command>')}` or `{cyan('pgf <command> --help')}` for detailed subcommand options.",
        ]
    )


def _make_group_help_handler(group_parser: argparse.ArgumentParser):
    def _handler(_args: argparse.Namespace) -> int:
        group_parser.print_help()
        return 0

    return _handler


def _cmd_help(args: argparse.Namespace, command_parsers: dict[str, argparse.ArgumentParser]) -> int:
    topic = getattr(args, "topic", None)
    if not topic:
        print(format_overview_help(collision=detect_pgf_alias_collision()))
        return 0
    subparser = command_parsers.get(topic)
    if subparser is None:
        available = ", ".join(sorted(command_parsers))
        print(
            f"{red('error:', stream=sys.stderr)} unknown help topic {topic!r} (available: {available})",
            file=sys.stderr,
        )
        return 2
    subparser.print_help()
    return 0


def _add_backup_target_args(parser: argparse.ArgumentParser) -> None:
    """Register shared filesystem, S3, and Azure Blob target CLI flags on `data backup|list|verify|restore`."""
    parser.add_argument(
        "--target-type",
        choices=["filesystem", "s3", "azure-blob"],
        default=None,
        help="Backup target backend (default: filesystem, or s3/azure-blob when bucket/container is set).",
    )
    parser.add_argument("--target-dir", default=None, help="Filesystem backup directory (default: ./backups).")
    parser.add_argument("--target-prefix", default=None, help="Optional object key prefix inside target.")
    parser.add_argument("--s3-bucket", default=None, help="S3 bucket name (for --target-type s3).")
    parser.add_argument("--s3-region", default=None, help="AWS region for S3 target (default: us-east-1).")
    parser.add_argument(
        "--s3-endpoint",
        default=None,
        help="Custom S3 endpoint URL (for Moto, MinIO, RustFS, Garage, or AWS VPC endpoints).",
    )
    parser.add_argument(
        "--s3-addressing-style",
        choices=["auto", "path", "virtual"],
        default=None,
        help="S3 bucket addressing style (default: auto).",
    )
    parser.add_argument(
        "--s3-sse",
        choices=["AES256", "aws:kms"],
        default=None,
        help="S3 server-side encryption mode (AES256 or aws:kms).",
    )
    parser.add_argument("--s3-kms-key-id", default=None, help="KMS key ID/ARN when --s3-sse aws:kms is enabled.")
    parser.add_argument(
        "--s3-access-key-id-ref",
        default=None,
        help="Secret reference for S3 access key ID (env://VAR or file:///path; defaults to IAM/STS chain).",
    )
    parser.add_argument(
        "--s3-secret-access-key-ref",
        default=None,
        help="Secret reference for S3 secret access key (env://VAR or file:///path).",
    )
    parser.add_argument(
        "--s3-session-token-ref",
        default=None,
        help="Optional secret reference for temporary STS session token (env://VAR or file:///path).",
    )
    parser.add_argument(
        "--s3-multipart-chunk-size-mb",
        type=int,
        default=None,
        help="S3 multipart upload part size in MiB (>= 5, default: 8).",
    )
    parser.add_argument("--s3-ca-bundle", default=None, help="Custom CA certificate bundle path for S3 HTTPS.")
    parser.add_argument("--s3-insecure", action="store_true", help="Disable TLS verification for custom S3 endpoint.")
    parser.add_argument(
        "--azure-container", default=None, help="Azure Blob container name (for --target-type azure-blob)."
    )
    parser.add_argument("--azure-account-name", default=None, help="Azure Storage account name.")
    parser.add_argument(
        "--azure-account-url",
        default=None,
        help="Custom Azure Blob account URL (for Azurite, Sovereign clouds, or Private Link).",
    )
    parser.add_argument(
        "--azure-account-key-ref",
        default=None,
        help="Secret reference for Azure Storage account key (env://VAR or file:///path).",
    )
    parser.add_argument(
        "--azure-sas-token-ref",
        default=None,
        help="Secret reference for scoped write-only Azure SAS token (env://VAR or file:///path).",
    )
    parser.add_argument(
        "--azure-connection-string-ref",
        default=None,
        help="Secret reference for Azure Storage connection string (env://VAR or file:///path).",
    )
    parser.add_argument(
        "--azure-block-size-mb",
        type=int,
        default=None,
        help="Azure Block Blob streaming staging block size in MiB (1-100, default: 4).",
    )
    parser.add_argument(
        "--azure-access-tier",
        choices=["Hot", "Cool", "Cold", "Archive"],
        default=None,
        help="Explicit Azure Blob access tier override.",
    )
    parser.add_argument("--azure-encryption-scope", default=None, help="Azure server-side CMK encryption scope name.")
    parser.add_argument("--azure-ca-bundle", default=None, help="Custom CA bundle path for Azure Blob HTTPS.")
    parser.add_argument("--azure-insecure", action="store_true", help="Disable TLS verification for Azure endpoint.")


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    parser = argparse.ArgumentParser(
        prog="pgfuseki",
        description="Repository-local development CLI for the perfectly-good-fuseki container image (alias: pgf).",
    )
    parser.add_argument(
        "--runtime",
        choices=["auto", "podman", "docker"],
        default=None,
        help="Container runtime override (default: podman preferred, docker fallback).",
    )

    subparsers = parser.add_subparsers(dest="command")
    command_parsers: dict[str, argparse.ArgumentParser] = {}

    # version
    p_ver = subparsers.add_parser("version", help="Show version, image tag parity, and git release provenance.")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ver.set_defaults(handler=_cmd_version)
    command_parsers["version"] = p_ver

    # ping
    p_ping = subparsers.add_parser("ping", help="Probe Fuseki /$/ping health endpoint.")
    p_ping.add_argument("--host", default=DEFAULT_HOST, help=f"Target host (default: {DEFAULT_HOST}).")
    p_ping.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Target port (default: {DEFAULT_PORT}).")
    p_ping.add_argument(
        "--path",
        default=DEFAULT_HEALTH_ENDPOINT,
        help=f"Health endpoint path (default: {DEFAULT_HEALTH_ENDPOINT}).",
    )
    p_ping.add_argument("--wait", type=float, default=None, help="Wait up to N seconds for healthy response.")
    p_ping.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ping.set_defaults(handler=_cmd_ping)
    command_parsers["ping"] = p_ping

    # auth
    p_auth = subparsers.add_parser("auth", help="Shiro authentication helpers.")
    p_auth.set_defaults(handler=_make_group_help_handler(p_auth))
    auth_sub = p_auth.add_subparsers(dest="auth_command")
    command_parsers["auth"] = p_auth

    p_hash = auth_sub.add_parser(
        "hash-password",
        help="Generate a salted Shiro1 SHA-256 password hash (ready for config/shiro.ini).",
    )
    p_hash.add_argument("--user", default=None, help="Format a full `[users]` line for this username.")
    p_hash.add_argument("--roles", default="admin", help="Comma-separated Shiro roles when --user is set.")
    p_hash.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_SHIRO1_ITERATIONS,
        help=f"SHA-256 hash iterations (default: {DEFAULT_SHIRO1_ITERATIONS}).",
    )
    p_hash.add_argument("--password-stdin", action="store_true", help="Read password from stdin instead of prompt.")
    p_hash.set_defaults(handler=_cmd_auth_hash_password)

    # image
    p_image = subparsers.add_parser("image", help="Build and prune local container images.")
    p_image.set_defaults(handler=_make_group_help_handler(p_image))
    image_sub = p_image.add_subparsers(dest="image_command")
    command_parsers["image"] = p_image

    p_build = image_sub.add_parser("build", help="Build the container image from Dockerfile.")
    p_build.add_argument(
        "-r",
        "--release",
        action="store_true",
        help="Force exact `<version>` tag and advance `:latest` (auto-selected on clean `v<version>` git tags).",
    )
    p_build.add_argument(
        "--for-tests", action="store_true", help="Tag image as <version>-test (does not move :latest)."
    )
    p_build.add_argument(
        "--tag",
        default=None,
        help="Explicit image tag override (use 'dev' to force <version>-<sha>[-dirty]; does not move :latest).",
    )
    p_build.add_argument("--image-name", default=None, help="Image name override (default: pgfuseki).")
    p_build.add_argument("--fuseki-version", default=None, help="Pin Apache Jena Fuseki version.")
    p_build.add_argument("--jena-cli-version", default=None, help="Pin Apache Jena CLI tools version.")
    p_build.add_argument("--dry-run", action="store_true", help="Print build commands without executing.")
    p_build.set_defaults(handler=_cmd_image_build)

    p_prune = image_sub.add_parser("prune", help="Remove dangling (untagged) local container images.")
    p_prune.add_argument("--dry-run", action="store_true", help="Print prune commands without executing.")
    p_prune.set_defaults(handler=_cmd_image_prune)

    p_resver = image_sub.add_parser("resolve-version", help="Print latest stable Fuseki version from Maven/Apache.")
    p_resver.set_defaults(handler=_cmd_image_resolve_version)

    # dev
    p_dev = subparsers.add_parser("dev", help="Manage the local development Fuseki container.")
    p_dev.set_defaults(handler=_make_group_help_handler(p_dev))
    dev_sub = p_dev.add_subparsers(dest="dev_command")
    command_parsers["dev"] = p_dev

    p_dcreate = dev_sub.add_parser("create", help="Create and start the persistent dev container.")
    p_dcreate.add_argument("tag", nargs="?", default=None, help="Optional image tag override.")
    p_dcreate.add_argument("--port", type=int, default=None, help="Host port override (default: 3030).")
    p_dcreate.add_argument("--config-dir", default=None, help="Host config directory to mount read-only.")
    p_dcreate.add_argument("--upgrade", action="store_true", help="Upgrade existing dev container in place.")
    p_dcreate.add_argument("--no-wait", action="store_true", help="Do not wait for /$/ping health gate.")
    p_dcreate.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dcreate.set_defaults(handler=_cmd_dev_create)

    p_dstart = dev_sub.add_parser("start", help="Start an existing dev container.")
    p_dstart.add_argument("--no-wait", action="store_true", help="Do not wait for /$/ping health gate.")
    p_dstart.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dstart.set_defaults(handler=_cmd_dev_start)

    p_dstop = dev_sub.add_parser("stop", help="Stop the running dev container.")
    p_dstop.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dstop.set_defaults(handler=_cmd_dev_stop)

    p_drestart = dev_sub.add_parser("restart", help="Restart the dev container (waits for TIME_WAIT).")
    p_drestart.add_argument("--no-wait", action="store_true", help="Do not wait for /$/ping health gate.")
    p_drestart.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_drestart.set_defaults(handler=_cmd_dev_restart)

    p_dupgrade = dev_sub.add_parser("upgrade", help="Recreate dev container with latest tag (preserves state).")
    p_dupgrade.add_argument("tag", nargs="?", default=None, help="Optional image tag override.")
    p_dupgrade.add_argument("--port", type=int, default=None, help="Host port override.")
    p_dupgrade.add_argument("--config-dir", default=None, help="Host config directory to mount read-only.")
    p_dupgrade.add_argument("--no-wait", action="store_true", help="Do not wait for /$/ping health gate.")
    p_dupgrade.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dupgrade.set_defaults(handler=_cmd_dev_upgrade)

    p_ddelete = dev_sub.add_parser("delete", help="Delete the dev container (preserves data volume by default).")
    p_ddelete.add_argument("--purge-volume", action="store_true", help="Also delete the persistent dev data volume.")
    p_ddelete.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_ddelete.set_defaults(handler=_cmd_dev_delete)

    p_dstatus = dev_sub.add_parser("status", help="Show dev container state, bound port, health, and volume.")
    p_dstatus.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dstatus.set_defaults(handler=_cmd_dev_status)

    p_dlogs = dev_sub.add_parser("logs", help="Show or follow logs from the dev container.")
    p_dlogs.add_argument("--tail", type=int, default=50, help="Number of trailing lines (default: 50).")
    p_dlogs.add_argument("-f", "--follow", action="store_true", help="Follow log output.")
    p_dlogs.set_defaults(handler=_cmd_dev_logs)

    # data (offline TDB2 CLI wrappers + streaming backup/restore engine)
    p_data = subparsers.add_parser("data", help="Offline TDB2 CLI tools and streaming backup/restore engine.")
    p_data.set_defaults(handler=_make_group_help_handler(p_data))
    data_sub = p_data.add_subparsers(dest="data_command")
    command_parsers["data"] = p_data

    p_dquery = data_sub.add_parser("query", help="Run offline tdb2.tdbquery against the dev TDB2 volume.")
    p_dquery.add_argument("sparql", help="SPARQL query string.")
    p_dquery.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dquery.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dquery.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dquery.set_defaults(handler=_cmd_data_query)

    p_dload = data_sub.add_parser("load", help="Bulk-load an RDF file via offline tdb2.tdbloader (+ Lucene reindex).")
    p_dload.add_argument("file", help="Path to RDF file (.nt, .ttl, .nq, etc.) on the host.")
    p_dload.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dload.add_argument(
        "--no-reindex",
        action="store_true",
        help="Skip offline jena.textindexer rebuild (useful when loading multiple files sequentially).",
    )
    p_dload.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dload.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dload.set_defaults(handler=_cmd_data_load)

    p_dcompact = data_sub.add_parser("compact", help="Compact the dev TDB2 dataset offline via tdb2.tdbcompact.")
    p_dcompact.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dcompact.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dcompact.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dcompact.set_defaults(handler=_cmd_data_compact)

    p_dbackup = data_sub.add_parser(
        "backup",
        help="Stream an MVCC-consistent N-Quads backup with zstd/gzip compression and dual SHA-256 manifest.",
    )
    p_dbackup.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    p_dbackup.add_argument(
        "--source",
        dest="source_mode",
        choices=["http-stream", "admin-api", "offline-tdb2"],
        default=None,
        help="Backup source mode (default: http-stream).",
    )
    p_dbackup.add_argument(
        "--source-host",
        default=None,
        help="Originating host/instance label for backup filenames & manifest (default: local hostname).",
    )
    p_dbackup.add_argument("--url", default=None, help="Fuseki base URL (default: http://127.0.0.1:3030).")
    p_dbackup.add_argument(
        "--dataset",
        action="append",
        default=None,
        help="Dataset name to back up (repeatable; default: default).",
    )
    p_dbackup.add_argument(
        "--all-datasets",
        action="store_true",
        help="Discover all datasets via GET /$/datasets (requires admin credentials).",
    )
    p_dbackup.add_argument("--username", default=None, help="HTTP Basic username (default: backup_user).")
    p_dbackup.add_argument(
        "--password-ref",
        default=None,
        help="Secret reference for HTTP password (env://VAR or file:///path).",
    )
    p_dbackup.add_argument("--admin-username", default=None, help="Admin username for --all-datasets / admin-api.")
    p_dbackup.add_argument(
        "--admin-password-ref",
        default=None,
        help="Secret reference for admin password (env://VAR or file:///path).",
    )
    _add_backup_target_args(p_dbackup)
    p_dbackup.add_argument("--compression", choices=["zstd", "gzip", "none"], default=None, help="Compression codec.")
    p_dbackup.add_argument(
        "--compression-level", type=int, default=None, help="Compression level (zstd 1-19, gzip 1-9)."
    )
    p_dbackup.add_argument(
        "--encryption",
        choices=["none", "x25519", "aws-kms"],
        default=None,
        help="Client-side streaming AEAD encryption mode (default: none).",
    )
    p_dbackup.add_argument("--x25519-public-key", default=None, help="Base64/PEM X25519 public key for encryption.")
    p_dbackup.add_argument("--kms-key-id", default=None, help="AWS KMS key ID/ARN for aws-kms envelope encryption.")
    p_dbackup.add_argument("--kms-region", default=None, help="AWS region for KMS client (default: us-east-1).")
    p_dbackup.add_argument("--kms-endpoint", default=None, help="Custom AWS KMS endpoint URL (e.g. Moto).")
    p_dbackup.add_argument("--tier", default=None, help="Explicit retention tier override (e.g. daily, weekly).")
    p_dbackup.add_argument("--volume", default=None, help="Container data volume (for offline-tdb2 / admin-api).")
    p_dbackup.add_argument("--data-dir", default=None, help="Host data directory (for offline-tdb2 / admin-api).")
    p_dbackup.add_argument("--image", default=None, help="Container image for offline-tdb2 / admin-api volume reads.")
    p_dbackup.add_argument("--dev", action="store_true", help="Bind default local dev container volume & image.")
    p_dbackup.add_argument("--timeout", type=float, default=None, help="HTTP read timeout in seconds.")
    p_dbackup.add_argument("--ca-bundle", default=None, help="Custom CA certificate bundle path for HTTPS.")
    p_dbackup.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification.")
    p_dbackup.add_argument(
        "--log-format", choices=["text", "json"], default=None, help="Diagnostic log format on stderr."
    )
    p_dbackup.add_argument("--json", action="store_true", help="Emit structured JSON summary on stdout.")
    p_dbackup.add_argument("--dry-run", action="store_true", help="Compute keys/tiers without streaming or writing.")
    p_dbackup.set_defaults(handler=_cmd_data_backup)

    p_dlist = data_sub.add_parser("list", help="List available backup manifests in the configured target.")
    p_dlist.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    _add_backup_target_args(p_dlist)
    p_dlist.add_argument("--dataset", default=None, help="Filter backups by dataset name.")
    p_dlist.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dlist.set_defaults(handler=_cmd_data_list)

    p_dverify = data_sub.add_parser("verify", help="Verify a backup's dual SHA-256 digests and decompression stream.")
    p_dverify.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    p_dverify.add_argument("--manifest", default=None, help="Explicit manifest key to verify (default: latest).")
    p_dverify.add_argument("--dataset", default=None, help="Dataset name when verifying the latest backup.")
    _add_backup_target_args(p_dverify)
    p_dverify.add_argument(
        "--x25519-private-key-ref",
        default=None,
        help="Secret reference for X25519 private key when verifying x25519-encrypted backups.",
    )
    p_dverify.add_argument("--kms-key-id", default=None, help="Optional AWS KMS key ID/ARN for decrypt verification.")
    p_dverify.add_argument("--kms-region", default=None, help="AWS region for KMS client (default: us-east-1).")
    p_dverify.add_argument("--kms-endpoint", default=None, help="Custom AWS KMS endpoint URL (e.g. Moto).")
    p_dverify.add_argument(
        "--log-format", choices=["text", "json"], default=None, help="Diagnostic log format on stderr."
    )
    p_dverify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dverify.set_defaults(handler=_cmd_data_verify)

    p_drestore = data_sub.add_parser(
        "restore",
        help="Verify and restore a dataset backup via atomic --mode cold (default) or opt-in --mode live.",
    )
    p_drestore.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    p_drestore.add_argument("--manifest", default=None, help="Explicit manifest key to restore (default: latest).")
    p_drestore.add_argument("--dataset", default=None, help="Source dataset name when resolving the latest backup.")
    p_drestore.add_argument(
        "--target-dataset", default=None, help="Target dataset name override (default: manifest dataset)."
    )
    p_drestore.add_argument(
        "--mode",
        choices=["cold", "live"],
        default="cold",
        help="Restore mode: atomic offline cold (tdb2.tdbloader + jena.textindexer, default) or live HTTP PUT.",
    )
    p_drestore.add_argument(
        "--allow-stale-lucene",
        action="store_true",
        help="Required acknowledgement for --mode live because PUT /{dataset}/data does not clear Lucene.",
    )
    _add_backup_target_args(p_drestore)
    p_drestore.add_argument(
        "--x25519-private-key-ref",
        default=None,
        help="Secret reference for X25519 private key when restoring x25519-encrypted backups.",
    )
    p_drestore.add_argument("--kms-key-id", default=None, help="Optional AWS KMS key ID/ARN for aws-kms restore.")
    p_drestore.add_argument("--kms-region", default=None, help="AWS region for KMS client (default: us-east-1).")
    p_drestore.add_argument("--kms-endpoint", default=None, help="Custom AWS KMS endpoint URL (e.g. Moto).")
    p_drestore.add_argument("--volume", default=None, help="Target container volume for --mode cold.")
    p_drestore.add_argument("--data-dir", default=None, help="Target host data directory for --mode cold.")
    p_drestore.add_argument("--config-dir", default=None, help="Host config directory containing config.ttl.")
    p_drestore.add_argument(
        "--container", default=None, help="Running Fuseki container to stop/restart during cold restore."
    )
    p_drestore.add_argument("--image", default=None, help="pgfuseki container image for --mode cold.")
    p_drestore.add_argument(
        "--dev", action="store_true", help="Target the local dev container, volume, config, & image."
    )
    p_drestore.add_argument("--url", default=None, help="Fuseki base URL for --mode live.")
    p_drestore.add_argument("--username", default=None, help="HTTP Basic username for --mode live (rw_user/admin).")
    p_drestore.add_argument(
        "--password-ref",
        default=None,
        help="Secret reference for --mode live password (env://VAR or file:///path).",
    )
    p_drestore.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds for --mode live.")
    p_drestore.add_argument("--ca-bundle", default=None, help="Custom CA certificate bundle path for HTTPS.")
    p_drestore.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification.")
    p_drestore.add_argument(
        "--log-format", choices=["text", "json"], default=None, help="Diagnostic log format on stderr."
    )
    p_drestore.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_drestore.add_argument(
        "--dry-run", action="store_true", help="Verify backup and print restore plan without mutating."
    )
    p_drestore.set_defaults(handler=_cmd_data_restore)

    p_dprune = data_sub.add_parser(
        "prune",
        help="Prune expired backups on non-WORM filesystem targets using configured retention.tiers.",
    )
    p_dprune.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    _add_backup_target_args(p_dprune)
    p_dprune.add_argument("--dataset", default=None, help="Optional dataset name filter.")
    p_dprune.add_argument(
        "--verify",
        action="store_true",
        help="Stream-verify payloads (SHA-256 + decompression) before counting backups toward min_keep_per_dataset.",
    )
    p_dprune.add_argument(
        "--log-format", choices=["text", "json"], default=None, help="Diagnostic log format on stderr."
    )
    p_dprune.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dprune.add_argument("--dry-run", action="store_true", help="Report planned deletions without deleting files.")
    p_dprune.set_defaults(handler=_cmd_data_prune)

    p_dlifecycle = data_sub.add_parser(
        "lifecycle-policy",
        help="Generate AWS S3 or Azure Blob Lifecycle Management policy JSON from configured retention.tiers.",
    )
    p_dlifecycle.add_argument("--config", default=None, help="Path to backup config file (.toml, .yaml, or .yml).")
    p_dlifecycle.add_argument(
        "--provider",
        choices=["aws", "azure"],
        default="aws",
        help="Cloud lifecycle policy dialect (default: aws).",
    )
    p_dlifecycle.add_argument("--target-prefix", default=None, help="Optional key prefix filter.")
    p_dlifecycle.add_argument(
        "--azure-container",
        default=None,
        help="Azure Blob container name when --provider azure is selected (default: target.container or 'backups').",
    )
    p_dlifecycle.add_argument(
        "--abort-multipart-days",
        type=int,
        default=7,
        help="Days after initiation to abort incomplete S3 multipart uploads (default: 7).",
    )
    p_dlifecycle.add_argument("--output", default=None, help="Write JSON policy to file instead of stdout.")
    p_dlifecycle.set_defaults(handler=_cmd_data_lifecycle_policy)

    # jena (pinned FUSEKI_VERSION check & bump)
    p_jena = subparsers.add_parser("jena", help="Check and bump pinned Apache Jena / Fuseki version and checksums.")
    p_jena.set_defaults(handler=_make_group_help_handler(p_jena))
    jena_sub = p_jena.add_subparsers(dest="jena_command")
    command_parsers["jena"] = p_jena

    p_jcheck = jena_sub.add_parser("check", help="Compare pinned FUSEKI_VERSION against upstream and OSV advisories.")
    p_jcheck.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_jcheck.add_argument("--timeout", type=float, default=8.0, help="Per-request network timeout in seconds.")
    p_jcheck.set_defaults(handler=_cmd_jena_check)

    p_jbump = jena_sub.add_parser(
        "bump",
        help="Verify and pin a newer or specific official Apache Jena/Fuseki release (`latest` or `X.Y.Z`).",
    )
    p_jbump.add_argument("target", nargs="?", default="latest", help="Target version: 'latest' or 'X.Y.Z'.")
    p_jbump.add_argument("--dry-run", action="store_true", help="Verify upstream release without modifying repo files.")
    p_jbump.add_argument("--timeout", type=float, default=15.0, help="Per-request network timeout in seconds.")
    p_jbump.set_defaults(handler=_cmd_jena_bump)

    p_jrefresh = jena_sub.add_parser("_refresh-cache", help=argparse.SUPPRESS)
    p_jrefresh.add_argument("--timeout", type=float, default=5.0)
    p_jrefresh.set_defaults(handler=_cmd_jena_refresh_cache)

    # help
    p_help = subparsers.add_parser("help", help="Show CLI overview or detailed help for a command.")
    p_help.add_argument("topic", nargs="?", default=None, help="Optional command name to inspect.")
    p_help.set_defaults(handler=lambda a: _cmd_help(a, command_parsers))

    return parser, command_parsers


def main(argv: Sequence[str] | None = None) -> int:
    parser, _command_parsers = build_parser()
    args = parser.parse_args(argv)
    set_runtime_override(args.runtime)
    handler = getattr(args, "handler", None)
    if handler is None:
        print(format_overview_help(collision=detect_pgf_alias_collision()))
        return 0
    rc = int(handler(args))
    if args.command not in {"jena", "help"} and not getattr(args, "json", False):
        with contextlib.suppress(SystemExit):
            maybe_notify_update(find_repo_root())
    return rc


if __name__ == "__main__":
    sys.exit(main())
