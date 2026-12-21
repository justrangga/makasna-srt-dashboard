"""Central, side-effect-free authorization policy for MediaMTX clients.

The dashboard remains the source of truth for device identities and route grants.
This module deliberately does not implement transport gateways or open sockets.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from werkzeug.security import check_password_hash

# MediaMTX reports the transport protocol for each authorization callback.
# RTMP/RTMPS and RTSP/RTSPS remain distinct grants; enabling one never silently
# grants the other. TLS must be configured separately at the listener/proxy.
SUPPORTED_PROTOCOLS = frozenset({"srt", "rtmp", "rtmps", "rtsp", "rtsps", "hls", "webrtc"})
SUPPORTED_ACTIONS = frozenset({"publish", "read"})


def normalize_protocols(value: Any) -> list[str]:
    """Validate a strict per-device protocol allowlist (no implicit TLS aliases)."""
    if value is None:
        return sorted(SUPPORTED_PROTOCOLS)
    if not isinstance(value, (list, tuple, set)) or not value:
        raise ValueError("At least one supported protocol is required")
    normalized = sorted({str(item).strip().lower() for item in value})
    if any(item not in SUPPORTED_PROTOCOLS for item in normalized):
        raise ValueError("Unsupported media protocol")
    return normalized


def is_expired(expires_at: Any, now: datetime | None = None) -> bool:
    if not expires_at:
        return False
    try:
        parsed = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed <= (now or datetime.now(timezone.utc))
    except (TypeError, ValueError, OverflowError):
        return True


def authorize_client(
    clients: Iterable[dict], *, username: str, password: str,
    route_id: str, action: str, protocol: str,
    now: datetime | None = None,
) -> tuple[bool, dict | None]:
    """Return (allowed, client). Deny by default on malformed or incomplete grants."""
    action = str(action or "").lower()
    protocol = str(protocol or "").lower()
    if (not isinstance(username, str) or not isinstance(password, str)
            or not username or not password or len(username) > 128 or len(password) > 256
            or not isinstance(route_id, str) or not route_id or len(route_id) > 128
            or action not in SUPPORTED_ACTIONS or protocol not in SUPPORTED_PROTOCOLS):
        return False, None
    for client in clients:
        if not isinstance(client, dict) or client.get("username") != username:
            continue
        if client.get("revoked_at") or is_expired(client.get("expires_at"), now):
            return False, None
        try:
            allowed_protocols = normalize_protocols(client.get("protocols"))
        except ValueError:
            return False, None
        if protocol not in allowed_protocols:
            return False, None
        grants = client.get("grants")
        actions = grants.get(route_id, []) if isinstance(grants, dict) else []
        if not isinstance(actions, list) or action not in actions:
            return False, None
        stored_hash = str(client.get("password_hash") or "")
        try:
            valid_password = bool(stored_hash) and check_password_hash(stored_hash, password)
        except (ValueError, TypeError):
            valid_password = False
        return (True, client) if valid_password else (False, None)
    return False, None
