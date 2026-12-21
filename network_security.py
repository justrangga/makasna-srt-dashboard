"""Network target validation and secret-safe URL formatting for Makasna.

External destinations are denied unless their resolved addresses are globally
routable or explicitly covered by MAKASNA_ALLOWED_NETWORK_CIDRS.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class NetworkTargetError(ValueError):
    """Raised when a URL or host is unsafe for an outbound media process."""


_SAFE_QUERY_KEYS = {"latency", "mode", "pkt_size", "fifo_size", "overrun_nonfatal", "listen", "timeout", "buffer_size", "rw_timeout"}
_CONTROL_CHARS = re.compile(r"[\x00-\x20\x7f]")


def allowed_networks(value: str | None = None):
    raw = os.environ.get("MAKASNA_ALLOWED_NETWORK_CIDRS", "") if value is None else value
    networks = []
    for item in str(raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise NetworkTargetError(f"Invalid allowed network CIDR: {item}") from exc
    return networks


def _is_explicitly_allowed(ip, networks):
    return any(ip.version == net.version and ip in net for net in networks)


def validate_host(host: str, *, networks=None, allow_loopback: bool = False, resolve_dns: bool = True):
    host = str(host or "").strip().strip("[]")
    if not host or len(host) > 253 or _CONTROL_CHARS.search(host) or "%" in host:
        raise NetworkTargetError("A valid destination host is required")
    networks = allowed_networks() if networks is None else networks
    try:
        ip = ipaddress.ip_address(host)
        addresses = [ip]
    except ValueError:
        normalized = host.rstrip(".").encode("idna").decode("ascii").lower()
        if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(".localhost"):
            if allow_loopback:
                return ["127.0.0.1", "::1"]
            raise NetworkTargetError("Loopback destinations are not allowed")
        if not re.fullmatch(r"[a-z0-9.-]+", normalized) or ".." in normalized:
            raise NetworkTargetError("Destination hostname is invalid")
        if not resolve_dns:
            return []
        try:
            records = socket.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise NetworkTargetError("Destination hostname could not be resolved") from exc
        addresses = []
        for record in records:
            try:
                addresses.append(ipaddress.ip_address(record[4][0].split("%", 1)[0]))
            except ValueError:
                continue
        if not addresses:
            raise NetworkTargetError("Destination hostname has no usable address")

    unique = []
    for ip in addresses:
        if ip not in unique:
            unique.append(ip)
    for ip in unique:
        if allow_loopback and ip.is_loopback:
            continue
        if _is_explicitly_allowed(ip, networks):
            continue
        if not ip.is_global:
            raise NetworkTargetError("Private, loopback, link-local, multicast, or reserved destination is not allowed")
    return [str(ip) for ip in unique]


def validate_url(url: str, *, allowed_schemes=None, networks=None, allow_loopback=False, resolve_dns=True):
    raw = str(url or "").strip()
    if not raw or len(raw) > 4096 or _CONTROL_CHARS.search(raw) or "\\" in raw:
        raise NetworkTargetError("URL is empty, too long, or contains invalid characters")
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        allowed = set(allowed_schemes or {"http", "https", "srt", "rtmp", "rtmps", "rtsp", "rtsps", "udp"})
        if scheme not in allowed:
            raise NetworkTargetError(f"URL scheme '{scheme or '(missing)'}' is not allowed")
        if not parsed.hostname:
            raise NetworkTargetError("URL must include a hostname")
        if parsed.fragment:
            raise NetworkTargetError("URL fragments are not allowed")
        # Accessing .port also validates malformed/out-of-range ports.
        port = parsed.port
        if port is not None and not (1 <= port <= 65535):
            raise NetworkTargetError("URL port is invalid")
        validate_host(parsed.hostname, networks=networks, allow_loopback=allow_loopback, resolve_dns=resolve_dns)
        return parsed
    except NetworkTargetError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise NetworkTargetError("URL is malformed") from exc


def redact_url(url: str) -> str:
    """Return a log/API-safe URL with credentials and stream keys removed."""
    raw = str(url or "")
    try:
        parsed = urlsplit(raw)
        if not parsed.scheme or not parsed.hostname:
            return "[redacted-url]" if raw else ""
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        try:
            port = f":{parsed.port}" if parsed.port else ""
        except ValueError:
            port = ""
        query = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            # Query values are private by default: signed URLs often use provider-
            # specific parameter names that cannot be exhaustively enumerated.
            query.append((key, value if key.casefold() in _SAFE_QUERY_KEYS else "[redacted]"))
        # Paths can contain signed media keys as well as ordinary stream names;
        # keep diagnostics useful without returning the path itself.
        path = "/[redacted]" if parsed.path and parsed.path != "/" else parsed.path
        return urlunsplit((parsed.scheme, host + port, path, urlencode(query, safe="[]"), ""))
    except Exception:
        return "[redacted-url]"


def validate_ytdlp_page(url: str):
    parsed = validate_url(url, allowed_schemes={"https"})
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed_domains = ("youtube.com", "youtu.be", "twitch.tv", "dailymotion.com", "vimeo.com")
    if not any(host == domain or host.endswith("." + domain) for domain in allowed_domains):
        raise NetworkTargetError("Only approved public video platform URLs can be resolved")
    return parsed
