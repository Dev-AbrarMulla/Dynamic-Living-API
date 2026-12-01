"""Security layer: secret redaction, SSRF / upstream allow-list guard, credential vault with failover,
admin authentication and size limits.

Principles
  * The proxy only ever talks to upstreams an operator configured. A request path can never change the host.
  * Secrets never reach logs, the event store, generated patches, PR bodies, or the LLM prompt.
  * Upstream credentials live in the proxy (read from env vars), never in the client and never in the DB.
  * Credential problems are never "repaired": failover only to another configured key in the same group.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Query

# --------------------------------------------------------------------------- redaction
SENSITIVE_KEY = re.compile(
    r"(pass(word|wd)?|secret|token|api[-_]?key|apikey|authorization|auth|cookie|session|"
    r"private[-_]?key|credential|card[-_]?(number|no)|cvv|ssn|iban)", re.I)
SECRET_VALUE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}|xox[abpr]-[A-Za-z0-9\-]{10,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{10,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
REDACTED = "[REDACTED]"


def redact(obj: Any, mask_pii: bool = False, _depth: int = 0) -> Any:
    """Return a copy with secret-looking keys and values replaced. Safe on any JSON-like value."""
    if _depth > 30:
        return "[TRUNCATED]"
    if isinstance(obj, dict):
        return {k: REDACTED if isinstance(k, str) and SENSITIVE_KEY.search(k) and not isinstance(v, (dict, list))
                else redact(v, mask_pii, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, mask_pii, _depth + 1) for v in obj]
    if isinstance(obj, str):
        s = SECRET_VALUE.sub(REDACTED, obj)
        return EMAIL.sub("[EMAIL]", s) if mask_pii else s
    return obj


def for_llm(obj: Any, max_str: int = 80) -> Any:
    """What the model may see: redacted, PII masked, long strings truncated (limits prompt injection)."""
    def trunc(v):
        if isinstance(v, dict):
            return {k: trunc(x) for k, x in v.items()}
        if isinstance(v, list):
            return [trunc(x) for x in v[:5]]
        if isinstance(v, str) and len(v) > max_str:
            return v[:max_str] + "..."
        return v
    return trunc(redact(obj, mask_pii=True))


# --------------------------------------------------------------------------- SSRF / allow-list
class EgressError(ValueError):
    pass


_BAD_PATH = re.compile(r"(\.\.|//|\\|@|://|%2e%2e|%2f|%5c|%40|[\x00-\x1f\x7f])", re.I)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").lower() in ("1", "true", "yes")


def check_ip(ip: str) -> None:
    a = ipaddress.ip_address(ip)
    if _env_flag("HEALER_ALLOW_PRIVATE"):  # local development / tests against 127.0.0.1 only
        return
    if (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved
            or a.is_unspecified or str(a) in ("169.254.169.254", "fd00:ec2::254")):
        raise EgressError(f"address {ip} is not a public address")


def check_upstream_base(url: str) -> str:
    """Validate an operator-configured upstream base URL. Called at registration time."""
    u = urlsplit(url)
    if u.scheme not in ("https", "http"):
        raise EgressError("scheme must be https")
    if u.scheme == "http" and not _env_flag("HEALER_ALLOW_HTTP"):
        raise EgressError("plain http is refused (set HEALER_ALLOW_HTTP=1 for local development)")
    if not u.hostname or u.username or u.password:
        raise EgressError("upstream URL must have a host and no embedded credentials")
    allowed = [h.strip().lower() for h in os.getenv("HEALER_ALLOWED_HOSTS", "").split(",") if h.strip()]
    host = u.hostname.lower()
    if allowed and not any(host == h or (h.startswith("*.") and host.endswith(h[1:])) for h in allowed):
        raise EgressError(f"host {host} is not in HEALER_ALLOWED_HOSTS")
    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror as e:
        raise EgressError(f"cannot resolve {host}") from e
    for info in infos:
        check_ip(info[4][0])
    return url.rstrip("/")


def safe_path(path: str) -> str:
    """A client-supplied path may only add segments under the configured upstream - never a new host."""
    if _BAD_PATH.search(path) or len(path) > 512:
        raise EgressError("path rejected")
    return "/" + path.lstrip("/")


# --------------------------------------------------------------------------- credentials
class CredentialVault:
    """Upstream credentials, by group. Configured with HEALER_CREDENTIALS (JSON); values come from env vars.

    {"maps": [{"alias": "primary",   "env": "MAPS_KEY",   "header": "X-Api-Key"},
              {"alias": "secondary", "env": "MAPS_KEY_2", "header": "X-Api-Key",
               "failover_on": ["credential_expired", "rate_limited"]}]}
    """
    DEFAULT_FAILOVER = ("credential_expired", "rate_limited")

    def __init__(self, config: dict | None = None):
        if config is None:
            raw = os.getenv("HEALER_CREDENTIALS", "")
            config = json.loads(raw) if raw else {}
        self.groups = config
        self.state: dict[str, dict] = {}   # "group/alias" -> {"status": ..., "until": ts}
        self.lock = threading.Lock()

    def _usable(self, group: str, c: dict) -> bool:
        st = self.state.get(f"{group}/{c['alias']}", {})
        if st.get("status") in ("invalid", "revoked", "expired"):
            return False
        return not (st.get("status") == "cooling" and time.time() < st.get("until", 0))

    def headers(self, group: str | None, skip: set[str] = frozenset()) -> tuple[dict, str | None]:
        """Headers for the first usable credential of the group, and its alias."""
        for c in self.groups.get(group or "", []):
            if c["alias"] in skip or not self._usable(group, c):
                continue
            val = os.getenv(c["env"], "")
            if not val:
                continue
            prefix = c.get("prefix", "")
            return {c.get("header", "Authorization"): f"{prefix} {val}".strip()}, c["alias"]
        return {}, None

    def report(self, group: str, alias: str, category: str, retry_after: float | None = None) -> bool:
        """Record a credential problem. Returns True if failover to another credential is allowed."""
        status = {"credential_expired": "expired", "credential_invalid": "invalid",
                  "rate_limited": "cooling"}.get(category)
        if status:
            with self.lock:
                self.state[f"{group}/{alias}"] = {"status": status, "until": time.time() + (retry_after or 60)}
        cfg = next((c for c in self.groups.get(group, []) if c["alias"] == alias), {})
        return category in cfg.get("failover_on", self.DEFAULT_FAILOVER)

    def summary(self) -> dict:
        """Aliases and states only - never values."""
        return {g: [{"alias": c["alias"], "env": c["env"], "configured": bool(os.getenv(c["env"])),
                     "state": self.state.get(f"{g}/{c['alias']}", {}).get("status", "ok")} for c in cs]
                for g, cs in self.groups.items()}


# --------------------------------------------------------------------------- admin auth & limits
ADMIN_TOKEN = os.getenv("HEALER_ADMIN_TOKEN") or secrets.token_urlsafe(24)
if not os.getenv("HEALER_ADMIN_TOKEN"):
    print(f"[security] HEALER_ADMIN_TOKEN not set; generated one for this process: {ADMIN_TOKEN}")

MAX_BODY = int(os.getenv("HEALER_MAX_BODY_BYTES", "262144"))
# hop-by-hop and client identity headers that must never be forwarded upstream
STRIP_HEADERS = {"host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te", "trailer",
                 "transfer-encoding", "upgrade", "authorization", "cookie", "content-length", "x-api-key"}


def require_admin(authorization: str | None = Header(None), token: str | None = Query(None)) -> None:
    supplied = (authorization or "").removeprefix("Bearer ").strip() or (token or "")
    if not hmac.compare_digest(supplied.encode(), ADMIN_TOKEN.encode()):
        raise HTTPException(401, "admin token required")


class RateLimiter:
    """Simple sliding-window limiter, used to cap LLM heal attempts per minute."""

    def __init__(self, per_minute: int):
        self.per_minute, self.hits, self.lock = per_minute, [], threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            now = time.time()
            self.hits = [t for t in self.hits if now - t < 60]
            if len(self.hits) >= self.per_minute:
                return False
            self.hits.append(now)
            return True
