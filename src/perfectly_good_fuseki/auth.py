"""Salted password hashing helpers compatible with Apache Shiro `PasswordMatcher`."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

DEFAULT_SHIRO1_ITERATIONS = 500_000
DEFAULT_SALT_BYTES = 16


def shiro1_sha256_hash(
    password: str,
    *,
    iterations: int = DEFAULT_SHIRO1_ITERATIONS,
    salt: bytes | None = None,
) -> str:
    """Generate a `$shiro1$SHA-256$<iterations>$<b64-salt>$<b64-digest>` hash.

    Matches Apache Shiro `SimpleHash` / `Shiro1CryptFormat` verification used by
    `DefaultPasswordService` and `PasswordMatcher`.
    """
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    raw_salt = salt if salt is not None else os.urandom(DEFAULT_SALT_BYTES)
    digest = hashlib.sha256(raw_salt + password.encode("utf-8")).digest()
    for _ in range(iterations - 1):
        digest = hashlib.sha256(digest).digest()
    salt_b64 = base64.b64encode(raw_salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"$shiro1$SHA-256${iterations}${salt_b64}${digest_b64}"


def verify_shiro1_sha256_hash(password: str, encoded: str) -> bool:
    """Verify a plaintext password against a `$shiro1$SHA-256$...` hash string."""
    stripped = encoded.strip().strip('"')
    parts = stripped.split("$")
    if len(parts) != 6 or parts[0] != "" or parts[1] != "shiro1" or parts[2] != "SHA-256":
        return False
    try:
        iterations = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"), validate=True)
    except (ValueError, TypeError):
        return False
    if iterations < 1:
        return False
    candidate = shiro1_sha256_hash(password, iterations=iterations, salt=salt)
    return hmac.compare_digest(candidate, stripped)


def format_shiro_user_entry(
    username: str,
    password: str,
    roles: str = "admin",
    *,
    iterations: int = DEFAULT_SHIRO1_ITERATIONS,
) -> str:
    """Format a ready-to-paste `shiro.ini` `[users]` line with a quoted hash."""
    hashed = shiro1_sha256_hash(password, iterations=iterations)
    clean_roles = ", ".join(r.strip() for r in roles.split(",") if r.strip())
    if clean_roles:
        return f'{username} = "{hashed}", {clean_roles}'
    return f'{username} = "{hashed}"'
