"""Repo-local Python development CLI (`uv run pgfuseki`)."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Sequence

from perfectly_good_fuseki.auth import DEFAULT_SHIRO1_ITERATIONS, format_shiro_user_entry, shiro1_sha256_hash
from perfectly_good_fuseki.common import (
    DEFAULT_HEALTH_ENDPOINT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    die,
    find_repo_root,
)
from perfectly_good_fuseki.container import set_runtime_override
from perfectly_good_fuseki.http_client import ping_fuseki, wait_for_healthy
from perfectly_good_fuseki.image import build_image, prune_images, resolve_latest_fuseki_version
from perfectly_good_fuseki.style import status_badge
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pgfuseki",
        description="Repository-local development CLI for the perfectly-good-fuseki container image.",
    )
    parser.add_argument(
        "--runtime",
        choices=["auto", "podman", "docker"],
        default=None,
        help="Container runtime override (default: podman preferred, docker fallback).",
    )

    subparsers = parser.add_subparsers(dest="command")

    # version
    p_ver = subparsers.add_parser("version", help="Show version and git commit provenance.")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ver.set_defaults(handler=_cmd_version)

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

    # auth
    p_auth = subparsers.add_parser("auth", help="Shiro authentication helpers.")
    auth_sub = p_auth.add_subparsers(dest="auth_command")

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
    image_sub = p_image.add_subparsers(dest="image_command")

    p_build = image_sub.add_parser("build", help="Build the container image from Dockerfile.")
    p_build.add_argument("-r", "--release", action="store_true", help="Tag image with exact project version.")
    p_build.add_argument("--for-tests", action="store_true", help="Tag image as <version>-test.")
    p_build.add_argument("--tag", default=None, help="Explicit image tag override.")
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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    set_runtime_override(args.runtime)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    return int(handler(args))


if __name__ == "__main__":
    sys.exit(main())
