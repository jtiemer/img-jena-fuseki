"""Resilient stdlib HTTP client and health probes for Apache Jena/Fuseki."""

from __future__ import annotations

import base64
import http.client
import json
import time
from dataclasses import dataclass
from typing import Any

from perfectly_good_fuseki.common import DEFAULT_HEALTH_ENDPOINT


@dataclass(frozen=True)
class FusekiResponse:
    """Captured HTTP response from Fuseki."""

    status: int
    body: str
    headers: dict[str, str]

    def json(self) -> Any:
        return json.loads(self.body) if self.body else {}


def basic_auth_header(username: str, password: str) -> str:
    """Encode an HTTP Basic Authorization header value."""
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
    timeout: float = 15.0,
) -> FusekiResponse | None:
    """Issue an HTTP request to Fuseki; return `FusekiResponse`, or `None` on transport error."""
    req_headers = dict(headers or {})
    if auth is not None:
        req_headers["Authorization"] = basic_auth_header(auth[0], auth[1])
    payload = body.encode("utf-8") if isinstance(body, str) else body

    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return FusekiResponse(status=resp.status, body=raw, headers=resp_headers)
    except (http.client.HTTPException, OSError):
        return None
    finally:
        if conn is not None:
            conn.close()


def ping_fuseki(
    host: str,
    port: int,
    *,
    path: str = DEFAULT_HEALTH_ENDPOINT,
    timeout: float = 3.0,
) -> str | None:
    """Hit `/$/ping` and return the stripped timestamp when HTTP 200, else `None`."""
    resp = http_request(host, port, "GET", path, timeout=timeout)
    if resp is None or resp.status != 200:
        return None
    return resp.body.strip()


def wait_for_healthy(
    host: str,
    port: int,
    *,
    path: str = DEFAULT_HEALTH_ENDPOINT,
    timeout: float = 40.0,
    poll_interval: float = 1.0,
) -> str | None:
    """Poll `/$/ping` until HTTP 200 or `timeout` seconds elapse."""
    deadline = time.monotonic() + timeout
    while True:
        stamp = ping_fuseki(host, port, path=path, timeout=min(3.0, max(0.5, deadline - time.monotonic())))
        if stamp is not None:
            return stamp
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def get_server_status(
    host: str,
    port: int,
    *,
    auth: tuple[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Query `/$/server` and return parsed JSON metadata when HTTP 200, else `None`."""
    resp = http_request(host, port, "GET", "/$/server", auth=auth, timeout=timeout)
    if resp is None or resp.status != 200:
        return None
    try:
        data = resp.json()
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
