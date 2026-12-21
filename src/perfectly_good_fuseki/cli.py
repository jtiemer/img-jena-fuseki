"""Repo-local Python development CLI (`uv run pgfuseki`)."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from perfectly_good_fuseki.auth import DEFAULT_SHIRO1_ITERATIONS, format_shiro_user_entry, shiro1_sha256_hash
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
    return data_load(Path(args.file), dataset=args.dataset, tag=args.tag, runtime=args.runtime, dry_run=args.dry_run)


def _cmd_data_compact(args: argparse.Namespace) -> int:
    return data_compact(dataset=args.dataset, tag=args.tag, runtime=args.runtime, dry_run=args.dry_run)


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
        ("data", "Run lock-safe offline Apache Jena TDB2 CLI tools (query, load, compact)"),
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

    # data (lock-safe offline TDB2 CLI wrappers)
    p_data = subparsers.add_parser("data", help="Lock-safe offline Apache Jena TDB2 CLI wrappers for dev volume.")
    p_data.set_defaults(handler=_make_group_help_handler(p_data))
    data_sub = p_data.add_subparsers(dest="data_command")
    command_parsers["data"] = p_data

    p_dquery = data_sub.add_parser("query", help="Run offline tdb2.tdbquery against the dev TDB2 volume.")
    p_dquery.add_argument("sparql", help="SPARQL query string.")
    p_dquery.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dquery.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dquery.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dquery.set_defaults(handler=_cmd_data_query)

    p_dload = data_sub.add_parser("load", help="Bulk-load an RDF file via offline tdb2.tdbloader.")
    p_dload.add_argument("file", help="Path to RDF file (.nt, .ttl, .nq, etc.) on the host.")
    p_dload.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dload.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dload.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dload.set_defaults(handler=_cmd_data_load)

    p_dcompact = data_sub.add_parser("compact", help="Compact the dev TDB2 dataset offline via tdb2.tdbcompact.")
    p_dcompact.add_argument("--dataset", default="default", help="Dataset directory name (default: default).")
    p_dcompact.add_argument("--tag", default=None, help="Optional image tag override.")
    p_dcompact.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    p_dcompact.set_defaults(handler=_cmd_data_compact)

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
