"""Access control for the API, so it can be hosted.

Two tokens, set in the environment before the server starts:

    BIOHIVE_TOKEN        operator: may watch and act (orders, controls, faults, safety stops)
    BIOHIVE_VIEW_TOKEN   optional viewer: may only watch

With neither set the server is in local mode: no login, and it answers only this machine (loopback).
Browsers sign in once (POST /api/login) and get an HttpOnly, SameSite=Strict session cookie that the
WebSocket also carries; scripts may send `Authorization: Bearer <token>` instead. A session is signed
with its role's token, so changing a token signs everyone with that role out.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import time
from dataclasses import dataclass, field
from typing import Literal, Mapping, Optional

Role = Literal["operator", "viewer"]
COOKIE = "biohive_session"
SESSION_S = 12 * 3600
MIN_TOKEN = 16                       # characters; shorter tokens are refused at start
MAX_FAILURES, FAILURE_WINDOW_S = 10, 300.0


@dataclass
class Auth:
    operator: Optional[str] = None
    viewer: Optional[str] = None
    failures: dict[str, list[float]] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Auth":
        a = cls(env.get("BIOHIVE_TOKEN") or None, env.get("BIOHIVE_VIEW_TOKEN") or None)
        if a.viewer and not a.operator:
            raise RuntimeError("BIOHIVE_VIEW_TOKEN needs BIOHIVE_TOKEN as well")
        for name, t in (("BIOHIVE_TOKEN", a.operator), ("BIOHIVE_VIEW_TOKEN", a.viewer)):
            if t is not None and len(t) < MIN_TOKEN:
                raise RuntimeError(f"{name} must be at least {MIN_TOKEN} characters")
        if a.operator and a.operator == a.viewer:
            raise RuntimeError("BIOHIVE_TOKEN and BIOHIVE_VIEW_TOKEN must differ")
        trusted = [h.strip() for h in env.get("FORWARDED_ALLOW_IPS", "").split(",") if h.strip()]
        if not a.enabled and any(not is_loopback(h) for h in trusted):
            # A trusted proxy could claim to be 127.0.0.1 and walk into local mode as the operator.
            raise RuntimeError("FORWARDED_ALLOW_IPS trusts a proxy, so set BIOHIVE_TOKEN: local mode is for this machine only")
        return a

    @property
    def enabled(self) -> bool:
        return self.operator is not None

    def _key(self, role: str) -> Optional[str]:
        return {"operator": self.operator, "viewer": self.viewer}.get(role)

    def role_for_token(self, token: str) -> Optional[Role]:
        # Compare against every token, so the time taken does not say which one nearly matched.
        found: Optional[Role] = None
        for role in ("operator", "viewer"):
            key = self._key(role)
            if key is not None and hmac.compare_digest(_bytes(token), _bytes(key)):
                found = role
        return found

    def issue(self, role: Role, now: Optional[float] = None) -> str:
        expiry = int((time.time() if now is None else now) + SESSION_S)
        body = f"{role}.{expiry}"
        return f"{body}.{_sign(self._key(role) or '', body)}"

    def role_for_session(self, value: Optional[str], now: Optional[float] = None) -> Optional[Role]:
        if not value or value.count(".") != 2:
            return None
        role, expiry, sig = value.split(".")
        key = self._key(role)
        if key is None or session_expiry(value) is None or int(expiry) < (time.time() if now is None else now):
            return None
        good = hmac.compare_digest(_bytes(sig), _sign(key, f"{role}.{expiry}").encode())
        return role if good else None  # type: ignore[return-value]

    def role(self, headers: Mapping[str, str], cookies: Mapping[str, str], client: str = "?") -> Optional[Role]:
        """The caller's role: operator for everyone in local mode, else from a bearer token or a session.
        A wrong bearer token counts toward the same guessing limit as a wrong sign-in."""
        if not self.enabled:
            return "operator"
        bearer = headers.get("authorization", "")
        if bearer[:7].lower() == "bearer ":
            if self.locked_out(client):
                return None
            role = self.role_for_token(bearer[7:].strip())
            if role is None:
                self.failed(client)
            return role
        return self.role_for_session(cookies.get(COOKIE))

    # ------------------------------------------------------------ guessing limit, per client address
    def locked_out(self, client: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        recent = [t for t in self.failures.get(client, []) if now - t < FAILURE_WINDOW_S]
        if recent:
            self.failures[client] = recent
        else:
            self.failures.pop(client, None)
        return len(recent) >= MAX_FAILURES

    def failed(self, client: str, now: Optional[float] = None) -> None:
        self.failures.setdefault(client, []).append(time.time() if now is None else now)
        if len(self.failures) > 10_000:                        # bound memory under a spray of addresses
            self.failures.pop(next(iter(self.failures)))


def _bytes(s: str) -> bytes:
    return s.encode("utf-8", "surrogatepass")        # any text the client sent, without raising


def _sign(key: str, body: str) -> str:
    return hmac.new(_bytes(key), _bytes(body), hashlib.sha256).hexdigest()


def session_expiry(value: Optional[str]) -> Optional[int]:
    """The expiry written in a session value, if it is well formed (the signature is not checked here)."""
    parts = (value or "").split(".")
    if len(parts) != 3 or not (parts[1].isascii() and parts[1].isdigit() and len(parts[1]) <= 12):
        return None
    return int(parts[1])


LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def is_local_host(host_header: Optional[str]) -> bool:
    """Whether the Host header names this machine. A page on another site that rebinds its own name to
    127.0.0.1 still sends its own name here, so local mode refuses it."""
    if not host_header:
        return False
    host = host_header.rsplit(":", 1)[0] if not host_header.endswith("]") else host_header
    return host.lower() in LOCAL_HOSTS


def is_loopback(host: Optional[str]) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
