#!/usr/bin/env python3
"""
Makasna Live Video Transport Gateway
Route-based live streaming gateway with multi-destination fan-out,
failover policies, real-time SRT/IP telemetry, and process supervision.
"""

import os
import sys
import secrets
import hmac

os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"

import json
import time
import psutil
import requests
import subprocess
import threading
import signal
import re
import shutil
import atexit
import uuid
import logging
import fcntl
import ipaddress
import socket
import struct
import tempfile
import copy
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, timedelta
from functools import wraps
from urllib.parse import urlsplit, parse_qs, unquote
from flask import Flask, render_template, request, jsonify, send_from_directory, session, redirect, url_for, Response
from werkzeug.utils import secure_filename
from access_control import authorize_client, normalize_protocols
from urllib.parse import quote
from network_security import (
    NetworkTargetError, validate_url as validate_network_url, validate_host as validate_network_host,
    validate_ytdlp_page, redact_url, allowed_networks,
)

app = Flask(__name__)
SECRET_KEY = os.environ.get("SECRET_KEY", "")
if len(SECRET_KEY) < 32 or SECRET_KEY.lower() in ("change-me", "replace-with-a-random-value"):
    raise RuntimeError("SECRET_KEY must be configured with at least 32 characters before starting Makasna")
app.secret_key = SECRET_KEY
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "true").lower() in ("1", "true", "yes", "on")
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
app.config["SESSION_IDLE_TIMEOUT_SECONDS"] = 30 * 60
app.config["SESSION_ABSOLUTE_TIMEOUT_SECONDS"] = 12 * 60 * 60
app.config["SESSION_REMEMBER_TIMEOUT_SECONDS"] = 7 * 24 * 60 * 60
DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "admin")
DASHBOARD_PASS = os.environ.get("DASHBOARD_PASS")
if not DASHBOARD_PASS:
    logging.getLogger(__name__).warning("DASHBOARD_PASS is not set; first-run setup will be required.")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Source code stays read-only. Mutable state and logs live outside the source tree.
DATA_DIR = os.path.abspath(os.environ.get("MAKASNA_DATA_DIR") or os.path.join(BASE_DIR, "data"))
LOGS_DIR = os.path.abspath(os.environ.get("MAKASNA_LOG_DIR") or os.path.join(DATA_DIR, "logs"))
os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
os.makedirs(LOGS_DIR, mode=0o750, exist_ok=True)

def _migrate_legacy_state_file(filename):
    """Copy legacy state once; never overwrite an existing destination file."""
    target = os.path.join(DATA_DIR, filename)
    if os.path.lexists(target):
        return
    candidates = (os.path.join(BASE_DIR, filename), os.path.join(BASE_DIR, "data", filename))
    source = next((candidate for candidate in candidates
                   if os.path.isfile(candidate) and os.access(candidate, os.R_OK)
                   and os.path.realpath(candidate) != os.path.realpath(target)), None)
    if not source:
        return
    fd = None
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".legacy-migrate-", dir=DATA_DIR)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out_fp, open(source, "rb") as in_fp:
            fd = None
            shutil.copyfileobj(in_fp, out_fp)
            out_fp.flush()
            os.fsync(out_fp.fileno())
        # Hard-link gives an atomic no-overwrite commit on the same filesystem.
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
    except OSError as exc:
        logging.getLogger(__name__).error("Legacy state migration failed for %s: %s", filename, exc.__class__.__name__)
    finally:
        if fd is not None:
            os.close(fd)
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)

for _legacy_state_name in (
    "auth_config.json", "routes.json", "forwards.json", "events.json",
    "share_links.json", "client_credentials.json", "security_state.sqlite3",
    "security_state.sqlite3-wal", "resource_state.sqlite3", "resource_state.sqlite3-wal",
):
    _migrate_legacy_state_file(_legacy_state_name)

SECURITY_DB_FILE = os.environ.get("MAKASNA_SECURITY_DB") or os.path.join(DATA_DIR, "security_state.sqlite3")
from security import (
    initialize_security_db, login_allowed, record_login_failure, clear_login_failures,
    initialize_resource_db, media_auth_allowed, record_media_auth_failure, clear_media_auth_failures,
    atomic_write_json, safe_tail_file, inspect_sqlite_database, checkpoint_sqlite_database,
    normalize_media_actions,
)
initialize_security_db(SECURITY_DB_FILE)
RESOURCE_DB_FILE = os.environ.get("MAKASNA_RESOURCE_DB") or os.path.join(DATA_DIR, "resource_state.sqlite3")
initialize_resource_db(RESOURCE_DB_FILE)

def _env_int(name, default, minimum=1, maximum=1_000_000):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))

MAX_ROUTES = _env_int("MAKASNA_MAX_ROUTES", 64, 1, 10000)
MAX_DESTINATIONS_PER_ROUTE = _env_int("MAKASNA_MAX_DESTINATIONS_PER_ROUTE", 8, 1, 128)
MAX_VIDEO_BITRATE_KBPS = _env_int("MAKASNA_MAX_VIDEO_BITRATE_KBPS", 25000, 256, 100000)
MAX_AUDIO_BITRATE_KBPS = _env_int("MAKASNA_MAX_AUDIO_BITRATE_KBPS", 512, 32, 2048)
MAX_BUFFER_SIZE_KBPS = _env_int("MAKASNA_MAX_BUFFER_SIZE_KBPS", 100000, 512, 200000)
MAX_ACTIVE_FFMPEG_PROCESSES = _env_int("MAKASNA_MAX_ACTIVE_FFMPEG_PROCESSES", 32, 1, 512)
MAX_CONCURRENT_TRANSCODE_ROUTES = _env_int("MAKASNA_MAX_CONCURRENT_TRANSCODE_ROUTES", 8, 1, 128)
FFMPEG_THREADS_PER_TRANSCODE = _env_int("MAKASNA_FFMPEG_THREADS_PER_TRANSCODE", 2, 1, 16)
FFMPEG_LOG_MAX_BYTES = _env_int("MAKASNA_FFMPEG_LOG_MAX_BYTES", 5 * 1024 * 1024, 65536, 100 * 1024 * 1024)
FFMPEG_LOG_BACKUPS = _env_int("MAKASNA_FFMPEG_LOG_BACKUPS", 3, 1, 10)
_ffmpeg_log_lock = threading.Lock()

from werkzeug.security import generate_password_hash, check_password_hash
import hashlib

# First-run setup: credentials are stored hashed in auth_config.json after the
# operator completes the setup wizard. Until then, env defaults (if any) apply.
AUTH_CONFIG_FILE = os.environ.get("MAKASNA_AUTH_CONFIG_OVERRIDE") or os.path.join(DATA_DIR, "auth_config.json")
_auth_state_lock = threading.Lock()

def _write_auth_config(data):
    with _auth_state_lock:
        atomic_write_json(AUTH_CONFIG_FILE, data, mode=0o600)
    return data

def load_auth_config():
    """Multi-user auth store. Migrates the legacy single-account shape on read."""
    if os.path.exists(AUTH_CONFIG_FILE):
        try:
            with open(AUTH_CONFIG_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("setup_complete"):
                if not isinstance(data.get("users"), list):
                    # legacy single-account file -> migrate
                    if data.get("password_hash"):
                        data["users"] = [{
                            "username": data.get("username", "admin"),
                            "password_hash": data.get("password_hash"),
                            "created_at": data.get("updated_at", now_iso()),
                            "session_version": 1
                        }]
                        data.pop("username", None)
                        data.pop("password_hash", None)
                        return _write_auth_config(data)
                    return None
                if data.get("users"):
                    changed = False
                    for user in data.get("users", []):
                        if isinstance(user, dict) and not isinstance(user.get("session_version"), int):
                            user["session_version"] = 1
                            changed = True
                    if changed:
                        return _write_auth_config(data)
                    return data
        except Exception:
            pass
    return None

def save_auth_config(username, password):
    """Create the initial (first) operator account."""
    data = {
        "users": [{
            "username": username.strip() or "admin",
            "password_hash": generate_password_hash(password),
            "created_at": now_iso(),
            "session_version": 1
        }],
        "setup_complete": True,
        "updated_at": now_iso()
    }
    return _write_auth_config(data)

def find_user(username):
    cfg = load_auth_config()
    if not cfg:
        return None, None
    for u in cfg.get("users", []):
        if u.get("username", "").lower() == str(username).strip().lower():
            return cfg, u
    return cfg, None

def verify_login(username, password):
    cfg, user = find_user(username)
    if not user:
        return False
    return check_password_hash(user.get("password_hash", ""), password)

def get_active_credentials():
    cfg = load_auth_config()
    if cfg:
        users = cfg.get("users", [])
        if users:
            return users[0].get("username", "admin"), users[0].get("password_hash"), True
    return DASHBOARD_USER, DASHBOARD_PASS, False

ROUTES_FILE = os.path.join(DATA_DIR, "routes.json")
ROUTES_LOCK_FILE = ROUTES_FILE + ".lock"
LEGACY_FORWARDS_FILE = os.path.join(DATA_DIR, "forwards.json")
EVENTS_FILE = os.path.join(DATA_DIR, "events.json")
SHARE_LINKS_FILE = os.path.join(DATA_DIR, "share_links.json")
SHARE_LINKS_LOCK_FILE = SHARE_LINKS_FILE + ".lock"
_share_links_thread_lock = threading.Lock()
CLIENT_CREDENTIALS_FILE = os.environ.get("MAKASNA_CLIENT_CREDENTIALS_FILE") or os.path.join(DATA_DIR, "client_credentials.json")
CLIENT_CREDENTIALS_LOCK_FILE = CLIENT_CREDENTIALS_FILE + ".lock"
SRT_GATEWAY_FILE = os.environ.get("MAKASNA_SRT_GATEWAY_FILE") or os.path.join(DATA_DIR, "srt_gateway.json")
SRT_GATEWAY_LOCK_FILE = SRT_GATEWAY_FILE + ".lock"
SRT_GATEWAY_STATUS_FILE = os.environ.get("MAKASNA_SRT_GATEWAY_STATUS_FILE") or os.path.join(DATA_DIR, "srt_gateway_status.json")
_srt_gateway_lock = threading.Lock()
SRT_GATEWAY_PORT_MIN = _env_int("MAKASNA_SRT_GATEWAY_PORT_MIN", 10001, 1024, 65535)
SRT_GATEWAY_PORT_MAX = _env_int("MAKASNA_SRT_GATEWAY_PORT_MAX", 11999, SRT_GATEWAY_PORT_MIN, 65535)
REMOTE_PROD_FILE = os.environ.get("MAKASNA_REMOTE_PROD_FILE") or os.path.join(DATA_DIR, "remote_prod_ports.json")
REMOTE_PROD_LOCK_FILE = REMOTE_PROD_FILE + ".lock"
REMOTE_PROD_STATUS_FILE = os.environ.get("MAKASNA_REMOTE_PROD_STATUS_FILE") or os.path.join(DATA_DIR, "remote_prod_status.json")
_remote_prod_lock = threading.Lock()
REMOTE_PROD_IN_MIN = _env_int("MAKASNA_REMOTE_PROD_IN_MIN", 12001, 1024, 65535)
REMOTE_PROD_IN_MAX = _env_int("MAKASNA_REMOTE_PROD_IN_MAX", 12100, REMOTE_PROD_IN_MIN, 65535)
REMOTE_PROD_OUT_MIN = _env_int("MAKASNA_REMOTE_PROD_OUT_MIN", 12101, 1024, 65535)
REMOTE_PROD_OUT_MAX = _env_int("MAKASNA_REMOTE_PROD_OUT_MAX", 12200, REMOTE_PROD_OUT_MIN, 65535)
TV_POOL_PORT_MIN = _env_int("MAKASNA_TV_POOL_PORT_MIN", 13001, 1024, 65535)
TV_POOL_PORT_MAX = _env_int("MAKASNA_TV_POOL_PORT_MAX", 13020, TV_POOL_PORT_MIN, 65535)
_client_credentials_thread_lock = threading.Lock()
os.makedirs(LOGS_DIR, mode=0o750, exist_ok=True)
# Rotating Audit & System Loggers
AUDIT_LOG_FILE = os.path.join(LOGS_DIR, "system_audit.log")
audit_handler = RotatingFileHandler(AUDIT_LOG_FILE, maxBytes=10*1024*1024, backupCount=5, encoding="utf-8")
audit_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logger = logging.getLogger("makasna_gateway")
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(audit_handler)

MEDIAMTX_API = os.environ.get("MEDIAMTX_API", "http://127.0.0.1:9997")
MEDIAMTX_CONF = os.environ.get("MEDIAMTX_CONF", "/etc/mediamtx/mediamtx.yml")
MEDIAMTX_AUTH_SECRET = os.environ.get("MEDIAMTX_AUTH_SECRET", "")
try:
    MEDIAMTX_ALLOWED_PROTOCOLS = set(normalize_protocols([p.strip() for p in os.environ.get("MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS", "srt,rtmp,rtmps,rtsp,rtsps,hls,webrtc").split(",") if p.strip()]))
except ValueError as exc:
    raise RuntimeError("MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS contains an unsupported protocol") from exc
if not MEDIAMTX_AUTH_SECRET:
    logger.error("MEDIAMTX_AUTH_SECRET is not set; external MediaMTX authentication will fail closed")

# Multi-worker Gunicorn coordination:
# Gunicorn runs multiple threaded workers (`--workers 3 --threads 4 --worker-class gthread`)
# so slow /hls blocking reloads never stall polling. One worker holds supervisor.lock
# as the process-management leader and serves internal RPC over a Unix domain socket
# so all workers share one authoritative view of active routes, SLS stats, and events.
IS_SUPERVISOR_LEADER = False
_leader_init_lock = threading.Lock()
_route_ops_lock = threading.Lock()
_SUPERVISOR_SOCK_PATH = os.environ.get("MAKASNA_SUPERVISOR_SOCK") or os.path.join(
    tempfile.gettempdir(),
    f"makasna_sup_{hashlib.sha1(os.path.abspath(BASE_DIR).encode('utf-8')).hexdigest()[:12]}.sock",
)

# Global active processes & telemetry state
# route_id -> {
#   "proc": subprocess.Popen,
#   "started_at": float,
#   "active_source": "primary" | "secondary",
#   "log_file": str,
#   "stats": dict,
#   "status": str
# }
active_routes = {}
active_routes_lock = threading.Lock()
events_lock = threading.Lock()
_SUPERVISOR_STOP = threading.Event()
_SUPERVISOR_THREAD = None
_IPC_THREAD = None

# Failover policies
FAILOVER_POLICIES = ("auto_failover", "manual", "maintain_primary", "maintain_stability", "manual_switchback")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _sock_send_msg(sock, obj):
    raw = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack("!I", len(raw)) + raw)


def _sock_recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("IPC socket closed")
        buf.extend(chunk)
    return bytes(buf)


def _sock_recv_msg(sock):
    header = _sock_recv_exact(sock, 4)
    (length,) = struct.unpack("!I", header)
    if length > 16 * 1024 * 1024:
        raise ValueError("IPC message too large")
    body = _sock_recv_exact(sock, length)
    return json.loads(body.decode("utf-8"))


_events_cache = None
_events_dirty = False


def _ensure_events_loaded():
    global _events_cache
    if _events_cache is None:
        if os.path.exists(EVENTS_FILE):
            try:
                with open(EVENTS_FILE, "r") as f:
                    loaded = json.load(f)
                    _events_cache = loaded if isinstance(loaded, list) else []
            except Exception:
                _events_cache = []
        else:
            _events_cache = []


def _local_log_event(route_id, route_name, event_type, message, level="info"):
    global _events_dirty
    entry = {
        "id": str(uuid.uuid4())[:8],
        "timestamp": now_iso(),
        "route_id": route_id,
        "route_name": route_name,
        "type": event_type,
        "message": message,
        "level": level
    }
    with events_lock:
        _ensure_events_loaded()
        _events_cache.insert(0, entry)
        if len(_events_cache) > 500:
            del _events_cache[500:]
        _events_dirty = True

    # Persist directly to system audit log file
    try:
        log_line = f"[{route_name}] [{event_type}] {message}"
        if level == "error":
            logger.error(log_line)
        elif level == "warning":
            logger.warning(log_line)
        else:
            logger.info(log_line)
    except Exception:
        pass


def _local_get_events(limit=100):
    with events_lock:
        _ensure_events_loaded()
        return list(_events_cache[:limit])


def _local_clear_events():
    global _events_cache, _events_dirty
    with events_lock:
        _events_cache = []
        _events_dirty = True
        try:
            atomic_write_json(EVENTS_FILE, [], mode=0o600)
            _events_dirty = False
        except Exception:
            pass


def log_event(route_id, route_name, event_type, message, level="info"):
    if IS_SUPERVISOR_LEADER:
        _local_log_event(route_id, route_name, event_type, message, level=level)
        return
    try:
        _rpc_call("log_event", {
            "route_id": route_id,
            "route_name": route_name,
            "event_type": event_type,
            "message": message,
            "level": level,
        }, timeout=5.0)
    except Exception:
        _local_log_event(route_id, route_name, event_type, message, level=level)


def flush_events_to_disk():
    global _events_dirty
    with events_lock:
        if _events_dirty and _events_cache is not None:
            try:
                atomic_write_json(EVENTS_FILE, _events_cache, mode=0o600)
                _events_dirty = False
            except Exception:
                pass


_routes_cache = None
_routes_cache_mtime = None
_routes_lock = threading.Lock()


def load_routes():
    global _routes_cache, _routes_cache_mtime
    with _routes_lock:
        if os.path.exists(ROUTES_FILE):
            try:
                st = os.stat(ROUTES_FILE)
                mtime = (st.st_mtime_ns, st.st_size)
                if _routes_cache is not None and _routes_cache_mtime == mtime:
                    return copy.deepcopy(_routes_cache)
                with open(ROUTES_FILE, "r") as f:
                    _routes_cache = json.load(f)
                _routes_cache_mtime = mtime
                return copy.deepcopy(_routes_cache)
            except Exception:
                return copy.deepcopy(_routes_cache) if _routes_cache is not None else []
        _routes_cache = None
        _routes_cache_mtime = None
    # If legacy forwards.json exists and routes.json doesn't, migrate
    if os.path.exists(LEGACY_FORWARDS_FILE):
        try:
            with open(LEGACY_FORWARDS_FILE, "r") as f:
                legacy = json.load(f)
            routes = []
            for item in legacy:
                rid = item.get("id") or str(uuid.uuid4())[:8]
                dest_url = item.get("destination", "")
                route = {
                    "id": rid,
                    "name": item.get("name", f"Route {rid}"),
                    "enabled": bool(item.get("enabled", True)),
                    "failover_policy": "auto_failover",
                    "active_source": "primary",
                    "primary_source": {
                        "type": "local_stream" if not item.get("source", "").startswith(("srt://", "udp://", "rtmp://")) else "srt_caller",
                        "stream_id": item.get("source", "live"),
                        "address": "127.0.0.1",
                        "port": 8890,
                        "latency": 200,
                        "passphrase": ""
                    },
                    "secondary_source": {
                        "enabled": False,
                        "type": "srt_listener",
                        "stream_id": f"{item.get('source', 'live')}_backup",
                        "address": "0.0.0.0",
                        "port": 12101,
                        "latency": 200,
                        "passphrase": ""
                    },
                    "destinations": [
                        {
                            "id": "dest-1",
                            "label": "Production Output",
                            "type": "rtmp" if "rtmp" in dest_url else "srt_caller" if "srt" in dest_url else "udp",
                            "url": dest_url,
                            "mode": item.get("mode", "copy"),
                            "video_bitrate": int(item.get("video_bitrate", 4500)),
                            "max_bitrate": int(item.get("max_bitrate", 5000)),
                            "buffer_size": int(item.get("buffer_size", 9000)),
                            "audio_bitrate": int(item.get("audio_bitrate", 160)),
                            "encoder_preset": item.get("encoder_preset", "veryfast"),
                            "audio_track": int(item.get("audio_index", 0))
                        }
                    ],
                    "created_at": now_iso(),
                    "updated_at": now_iso()
                }
                routes.append(route)
            save_routes(routes)
            return routes
        except Exception:
            return []
    return []


def save_routes(routes):
    global _routes_cache, _routes_cache_mtime
    with _routes_lock:
        lock_fp = open(ROUTES_LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX)
            atomic_write_json(ROUTES_FILE, routes, mode=0o600)
            _routes_cache = copy.deepcopy(routes)
            try:
                st = os.stat(ROUTES_FILE)
                _routes_cache_mtime = (st.st_mtime_ns, st.st_size)
            except Exception:
                _routes_cache_mtime = None
        finally:
            try:
                fcntl.flock(lock_fp, fcntl.LOCK_UN)
            except Exception:
                pass
            lock_fp.close()


def _mutate_routes(mutator):
    """Cross-process atomic read-modify-write for routes.json."""
    global _routes_cache, _routes_cache_mtime
    with _routes_lock:
        lock_fp = open(ROUTES_LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX)
            if os.path.exists(ROUTES_FILE):
                with open(ROUTES_FILE, "r") as f:
                    routes = json.load(f)
            else:
                routes = []
            result = mutator(routes)
            atomic_write_json(ROUTES_FILE, routes, mode=0o600)
            _routes_cache = copy.deepcopy(routes)
            try:
                st = os.stat(ROUTES_FILE)
                _routes_cache_mtime = (st.st_mtime_ns, st.st_size)
            except Exception:
                _routes_cache_mtime = None
            return routes, result
        finally:
            try:
                fcntl.flock(lock_fp, fcntl.LOCK_UN)
            except Exception:
                pass
            lock_fp.close()


def get_route(route_id):
    routes = load_routes()
    for r in routes:
        if r["id"] == route_id:
            return r
    return None


def _validate_operator_session():
    """Validate account existence, revocation version, idle and absolute expiry."""
    if not session.get("logged_in"):
        return False
    username = session.get("username", "")
    _, user = find_user(username)
    if not user:
        session.clear()
        return False
    try:
        if int(session.get("auth_version", -1)) != int(user.get("session_version", 1)):
            session.clear()
            return False
        now = time.time()
        issued = float(session.get("auth_issued_at", 0))
        last_seen = float(session.get("auth_last_seen", 0))
        remembered = bool(session.get("remember_session"))
        absolute_limit = (app.config["SESSION_REMEMBER_TIMEOUT_SECONDS"] if remembered
                          else app.config["SESSION_ABSOLUTE_TIMEOUT_SECONDS"])
        if not issued or not last_seen or now - issued > absolute_limit or now - last_seen > app.config["SESSION_IDLE_TIMEOUT_SECONDS"]:
            session.clear()
            return False
        session["auth_last_seen"] = now
        session.modified = True
        return True
    except (TypeError, ValueError, OverflowError):
        session.clear()
        return False


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not load_auth_config():
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Setup required", "setup_required": True}), 403
            return redirect(url_for("first_run_setup"))
        if _validate_operator_session():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return redirect(url_for("login"))
    return wrapped


# =========================================================================
# Client identities and MediaMTX external authorization
# =========================================================================
def _read_client_store_unlocked():
    if not os.path.exists(CLIENT_CREDENTIALS_FILE):
        return {"version": 1, "clients": []}
    try:
        with open(CLIENT_CREDENTIALS_FILE, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if not isinstance(data, dict) or not isinstance(data.get("clients"), list):
            raise ValueError("invalid client credential store")
        return data
    except Exception as exc:
        logger.error("Client credential store could not be read; authorization will fail closed: %s", exc)
        return None

def _write_client_store_unlocked(data):
    directory = os.path.dirname(CLIENT_CREDENTIALS_FILE) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    atomic_write_json(CLIENT_CREDENTIALS_FILE, data, mode=0o600)

def _mutate_client_store(mutator):
    os.makedirs(os.path.dirname(CLIENT_CREDENTIALS_FILE) or ".", exist_ok=True)
    with _client_credentials_thread_lock:
        lock_fd = os.open(CLIENT_CREDENTIALS_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = _read_client_store_unlocked()
            if data is None:
                raise RuntimeError("Client credential store is unavailable; refusing authorization changes")
            result = mutator(data)
            _write_client_store_unlocked(data)
            return result
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

def _route_media_path(route_id, suffix):
    """Build a stable, MediaMTX-safe path owned by one Makasna route."""
    rid = str(route_id or "").strip()
    if rid.startswith("route_"):
        rid = rid[6:]
    rid = re.sub(r"[^A-Za-z0-9_-]", "_", rid)[:80] or "unknown"
    return f"route_{rid}_{suffix}"


def _route_ingest_path(route_id, source_slot="primary"):
    slot = "secondary" if str(source_slot).lower() in ("secondary", "standby") else "primary"
    return _route_media_path(route_id, f"ingest_{slot}")


def _route_egress_path(route_id, destination_index):
    try:
        index = max(1, int(destination_index) + 1)
    except (TypeError, ValueError):
        index = 1
    return _route_media_path(route_id, f"egress_{index}")


def _provision_passphrase_gateway_endpoint(route_id, route_name, slot, passphrase, requested_port=None):
    """Ensure a dedicated SRT passphrase listener endpoint exists in srt_gateway.json."""
    phrase = re.sub(r"[^A-Za-z0-9_-]", "", str(passphrase or ""))[:79]
    if len(phrase) < 10:
        phrase = secrets.token_urlsafe(24)[:32]
    media_path = _route_ingest_path(route_id, slot)
    label = f"{route_name} ({slot.capitalize()})"[:80]

    def _upsert(store):
        entries = store.setdefault("endpoints", [])
        bounds = _srt_gateway_port_ranges()["publish"]
        existing = next(
            (e for e in entries
             if e.get("route_id") == route_id
             and e.get("direction") == "publish"
             and e.get("media_path") == media_path
             and not e.get("revoked_at")),
            None,
        )
        if existing:
            existing["passphrase"] = phrase
            existing["enabled"] = True
            existing["name"] = label
            return copy.deepcopy(existing)
        used = {int(e.get("port")) for e in entries if str(e.get("port", "")).isdigit()}
        if requested_port and bounds["min"] <= int(requested_port) <= bounds["max"] and int(requested_port) not in used:
            port = int(requested_port)
        else:
            port = next((p for p in range(bounds["min"], bounds["max"] + 1) if p not in used), None)
        if port is None:
            raise OverflowError("No free dedicated gateway publish ports")
        ep = {
            "id": uuid.uuid4().hex,
            "name": label,
            "direction": "publish",
            "route_id": route_id,
            "media_path": media_path,
            "port": port,
            "passphrase": phrase,
            "enabled": True,
            "created_at": now_iso(),
            "revoked_at": None,
        }
        entries.append(ep)
        return copy.deepcopy(ep)

    return _mutate_srt_gateway(_upsert)


def _provision_read_gateway_endpoint(route_id, route_name, dest_idx, label_suffix, passphrase, requested_port=None, audio_mode="multitrack", allow_no_passphrase=False):
    """Ensure a dedicated SRT read listener endpoint exists in srt_gateway.json."""
    raw_phrase = str(passphrase or "").strip()
    if allow_no_passphrase and not raw_phrase:
        phrase = ""
    else:
        phrase = re.sub(r"[^A-Za-z0-9_-]", "", raw_phrase)[:79]
        if len(phrase) < 10:
            phrase = secrets.token_urlsafe(24)[:32]
    media_path = _route_egress_path(route_id, dest_idx)
    label = f"{route_name} ({label_suffix})"[:80]
    norm_audio = "single_stereo" if str(audio_mode or "multitrack").lower() in ("single_stereo", "stereo", "single") else "multitrack"

    def _upsert(store):
        entries = store.setdefault("endpoints", [])
        bounds = _srt_gateway_port_ranges()["read"]
        existing = next(
            (e for e in entries
             if e.get("route_id") == route_id
             and e.get("direction") == "read"
             and e.get("media_path") == media_path
             and not e.get("revoked_at")),
            None,
        )
        if existing:
            existing["passphrase"] = phrase
            existing["enabled"] = True
            existing["name"] = label
            existing["audio_mode"] = norm_audio
            if requested_port and 1024 <= int(requested_port) <= 65535:
                used_other = {int(e.get("port")) for e in entries if e is not existing and str(e.get("port", "")).isdigit()}
                if int(requested_port) not in used_other:
                    existing["port"] = int(requested_port)
            return copy.deepcopy(existing)
        used = {int(e.get("port")) for e in entries if str(e.get("port", "")).isdigit()}
        if requested_port and 1024 <= int(requested_port) <= 65535 and int(requested_port) not in used:
            port = int(requested_port)
        else:
            port = next((p for p in range(bounds["min"], bounds["max"] + 1) if p not in used), None)
        if port is None:
            raise OverflowError("No free dedicated gateway read ports")
        ep = {
            "id": uuid.uuid4().hex,
            "name": label,
            "direction": "read",
            "route_id": route_id,
            "media_path": media_path,
            "port": port,
            "passphrase": phrase,
            "audio_mode": norm_audio,
            "enabled": True,
            "created_at": now_iso(),
            "revoked_at": None,
        }
        entries.append(ep)
        return copy.deepcopy(ep)

    return _mutate_srt_gateway(_upsert)


def _provision_route_destination_gateways(route_obj):
    """Auto-provision SRT read listener endpoints for srt_passphrase, ip_port_only, and tv_pool outputs."""
    rid = route_obj["id"]
    rname = route_obj.get("name", rid)
    changed = False
    for idx, dest in enumerate(route_obj.get("destinations") or []):
        dtype = dest.get("type", "")
        if dtype not in ("srt_passphrase", "ip_port_only", "tv_pool"):
            continue
        suffix = dest.get("label") or ("TV Pool" if dtype == "tv_pool" else f"Out {idx + 1}")
        req_port = int(dest.get("port") or 0) or None
        amode = "multitrack" if dest.get("audio_channel_map", "all") == "all" else "single_stereo"
        allow_none = dtype in ("ip_port_only", "tv_pool")
        raw_pass = "" if dtype == "ip_port_only" else dest.get("passphrase")
        try:
            ep = _provision_read_gateway_endpoint(rid, rname, idx, suffix, raw_pass, requested_port=req_port, audio_mode=amode, allow_no_passphrase=allow_none)
            dest["port"] = ep["port"]
            dest["passphrase"] = ep["passphrase"]
            dest["stream_id"] = ""
            dest["gateway_endpoint_id"] = ep["id"]
            changed = True
        except Exception as exc:
            logger.warning("Could not auto-provision %s output port for %s dest %d: %s", dtype, rid, idx, exc)
    if changed:
        def _persist(routes):
            for item in routes:
                if item["id"] == rid:
                    item["destinations"] = copy.deepcopy(route_obj["destinations"])
                    break
        _mutate_routes(_persist)


def _route_path_aliases(route):
    aliases = set()
    rid = str(route.get("id", "")).strip()
    if rid:
        aliases.update((rid, rid if rid.startswith("route_") else f"route_{rid}"))
        primary = route.get("primary_source") or {}
        if primary.get("type") == "srt_listener":
            aliases.add(_route_ingest_path(rid, "primary"))
        secondary = route.get("secondary_source") or {}
        if secondary.get("enabled") and secondary.get("type") == "srt_listener":
            aliases.add(_route_ingest_path(rid, "secondary"))
    for key in ("primary_source", "secondary_source"):
        source = route.get(key) or {}
        sid = str(source.get("stream_id", "")).strip()
        if sid and sid not in ("live", "MAKASNA"):
            aliases.add(sid)
            if sid.startswith(("publish:", "read:")):
                aliases.add(sid.split(":", 1)[1])
        stream_key = str(source.get("stream_key", "")).strip()
        if source.get("type") in ("rtmp_server", "rtmp_ingest") and not stream_key:
            stream_key = sid
        if stream_key:
            aliases.add(f"live/{stream_key}")
    for idx, dest in enumerate(route.get("destinations", []) or []):
        dest = dest or {}
        sid = str(dest.get("stream_id", "")).strip()
        if sid:
            aliases.add(sid)
        if dest.get("type") == "srt_listener":
            aliases.add(_route_egress_path(rid, idx))
    return {item for item in aliases if item and len(item) <= 255 and not any(ch in item for ch in "\r\n\x00")}


def _route_action_paths(route, action):
    """Return only MediaMTX paths that belong to this route and action."""
    paths = set()
    rid = str(route.get("id", "")).strip()
    if action == "publish":
        sources = [("primary", route.get("primary_source") or {})]
        secondary = route.get("secondary_source") or {}
        if secondary.get("enabled"):
            sources.append(("secondary", secondary))
        for slot, source in sources:
            stype = source.get("type")
            sid = str(source.get("stream_id", "")).strip()
            if stype == "srt_listener" and rid:
                # Public SRT publishers now enter through MediaMTX, never a raw FFmpeg listener.
                paths.add(_route_ingest_path(rid, slot))
            elif stype == "local_stream" and sid:
                paths.add(sid.split(":", 1)[1] if sid.startswith(("read:", "publish:")) else sid)
            elif stype in ("rtmp_server", "rtmp_ingest", "rtsp_server", "rtsp_ingest"):
                key = str(source.get("stream_key") or source.get("path") or sid).strip()
                if key:
                    paths.add(key.lstrip("/"))
                    if stype in ("rtmp_server", "rtmp_ingest"):
                        paths.add(f"live/{key}")
    elif action == "read":
        if rid:
            # Stable route path is the common read path for SRT, RTMP and RTSP clients.
            paths.add(rid if rid.startswith("route_") else f"route_{rid}")
        for idx, dest in enumerate(route.get("destinations", []) or []):
            dest = dest or {}
            dtype = str(dest.get("type", "")).lower()
            sid = str(dest.get("stream_id", "") or dest.get("path", "")).strip()
            if dtype in ("srt_local", "rtmp", "rtmp_client", "rtsp", "rtsp_client") and sid:
                paths.add(sid.lstrip("/"))
            elif dtype == "srt_listener" and rid:
                # Legacy listener destinations are migrated to per-route MediaMTX paths.
                paths.add(_route_egress_path(rid, idx))
    return {item for item in paths if item and len(item) <= 255 and not any(ch in item for ch in "\r\n\x00")}

def _client_public_view(client):
    view = {k: client.get(k) for k in ("id", "name", "username", "grants", "protocols", "created_at", "expires_at", "revoked_at")}
    view["expired"] = _client_is_expired(client)
    return view

def _client_is_expired(client):
    raw = client.get("expires_at")
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= datetime.now(timezone.utc)
    except Exception:
        return True

def _kick_client_sessions(client):
    endpoints = {
        "srt": ("srt/conns", "srtconns"), "rtmp": ("rtmp/conns", "rtmpconns"),
        "rtmps": ("rtmps/conns", "rtmpsconns"), "rtsp": ("rtsp/conns", "rtspconns"),
        "rtsps": ("rtsps/conns", "rtspsconns"), "webrtc": ("webrtc/sessions", "webrtcsessions"),
        "hls": ("hls/sessions", "hlssessions"),
    }
    kicked = 0
    for item in client.get("sessions", []) or []:
        protocol = str(item.get("protocol", "")).lower()
        session_id = str(item.get("id", ""))
        endpoint_pair = endpoints.get(protocol)
        if not endpoint_pair or not session_id or len(session_id) > 128:
            continue
        try:
            response = requests.post(f"{MEDIAMTX_API}/v3/{endpoint_pair[0]}/kick/{session_id}", timeout=2.0)
            if response.status_code == 404:
                response = requests.post(f"{MEDIAMTX_API}/v3/{endpoint_pair[1]}/kick/{session_id}", timeout=2.0)
            if response.status_code < 300:
                kicked += 1
        except Exception:
            logger.warning("Could not kick a revoked client session (protocol=%s)", protocol)
    return kicked

# =========================================================================
# System & SRT Metrics
# =========================================================================
_last_net = None
_last_net_time = 0

def _as_bounded_int(value, field, minimum, maximum, default):
    candidate = default if value in (None, "") else value
    if isinstance(candidate, bool) or (isinstance(candidate, float) and not candidate.is_integer()):
        raise ValueError(f"{field} must be an integer")
    try:
        parsed = int(candidate)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field} must be an integer")
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return parsed

def validate_route_resource_limits(route_data, existing_routes=None, creating=False):
    """Validate route schema and resource-affecting settings before persistence/start."""
    if not isinstance(route_data, dict):
        raise ValueError("Route configuration must be an object")
    existing_routes = existing_routes or []
    route_name = route_data.get("name")
    if route_name is not None and (not isinstance(route_name, str) or len(route_name.strip()) > 120 or re.search(r"[\x00-\x1f]", route_name)):
        raise ValueError("Route name must be plain text up to 120 characters")
    if route_data.get("failover_policy") is not None and str(route_data.get("failover_policy")) not in FAILOVER_POLICIES:
        raise ValueError("Failover policy is not supported")
    if creating and len(existing_routes) >= MAX_ROUTES:
        raise ValueError(f"Route limit reached ({MAX_ROUTES})")
    destinations = route_data.get("destinations", [])
    if not isinstance(destinations, list):
        raise ValueError("destinations must be a list")
    if len(destinations) > MAX_DESTINATIONS_PER_ROUTE:
        raise ValueError(f"A route may have at most {MAX_DESTINATIONS_PER_ROUTE} destinations")
    for index, dest in enumerate(destinations):
        if not isinstance(dest, dict):
            raise ValueError(f"Destination {index + 1} is invalid")
        for field in ("type", "label", "url", "address", "stream_id", "passphrase", "rtmp_url", "stream_key", "mode", "video_mode", "audio_mode", "audio_codec", "video_codec", "encoder_preset", "audio_channel_map", "scale", "fps"):
            if field in dest and not isinstance(dest[field], str):
                raise ValueError(f"Destination {index + 1}: {field} must be text")
        label = str(dest.get("label", ""))
        if len(label) > 80 or re.search(r"[\x00-\x1f]", label):
            raise ValueError(f"Destination {index + 1}: label must be plain text up to 80 characters")
        if str(dest.get("type", "srt_caller")) not in {"srt_caller", "srt_listener", "srt_local", "srt_passphrase", "ip_port_only", "tv_pool", "rtmp", "udp"}:
            raise ValueError(f"Destination {index + 1}: destination type is not supported")
        sid = str(dest.get("stream_id", ""))
        if len(sid) > 512 or re.search(r"[\s\x00-\x1f&?#=%]", sid):
            raise ValueError(f"Destination {index + 1}: stream ID contains unsupported characters")
        stream_key = str(dest.get("stream_key", ""))
        if stream_key and (len(stream_key) > 256 or not re.fullmatch(r"[A-Za-z0-9._~/-]+", stream_key) or ".." in stream_key.split("/")):
            raise ValueError(f"Destination {index + 1}: stream key contains unsupported characters")
        passphrase = str(dest.get("passphrase", ""))
        if passphrase and (not re.fullmatch(r"[A-Za-z0-9._~-]{10,79}", passphrase)):
            raise ValueError(f"Destination {index + 1}: SRT passphrase must be 10–79 characters without control characters")
        video = _as_bounded_int(dest.get("video_bitrate"), "video_bitrate", 64, MAX_VIDEO_BITRATE_KBPS, 4500)
        maximum = _as_bounded_int(dest.get("max_bitrate"), "max_bitrate", 64, MAX_VIDEO_BITRATE_KBPS, min(max(video, 5000), MAX_VIDEO_BITRATE_KBPS))
        _as_bounded_int(dest.get("buffer_size"), "buffer_size", 128, MAX_BUFFER_SIZE_KBPS, 9000)
        _as_bounded_int(dest.get("audio_bitrate"), "audio_bitrate", 32, MAX_AUDIO_BITRATE_KBPS, 192)
        _as_bounded_int(dest.get("latency"), "destination latency", 20, 5000, 200)
        if dest.get("port") not in (None, "", 0, "0"):
            _as_bounded_int(dest.get("port"), "destination port", 1, 65535, 9000)
        if maximum < video:
            raise ValueError(f"Destination {index + 1}: max_bitrate cannot be lower than video_bitrate")
        video_mode = str(dest.get("video_mode", dest.get("mode", "copy"))).lower()
        audio_mode = str(dest.get("audio_mode", dest.get("audio_codec", "copy"))).lower()
        if video_mode not in {"copy", "transcode"}:
            raise ValueError(f"Destination {index + 1}: unsupported video mode")
        if audio_mode not in {"copy", "aac"}:
            raise ValueError(f"Destination {index + 1}: unsupported audio mode")
        if str(dest.get("video_codec", "libx264")) not in {"libx264", "libx265"}:
            raise ValueError(f"Destination {index + 1}: video codec is not allowed")
        if str(dest.get("encoder_preset", "veryfast")) not in {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"}:
            raise ValueError(f"Destination {index + 1}: encoder preset is not allowed")
        channel_map = str(dest.get("audio_channel_map", "all"))
        allowed_maps = {"all", "track_1", "track_2", "track_3", "ch1_ch2", "ch3_ch4", "ch5_ch6", "ch7_ch8", "ch1_mono", "ch2_mono", "ch3_mono", "ch4_mono"}
        if channel_map not in allowed_maps:
            raise ValueError(f"Destination {index + 1}: audio channel mapping is not allowed")
        _as_bounded_int(dest.get("audio_track"), "audio_track", -1, 63, 0)
        if dest.get("deinterlace") is not None and not isinstance(dest.get("deinterlace"), bool):
            raise ValueError(f"Destination {index + 1}: deinterlace must be boolean")
        if str(dest.get("scale", "original")) not in {"original", "1080p", "720p", "576p", "480p"}:
            raise ValueError(f"Destination {index + 1}: scale is not allowed")
        if str(dest.get("fps", "original")) not in {"original", "25", "30", "50", "60"}:
            raise ValueError(f"Destination {index + 1}: frame rate is not allowed")
    allowed_source_types = {"srt_listener", "srt_passphrase", "external_input", "local_playback", "local_stream", "rtmp_server", "rtmp_ingest", "direct_url", "srt_caller", "srt_rendezvous", "udp", "rtmp"}
    for key in ("primary_source", "secondary_source"):
        source = route_data.get(key)
        if source is None:
            continue
        if not isinstance(source, dict):
            raise ValueError(f"{key} must be an object")
        for field in ("type", "url", "address", "stream_id", "passphrase", "stream_key"):
            if field in source and not isinstance(source[field], str):
                raise ValueError(f"{key} {field} must be text")
        if str(source.get("type", "srt_caller")) not in allowed_source_types:
            raise ValueError(f"{key} type is not supported")
        sid = str(source.get("stream_id", ""))
        if len(sid) > 512 or re.search(r"[\s\x00-\x1f&?#=%]", sid):
            raise ValueError(f"{key} stream ID contains unsupported characters")
        passphrase = str(source.get("passphrase", ""))
        if passphrase and (not re.fullmatch(r"[A-Za-z0-9._~-]{10,79}", passphrase)):
            raise ValueError(f"{key} SRT passphrase must be 10–79 characters without control characters")
        source_key = str(source.get("stream_key", ""))
        if source_key and (len(source_key) > 256 or not re.fullmatch(r"[A-Za-z0-9._~/-]+", source_key) or ".." in source_key.split("/")):
            raise ValueError(f"{key} stream key contains unsupported characters")
        if str(source.get("type", "")) in {"rtmp_server", "rtmp_ingest", "rtmp"} and sid and (not re.fullmatch(r"[A-Za-z0-9._~/-]+", sid) or ".." in sid.split("/")):
            raise ValueError(f"{key} RTMP stream key contains unsupported characters")
        if source.get("url") and len(str(source.get("url"))) > 4096:
            raise ValueError(f"{key} URL is too long")
        if source.get("enabled") is not None and not isinstance(source.get("enabled"), bool):
            raise ValueError(f"{key} enabled must be boolean")
        if source.get("port") not in (None, "", 0, "0"):
            _as_bounded_int(source.get("port"), f"{key} port", 1, 65535, 8890)
        if source.get("latency") not in (None, ""):
            _as_bounded_int(source.get("latency"), f"{key} latency", 20, 5000, 200)
    return True

def _route_requires_transcode(route):
    for dest in route.get("destinations", []) or []:
        if (dest.get("video_mode", dest.get("mode", "copy")) == "transcode"
                or dest.get("scale", "original") != "original"
                or bool(dest.get("deinterlace"))
                or str(dest.get("fps", "original")) != "original"
                or dest.get("audio_mode", dest.get("audio_codec", "copy")) == "aac"
                or dest.get("type") == "rtmp"):
            return True
    return False

_LOG_URL_PATTERN = re.compile(r"(?i)(?:srt|rtmp|rtmps|rtsp|rtsps|https?|udp)://[^\s\"'<>]+")

def _redact_ffmpeg_log_line(line):
    def _replace(match):
        candidate = match.group(0).rstrip(",;.)]")
        suffix = match.group(0)[len(candidate):]
        return redact_url(candidate) + suffix
    return _LOG_URL_PATTERN.sub(_replace, str(line))


def _capture_ffmpeg_output(pipe, log_path):
    """Write bounded FFmpeg output after removing URL credentials and stream keys."""
    try:
        for line in iter(pipe.readline, ""):
            line = _redact_ffmpeg_log_line(line)
            with _ffmpeg_log_lock:
                try:
                    if os.path.exists(log_path) and os.path.getsize(log_path) >= FFMPEG_LOG_MAX_BYTES:
                        oldest = f"{log_path}.{FFMPEG_LOG_BACKUPS}"
                        if os.path.exists(oldest):
                            os.remove(oldest)
                        for idx in range(FFMPEG_LOG_BACKUPS - 1, 0, -1):
                            src, dst = f"{log_path}.{idx}", f"{log_path}.{idx + 1}"
                            if os.path.exists(src):
                                os.replace(src, dst)
                        if os.path.exists(log_path):
                            os.replace(log_path, f"{log_path}.1")
                    with open(log_path, "a", encoding="utf-8", errors="replace") as log_fp:
                        log_fp.write(line)
                except OSError:
                    logger.exception("Unable to write bounded FFmpeg log")
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def get_system_stats():
    global _last_net, _last_net_time
    cpu = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()
    now = time.time()
    net = psutil.net_io_counters()

    rx_mbps = 0.0
    tx_mbps = 0.0
    if _last_net and (now - _last_net_time) > 0:
        dt = now - _last_net_time
        rx_mbps = round(((net.bytes_recv - _last_net.bytes_recv) * 8) / (dt * 1_000_000), 2)
        tx_mbps = round(((net.bytes_sent - _last_net.bytes_sent) * 8) / (dt * 1_000_000), 2)
    _last_net = net
    _last_net_time = now

    routes = load_routes()
    active_snap = get_active_routes_snapshot()
    active_count = sum(1 for info in active_snap.values() if info.get("running"))
    disk = psutil.disk_usage('/')

    return {
        "cpu": cpu,
        "ram_percent": mem.percent,
        "ram_used_mb": mem.used // (1024 * 1024),
        "ram_total_mb": mem.total // (1024 * 1024),
        "disk_percent": disk.percent,
        "disk_used_gb": round((disk.total - disk.free) / (1024 ** 3), 1),
        "disk_free_gb": round(disk.free / (1024 ** 3), 1),
        "disk_total_gb": round(disk.total / (1024 ** 3), 1),
        "rx_mbps": max(0.0, rx_mbps),
        "tx_mbps": max(0.0, tx_mbps),
        "active_routes": active_count,
        "total_routes": len(routes),
        "max_routes": MAX_ROUTES,
        "active_ffmpeg_processes": active_count,
        "max_ffmpeg_processes": MAX_ACTIVE_FFMPEG_PROCESSES,
        "transcode_routes": sum(1 for info in active_snap.values() if info.get("running") and _route_requires_transcode(info.get("route") or {})),
        "max_concurrent_transcode_routes": MAX_CONCURRENT_TRANSCODE_ROUTES,
        "uptime_seconds": max(0, int(now - psutil.boot_time())),
    }


def get_mediamtx_srt_connections():
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/srtconns/list", timeout=1.5)
        if r.status_code == 200:
            return r.json().get("items", [])
    except Exception:
        pass
    return []


def get_mediamtx_paths():
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=1.5)
        if r.status_code == 200:
            return r.json().get("items", [])
    except Exception:
        pass
    return []


def classify_health(rtt, loss_rate, drops):
    if rtt is None and loss_rate is None:
        return "Unknown"
    rtt_val = rtt or 0
    loss_val = loss_rate or 0
    drop_val = drops or 0
    if loss_val > 5.0 or rtt_val > 350 or (drop_val > 100 and loss_val > 0.5):
        return "Critical"
    if loss_val > 1.0 or rtt_val > 180 or (drop_val > 10 and loss_val > 0.1):
        return "Degraded"
    return "Healthy"


# =========================================================================
# Route Media Process Engine
# =========================================================================
def resolve_direct_stream_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    parsed = validate_network_url(url, allowed_schemes={"http", "https", "srt", "rtmp", "rtmps", "rtsp", "rtsps", "udp"})
    host = (parsed.hostname or "").lower().rstrip(".")
    is_platform_page = any(host == domain or host.endswith("." + domain) for domain in ("youtube.com", "youtu.be", "twitch.tv", "dailymotion.com", "vimeo.com"))
    if is_platform_page:
        validate_ytdlp_page(url)
        try:
            import yt_dlp
            ydl_opts = {
                "format": "best[protocol^=m3u8]/best[protocol^=http]/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "socket_timeout": 5,
                "retries": 1,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and info.get("url"):
                    resolved = str(info["url"])
                    validate_network_url(resolved, allowed_schemes={"http", "https", "rtmps", "rtmp"})
                    logger.info("Resolved direct stream URL for %s", redact_url(url))
                    return resolved
        except NetworkTargetError:
            raise
        except Exception as exc:
            logger.warning("yt-dlp resolution failed for %s (%s)", redact_url(url), exc.__class__.__name__)
            raise ValueError("The public video URL could not be safely resolved") from None
    return url


def validate_route_network_config(route_data):
    """Validate all externally supplied route endpoints before saving or spawning FFmpeg."""
    networks = allowed_networks()
    for key in ("primary_source", "secondary_source"):
        source = route_data.get(key) or {}
        if not isinstance(source, dict) or (key == "secondary_source" and not source.get("enabled", True)):
            continue
        stype = str(source.get("type", "srt_caller"))
        if stype in {"srt_listener", "srt_passphrase", "local_stream", "local_playback", "rtmp_server", "rtmp_ingest"}:
            continue  # These resolve only to fixed loopback MediaMTX paths or local playback.
        if stype == "external_input":
            ext_proto = str(source.get("external_protocol") or "srt").lower()
            if ext_proto in {"rtmp", "hls"}:
                target_url = str(source.get("url") or "").strip()
                validate_network_url(target_url, networks=networks)
                continue
            # Otherwise fall through to SRT validation below.
        full_url = str(source.get("url") or "").strip()
        if not full_url:
            for field in ("address", "stream_id"):
                candidate = str(source.get(field) or "").strip()
                if "://" in candidate:
                    full_url = candidate
                    break
        if stype == "direct_url" or full_url:
            target_url = full_url or source.get("url") or source.get("address") or source.get("stream_id") or ""
            internal_srt = False
            if stype in {"srt_caller", "external_input"}:
                parsed_target = urlsplit(str(target_url))
                internal_srt = parsed_target.scheme.lower() == "srt" and parsed_target.hostname in {"127.0.0.1", "localhost", "::1"} and parsed_target.port == 8890
            validate_network_url(target_url, networks=networks, allow_loopback=internal_srt)
        elif stype in {"srt_caller", "external_input", "srt_rendezvous", "udp", "rtmp"}:
            address = str(source.get("address", "")).strip()
            port = int(source.get("port") or 0)
            if not (stype in {"srt_caller", "external_input"} and address in {"127.0.0.1", "localhost", "::1"} and port == 8890):
                validate_network_host(address, networks=networks)
        else:
            raise NetworkTargetError("Unsupported source type")
    destinations = route_data.get("destinations") or []
    if not isinstance(destinations, list):
        raise NetworkTargetError("Destinations must be a list")
    for dest in destinations:
        if not isinstance(dest, dict):
            raise NetworkTargetError("Destination configuration is invalid")
        dtype = str(dest.get("type", "srt_caller"))
        if dtype in {"srt_listener", "srt_local", "srt_passphrase", "ip_port_only", "tv_pool"}:
            continue  # Egress is a fixed local MediaMTX path (or dedicated SRT gateway read listener).
        if dest.get("url"):
            parsed_dest = urlsplit(str(dest["url"]))
            internal_srt = dtype == "srt_caller" and parsed_dest.scheme.lower() == "srt" and parsed_dest.hostname in {"127.0.0.1", "localhost", "::1"} and parsed_dest.port == 8890
            validate_network_url(dest["url"], networks=networks, allow_loopback=internal_srt)
        if dest.get("rtmp_url"):
            validate_network_url(dest["rtmp_url"], allowed_schemes={"rtmp", "rtmps"}, networks=networks)
        # A structured SRT Caller uses address when url is absent or is not an
        # SRT URL. Other destination types use the explicitly validated URL.
        structured_srt = dtype == "srt_caller" and not str(dest.get("url") or "").startswith("srt://")
        if dest.get("address") and structured_srt:
            address = str(dest["address"]).strip()
            port = int(dest.get("port") or 0)
            if not (address in {"127.0.0.1", "localhost", "::1"} and port == 8890):
                validate_network_host(address, networks=networks)
    return True


def build_source_url(source_config, route_id=None, source_slot="primary"):
    stype = source_config.get("type", "srt_caller")

    if stype in ("srt_listener", "srt_passphrase"):
        if not route_id:
            return ""
        ingest_path = _route_ingest_path(route_id, source_slot)
        # FFmpeg reads the authenticated MediaMTX path over native SRT (MPEG-TS) loopback
        # to preserve all audio codecs and multitrack audio without RTSP SDP failures.
        return f"srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=read:{ingest_path}&pkt_size=1316"

    # 1. Direct Stream URL (YouTube, Web Live, HLS, or direct link)
    if stype == "direct_url":
        raw_url = str(source_config.get("url") or source_config.get("address") or source_config.get("stream_id") or "").strip()
        return resolve_direct_stream_url(raw_url)

    # 1b. Local Playback (local MediaMTX path)
    if stype == "local_playback":
        raw_path = str(source_config.get("stream_id") or source_config.get("url") or "live").strip().lstrip("/")
        if raw_path.startswith(("rtsp://", "rtmp://", "http://", "https://", "file://")):
            return resolve_direct_stream_url(raw_path)
        return f"rtsp://127.0.0.1:8554/{raw_path or 'live'}"

    # 1c. Receive input from another server (SRT / RTMP / HLS)
    if stype == "external_input":
        ext_proto = str(source_config.get("external_protocol") or "srt").lower()
        raw_url = str(source_config.get("url") or "").strip()
        if ext_proto in ("rtmp", "hls") or raw_url.startswith(("rtmp://", "rtmps://", "http://", "https://")):
            return resolve_direct_stream_url(raw_url)
        # Otherwise treat as SRT caller pull
        addr = str(source_config.get("address") or "127.0.0.1").strip()
        port = source_config.get("port", 9000)
        latency = source_config.get("latency", 200)
        stream_id = str(source_config.get("stream_id") or "").strip()
        passphrase = str(source_config.get("passphrase") or "").strip()
        if raw_url.startswith("srt://"):
            return raw_url
        opts = ["mode=caller", f"latency={int(latency) * 1000}"]
        if stream_id:
            effective_sid = stream_id
            if addr in ("127.0.0.1", "localhost") and int(port) == 8890 and not effective_sid.startswith(("read:", "publish:")):
                effective_sid = f"read:{effective_sid}"
            opts.append(f"streamid={effective_sid}")
        if passphrase:
            opts.append(f"passphrase={passphrase}")
        return f"srt://{addr}:{port}?" + "&".join(opts)

    # 2. Server RTMP (Push from client with Stream Key)
    if stype in ("rtmp_server", "rtmp_ingest"):
        stream_key = str(source_config.get("stream_key") or source_config.get("stream_id") or "live").strip()
        # MediaMTX exposes RTMP ingest locally on 1935 and 8554
        return f"rtmp://127.0.0.1:1935/live/{stream_key}"

    # Check if a direct URL was provided in url, address, or stream_id
    for key in ("url", "address", "stream_id"):
        val = str(source_config.get(key) or "").strip()
        if val.startswith(("srt://", "udp://", "rtmp://", "rtmps://", "rtsp://", "rtsps://", "http://", "https://")):
            if "read%3A" in val or "publish%3A" in val:
                val = val.replace("read%3A", "read:").replace("publish%3A", "publish:")
            return resolve_direct_stream_url(val)

    stream_id = str(source_config.get("stream_id") or "live").strip()
    addr = str(source_config.get("address") or "127.0.0.1").strip()
    port = source_config.get("port", 8890)
    latency = source_config.get("latency", 200)
    passphrase = source_config.get("passphrase", "").strip()

    if stype == "local_stream":
        # Pull from local MediaMTX RTSP path
        return f"rtsp://127.0.0.1:8554/{stream_id or 'live'}"
    elif stype == "srt_caller":
        # Connect / pull from remote external SRT server or local MediaMTX
        opts = [f"mode=caller", f"latency={int(latency) * 1000}"]
        if stream_id:
            # If pulling from local MediaMTX (127.0.0.1:8890) and prefix not supplied, prefix with read:
            effective_sid = stream_id
            if addr in ("127.0.0.1", "localhost") and int(port) == 8890:
                if not effective_sid.startswith(("read:", "publish:")):
                    effective_sid = f"read:{effective_sid}"
            opts.append(f"streamid={effective_sid}")
        if passphrase:
            opts.append(f"passphrase={passphrase}")
        return f"srt://{addr}:{port}?" + "&".join(opts)
    elif stype == "srt_rendezvous":
        opts = [f"mode=rendezvous", f"latency={int(latency) * 1000}"]
        if passphrase:
            opts.append(f"passphrase={passphrase}")
        return f"srt://{addr}:{port}?" + "&".join(opts)
    elif stype == "udp":
        return f"udp://{addr}:{port}?overrun_nonfatal=1&fifo_size=50000000"
    elif stype == "rtmp":
        return f"rtmp://{addr}:{port}/{stream_id}"
    return f"rtsp://127.0.0.1:8554/{stream_id or 'live'}"


def build_video_filters(dest, route_id=None, dest_idx=0):
    scale = dest.get("scale", "original")
    scale_filter = None
    if scale == "1080p":
        scale_filter = "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"
    elif scale == "720p":
        scale_filter = "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2"
    elif scale == "576p":
        scale_filter = "scale=1024:576:force_original_aspect_ratio=decrease,pad=1024:576:(ow-iw)/2:(oh-ih)/2"
    elif scale == "480p":
        scale_filter = "scale=854:480:force_original_aspect_ratio=decrease,pad=854:480:(ow-iw)/2:(oh-ih)/2"

    deint_filter = "bwdif=mode=1" if dest.get("deinterlace") else None
    fps_val = str(dest.get("fps", "original")).strip()
    fps_filter = f"fps={fps_val}" if fps_val in ("25", "30", "50", "60") else None

    pre_filters = []
    if deint_filter:
        pre_filters.append(deint_filter)
    if scale_filter:
        pre_filters.append(scale_filter)
    if fps_filter:
        pre_filters.append(fps_filter)

    return ",".join(pre_filters) if pre_filters else None


def build_ffmpeg_cmd(route, source_config, source_slot="primary"):
    validate_route_resource_limits(route, existing_routes=[], creating=False)
    validate_route_network_config(route)
    input_url = build_source_url(source_config, route.get("id"), source_slot=source_slot) or ""
    route_id = str(route["id"]).strip()
    stream_path = route_id if route_id.startswith("route_") else f"route_{route_id}"

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y"]

    # Input specific flags
    stype = source_config.get("type", "srt_caller")
    if stype in ("local_stream", "rtmp_server") or input_url.startswith(("rtsp://", "rtsps://")):
        cmd.extend(["-rtsp_transport", "tcp"])
    elif stype in ("srt_listener", "srt_caller", "srt_rendezvous") or input_url.startswith("srt://"):
        cmd.extend(["-thread_queue_size", "1024"])
    elif input_url.startswith(("http://", "https://")):
        cmd.extend(["-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])

    input_scheme = urlsplit(input_url).scheme.lower()
    protocol_whitelists = {
        "http": "http,https,tcp,tls,crypto,data",
        "https": "http,https,tcp,tls,crypto,data",
        "srt": "srt,udp,tcp",
        "rtmp": "rtmp,rtmps,tcp,tls",
        "rtmps": "rtmp,rtmps,tcp,tls",
        "rtsp": "rtsp,rtp,udp,tcp",
        "rtsps": "rtsp,rtp,udp,tcp,tls",
        "udp": "udp,rtp",
    }
    if input_scheme not in protocol_whitelists:
        raise NetworkTargetError("Input protocol is not allowed for FFmpeg")
    cmd.extend(["-protocol_whitelist", protocol_whitelists[input_scheme], "-i", input_url])

    # Always publish an internal preview path. Private Monitor Links and the
    # admin preview player read this route-specific path through the Flask proxy.
    # The additional local output is intentionally retained alongside fan-out outputs.
    cmd.extend([
        "-map", "0:v:0?",
        "-map", "0:a:0?",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-f", "flv",
        f"rtmp://127.0.0.1:1935/{stream_path}"
    ])

    # 2. Fan-out to all configured Destinations
    for dest_idx, dest in enumerate(route.get("destinations", [])):
        dtype = dest.get("type", "srt_caller")
        durl = dest.get("url", "").strip()

        # SRT Caller: If structured parameters are given
        if dtype == "srt_caller" and (not durl or not durl.startswith("srt://")):
            d_addr = dest.get("address", "").strip()
            d_port = dest.get("port", 9000)
            d_sid = dest.get("stream_id", "").strip()
            d_lat = int(dest.get("latency", 200))
            d_pass = dest.get("passphrase", "").strip()
            if d_addr:
                opts = ["mode=caller", f"latency={d_lat * 1000}"]
                if d_sid:
                    opts.append(f"streamid={d_sid}")
                if d_pass:
                    opts.append(f"passphrase={d_pass}")
                durl = f"srt://{d_addr}:{d_port}?" + "&".join(opts)

        # Legacy SRT Listener / SLS destinations are migrated to a protected
        # MediaMTX path. No FFmpeg listener socket or unauthenticated SLS port is opened.
        if dtype == "srt_listener":
            egress_path = _route_egress_path(route_id, dest_idx)
            d_lat = int(dest.get("latency", 200))
            opts = [f"streamid=publish:{egress_path}", f"latency={d_lat * 1000}", "pkt_size=1316"]
            durl = f"srt://127.0.0.1:8890?" + "&".join(opts)

        # Output with Passphrase Only, IP & Port Only, or TV Pool (fixed port):
        # Publish to local MediaMTX over native SRT (MPEG-TS) so all codecs and multitrack
        # audio are preserved end-to-end; srt_gateway.py exposes the SRT read listener.
        if dtype in ("srt_passphrase", "ip_port_only", "tv_pool"):
            egress_path = _route_egress_path(route_id, dest_idx)
            durl = f"srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=publish:{egress_path}&pkt_size=1316"

        # Direct SRT Local: Ingest to local MediaMTX SRT server for receivers to pull
        if dtype == "srt_local":
            d_sid = dest.get("stream_id", "").strip() or f"route_{route_id}"
            d_lat = int(dest.get("latency", 200))
            d_pass = dest.get("passphrase", "").strip()
            opts = [f"streamid=publish:{d_sid}", f"latency={d_lat * 1000}"]
            if d_pass:
                opts.append(f"passphrase={d_pass}")
            durl = f"srt://127.0.0.1:8890?" + "&".join(opts)

        # RTMP Push: If rtmp_url and stream_key are given
        if dtype == "rtmp" and dest.get("rtmp_url"):
            base_rtmp = dest.get("rtmp_url", "").strip().rstrip("/")
            s_key = dest.get("stream_key", "").strip()
            if base_rtmp and s_key:
                durl = f"{base_rtmp}/{s_key}"
            elif base_rtmp:
                durl = base_rtmp

        if not durl:
            continue

        v_mode = dest.get("video_mode", dest.get("mode", "copy"))
        a_mode = dest.get("audio_mode", dest.get("audio_codec", "copy"))
        v_bitrate = int(dest.get("video_bitrate", 4500))
        a_bitrate = int(dest.get("audio_bitrate", 192))
        a_channel_map = dest.get("audio_channel_map", "all")
        a_idx = int(dest.get("audio_track", -1 if a_channel_map == "all" else 0))

        if a_channel_map == "track_1":
            a_idx = 0
        elif a_channel_map == "track_2":
            a_idx = 1
        elif a_channel_map == "track_3":
            a_idx = 2
        elif a_channel_map == "all":
            a_idx = -1

        is_rtmp_target = durl.startswith(("rtmp://", "rtmps://"))

        # Map video and audio track(s)
        # For SRT/UDP/RTSP with "all" / multitrack (-1), map ALL audio tracks.
        # RTMP/FLV only supports a single audio stream, so fall back to track 0.
        cmd.extend(["-map", "0:v:0?"])
        if a_idx == -1 and not is_rtmp_target:
            cmd.extend(["-map", "0:a?"])
        elif a_idx >= 0:
            cmd.extend(["-map", f"0:a:{a_idx}?"])
        else:
            cmd.extend(["-map", "0:a:0?"])

        vf = build_video_filters(dest, route_id=route_id, dest_idx=dest_idx)

        if vf or v_mode == "transcode":
            v_codec = dest.get("video_codec", "libx264")
            max_b = int(dest.get("max_bitrate", int(v_bitrate * 1.15)))
            buf_b = int(dest.get("buffer_size", int(v_bitrate * 2)))
            preset = dest.get("encoder_preset", "veryfast")

            if vf:
                cmd.extend(["-vf", vf])

            cmd.extend([
                "-c:v", v_codec,
                "-preset", preset,
                "-b:v", f"{v_bitrate}k",
                "-maxrate", f"{max_b}k",
                "-bufsize", f"{buf_b}k",
                "-threads:v", str(FFMPEG_THREADS_PER_TRANSCODE),
                "-pix_fmt", "yuv420p"
            ])
        else:
            cmd.extend(["-c:v", "copy", "-bsf:v", "dump_extra"])

        # Audio multi-channel mapping and encoding
        af_filters = []
        if a_channel_map == "ch1_ch2":
            af_filters.append("pan=stereo|c0=c0|c1=c1")
        elif a_channel_map == "ch3_ch4":
            af_filters.append("pan=stereo|c0=c2|c1=c3")
        elif a_channel_map == "ch5_ch6":
            af_filters.append("pan=stereo|c0=c4|c1=c5")
        elif a_channel_map == "ch7_ch8":
            af_filters.append("pan=stereo|c0=c6|c1=c7")
        elif a_channel_map == "ch1_mono":
            af_filters.append("pan=stereo|c0=c0|c1=c0")
        elif a_channel_map == "ch2_mono":
            af_filters.append("pan=stereo|c0=c1|c1=c1")
        elif a_channel_map == "ch3_mono":
            af_filters.append("pan=stereo|c0=c2|c1=c2")
        elif a_channel_map == "ch4_mono":
            af_filters.append("pan=stereo|c0=c3|c1=c3")

        is_rtmp = durl.startswith(("rtmp://", "rtmps://"))

        if af_filters or a_mode == "aac" or is_rtmp:
            if af_filters:
                cmd.extend(["-af", ",".join(af_filters)])
            cmd.extend([
                "-c:a", "aac",
                "-b:a", f"{a_bitrate}k",
                "-ar", "48000"
            ])
        else:
            cmd.extend(["-c:a", "copy"])

        # Format detection
        if is_rtmp:
            cmd.extend(["-f", "flv", durl])
        elif durl.startswith("udp://"):
            cmd.extend([
                "-pat_period", "0.2",
                "-sdt_period", "0.5",
                "-pcr_period", "20",
                "-f", "mpegts",
                "-pkt_size", "1316",
                durl
            ])
        elif durl.startswith("rtsp://"):
            cmd.extend([
                "-f", "rtsp",
                "-rtsp_transport", "tcp",
                durl
            ])
        elif durl.startswith("srt://"):
            cmd.extend([
                "-pat_period", "0.2",
                "-sdt_period", "0.5",
                "-pcr_period", "20",
                "-f", "mpegts",
                durl
            ])
        else:
            cmd.extend([durl])

    return cmd


def _local_stop_route_process_unlocked(route_id, preserve_backoff=False):
    with active_routes_lock:
        info = active_routes.pop(route_id, None)
    if not preserve_backoff:
        route_backoffs.pop(route_id, None)
    if not info:
        if not preserve_backoff:
            with active_routes_lock:
                no_active = not active_routes
            if no_active:
                with sls_stats_lock:
                    sls_stats_data.clear()
        return True

    proc = info.get("proc")
    if proc and proc.poll() is None:
        try:
            # FFmpeg is started in a new session; terminate the whole process group.
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    log_fp = info.get("log_fp")
    if log_fp:
        try:
            log_fp.close()
        except Exception:
            pass
    log_thread = info.get("log_thread")
    if log_thread and log_thread.is_alive():
        log_thread.join(timeout=1.0)

    if not preserve_backoff:
        with active_routes_lock:
            no_active = not active_routes
        if no_active:
            with sls_stats_lock:
                sls_stats_data.clear()

    r = get_route(route_id)
    name = r["name"] if r else route_id
    _local_log_event(route_id, name, "stopped", "Route process stopped")
    return True


def _local_stop_route_process(route_id):
    with _route_ops_lock:
        return _local_stop_route_process_unlocked(route_id)


def _local_start_route_process(route, source_type="primary", only_if_stopped=False, stop_delay=0.0):
    route_id = route["id"]
    with _route_ops_lock:
        if only_if_stopped:
            with active_routes_lock:
                existing = active_routes.get(route_id)
                if existing and existing.get("proc") and existing["proc"].poll() is None:
                    return True, None
            latest = get_route(route_id)
            if not latest or not (latest.get("enabled", True) and latest.get("running", True)):
                return False, "Route is stopped"
            route = latest

        _local_stop_route_process_unlocked(route_id, preserve_backoff=True)
        if stop_delay and stop_delay > 0:
            time.sleep(stop_delay)

        try:
            validate_route_resource_limits(route, load_routes(), creating=False)
        except ValueError as exc:
            _local_log_event(route_id, route.get("name", route_id), "resource_validation", str(exc), "error")
            return False, str(exc)

        source_cfg = route["primary_source"] if source_type == "primary" else route.get("secondary_source", {})
        actual_source = source_type
        # If source is primary and offline, fallback to STANDBY_SLATE.
        # Check MediaMTX-backed local inputs, including authenticated SRT Listener routes.
        # Remote callers, direct URLs, UDP, and external HLS sources remain externally managed.
        if source_type == "primary":
            p_src = route.get("primary_source", {})
            p_type = p_src.get("type", "srt_caller")
            p_addr = str(p_src.get("address", "")).strip()
            p_port = int(p_src.get("port") or 0)
            is_authenticated_listener = p_type == "srt_listener"
            is_local_mediamtx = (p_type == "local_stream") or is_authenticated_listener or (
                p_type == "srt_caller" and p_addr in ("127.0.0.1", "localhost") and p_port == 8890
            )
            is_ready = not is_local_mediamtx  # non-local sources are always considered ready
            if is_local_mediamtx:
                p_sid = p_src.get("stream_id", "").strip()
                p_clean = _route_ingest_path(route_id, "primary") if is_authenticated_listener else p_sid.replace("read:", "").replace("publish:", "").strip()
                try:
                    r = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=1.5)
                    if r.status_code == 200:
                        for it in r.json().get("items", []):
                            if it.get("name") == p_clean and it.get("ready"):
                                is_ready = True
                                break
                except Exception:
                    pass

            if not is_ready:
                # Fallback to local STANDBY_SLATE so TV Pool socket stays alive with idle graphics
                source_cfg = {
                    "type": "srt_caller",
                    "address": "127.0.0.1",
                    "port": 8890,
                    "stream_id": "read:STANDBY_SLATE",
                    "latency": 200,
                    "enabled": True
                }
                actual_source = "secondary"

        try:
            cmd = build_ffmpeg_cmd(route, source_cfg, source_slot=actual_source)
        except (ValueError, NetworkTargetError) as exc:
            safe_reason = str(exc)[:240]
            _local_log_event(route_id, route.get("name", route_id), "security_validation", safe_reason, "error")
            return False, safe_reason

        with active_routes_lock:
            running_infos = [item for item in active_routes.values() if item.get("proc") and item["proc"].poll() is None]
            running_count = len(running_infos)
            transcode_count = sum(1 for item in running_infos if _route_requires_transcode(item.get("route") or {}))
        if running_count >= MAX_ACTIVE_FFMPEG_PROCESSES or (_route_requires_transcode(route) and transcode_count >= MAX_CONCURRENT_TRANSCODE_ROUTES):
            reason = (f"FFmpeg process limit reached ({MAX_ACTIVE_FFMPEG_PROCESSES})" if running_count >= MAX_ACTIVE_FFMPEG_PROCESSES
                      else f"Concurrent transcode route limit reached ({MAX_CONCURRENT_TRANSCODE_ROUTES})")
            bo = route_backoffs.setdefault(route_id, {"failures": 0, "next_retry": 0, "last_code": None})
            bo["failures"] += 1
            delay = min(300, 5 * (2 ** min(bo["failures"] - 1, 6)))
            bo["next_retry"] = time.time() + delay
            _local_log_event(route_id, route.get("name", route_id), "resource_limit", f"{reason}; retry deferred for {delay}s", "warning")
            return False, reason

        log_file_path = os.path.join(LOGS_DIR, f"route_{route_id}.log")
        # Do not write the raw FFmpeg command: it may contain SRT passwords or RTMP stream keys.
        with _ffmpeg_log_lock:
            with open(log_file_path, "a", encoding="utf-8") as log_fp:
                log_fp.write(f"\n--- Starting Route '{route['name']}' ({source_type} source) at {now_iso()} ---\n")
                log_fp.write("FFmpeg arguments omitted (may contain credentials).\n\n")

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                start_new_session=True
            )
        except Exception as e:
            logger.error("FFmpeg spawn failed for route %s (%s)", route_id, e.__class__.__name__)
            _local_log_event(route_id, route["name"], "start_failed", "FFmpeg process could not be started", "error")
            return False, "FFmpeg process could not be started"
        log_thread = threading.Thread(target=_capture_ffmpeg_output, args=(proc.stdout, log_file_path), daemon=True, name=f"ffmpeg-log-{route_id}")
        log_thread.start()

        with active_routes_lock:
            active_routes[route_id] = {
                "proc": proc,
                "started_at": time.time(),
                "active_source": actual_source,
                "route": route,
                "log_file": log_file_path,
                "log_fp": None,
                "log_thread": log_thread,
                "exit_handled": False,
                "status": "RUNNING",
                "stats": {
                    "receive_rate_mbps": 0.0,
                    "rtt_ms": 0.0,
                    "packet_loss_pct": 0.0,
                    "packet_loss_count": 0,
                    "dropped_packets": 0,
                    "retransmitted_packets": 0,
                    "link_capacity_mbps": 0.0,
                    "total_bytes_mb": 0.0,
                    "resolution": "Waiting for stream",
                    "framerate": "--",
                    "health": "Healthy"
                }
            }

        _local_log_event(route_id, route["name"], "started", f"Route started with {source_type} source (PID {proc.pid})")
        return True, None


def _local_get_active_routes_snapshot():
    snap = {}
    with active_routes_lock:
        for rid, info in active_routes.items():
            proc = info.get("proc")
            is_running = bool(proc and proc.poll() is None)
            snap[rid] = {
                "running": is_running,
                "status": info.get("status", "RUNNING") if is_running else "STOPPED",
                "active_source": info.get("active_source", "primary"),
                "started_at": info.get("started_at", 0),
                "stats": dict(info.get("stats") or {}),
                "route": info.get("route"),
            }
    return snap


def stop_route_process(route_id):
    if IS_SUPERVISOR_LEADER:
        return _local_stop_route_process(route_id)
    res = _rpc_call("stop_route", {"route_id": route_id})
    return bool(res.get("ok", True))


def start_route_process(route, source_type="primary", stop_delay=0.0):
    if IS_SUPERVISOR_LEADER:
        return _local_start_route_process(route, source_type=source_type, stop_delay=stop_delay)
    res = _rpc_call("start_route", {"route": route, "source_type": source_type, "stop_delay": stop_delay})
    return bool(res.get("ok")), res.get("error")


def get_active_routes_snapshot():
    if IS_SUPERVISOR_LEADER:
        return _local_get_active_routes_snapshot()
    try:
        res = _rpc_call("get_active_routes_snapshot", timeout=5.0)
        snap = res.get("snapshot")
        if isinstance(snap, dict):
            return snap
    except Exception:
        pass
    return _local_get_active_routes_snapshot()


def _local_update_sls_stats(items, ts=None):
    global sls_stats_data, sls_stats_last_update
    with sls_stats_lock:
        sls_stats_data = list(items)
        sls_stats_last_update = ts if ts is not None else time.time()


def _local_get_sls_stats():
    with sls_stats_lock:
        return list(sls_stats_data), sls_stats_last_update


def get_sls_stats_snapshot():
    if IS_SUPERVISOR_LEADER:
        return _local_get_sls_stats()
    try:
        res = _rpc_call("get_sls_stats", timeout=5.0)
        return list(res.get("items") or []), float(res.get("last_update") or 0)
    except Exception:
        return _local_get_sls_stats()


# =========================================================================
# Background Process Supervisor & Failover Engine
# =========================================================================
route_backoffs = {}
_last_known_publishers = {}
_last_known_readers = {}

def supervisor_thread():
    global _last_known_publishers, _last_known_readers
    last_flush = time.time()
    if _SUPERVISOR_STOP.wait(1):
        return
    while not _SUPERVISOR_STOP.is_set():
        try:
            now = time.time()
            if now - last_flush > 5:
                flush_events_to_disk()
                last_flush = now

            routes = load_routes()
            routes_map = {r["id"]: r for r in routes}

            # 1. Update MediaMTX telemetry & probe stream specs
            srt_conns = get_mediamtx_srt_connections()
            paths = get_mediamtx_paths()
            paths_map = {p.get("name"): p for p in paths if isinstance(p, dict)}

            # Track inbound SRT publishers and listeners for logging
            current_pubs = {}
            current_rdrs = {}
            for conn in srt_conns:
                cid = conn.get("id")
                state = conn.get("state")
                path_name = conn.get("path") or "unknown"
                remote_addr = conn.get("remoteAddr", "unknown")
                if state == "publish":
                    current_pubs[cid] = {"path": path_name, "remote": remote_addr}
                    if cid not in _last_known_publishers:
                        _local_log_event("srt_ingest", "SRT Inbound", "publisher_connected", f"SRT publisher connected on stream '{path_name}' from {remote_addr}", "info")
                elif state == "read":
                    current_rdrs[cid] = {"path": path_name, "remote": remote_addr}
                    if cid not in _last_known_readers:
                        _local_log_event("srt_egress", "SRT Listener", "reader_connected", f"SRT listener connected to stream '{path_name}' from {remote_addr}", "info")

            for old_cid, old_info in list(_last_known_publishers.items()):
                if old_cid not in current_pubs:
                    _local_log_event("srt_ingest", "SRT Inbound", "publisher_disconnected", f"SRT publisher disconnected from stream '{old_info['path']}' ({old_info['remote']})", "warning")

            for old_cid, old_info in list(_last_known_readers.items()):
                if old_cid not in current_rdrs:
                    _local_log_event("srt_egress", "SRT Listener", "reader_disconnected", f"SRT listener disconnected from stream '{old_info['path']}' ({old_info['remote']})", "info")

            _last_known_publishers = current_pubs
            _last_known_readers = current_rdrs

            routes_to_autostart = []
            routes_to_start = []
            with active_routes_lock:
                # Ensure all enabled & running routes are active in supervisor
                for r in routes:
                    rid = r.get("id")
                    if r.get("enabled", True) and r.get("running", True) and rid not in active_routes:
                        bo = route_backoffs.setdefault(rid, {"failures": 0, "next_retry": 0, "last_code": None})
                        if now >= bo["next_retry"]:
                            routes_to_autostart.append((r, r.get("active_source", "primary")))

            for r, src_type in routes_to_autostart:
                if _SUPERVISOR_STOP.is_set():
                    break
                _local_start_route_process(r, source_type=src_type, only_if_stopped=True)

            with active_routes_lock:
                for rid, info in list(active_routes.items()):
                    proc = info.get("proc")
                    route = routes_map.get(rid)
                    if not route or not route.get("running", True):
                        continue

                    # Check if process died
                    if proc and proc.poll() is not None:
                        exit_code = proc.poll()
                        try:
                            proc.wait(timeout=0.1)
                        except Exception:
                            pass

                        bo = route_backoffs.setdefault(rid, {"failures": 0, "next_retry": 0, "last_code": None})
                        if not info.get("exit_handled"):
                            info["exit_handled"] = True
                            # A route that ran steadily for at least one minute gets a fresh retry budget.
                            if now - float(info.get("started_at") or now) >= 60:
                                bo["failures"] = 0
                            if bo["last_code"] != exit_code:
                                _local_log_event(rid, route["name"], "process_exited", f"Process stopped (exit code {exit_code})", "warning")
                                bo["last_code"] = exit_code
                            bo["failures"] += 1
                            backoff = min(300, 5 * (2 ** min(bo["failures"] - 1, 6)))
                            bo["next_retry"] = now + backoff
                            _local_log_event(rid, route["name"], "restart_backoff", f"Automatic restart delayed for {backoff}s after failure #{bo['failures']}", "warning")

                        # Evaluate Failover
                        policy = route.get("failover_policy", "auto_failover")
                        sec_cfg = route.get("secondary_source", {})
                        has_sec = sec_cfg.get("enabled", False)

                        if has_sec and info.get("active_source") == "primary" and policy in ("auto_failover", "maintain_primary", "maintain_stability", "manual_switchback"):
                            _local_log_event(rid, route["name"], "failover", f"Switching to secondary source under policy '{policy}'", "warning")
                            routes_to_start.append((route, "secondary"))
                            bo["failures"] = 0
                            bo["last_code"] = None
                        elif not has_sec and policy in ("auto_failover", "maintain_primary") and info.get("active_source") == "primary":
                            slate_sec = {
                                "type": "srt_caller",
                                "address": "127.0.0.1",
                                "port": 8890,
                                "stream_id": "read:STANDBY_SLATE",
                                "latency": 200,
                                "enabled": True
                            }
                            route_with_slate = dict(route)
                            route_with_slate["secondary_source"] = slate_sec
                            _local_log_event(rid, route["name"], "failover", "Primary offline, switching to STANDBY SLATE fallback", "info")
                            routes_to_start.append((route_with_slate, "secondary"))
                            bo["failures"] = 0
                            bo["last_code"] = None
                        elif route.get("enabled", True) and route.get("running", True):
                            info["status"] = f"WAITING FOR SOURCE ({bo['failures']})"
                            info["stats"]["health"] = "Disconnected"
                            if now >= bo["next_retry"]:
                                if info.get("active_source") == "secondary" and not has_sec:
                                    slate_sec = {
                                        "type": "srt_caller",
                                        "address": "127.0.0.1",
                                        "port": 8890,
                                        "stream_id": "read:STANDBY_SLATE",
                                        "latency": 200,
                                        "enabled": True
                                    }
                                    route_with_slate = dict(route)
                                    route_with_slate["secondary_source"] = slate_sec
                                    routes_to_start.append((route_with_slate, "secondary"))
                                else:
                                    routes_to_start.append((route, info.get("active_source", "primary")))
                        continue

                    # Collect metrics for active route
                    # Check all stream IDs and paths belonging to this route
                    route_stream_ids = set(_route_path_aliases(route))
                    p_sid = route.get("primary_source", {}).get("stream_id", "").strip()
                    if p_sid:
                        route_stream_ids.add(p_sid)
                    s_sid = route.get("secondary_source", {}).get("stream_id", "").strip()
                    if s_sid:
                        route_stream_ids.add(s_sid)
                    for d in route.get("destinations", []):
                        d_sid = d.get("stream_id", "").strip()
                        if d_sid:
                            route_stream_ids.add(d_sid)
                    route_stream_ids.add(rid)
                    if not rid.startswith("route_"):
                        route_stream_ids.add(f"route_{rid}")

                    # If currently on secondary / standby slate and primary source is healthy again, switch back
                    if info.get("active_source") == "secondary":
                        primary_ready = False
                        p_source = route.get("primary_source", {}) or {}
                        p_sid_clean = _route_ingest_path(rid, "primary") if p_source.get("type") == "srt_listener" else p_sid.replace("read:", "").replace("publish:", "").strip()
                        if p_sid_clean and p_sid_clean in paths_map and paths_map[p_sid_clean].get("ready"):
                            primary_ready = True
                        if primary_ready:
                            _local_log_event(rid, route["name"], "switchback", "Primary contribution source is online, switching back from STANDBY", "info")
                            routes_to_start.append((route, "primary"))
                            continue

                    # Check MediaMTX SRT publisher
                    matched_conn = None
                    for conn in srt_conns:
                        if conn.get("state") == "publish" and conn.get("path") in route_stream_ids:
                            if not matched_conn or float(conn.get("mbpsReceiveRate", 0)) > float(matched_conn.get("mbpsReceiveRate", 0)):
                                matched_conn = conn

                    # Check MediaMTX path entries
                    path_entry = None
                    for sid in route_stream_ids:
                        if sid in paths_map and paths_map[sid].get("ready"):
                            path_entry = paths_map[sid]
                            break

                    stats = info.get("stats", {})
                    if matched_conn:
                        rtt = matched_conn.get("msRTT", 0)
                        loss_rate = matched_conn.get("packetsReceivedLossRate", 0.0)
                        drops = matched_conn.get("packetsReceivedDrop", 0)
                        stats["receive_rate_mbps"] = round(float(matched_conn.get("mbpsReceiveRate", 0.0)), 2)
                        stats["rtt_ms"] = round(float(rtt), 2)
                        stats["packet_loss_pct"] = round(float(loss_rate), 2)
                        stats["packet_loss_count"] = int(matched_conn.get("packetsReceivedLoss", 0))
                        stats["dropped_packets"] = int(drops)
                        stats["retransmitted_packets"] = int(matched_conn.get("packetsReceivedRetrans", 0))
                        stats["link_capacity_mbps"] = round(float(matched_conn.get("mbpsLinkCapacity", 0.0)), 2)
                        stats["total_bytes_mb"] = round(int(matched_conn.get("bytesReceived", 0)) / (1024 * 1024), 2)
                        stats["health"] = classify_health(rtt, loss_rate, drops)
                        if path_entry:
                            tracks = path_entry.get("tracks", [])
                            if tracks and (stats.get("resolution") == "Waiting for stream" or stats.get("resolution") == "--"):
                                stats["resolution"] = "1920x1080 (HD)"
                                stats["framerate"] = "25 fps"
                    elif path_entry and path_entry.get("ready"):
                        tracks = path_entry.get("tracks", [])
                        stats["health"] = "Healthy"
                        cur_bytes = path_entry.get("bytesReceived", 0)
                        prev_bytes = info.get("last_bytes")
                        prev_time = info.get("last_time", now)
                        dt = max(0.5, now - prev_time)
                        if prev_bytes is not None and cur_bytes >= prev_bytes:
                            rx_rate = max(0.0, ((cur_bytes - prev_bytes) * 8) / (dt * 1_000_000))
                            stats["receive_rate_mbps"] = round(rx_rate, 2)
                        info["last_bytes"] = cur_bytes
                        info["last_time"] = now
                        stats["total_bytes_mb"] = round(cur_bytes / (1024 * 1024), 2)
                        if tracks and (stats.get("resolution") == "Waiting for stream" or stats.get("resolution") == "--"):
                            stats["resolution"] = "1920x1080 (HD)"
                            stats["framerate"] = "25 fps"
                    else:
                        stats["health"] = "Connecting" if (time.time() - info.get("started_at", 0)) < 10 else "Disconnected"

                    info["stats"] = stats

        except Exception as exc:
            logger.exception(f"Supervisor loop error: {exc}")

        # Flush deferred start queue (failover, switchback, restart after crash)
        for r, src_type in routes_to_start:
            if _SUPERVISOR_STOP.is_set():
                break
            _local_start_route_process(r, source_type=src_type)
        _SUPERVISOR_STOP.wait(2)


def _dispatch_ipc_op(op, payload):
    if op == "start_route":
        ok, err = _local_start_route_process(
            payload["route"],
            source_type=payload.get("source_type", "primary"),
            stop_delay=float(payload.get("stop_delay", 0.0)),
        )
        return {"ok": ok, "error": err}
    if op == "stop_route":
        ok = _local_stop_route_process(payload["route_id"])
        return {"ok": ok}
    if op == "get_active_routes_snapshot":
        return {"ok": True, "snapshot": _local_get_active_routes_snapshot()}
    if op == "get_sls_stats":
        items, last_update = _local_get_sls_stats()
        return {"ok": True, "items": items, "last_update": last_update}
    if op == "update_sls_stats":
        _local_update_sls_stats(payload.get("items") or [], ts=payload.get("ts"))
        return {"ok": True}
    if op == "log_event":
        _local_log_event(
            payload.get("route_id", "system"),
            payload.get("route_name", "System"),
            payload.get("event_type", "info"),
            payload.get("message", ""),
            level=payload.get("level", "info"),
        )
        return {"ok": True}
    if op == "get_events":
        return {"ok": True, "events": _local_get_events(limit=int(payload.get("limit", 100)))}
    if op == "clear_events":
        _local_clear_events()
        return {"ok": True}
    return {"ok": False, "error": f"Unknown IPC op: {op}"}


def _handle_ipc_client(conn):
    try:
        conn.settimeout(15.0)
        req = _sock_recv_msg(conn)
        resp = _dispatch_ipc_op(req.get("op"), req.get("payload") or {})
        _sock_send_msg(conn, resp)
    except Exception as exc:
        try:
            _sock_send_msg(conn, {"ok": False, "error": str(exc)})
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _ipc_server_loop():
    try:
        if os.path.exists(_SUPERVISOR_SOCK_PATH):
            os.unlink(_SUPERVISOR_SOCK_PATH)
    except Exception:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(_SUPERVISOR_SOCK_PATH)
        try:
            os.chmod(_SUPERVISOR_SOCK_PATH, 0o600)
        except Exception:
            pass
        srv.listen(32)
        srv.settimeout(1.0)
        app.config["SUPERVISOR_IPC_SOCK"] = srv
        while not _SUPERVISOR_STOP.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            threading.Thread(target=_handle_ipc_client, args=(conn,), daemon=True).start()
    except Exception as exc:
        if not _SUPERVISOR_STOP.is_set():
            logger.error("Supervisor IPC server exited (%s)", exc.__class__.__name__)
    finally:
        try:
            srv.close()
        except Exception:
            pass


def _rpc_call(op, payload=None, timeout=15.0):
    payload = payload or {}
    last_err = None
    for _ in range(12):
        if IS_SUPERVISOR_LEADER:
            return _dispatch_ipc_op(op, payload)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(_SUPERVISOR_SOCK_PATH)
            _sock_send_msg(sock, {"op": op, "payload": payload})
            return _sock_recv_msg(sock)
        except (FileNotFoundError, ConnectionRefusedError, BrokenPipeError, EOFError, OSError) as exc:
            last_err = exc
            ensure_supervisor_leader()
            if IS_SUPERVISOR_LEADER:
                return _dispatch_ipc_op(op, payload)
            time.sleep(0.1)
        finally:
            try:
                sock.close()
            except Exception:
                pass
    raise RuntimeError(f"Supervisor IPC failed for '{op}': {last_err}")


def try_acquire_supervisor_lock():
    lock_file = os.path.join(LOGS_DIR, "supervisor.lock")
    try:
        f = open(lock_file, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        app.config["SUPERVISOR_LOCK_FP"] = f
        return True
    except (IOError, OSError):
        return False


def ensure_supervisor_leader():
    global IS_SUPERVISOR_LEADER, _SUPERVISOR_THREAD, _IPC_THREAD
    with _leader_init_lock:
        if IS_SUPERVISOR_LEADER:
            return True
        if try_acquire_supervisor_lock():
            IS_SUPERVISOR_LEADER = True
            _SUPERVISOR_STOP.clear()
            _IPC_THREAD = threading.Thread(target=_ipc_server_loop, daemon=True, name="makasna-ipc")
            _IPC_THREAD.start()
            _SUPERVISOR_THREAD = threading.Thread(target=supervisor_thread, daemon=True, name="makasna-supervisor")
            _SUPERVISOR_THREAD.start()
            logger.info(f"Supervisor leader started on worker PID {os.getpid()}")
            return True
        return False


# =========================================================================
# Web Application Routes & Auth
# =========================================================================
def _csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.before_request
def enforce_csrf_and_same_origin():
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return None
    # These callbacks authenticate independently (shared secret + loopback / bearer link).
    if request.path in ("/api/mediamtx/auth", "/api/sls/stat"):
        return None
    if request.path.startswith("/share/") and "/whep/" in request.path:
        return None
    # The legacy preview template negotiates authenticated WHEP directly. Require
    # a same-origin browser Origin in addition to the dashboard session cookie.
    if request.path.startswith("/whep/"):
        if session.get("logged_in"):
            origin = request.headers.get("Origin", "")
            parsed_origin = urlsplit(origin)
            if (parsed_origin.scheme not in ("http", "https") or not parsed_origin.netloc
                    or not hmac.compare_digest(parsed_origin.netloc.lower(), request.host.lower())):
                return jsonify({"ok": False, "error": "Cross-origin request rejected"}), 403
        return None
    expected_token = session.get("csrf_token", "")
    supplied_token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not expected_token or not supplied_token or not hmac.compare_digest(str(expected_token), str(supplied_token)):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "CSRF validation failed"}), 400
        return ("CSRF validation failed", 400)
    return None


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": _csrf_token()}

@app.after_request
def set_no_cache_headers(response):
    """HTML pages must always revalidate; stale dashboards show frozen stats."""
    ctype = response.headers.get("Content-Type", "")
    if "text/html" in ctype:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.context_processor
def inject_build_stamp():
    from datetime import datetime, timezone
    return {"build_stamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        # Passwords are opaque secrets: never trim or otherwise normalize them.
        password = request.form.get("password", "")
        remember = request.form.get("remember")
        client_ip = request.remote_addr or "unknown"  # Never trust an arbitrary X-Forwarded-For header.
        allowed, retry_after = login_allowed(SECURITY_DB_FILE, client_ip, username)
        if not allowed:
            logger.warning("Login throttled for account key from remote=%s", client_ip)
            response = app.make_response((render_template("login.html", error="Too many failed sign-in attempts. Try again later."), 429))
            response.headers["Retry-After"] = str(retry_after)
            return response
        ok = verify_login(username, password)
        if ok:
            _, user = find_user(username)
            if not user:
                failures, retry_after = record_login_failure(SECURITY_DB_FILE, client_ip, username)
                return render_template("login.html", error="Invalid username or password"), (429 if retry_after else 401)
            clear_login_failures(SECURITY_DB_FILE, client_ip, username)
            session.clear()  # Rotate the signed session contents after authentication.
            now = time.time()
            remembered = bool(remember is not None)
            session.permanent = remembered
            session["logged_in"] = True
            session["username"] = user.get("username", username)
            session["auth_version"] = int(user.get("session_version", 1))
            session["auth_issued_at"] = now
            session["auth_last_seen"] = now
            session["remember_session"] = remembered
            _csrf_token()
            log_event("system", "Auth", "login_success", f"User '{user.get('username', username)}' logged in successfully from {client_ip}", "info")
            return redirect(url_for("index"))
        failures, retry_after = record_login_failure(SECURITY_DB_FILE, client_ip, username)
        log_event("system", "Auth", "login_failed", f"Failed login attempt for user '{username[:80]}' from {client_ip}; failures={failures}", "warning")
        if retry_after:
            response = app.make_response((render_template("login.html", error="Too many failed sign-in attempts. Try again later."), 429))
            response.headers["Retry-After"] = str(retry_after)
            return response
        return render_template("login.html", error="Invalid username or password"), 401
    if _validate_operator_session():
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/setup", methods=["GET", "POST"])
def first_run_setup():
    cfg = load_auth_config()
    if cfg:
        return redirect(url_for("login"))

    env_user, env_pass, _ = DASHBOARD_USER, DASHBOARD_PASS, None

    if request.method == "POST":
        username = request.form.get("username", "").strip() or "admin"
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 8:
            return render_template("setup.html", error="Password must be at least 8 characters.", username=username)
        if password != confirm:
            return render_template("setup.html", error="Passwords do not match.", username=username)
        save_auth_config(username, password)
        log_event("system", "Auth", "setup_complete", f"First-run setup completed; dashboard user '{username}' created", "info")
        return redirect(url_for("login"))

    return render_template("setup.html", username=(env_user if env_pass else "admin"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    user = session.get("username", "admin")
    client_ip = request.remote_addr or "unknown"
    log_event("system", "Auth", "logout", f"User '{user}' logged out from {client_ip}", "info")
    session.clear()
    return redirect(url_for("login"))


def get_server_public_ip():
    """Return the operator-configured public IP/hostname; never invent a fallback."""
    configured = (os.environ.get("PUBLIC_HOST") or os.environ.get("SERVER_PUBLIC_IP") or "").strip()
    if not configured:
        return ""
    # Host validation rejects reserved/private IP literals and malformed hostnames.
    # DNS is intentionally not resolved here: operators may configure a hostname
    # before DNS propagation, and the value is only used to render client URLs.
    try:
        validate_network_host(configured, resolve_dns=False)
    except NetworkTargetError:
        logger.warning("PUBLIC_HOST/SERVER_PUBLIC_IP is invalid; streaming URLs are disabled")
        return ""
    return configured


@app.route("/")
@login_required
def index():
    pub_ip = get_server_public_ip()
    return render_template("dashboard.html", user=session.get("username", "admin"),
                           server_public_ip=pub_ip, public_host_configured=bool(pub_ip))


@app.route("/diag")
@login_required
def diag_live():
    """Authenticated read-only diagnostic: shows what THIS server currently sees."""
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=2)
        items = r.json().get("items", []) if r.status_code == 200 else []
        paths = [{"name": i.get("name"), "ready": i.get("ready")} for i in items]
    except Exception:
        paths = []
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/srtconns/list", timeout=2)
        conns = r.json().get("items", []) if r.status_code == 200 else []
        conns = [{"state": i.get("state"), "remote": i.get("remoteAddr"), "path": i.get("path")} for i in conns]
    except Exception:
        conns = []
    return jsonify({
        "ok": True,
        "server_time": now_iso(),
        "mediamtx_paths": paths,
        "srt_connections": conns
    })


@app.route("/download/sop")
@login_required
def download_sop():
    sop_path = os.path.join(BASE_DIR, "static", "Makasna_SOP.pdf")
    if os.path.exists(sop_path):
        return send_from_directory(
            os.path.join(BASE_DIR, "static"),
            "Makasna_SOP.pdf",
            as_attachment=True,
            mimetype="application/pdf"
        )
    return ("SOP document not found", 404)


@app.route("/favicon.ico")
def favicon():
    static_dir = os.path.join(BASE_DIR, "static")
    if os.path.exists(os.path.join(static_dir, "favicon.svg")):
        return send_from_directory(static_dir, "favicon.svg", mimetype="image/svg+xml")
    elif os.path.exists(os.path.join(static_dir, "favicon.png")):
        return send_from_directory(static_dir, "favicon.png", mimetype="image/png")
    return ("", 204)


@app.route("/static/<path:filename>")
def serve_static(filename):
    static_dir = os.path.join(BASE_DIR, "static")
    return send_from_directory(static_dir, filename)


# =========================================================================
# Route Management REST APIs
# =========================================================================
@app.route("/api/routes", methods=["GET"])
@login_required
def api_list_routes():
    routes = load_routes()
    active_snap = get_active_routes_snapshot()
    for r in routes:
        rid = r["id"]
        r["client_access_paths"] = sorted(_route_path_aliases(r))
        r["client_access_publish_paths"] = sorted(_route_action_paths(r, "publish"))
        r["client_access_read_paths"] = sorted(_route_action_paths(r, "read"))
        r["client_access_publish_supported"] = bool(r["client_access_publish_paths"])
        r["client_access_supported"] = bool(r["client_access_read_paths"] or r["client_access_publish_paths"])
        info = active_snap.get(rid)
        if info:
            is_running = bool(info.get("running"))
            r["running"] = is_running
            r["status"] = info.get("status", "RUNNING") if is_running else "STOPPED"
            r["current_active_source"] = info.get("active_source", r.get("active_source", "primary"))
            r["stats"] = info.get("stats", {})
        else:
            r["running"] = False
            r["status"] = "STOPPED"
            r["current_active_source"] = r.get("active_source", "primary")
            r["stats"] = None
    return jsonify({"ok": True, "routes": routes})


@app.route("/api/routes", methods=["POST"])
@login_required
def api_create_route():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Route payload must be an object"}), 400
    name_value = data.get("name", "")
    if not isinstance(name_value, str):
        return jsonify({"ok": False, "error": "Route name must be text"}), 400
    name = name_value.strip()
    if not name:
        return jsonify({"ok": False, "error": "Route name is required"}), 400

    try:
        validate_route_resource_limits(data, load_routes(), creating=True)
        validate_route_network_config(data)
    except (ValueError, NetworkTargetError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    rid = f"route_{str(uuid.uuid4())[:8]}"

    def _build_and_append(routes):
        if len(routes) >= MAX_ROUTES:
            raise ValueError(f"Route limit reached ({MAX_ROUTES})")
        # Primary source
        ps = data.get("primary_source", {})
        p_type = ps.get("type", "srt_listener")
        p_pass = str(ps.get("passphrase") or "").strip()
        if p_type == "srt_passphrase" and not p_pass:
            p_pass = secrets.token_urlsafe(24)[:32]
        primary_source = {
            "type": p_type,
            "external_protocol": str(ps.get("external_protocol") or "srt").lower(),
            "url": str(ps.get("url") or "").strip(),
            "stream_id": "" if p_type == "srt_passphrase" else str(ps.get("stream_id") or f"feed_{rid[-4:]}").strip(),
            "address": str(ps.get("address") or "0.0.0.0").strip(),
            "port": int(ps.get("port") or 8890),
            "latency": int(ps.get("latency") or 200),
            "passphrase": p_pass,
            "audio_mode": str(ps.get("audio_mode") or "multitrack").strip(),
            "audio_tracks": str(ps.get("audio_tracks") or "auto").strip()
        }

        # Secondary source for failover
        ss = data.get("secondary_source", {})
        s_type = ss.get("type", "srt_listener")
        s_pass = str(ss.get("passphrase") or "").strip()
        if s_type == "srt_passphrase" and ss.get("enabled") and not s_pass:
            s_pass = secrets.token_urlsafe(24)[:32]
        secondary_source = {
            "enabled": bool(ss.get("enabled", False)),
            "type": s_type,
            "external_protocol": str(ss.get("external_protocol") or "srt").lower(),
            "url": str(ss.get("url") or "").strip(),
            "stream_id": "" if s_type == "srt_passphrase" else str(ss.get("stream_id") or f"feed_{rid[-4:]}_sec").strip(),
            "address": str(ss.get("address") or "0.0.0.0").strip(),
            "port": int(ss.get("port") or 8890),
            "latency": int(ss.get("latency") or 200),
            "passphrase": s_pass
        }

        # Destinations (Fan-out)
        destinations = []
        for d in data.get("destinations", []):
            dest_type = d.get("type", "srt_caller")
            destinations.append({
                "id": d.get("id", f"dest_{uuid.uuid4().hex[:8]}"),
                "label": str(d.get("label") or "").strip(),
                "type": dest_type,
                "url": str(d.get("url") or "").strip(),
                "address": str(d.get("address") or "").strip(),
                "port": int(d.get("port", 8890 if dest_type == "srt_listener" else 9000)) if d.get("port") else (8890 if dest_type == "srt_listener" else 9000),
                "stream_id": str(d.get("stream_id") or "").strip(),
                "latency": int(d.get("latency", 200)) if d.get("latency") else 200,
                "passphrase": str(d.get("passphrase") or "").strip(),
                "rtmp_url": str(d.get("rtmp_url") or "").strip(),
                "stream_key": str(d.get("stream_key") or "").strip(),
                "mode": d.get("mode", "copy"),
                "video_mode": d.get("video_mode", d.get("mode", "copy")),
                "video_bitrate": int(d.get("video_bitrate", 4500)),
                "max_bitrate": max(int(d.get("video_bitrate", 4500)), int(d.get("max_bitrate", 5000))),
                "buffer_size": int(d.get("buffer_size", 9000)),
                "audio_mode": d.get("audio_mode", d.get("audio_codec", "copy")),
                "audio_codec": d.get("audio_codec", "copy"),
                "audio_bitrate": int(d.get("audio_bitrate", 192)),
                "audio_channel_map": d.get("audio_channel_map", "all"),
                "encoder_preset": d.get("encoder_preset", "veryfast"),
                "audio_track": int(d.get("audio_track", -1 if d.get("audio_channel_map", "all") == "all" else 0))
            })

        created = {
            "id": rid,
            "name": name,
            "enabled": True,
            "failover_policy": data.get("failover_policy", "auto_failover"),
            "active_source": "primary",
            "primary_source": primary_source,
            "secondary_source": secondary_source,
            "destinations": destinations,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "running": True,
            "status": "RUNNING"
        }
        routes.append(created)
        return created

    try:
        _, new_route = _mutate_routes(_build_and_append)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    # If using Passphrase-based SRT push, automatically reserve a dedicated SRT gateway port
    for slot in ("primary", "secondary"):
        src = new_route.get(f"{slot}_source") or {}
        if src.get("type") == "srt_passphrase" and (slot == "primary" or src.get("enabled")):
            try:
                ep = _provision_passphrase_gateway_endpoint(
                    rid, name, slot, src.get("passphrase"), requested_port=src.get("port")
                )
                src["port"] = ep["port"]
                src["passphrase"] = ep["passphrase"]
                src["gateway_endpoint_id"] = ep["id"]
                def _persist_ep(routes, _slot=slot, _port=ep["port"], _pass=ep["passphrase"], _eid=ep["id"]):
                    for item in routes:
                        if item["id"] == rid:
                            item[f"{_slot}_source"]["port"] = _port
                            item[f"{_slot}_source"]["passphrase"] = _pass
                            item[f"{_slot}_source"]["gateway_endpoint_id"] = _eid
                            break
                _mutate_routes(_persist_ep)
            except Exception as exc:
                logger.warning("Could not auto-provision SRT passphrase port for %s (%s): %s", rid, slot, exc)

    _provision_route_destination_gateways(new_route)

    # Start if enabled
    start_route_process(new_route, source_type="primary")
    log_event(rid, name, "created", f"New route created with {len(new_route['destinations'])} destinations")

    return jsonify({"ok": True, "route": new_route})


@app.route("/api/routes/<route_id>", methods=["GET"])
@login_required
def api_get_route(route_id):
    r = get_route(route_id)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    active_snap = get_active_routes_snapshot()
    info = active_snap.get(route_id)
    if info:
        r["running"] = bool(info.get("running"))
        r["current_active_source"] = info.get("active_source", "primary")
        r["stats"] = info.get("stats", {})
    else:
        r["running"] = False
        r["current_active_source"] = r.get("active_source", "primary")
        r["stats"] = None

    return jsonify({"ok": True, "route": r})


@app.route("/api/routes/<route_id>", methods=["PUT"])
@login_required
def api_update_route(route_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Route payload must be an object"}), 400
    current = get_route(route_id)
    if not current:
        return jsonify({"ok": False, "error": "Route not found"}), 404
    candidate = dict(current)
    candidate.update(data)
    try:
        validate_route_resource_limits(candidate, load_routes(), creating=False)
        validate_route_network_config(candidate)
    except (ValueError, NetworkTargetError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    def _update(routes):
        idx = next((i for i, item in enumerate(routes) if item["id"] == route_id), None)
        if idx is None:
            return None
        route = routes[idx]
        if "name" in data:
            route["name"] = data["name"].strip() or route["name"]
        if "primary_source" in data:
            route["primary_source"].update(data["primary_source"])
        if "secondary_source" in data:
            route["secondary_source"].update(data["secondary_source"])
        if "failover_policy" in data:
            route["failover_policy"] = data["failover_policy"]
        if "destinations" in data:
            route["destinations"] = data["destinations"]
        route["updated_at"] = now_iso()
        route["running"] = True
        route["status"] = "RUNNING"
        routes[idx] = route
        return dict(route)

    _, r = _mutate_routes(_update)
    if r is None:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    # If using Passphrase-based SRT push, automatically provision/update its dedicated SRT gateway port
    for slot in ("primary", "secondary"):
        src = r.get(f"{slot}_source") or {}
        if src.get("type") == "srt_passphrase" and (slot == "primary" or src.get("enabled")):
            try:
                ep = _provision_passphrase_gateway_endpoint(
                    route_id, r["name"], slot, src.get("passphrase"), requested_port=src.get("port")
                )
                src["port"] = ep["port"]
                src["passphrase"] = ep["passphrase"]
                src["gateway_endpoint_id"] = ep["id"]
                def _persist_ep(routes, _slot=slot, _port=ep["port"], _pass=ep["passphrase"], _eid=ep["id"]):
                    for item in routes:
                        if item["id"] == route_id:
                            item[f"{_slot}_source"]["port"] = _port
                            item[f"{_slot}_source"]["passphrase"] = _pass
                            item[f"{_slot}_source"]["gateway_endpoint_id"] = _eid
                            break
                _mutate_routes(_persist_ep)
            except Exception as exc:
                logger.warning("Could not auto-provision SRT passphrase port for %s (%s): %s", route_id, slot, exc)

    _provision_route_destination_gateways(r)

    # Immediately restart/start process with new parameters
    start_route_process(r, source_type=r.get("active_source", "primary"))

    log_event(route_id, r["name"], "updated", "Route configuration updated and started")
    return jsonify({"ok": True, "route": r})


@app.route("/api/routes/<route_id>", methods=["DELETE"])
@login_required
def api_delete_route(route_id):
    def _delete(routes):
        target = next((item for item in routes if item["id"] == route_id), None)
        if not target:
            return None
        routes[:] = [item for item in routes if item["id"] != route_id]
        return dict(target)

    _, r = _mutate_routes(_delete)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    stop_route_process(route_id)
    log_event(route_id, r["name"], "deleted", "Route deleted")
    return jsonify({"ok": True, "message": "Route deleted"})


def _set_route_running_state(route_id, running):
    def _setter(routes):
        for item in routes:
            if item["id"] == route_id:
                item["running"] = running
                item["status"] = "RUNNING" if running else "STOPPED"
                return dict(item)
        return None
    _, target = _mutate_routes(_setter)
    return target


@app.route("/api/routes/<route_id>/start", methods=["POST"])
@login_required
def api_start_route(route_id):
    r = _set_route_running_state(route_id, True)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    ok, err = start_route_process(r, source_type=r.get("active_source", "primary"))
    if not ok:
        _set_route_running_state(route_id, False)
        return jsonify({"ok": False, "error": err}), 500

    return jsonify({"ok": True, "message": "Route started"})


@app.route("/api/routes/<route_id>/stop", methods=["POST"])
@login_required
def api_stop_route(route_id):
    _set_route_running_state(route_id, False)
    stop_route_process(route_id)
    return jsonify({"ok": True, "message": "Route stopped"})


@app.route("/api/routes/<route_id>/restart", methods=["POST"])
@login_required
def api_restart_route(route_id):
    r = _set_route_running_state(route_id, True)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    ok, err = start_route_process(r, source_type=r.get("active_source", "primary"), stop_delay=0.5)
    if not ok:
        _set_route_running_state(route_id, False)
        return jsonify({"ok": False, "error": err}), 500

    return jsonify({"ok": True, "message": "Route restarted"})


@app.route("/api/routes/<route_id>/clone", methods=["POST"])
@login_required
def api_clone_route(route_id):
    def _clone(routes):
        if len(routes) >= MAX_ROUTES:
            return "__LIMIT__", None
        r = next((item for item in routes if item["id"] == route_id), None)
        if not r:
            return None, None
        new_rid = f"route_{str(uuid.uuid4())[:8]}"
        cloned = json.loads(json.dumps(r))
        cloned["id"] = new_rid
        cloned["name"] = f"{r['name']} (Copy)"
        cloned["enabled"] = False
        cloned["running"] = False
        cloned["status"] = "STOPPED"
        cloned["created_at"] = now_iso()
        cloned["updated_at"] = now_iso()

        routes.append(cloned)
        return r["name"], cloned

    _, (src_name, cloned) = _mutate_routes(_clone)
    if src_name == "__LIMIT__":
        return jsonify({"ok": False, "error": f"Route limit reached ({MAX_ROUTES})"}), 400
    if not cloned:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    log_event(cloned["id"], cloned["name"], "cloned", f"Cloned from '{src_name}'")
    return jsonify({"ok": True, "route": cloned})


def get_safe_json():
    try:
        data = request.get_json(silent=True, force=True)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    if request.form:
        return dict(request.form)
    return {}


@app.route("/api/routes/<route_id>/switch-source", methods=["POST"])
@login_required
def api_switch_source(route_id):
    data = request.json or {}
    target_source = data.get("source", "primary")  # "primary" or "secondary"
    if target_source not in ("primary", "secondary"):
        return jsonify({"ok": False, "error": "Source must be 'primary' or 'secondary'"}), 400

    def _switch(routes):
        for item in routes:
            if item["id"] == route_id:
                item["active_source"] = target_source
                item["running"] = True
                item["status"] = "RUNNING"
                item["updated_at"] = now_iso()
                return dict(item)
        return None

    _, r = _mutate_routes(_switch)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    ok, err = start_route_process(r, source_type=target_source)
    if not ok:
        return jsonify({"ok": False, "error": err}), 500

    log_event(route_id, r["name"], "source_switch", f"Switched active source to {target_source.upper()}")
    return jsonify({"ok": True, "active_source": target_source, "message": f"Active source switched to {target_source.upper()}"})


@app.route("/api/routes/<route_id>/telemetry", methods=["GET"])
@login_required
def api_route_telemetry(route_id):
    r = get_route(route_id)
    if not r:
        return jsonify({"ok": False, "error": "Route not found"}), 404

    active_snap = get_active_routes_snapshot()
    info = active_snap.get(route_id)
    if not info or not info.get("running"):
        return jsonify({
            "ok": True,
            "running": False,
            "active_source": r.get("active_source", "primary"),
            "metrics": None
        })

    stats = info.get("stats", {})
    return jsonify({
        "ok": True,
        "running": True,
        "active_source": info.get("active_source", "primary"),
        "uptime_seconds": max(0, int(time.time() - info.get("started_at", time.time()))),
        "metrics": stats,
        "destinations": r.get("destinations", [])
    })


def _read_share_links_unlocked():
    try:
        with open(SHARE_LINKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("Unable to read private monitor link store")
        return {}


def _mutate_share_links(mutator):
    """Atomic, multi-worker-safe update of private monitor link metadata."""
    os.makedirs(os.path.dirname(SHARE_LINKS_FILE), exist_ok=True)
    with _share_links_thread_lock:
        with open(SHARE_LINKS_LOCK_FILE, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            data = _read_share_links_unlocked()
            result = mutator(data)
            atomic_write_json(SHARE_LINKS_FILE, data, mode=0o600)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            return result


def _share_expired(entry):
    try:
        expiry = datetime.fromisoformat(str(entry.get("expires_at", "")).replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            return True
        return expiry <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True


def _close_share_sessions(entry):
    stream_name = entry.get("stream_name", "")
    for location in entry.get("whep_sessions", []) or []:
        try:
            path = urlsplit(str(location)).path
            if path.startswith(f"/{stream_name}/whep/"):
                requests.delete(f"http://127.0.0.1:8889{path}", timeout=3, allow_redirects=False)
        except requests.RequestException:
            logger.warning("Unable to close a revoked monitor WebRTC session")


def _find_share_link(token, close_expired=True):
    if not isinstance(token, str) or not (32 <= len(token) <= 128) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with open(SHARE_LINKS_LOCK_FILE, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        links = _read_share_links_unlocked()
        found = next((copy.deepcopy(v) for v in links.values()
                      if secrets.compare_digest(str(v.get("token_hash", "")), digest)), None)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    if not found or found.get("revoked_at") or _share_expired(found):
        if found and close_expired and not found.get("revoked_at"):
            _close_share_sessions(found)
            def expire(data):
                item = data.get(found.get("id"))
                if item and not item.get("revoked_at"):
                    item["revoked_at"] = now_iso()
                    item["revoke_reason"] = "expired"
            _mutate_share_links(expire)
        return None
    route = next((r for r in load_routes() if str(r.get("id")) == str(found.get("route_id"))), None)
    if not route:
        _close_share_sessions(found)
        def route_removed(data):
            item = data.get(found.get("id"))
            if item and not item.get("revoked_at"):
                item["revoked_at"] = now_iso()
                item["revoke_reason"] = "route_removed"
        _mutate_share_links(route_removed)
        return None
    found["route_name"] = route.get("name", found.get("route_id"))
    return found


def _safe_media_subpath(subpath, stream_name, suffix):
    decoded = unquote(str(subpath or ""))
    if any(ch in decoded for ch in ("\\", "\x00", "%", "?", "#")) or any(ord(ch) < 32 for ch in decoded):
        return None
    parts = decoded.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if not decoded.startswith(stream_name + "/"):
        return None
    if suffix == "whep" and decoded != stream_name + "/whep" and not decoded.startswith(stream_name + "/whep/"):
        return None
    return decoded


def _rewrite_hls_playlist(body, prefix, stream_name):
    """Rewrite every playlist/segment/key URI through the authenticated proxy."""
    import posixpath
    def rewrite(uri):
        raw = uri.strip().strip('"')
        parsed = urlsplit(raw)
        if parsed.scheme and parsed.scheme not in ("http", "https"):
            return raw
        path = parsed.path
        if not path:
            return raw
        if not path.startswith("/"):
            path = f"/{stream_name}/{path}"
        normalized = posixpath.normpath(path)
        if not normalized.startswith(f"/{stream_name}/"):
            return ""
        return f"{prefix}{normalized}" + (("?" + parsed.query) if parsed.query else "")

    output = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            output.append(line)
        elif stripped.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda m: 'URI="' + rewrite(m.group(1)) + '"', line)
            output.append(line)
        else:
            output.append(rewrite(stripped))
    return "\n".join(output) + ("\n" if body.endswith("\n") else "")


def _proxy_hls_response(subpath, token=None):
    if token:
        entry = _find_share_link(token)
        if not entry or "hls" not in entry.get("protocols", []):
            return Response("Not found", status=404)
        stream_name = entry["stream_name"]
        safe_path = _safe_media_subpath(subpath, stream_name, "hls")
        if not safe_path:
            return Response("Not found", status=404)
        prefix = f"/share/{token}/hls"
    else:
        safe_path = _safe_media_subpath(subpath, subpath.split("/", 1)[0], "hls")
        if not safe_path:
            return Response("Not found", status=404)
        if not _validate_operator_session():
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        stream_name = safe_path.split("/", 1)[0]
        prefix = "/hls"

    target_url = f"http://127.0.0.1:8888/{safe_path}"
    if request.query_string:
        target_url += "?" + request.query_string.decode("utf-8", errors="ignore")
    req_headers = {h: request.headers[h] for h in ("User-Agent", "Accept", "Range", "If-Range") if h in request.headers}
    try:
        upstream = requests.get(target_url, headers=req_headers, timeout=(5, 30), stream=True)
        headers = [(n, v) for n, v in upstream.headers.items()
                   if n.lower() not in ("content-encoding", "content-length", "transfer-encoding", "connection", "set-cookie")]
        headers.extend([("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")])
        if safe_path.lower().endswith(".m3u8") or "mpegurl" in upstream.headers.get("Content-Type", ""):
            content = upstream.content.decode("utf-8", errors="replace")
            rewritten = _rewrite_hls_playlist(content, prefix, stream_name)
            headers = [(n, v) for n, v in headers if n.lower() != "content-length"]
            upstream.close()
            return Response(rewritten, upstream.status_code, headers, content_type="application/vnd.apple.mpegurl")
        response = Response(upstream.iter_content(chunk_size=64 * 1024), upstream.status_code, headers)
        response.call_on_close(upstream.close)
        return response
    except requests.exceptions.RequestException:
        logger.warning("HLS upstream request failed for a monitor path")
        return jsonify({"error": "Streaming backend unavailable"}), 502


@app.route("/hls/<path:subpath>", methods=["GET"])
def proxy_hls(subpath):
    return _proxy_hls_response(subpath)


@app.route("/share/<token>", methods=["GET"])
def public_monitor(token):
    entry = _find_share_link(token)
    if not entry:
        return Response("This monitor link is invalid, expired, or revoked.", status=404)
    response = app.make_response(render_template(
        "preview.html", stream_name=entry["stream_name"], share_token=token,
        public_monitor=True, route_name=entry.get("route_name", entry["stream_name"])
    ))
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


@app.route("/share/<token>/validate", methods=["GET"])
def public_monitor_validate(token):
    if not _find_share_link(token):
        return jsonify({"ok": False, "error": "Monitor link expired or revoked"}), 404
    response = jsonify({"ok": True})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/share/<token>/hls/<path:subpath>", methods=["GET"])
def public_monitor_hls(token, subpath):
    return _proxy_hls_response(subpath, token=token)


def _proxy_whep_response(subpath, token=None):
    entry = None
    if token:
        entry = _find_share_link(token)
        if not entry or "webrtc" not in entry.get("protocols", []):
            return Response("Not found", status=404)
        safe_path = _safe_media_subpath(subpath, entry["stream_name"], "whep")
        if not safe_path:
            return Response("Not found", status=404)
    else:
        if not _validate_operator_session():
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        first = str(subpath).split("/", 1)[0]
        safe_path = _safe_media_subpath(subpath, first, "whep")
        if not safe_path:
            return Response("Not found", status=404)

    if request.method == "OPTIONS":
        resp = Response("", 204)
        resp.headers["Access-Control-Allow-Origin"] = request.host_url.rstrip("/")
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, If-Match, Authorization"
        resp.headers["Access-Control-Expose-Headers"] = "Location, Link, ETag"
        return resp

    target_url = f"http://127.0.0.1:8889/{safe_path}"
    if request.query_string:
        target_url += "?" + request.query_string.decode("utf-8", errors="ignore")
    try:
        req_headers = {k: request.headers[k] for k in ("Content-Type", "Accept", "If-Match", "User-Agent")
                       if k in request.headers}
        upstream = requests.request(request.method, target_url, headers=req_headers,
                                    data=request.get_data(), timeout=10, allow_redirects=False)
        headers = [(n, v) for n, v in upstream.headers.items()
                   if n.lower() not in ("content-encoding", "content-length", "transfer-encoding", "connection")]
        location = upstream.headers.get("Location")
        if location:
            location_path = urlsplit(location).path
            if token and location_path.startswith(f"/{entry['stream_name']}/whep/"):
                public_location = f"/share/{token}/whep{location_path}"
                headers = [(n, v) for n, v in headers if n.lower() != "location"]
                headers.append(("Location", public_location))
                if request.method == "POST" and upstream.status_code in (200, 201):
                    def remember(data):
                        item = data.get(entry["id"])
                        if item and not item.get("revoked_at"):
                            sessions = item.setdefault("whep_sessions", [])
                            if location_path not in sessions:
                                sessions.append(location_path)
                    _mutate_share_links(remember)
            elif not token and location_path.startswith(f"/{safe_path.split('/')[0]}/whep/"):
                headers = [(n, v) for n, v in headers if n.lower() != "location"]
                headers.append(("Location", "/whep" + location_path))
        headers.extend([("Access-Control-Allow-Origin", request.host_url.rstrip("/")),
                        ("Access-Control-Allow-Headers", "Content-Type, If-Match, Authorization"),
                        ("Access-Control-Expose-Headers", "Location, Link, ETag"),
                        ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")])
        return Response(upstream.content, upstream.status_code, headers)
    except requests.exceptions.RequestException:
        logger.warning("WebRTC upstream request failed for a monitor path")
        return jsonify({"error": "Streaming backend unavailable"}), 502


@app.route("/whep/<path:subpath>", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
def proxy_whep(subpath):
    return _proxy_whep_response(subpath)


@app.route("/share/<token>/whep/<path:subpath>", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
def public_monitor_whep(token, subpath):
    return _proxy_whep_response(subpath, token=token)


@app.route("/api/routes/<route_id>/share-links", methods=["GET", "POST"])
@login_required
def api_route_share_links(route_id):
    route = next((r for r in load_routes() if str(r.get("id")) == str(route_id)), None)
    if not route:
        return jsonify({"ok": False, "error": "Route not found"}), 404
    if request.method == "GET":
        with open(SHARE_LINKS_LOCK_FILE, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
            links = _read_share_links_unlocked()
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        items = [{k: v for k, v in item.items() if k not in ("token_hash", "whep_sessions")}
                 for item in links.values() if item.get("route_id") == route_id]
        return jsonify({"ok": True, "links": items})

    data = request.get_json(silent=True) or {}
    raw_expiry = str(data.get("expires_at", "")).strip()
    try:
        expires = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        if expires.tzinfo is None:
            raise ValueError("Timezone is required")
        expires = expires.astimezone(timezone.utc)
    except ValueError:
        return jsonify({"ok": False, "error": "A valid expiry date/time with timezone is required"}), 400
    if expires <= datetime.now(timezone.utc):
        return jsonify({"ok": False, "error": "Expiry must be in the future"}), 400
    protocols = data.get("protocols", ["hls", "webrtc"])
    if protocols != ["hls", "webrtc"]:
        return jsonify({"ok": False, "error": "This monitor configuration supports HLS and WebRTC together"}), 400

    token = secrets.token_urlsafe(32)
    link_id = uuid.uuid4().hex
    stream_name = route_id if route_id.startswith("route_") else f"route_{route_id}"
    entry = {
        "id": link_id, "route_id": route_id, "stream_name": stream_name,
        "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "created_at": now_iso(), "expires_at": expires.isoformat(),
        "revoked_at": None, "protocols": ["hls", "webrtc"], "whep_sessions": []
    }
    _mutate_share_links(lambda links: links.__setitem__(link_id, entry))
    monitor_path = url_for("public_monitor", token=token)
    return jsonify({"ok": True, "link": {k: v for k, v in entry.items() if k not in ("token_hash", "whep_sessions")},
                    "monitor_path": monitor_path}), 201


@app.route("/api/share-links/<link_id>", methods=["DELETE"])
@login_required
def api_revoke_share_link(link_id):
    closed = []
    def revoke(links):
        item = links.get(link_id)
        if not item:
            return False
        if not item.get("revoked_at"):
            item["revoked_at"] = now_iso()
            closed.extend(item.get("whep_sessions", []) or [])
        return True
    found = _mutate_share_links(revoke)
    if not found:
        return jsonify({"ok": False, "error": "Monitor link not found"}), 404
    entry = {"stream_name": "", "whep_sessions": closed}
    # Close only session URLs that belong to this link's stream.
    with open(SHARE_LINKS_LOCK_FILE, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        saved = _read_share_links_unlocked().get(link_id, {})
        entry["stream_name"] = saved.get("stream_name", "")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    _close_share_sessions(entry)
    return jsonify({"ok": True, "revoked": True})


@app.route("/api/diagnostics/ping", methods=["GET", "POST"])
@login_required
def api_diagnostics_ping():
    if request.method == "POST":
        data = request.get_json(silent=True) or request.form
        target_ip = (data.get("ip") or "").strip()
        count = int(data.get("count", 3))
    else:
        target_ip = (request.args.get("ip") or "").strip()
        count = int(request.args.get("count", 3))

    if not target_ip:
        return jsonify({"ok": False, "error": "Target IP address is required"}), 400

    # Clean port if included (e.g. 125.163.29.40:63079)
    if ":" in target_ip and not target_ip.startswith("["):
        parts = target_ip.split(":")
        if len(parts) == 2 and parts[1].isdigit():
            target_ip = parts[0]

    count = max(1, min(10, count))

    # Validate IP address or valid hostname safely
    is_valid = False
    try:
        ipaddress.ip_address(target_ip)
        is_valid = True
    except ValueError:
        if re.match(r'^[a-zA-Z0-9.-]{1,253}$', target_ip) and not target_ip.startswith('-'):
            is_valid = True

    if not is_valid:
        return jsonify({"ok": False, "error": f"Invalid IP address or hostname: '{target_ip}'"}), 400

    try:
        cmd = ["ping", "-c", str(count), "-W", "2", target_ip]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        raw_output = (res.stdout or "") + (res.stderr or "")

        lines = [line.strip() for line in raw_output.splitlines() if line.strip()]

        loss_pct = 100.0
        min_rtt = 0.0
        avg_rtt = 0.0
        max_rtt = 0.0
        mdev_rtt = 0.0
        transmitted = count
        received = 0

        for line in lines:
            if "packets transmitted" in line:
                m = re.search(r'(\d+)\s+(?:packets\s+)?transmitted.*?(\d+)\s+(?:packets\s+)?received.*?(\d+(?:\.\d+)?)%\s+packet\s+loss', line)
                if m:
                    transmitted = int(m.group(1))
                    received = int(m.group(2))
                    loss_pct = float(m.group(3))
            elif "rtt min/avg/max/mdev" in line or "round-trip min/avg/max" in line:
                m = re.search(r'=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)', line)
                if m:
                    min_rtt = float(m.group(1))
                    avg_rtt = float(m.group(2))
                    max_rtt = float(m.group(3))
                    mdev_rtt = float(m.group(4))

        if received == 0:
            quality = "Unreachable"
        elif avg_rtt < 15 and loss_pct == 0:
            quality = "Excellent"
        elif avg_rtt < 50 and loss_pct < 1:
            quality = "Good"
        elif avg_rtt < 100 or loss_pct < 5:
            quality = "Fair"
        else:
            quality = "Poor"

        return jsonify({
            "ok": True,
            "target_ip": target_ip,
            "packets_transmitted": transmitted,
            "packets_received": received,
            "packet_loss_pct": loss_pct,
            "min_rtt_ms": min_rtt,
            "avg_rtt_ms": avg_rtt,
            "max_rtt_ms": max_rtt,
            "mdev_rtt_ms": mdev_rtt,
            "quality": quality,
            "raw_output": raw_output,
            "lines": lines
        })
    except subprocess.TimeoutExpired:
        return jsonify({
            "ok": False,
            "target_ip": target_ip,
            "error": "Ping request timed out (destination host unreachable)",
            "packet_loss_pct": 100.0,
            "quality": "Timeout"
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/routes/<route_id>/preview", methods=["GET"])
@login_required
def api_route_preview(route_id):
    raw_rid = str(route_id).strip()
    stream_path = raw_rid if raw_rid.startswith("route_") else f"route_{raw_rid}"
    return jsonify({
        "ok": True,
        "stream_name": stream_path,
        "hls_url": f"/hls/{stream_path}/index.m3u8",
        "webrtc_url": f"/whep/{stream_path}/whep"
    })


@app.route("/preview/<path:stream_name>", methods=["GET"])
@login_required
def view_stream_preview(stream_name):
    safe_name = os.path.basename(stream_name).strip()
    return render_template("preview.html", stream_name=safe_name, share_token=None, public_monitor=False, route_name=safe_name)


def _is_trusted_internal_probe(source_cfg, input_url):
    """Allow only fixed loopback MediaMTX endpoints generated by known source types."""
    if not isinstance(source_cfg, dict):
        return False
    parsed = urlsplit(str(input_url or ""))
    try:
        port = parsed.port
    except ValueError:
        return False
    host = parsed.hostname
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    source_type = source_cfg.get("type")
    return (
        source_type == "local_stream" and parsed.scheme.lower() == "rtsp" and port == 8554
        or source_type in {"rtmp_server", "rtmp_ingest"} and parsed.scheme.lower() == "rtmp" and port == 1935
        or source_type == "srt_caller" and parsed.scheme.lower() == "srt" and port == 8890
    )


@app.route("/api/probe", methods=["POST"])
@login_required
def api_probe_source():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Probe payload must be an object"}), 400
    source_cfg = data.get("source", {})
    if isinstance(source_cfg, str):
        input_url = source_cfg.strip()
    elif isinstance(source_cfg, dict):
        if source_cfg.get("type") == "srt_listener":
            return jsonify({"ok": False, "error": "Authenticated SRT Listener paths are generated after the route is saved. Create the route, then grant a client Publish access."}), 400
        try:
            validate_route_resource_limits({"destinations": [], "primary_source": source_cfg})
            input_url = build_source_url(source_cfg)
        except (ValueError, NetworkTargetError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    else:
        return jsonify({"ok": False, "error": "Source configuration must be an object or URL string"}), 400

    if not input_url:
        return jsonify({"ok": False, "error": "Source URL or configuration is required"}), 400

    allow_internal_probe = _is_trusted_internal_probe(source_cfg, input_url)
    try:
        validate_network_url(input_url, allow_loopback=allow_internal_probe)
    except NetworkTargetError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    safe_input_url = redact_url(input_url)

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels:stream_tags=language,title",
        "-of", "json",
        "-analyzeduration", "2000000",
        "-probesize", "2000000"
    ]
    if input_url.startswith(("rtsp://", "rtsps://")):
        cmd.extend(["-rtsp_transport", "tcp"])
    probe_scheme = urlsplit(input_url).scheme.lower()
    probe_whitelist = {
        "http": "http,https,tcp,tls,crypto,data", "https": "http,https,tcp,tls,crypto,data",
        "srt": "srt,udp,tcp", "rtmp": "rtmp,rtmps,tcp,tls", "rtmps": "rtmp,rtmps,tcp,tls",
        "rtsp": "rtsp,rtp,udp,tcp", "rtsps": "rtsp,rtp,udp,tcp,tls", "udp": "udp,rtp",
    }
    if probe_scheme not in probe_whitelist:
        return jsonify({"ok": False, "error": "Probe protocol is not allowed"}), 400
    cmd.extend(["-protocol_whitelist", probe_whitelist[probe_scheme], "-i", input_url])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            logger.warning("Stream probe failed for %s (ffprobe exit=%s)", safe_input_url, proc.returncode)
            return jsonify({"ok": False, "error": f"Stream probe failed (ffprobe exit code {proc.returncode})", "input_url": safe_input_url})

        info = json.loads(proc.stdout)
        streams = info.get("streams", [])
        video = []
        audio = []
        for s in streams:
            ctype = s.get("codec_type")
            if ctype == "video":
                fps_eval = s.get("r_frame_rate", "")
                fps = None
                if "/" in fps_eval:
                    num, den = fps_eval.split("/")
                    if float(den) > 0:
                        fps = round(float(num) / float(den), 2)
                video.append({
                    "index": s.get("index"),
                    "codec": s.get("codec_name"),
                    "width": s.get("width"),
                    "height": s.get("height"),
                    "fps": fps
                })
            elif ctype == "audio":
                tags = s.get("tags") or {}
                audio.append({
                    "index": s.get("index"),
                    "codec": s.get("codec_name"),
                    "channels": s.get("channels"),
                    "sample_rate": s.get("sample_rate"),
                    "language": tags.get("language", "und"),
                    "title": tags.get("title", "")
                })
        return jsonify({"ok": True, "video_streams": video, "audio_streams": audio, "input_url": safe_input_url})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "Stream probe timed out (remote server not broadcasting or unreachable)", "input_url": safe_input_url})
    except Exception as exc:
        logger.warning("Stream probe failed for %s (%s)", safe_input_url, exc.__class__.__name__)
        return jsonify({"ok": False, "error": "Stream probe could not be completed", "input_url": safe_input_url})


@app.route("/api/system/stats", methods=["GET"])
@login_required
def api_system_stats():
    return jsonify({"ok": True, "stats": get_system_stats()})


def get_current_srt_port():
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/config/global/get", timeout=1.5)
        addr = r.json().get("srtAddress", ":8890")
        match = re.search(r":(\d+)$", addr)
        return int(match.group(1)) if match else 8890
    except Exception:
        return 8890


@app.route("/api/system/health", methods=["GET"])
@login_required
def api_system_health():
    stats = get_system_stats()
    srt_conns = get_mediamtx_srt_connections()
    pubs = [c for c in srt_conns if c.get("state") == "publish"]
    rdrs = [c for c in srt_conns if c.get("state") == "read"]
    db_health = {
        "security": inspect_sqlite_database(SECURITY_DB_FILE),
        "resource": inspect_sqlite_database(RESOURCE_DB_FILE),
    }
    db_ok = all(item.get("ok") for item in db_health.values())
    supervisor_ok = bool(IS_SUPERVISOR_LEADER or os.path.exists(_SUPERVISOR_SOCK_PATH))
    overall_ok = bool(db_ok and supervisor_ok)
    return jsonify({
        "ok": overall_ok,
        "status": "healthy" if overall_ok else "degraded",
        "dependencies": {"sqlite": db_health, "supervisor_available": supervisor_ok},
        "system": stats,
        "telemetry": {
            "srt_port": get_current_srt_port(),
            "srt_publishers": len(pubs),
            "srt_listeners": len(rdrs),
            "active_routes": stats.get("active_routes", 0),
            "total_routes": stats.get("total_routes", 0),
            "cpu_percent": stats.get("cpu", 0),
            "ram_percent": stats.get("ram_percent", 0),
            "disk_percent": stats.get("disk_percent", 0),
            "rx_mbps": stats.get("rx_mbps", 0),
            "tx_mbps": stats.get("tx_mbps", 0)
        },
        "timestamp": now_iso()
    })


@app.route("/api/telemetry", methods=["GET"])
@login_required
def api_telemetry_aggregate():
    return api_system_health()


@app.route("/api/logs", methods=["GET"])
@login_required
def api_get_logs():
    lines_count = max(1, min(request.args.get("lines", 100, type=int) or 100, 1000))
    log_name = request.args.get("file", "system_audit.log")
    safe_name = os.path.basename(log_name)
    if safe_name != log_name or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", safe_name):
        return jsonify({"ok": False, "error": "Invalid log filename"}), 400
    target_path = os.path.join(LOGS_DIR, safe_name)
    available_files = []
    try:
        for entry in os.scandir(LOGS_DIR):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".log"):
                available_files.append(entry.name)
    except OSError:
        pass
    available_files.sort()
    try:
        if os.path.commonpath([os.path.realpath(LOGS_DIR), os.path.realpath(target_path)]) != os.path.realpath(LOGS_DIR):
            return jsonify({"ok": False, "error": "Log path is outside the log directory"}), 400
        tail_lines, total_bytes = safe_tail_file(target_path, max_bytes=1024 * 1024, max_lines=lines_count)
        return jsonify({
            "ok": True,
            "filename": safe_name,
            "lines": [line.rstrip("\r\n") for line in tail_lines],
            "total_bytes": total_bytes,
            "truncated": total_bytes > 1024 * 1024,
            "available_files": available_files
        })
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "Log file not found", "available_files": available_files}), 404
    except (OSError, ValueError):
        return jsonify({"ok": False, "error": "Log file could not be safely read"}), 400


@app.route("/api/events", methods=["GET"])
@login_required
def api_events():
    limit = max(1, min(request.args.get("limit", 100, type=int) or 100, 500))
    if IS_SUPERVISOR_LEADER:
        return jsonify({"ok": True, "events": _local_get_events(limit)})
    try:
        res = _rpc_call("get_events", {"limit": limit}, timeout=5.0)
        return jsonify({"ok": True, "events": res.get("events", [])})
    except Exception:
        return jsonify({"ok": True, "events": _local_get_events(limit)})


@app.route("/api/events", methods=["DELETE"])
@login_required
def api_clear_events():
    if IS_SUPERVISOR_LEADER:
        _local_clear_events()
    else:
        try:
            _rpc_call("clear_events", {}, timeout=5.0)
        except Exception:
            _local_clear_events()
    return jsonify({"ok": True, "message": "All events cleared successfully"})


# Legacy forwarder API mapping for backward compatibility
@app.route("/api/forwards", methods=["GET"])
@login_required
def api_legacy_forwards():
    return api_list_routes()


@app.route("/api/srt/port", methods=["GET", "POST"])
@login_required
def api_srt_port():
    if request.method == "POST":
        data = request.json or {}
        port = data.get("port")
        try:
            port = int(port)
            if not (1024 <= port <= 65535):
                raise ValueError("Port out of range")
        except Exception:
            return jsonify({"ok": False, "error": "Invalid port number"}), 400

        # Update MediaMTX global config
        try:
            requests.post(f"{MEDIAMTX_API}/v3/config/global/patch", json={"srtAddress": f":{port}"}, timeout=2.0)
            return jsonify({"ok": True, "port": port, "message": f"SRT port updated to {port}"})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    # GET current port
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/config/global/get", timeout=2.0)
        addr = r.json().get("srtAddress", ":8890")
        match = re.search(r":(\d+)$", addr)
        port = int(match.group(1)) if match else 8890
        return jsonify({"ok": True, "port": port})
    except Exception:
        return jsonify({"ok": True, "port": 8890})


@app.route("/api/auth/credentials", methods=["POST"])
@login_required
def api_update_credentials():
    """Change the current operator's username and/or password."""
    data = request.json or {}
    username = str(data.get("username", "")).strip()
    current_password = str(data.get("current_password", ""))
    new_password = str(data.get("new_password", ""))

    if not username:
        return jsonify({"ok": False, "error": "Username is required"}), 400

    cfg = load_auth_config()
    if not cfg:
        return jsonify({"ok": False, "error": "Setup not completed yet"}), 400

    session_user = session.get("username", "")
    cfg, user = find_user(session_user)
    if not user or not check_password_hash(user.get("password_hash", ""), current_password):
        return jsonify({"ok": False, "error": "Current password is incorrect"}), 403

    if new_password and len(new_password) < 8:
        return jsonify({"ok": False, "error": "New password must be at least 8 characters"}), 400

    # username uniqueness check (case-insensitive, excluding self)
    for u in cfg.get("users", []):
        if u is user:
            continue
        if u.get("username", "").lower() == username.lower():
            return jsonify({"ok": False, "error": "That username is already taken"}), 400

    user["username"] = username
    password_changed = bool(new_password)
    if password_changed:
        user["password_hash"] = generate_password_hash(new_password)
        user["session_version"] = int(user.get("session_version", 1)) + 1
    cfg["updated_at"] = now_iso()
    _write_auth_config(cfg)
    log_event("system", "Auth", "credentials_updated", f"Operator account updated: username='{username}', password_changed={password_changed}", "info")
    if password_changed:
        session.clear()  # Revoke every session for this account, including the current one.
        return jsonify({"ok": True, "reauth_required": True, "message": "Account updated; sign in again."})
    session["username"] = username
    return jsonify({"ok": True, "message": "Account updated successfully"})


@app.route("/api/auth/users", methods=["GET"])
@login_required
def api_list_users():
    cfg = load_auth_config()
    users = [{"username": u.get("username"), "created_at": u.get("created_at")} for u in (cfg or {}).get("users", [])]
    return jsonify({"ok": True, "users": users, "current": session.get("username", "")})


@app.route("/api/auth/users", methods=["POST"])
@login_required
def api_add_user():
    """Add another operator account. Requires the current operator's password."""
    data = request.json or {}
    new_username = str(data.get("username", "")).strip()
    new_password = str(data.get("new_password", ""))
    admin_password = str(data.get("admin_password", ""))

    if not new_username:
        return jsonify({"ok": False, "error": "Username is required"}), 400
    if len(new_password) < 8:
        return jsonify({"ok": False, "error": "Password must be at least 8 characters"}), 400

    cfg, me = find_user(session.get("username", ""))
    if not me or not check_password_hash(me.get("password_hash", ""), admin_password):
        return jsonify({"ok": False, "error": "Your current password is incorrect"}), 403

    if find_user(new_username)[1]:
        return jsonify({"ok": False, "error": "That username already exists"}), 400

    cfg.setdefault("users", []).append({
        "username": new_username,
        "password_hash": generate_password_hash(new_password),
        "created_at": now_iso(),
        "session_version": 1
    })
    cfg["updated_at"] = now_iso()
    _write_auth_config(cfg)
    log_event("system", "Auth", "user_added", f"New operator account created: username='{new_username}' by '{session.get('username')}'", "info")
    return jsonify({"ok": True, "message": f"User '{new_username}' created"})


@app.route("/api/auth/users/<username>", methods=["DELETE"])
@login_required
def api_delete_user(username):
    """Remove an operator account. Cannot remove yourself or the last account."""
    cfg, me = find_user(session.get("username", ""))
    if not cfg:
        return jsonify({"ok": False, "error": "Setup not completed yet"}), 400
    if username.lower() == session.get("username", "").lower():
        return jsonify({"ok": False, "error": "You cannot delete the account you are signed in with"}), 400
    target = None
    for u in cfg.get("users", []):
        if u.get("username", "").lower() == username.lower():
            target = u
            break
    if not target:
        return jsonify({"ok": False, "error": "User not found"}), 404
    if len(cfg.get("users", [])) <= 1:
        return jsonify({"ok": False, "error": "At least one account must remain"}), 400
    cfg["users"].remove(target)
    cfg["updated_at"] = now_iso()
    _write_auth_config(cfg)
    log_event("system", "Auth", "user_deleted", f"Operator account removed: username='{username}' by '{session.get('username')}'", "info")
    return jsonify({"ok": True, "message": f"User '{username}' removed"})


# =========================================================================
# Client identity management and MediaMTX auth callback
# =========================================================================
@app.route("/api/clients", methods=["GET", "POST"])
@login_required
def api_clients():
    if request.method == "GET":
        store = _read_client_store_unlocked()
        if store is None:
            return jsonify({"ok": False, "error": "Client credential store unavailable"}), 503
        return jsonify({"ok": True, "clients": [_client_public_view(c) for c in store.get("clients", [])]})

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    grants = data.get("grants")
    if not name or len(name) > 80 or any(ord(ch) < 32 for ch in name):
        return jsonify({"ok": False, "error": "Client name must contain 1-80 printable characters"}), 400
    if not isinstance(grants, list) or not grants:
        return jsonify({"ok": False, "error": "At least one route permission is required"}), 400

    routes_by_id = {str(r.get("id")): r for r in load_routes() if r.get("id")}
    normalized_grants = {}
    for grant in grants:
        if not isinstance(grant, dict):
            return jsonify({"ok": False, "error": "Invalid route grant"}), 400
        route_id = str(grant.get("route_id", ""))
        actions = grant.get("actions", [])
        if route_id not in routes_by_id or not isinstance(actions, list):
            return jsonify({"ok": False, "error": "Unknown route or invalid actions"}), 400
        try:
            clean_actions = normalize_media_actions(actions)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if "publish" in clean_actions and not _route_action_paths(routes_by_id[route_id], "publish"):
            return jsonify({"ok": False, "error": "This route has no MediaMTX-backed publish path. Configure an authenticated SRT Listener, RTMP, or local MediaMTX input."}), 400
        normalized_grants[route_id] = clean_actions
    try:
        allowed_protocols = normalize_protocols(data.get("protocols"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    expires_at = data.get("expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                raise ValueError()
            expires_at = exp.astimezone(timezone.utc).isoformat()
        except Exception:
            return jsonify({"ok": False, "error": "Expiry must be a future ISO-8601 timestamp"}), 400

    client_id = uuid.uuid4().hex
    username = f"client_{client_id[:16]}"
    password = secrets.token_urlsafe(32)
    client = {
        "id": client_id, "name": name, "username": username,
        "password_hash": generate_password_hash(password),
        "grants": normalized_grants, "protocols": allowed_protocols, "created_at": now_iso(),
        "expires_at": expires_at, "revoked_at": None, "sessions": [],
    }
    try:
        def add(store):
            store.setdefault("version", 1)
            store.setdefault("clients", []).append(client)
        _mutate_client_store(add)
    except Exception:
        return jsonify({"ok": False, "error": "Could not securely save client credentials"}), 500
    log_event("system", "Client Access", "client_created", f"Client '{name}' created with route grants", "info")
    # The generated password is returned exactly once and is never stored in plaintext.
    # Include exact SRT Stream IDs so operators can provision encoders/receivers without
    # guessing route paths. The same credential is scoped by the route/action grants.
    connection_info = {}
    for granted_route_id, actions in normalized_grants.items():
        granted_route = routes_by_id[granted_route_id]
        connection_info[granted_route_id] = {
            "publish_stream_ids": [f"publish:{path}:{username}:{password}" for path in sorted(_route_action_paths(granted_route, "publish"))] if "publish" in actions else [],
            "read_stream_ids": [f"read:{path}:{username}:{password}" for path in sorted(_route_action_paths(granted_route, "read"))] if "read" in actions else [],
        }
    return jsonify({"ok": True, "client": _client_public_view(client), "credentials": {"username": username, "password": password}, "connection_info": connection_info}), 201

@app.route("/api/clients/<client_id>", methods=["PUT", "DELETE"])
@login_required
def api_client_detail(client_id):
    if request.method == "DELETE":
        permanent = str(request.args.get("permanent", "")).lower() in ("1", "true", "yes")
        if permanent:
            try:
                def remove_client(data_store):
                    clients = data_store.get("clients", [])
                    for idx, entry in enumerate(clients):
                        if entry.get("id") == client_id:
                            removed = copy.deepcopy(entry)
                            clients.pop(idx)
                            return removed, True
                    return None, False
                client, removed = _mutate_client_store(remove_client)
            except Exception:
                return jsonify({"ok": False, "error": "Could not delete client"}), 500
            if not client:
                return jsonify({"ok": False, "error": "Client not found"}), 404
            kicked = _kick_client_sessions(client) if not client.get("revoked_at") else 0
            log_event("system", "Client Access", "client_deleted", f"Client '{client.get('name')}' permanently deleted; {kicked} active sessions kicked", "warning")
            return jsonify({"ok": True, "message": "Client deleted", "kicked_sessions": kicked})
        try:
            def revoke(data_store):
                for entry in data_store.get("clients", []):
                    if entry.get("id") == client_id:
                        changed = not bool(entry.get("revoked_at"))
                        if changed:
                            entry["revoked_at"] = now_iso()
                        return copy.deepcopy(entry), changed
                return None, False
            client, changed = _mutate_client_store(revoke)
        except Exception:
            return jsonify({"ok": False, "error": "Could not revoke client"}), 500
        if not client:
            return jsonify({"ok": False, "error": "Client not found"}), 404
        kicked = _kick_client_sessions(client) if changed else 0
        if changed:
            log_event("system", "Client Access", "client_revoked", f"Client '{client.get('name')}' revoked; {kicked} active sessions kicked", "warning")
        return jsonify({"ok": True, "message": "Client revoked", "kicked_sessions": kicked})

    data = request.get_json(silent=True) or {}
    grants = data.get("grants")
    if not isinstance(grants, list) or not grants:
        return jsonify({"ok": False, "error": "At least one route permission is required"}), 400
    routes_by_id = {str(r.get("id")): r for r in load_routes() if r.get("id")}
    normalized = {}
    requested_protocols = data.get("protocols")
    try:
        normalized_protocols = normalize_protocols(requested_protocols) if requested_protocols is not None else None
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    for grant in grants:
        if not isinstance(grant, dict) or str(grant.get("route_id", "")) not in routes_by_id:
            return jsonify({"ok": False, "error": "Unknown route grant"}), 400
        try:
            actions = normalize_media_actions(grant.get("actions", []))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if "publish" in actions and not _route_action_paths(routes_by_id[str(grant["route_id"])], "publish"):
            return jsonify({"ok": False, "error": "This route has no MediaMTX-backed publish path."}), 400
        normalized[str(grant["route_id"])] = actions
    try:
        def update(data_store):
            for entry in data_store.get("clients", []):
                if entry.get("id") == client_id:
                    if entry.get("revoked_at"):
                        return copy.deepcopy(entry), False
                    entry["grants"] = normalized
                    if normalized_protocols is not None:
                        entry["protocols"] = normalized_protocols
                    entry["updated_at"] = now_iso()
                    return copy.deepcopy(entry), True
            return None, False
        client, updated = _mutate_client_store(update)
    except Exception:
        return jsonify({"ok": False, "error": "Could not update client grants"}), 500
    if not client:
        return jsonify({"ok": False, "error": "Client not found"}), 404
    if client.get("revoked_at"):
        return jsonify({"ok": False, "error": "Client is revoked"}), 409
    kicked = _kick_client_sessions(client) if updated else 0
    log_event("system", "Client Access", "client_permissions_updated", f"Permissions updated for client '{client.get('name')}'; {kicked} active sessions kicked", "info")
    return jsonify({"ok": True, "kicked_sessions": kicked})

@app.route("/api/mediamtx/auth", methods=["POST"])
def api_mediamtx_auth():
    # Require a shared secret as well as loopback. This prevents a same-host reverse proxy
    # from turning public requests into apparently-local callback requests.
    callback_key = request.args.get("key", "")
    if not MEDIAMTX_AUTH_SECRET or not secrets.compare_digest(callback_key, MEDIAMTX_AUTH_SECRET):
        return jsonify({"ok": False}), 403
    # MediaMTX must call this endpoint over loopback. Do not trust forwarded headers.
    try:
        peer = ipaddress.ip_address(request.remote_addr or "")
        if not peer.is_loopback:
            return jsonify({"ok": False}), 403
    except ValueError:
        return jsonify({"ok": False}), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False}), 400
    action = str(payload.get("action", "")).lower()
    protocol = str(payload.get("protocol", "")).lower()
    raw_path = payload.get("path", "")
    if not isinstance(raw_path, str):
        return jsonify({"ok": False}), 400
    path = raw_path.strip("/")
    remote_ip = str(payload.get("ip", ""))[:64]
    session_id = str(payload.get("id", ""))[:128]
    # Media paths may contain nested segments, but must not contain control chars,
    # dot traversal segments, URL delimiters, or backslashes. Reject malformed input
    # before route lookup and before recording authentication failures.
    path_parts = path.split("/")
    if (action not in ("publish", "read") or protocol not in MEDIAMTX_ALLOWED_PROTOCOLS
            or not path or len(path) > 255 or any(part in (".", "..") for part in path_parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or any(char in path for char in "\\?#")):
        return jsonify({"ok": False}), 403
    if remote_ip:
        try:
            ipaddress.ip_address(remote_ip)
        except ValueError:
            return jsonify({"ok": False}), 400

    # Internal application pipelines may use known route aliases from loopback.
    # External clients cannot claim loopback because MediaMTX supplies the peer IP.
    if remote_ip:
        try:
            source_ip = ipaddress.ip_address(remote_ip)
        except ValueError:
            source_ip = None
        if source_ip and source_ip.is_loopback:
            rp_paths = {str(ep.get("media_path", "")) for ep in (_read_remote_prod_store() or {}).get("endpoints", []) if isinstance(ep, dict)}
            gw_paths = {str(ep.get("media_path", "")) for ep in (_read_srt_gateway_store() or {}).get("endpoints", []) if isinstance(ep, dict)}
            known = path == "STANDBY_SLATE" or path in rp_paths or path in gw_paths or any(path in _route_path_aliases(route) for route in load_routes())
            if known:
                return ("", 200)

    username = str(payload.get("user", ""))
    supplied_password = str(payload.get("password", ""))
    token = str(payload.get("token", ""))
    if len(username) > 128 or len(supplied_password) > 256 or len(token) > 256:
        return jsonify({"ok": False}), 403
    auth_identity = f"{username.casefold() or 'anonymous'}|{remote_ip}|{action}|{protocol}"
    ip_guard_identity = f"ip-guard|{remote_ip}|{protocol}"
    allowed_attempt, retry_after = media_auth_allowed(RESOURCE_DB_FILE, auth_identity)
    ip_allowed, ip_retry_after = media_auth_allowed(RESOURCE_DB_FILE, ip_guard_identity)
    if not allowed_attempt or not ip_allowed:
        retry = max(retry_after, ip_retry_after)
        return jsonify({"ok": False, "error": "Connection attempts temporarily limited"}), 429, {"Retry-After": str(retry)}
    if not username or not (supplied_password or token):
        record_media_auth_failure(RESOURCE_DB_FILE, auth_identity)
        record_media_auth_failure(RESOURCE_DB_FILE, ip_guard_identity)
        # RTSP clients may make an anonymous challenge request; repeated requests are throttled.
        return jsonify({"ok": False}), 401
    candidate = supplied_password or token
    matching_routes = [route for route in load_routes() if path in _route_action_paths(route, action)]
    # Ambiguous path aliases are rejected rather than granting access to either route.
    if len(matching_routes) != 1:
        matching_routes = []
    matched_route_id = str(matching_routes[0].get("id")) if matching_routes else None
    try:
        def authorize_and_track(data_store):
            allowed, matched_client = authorize_client(
                data_store.get("clients", []), username=username, password=candidate,
                route_id=matched_route_id or "", action=action, protocol=protocol,
            )
            if not allowed or not matched_client:
                return False, None
            if session_id:
                sessions = matched_client.setdefault("sessions", [])
                session_ref = {"protocol": protocol, "id": session_id}
                if session_ref not in sessions:
                    sessions.append(session_ref)
                matched_client["sessions"] = sessions[-500:]
            return True, matched_client.get("expires_at")
        allowed, expires_at = _mutate_client_store(authorize_and_track)
    except Exception:
        logger.error("MediaMTX authorization store unavailable; rejecting request")
        return jsonify({"ok": False}), 503
    if not allowed:
        attempts, retry_after = record_media_auth_failure(RESOURCE_DB_FILE, auth_identity)
        _, ip_retry_after = record_media_auth_failure(RESOURCE_DB_FILE, ip_guard_identity)
        retry_after = max(retry_after, ip_retry_after)
        safe_user = re.sub(r"[^A-Za-z0-9_.-]", "_", username)[:48]
        safe_path = re.sub(r"[^A-Za-z0-9_./-]", "_", path)[:128]
        safe_ip = re.sub(r"[^0-9A-Fa-f:.]", "_", remote_ip)[:64]
        logger.warning("MediaMTX auth denied: action=%s protocol=%s path=%s user=%s ip=%s", action, protocol, safe_path, safe_user, safe_ip)
        headers = {"Retry-After": str(retry_after)} if retry_after else {}
        return jsonify({"ok": False}), 403, headers

    clear_media_auth_failures(RESOURCE_DB_FILE, auth_identity)
    clear_media_auth_failures(RESOURCE_DB_FILE, ip_guard_identity)
    response = {"expireAt": expires_at} if expires_at else {}
    return (jsonify(response) if response else ("", 200))


# =========================================================================
# SRT Compatibility Gateway endpoint registry
# =========================================================================
def _read_srt_gateway_store():
    try:
        st = os.lstat(SRT_GATEWAY_FILE)
        if not os.path.isfile(SRT_GATEWAY_FILE) or os.path.islink(SRT_GATEWAY_FILE) or st.st_nlink != 1 or (st.st_mode & 0o077):
            raise ValueError("unsafe gateway registry")
        with open(SRT_GATEWAY_FILE, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), list):
            raise ValueError("invalid gateway registry")
        return data
    except FileNotFoundError:
        return {"version": 1, "endpoints": []}
    except Exception:
        logger.exception("SRT gateway registry unavailable; failing closed")
        return None

def _mutate_srt_gateway(mutator):
    os.makedirs(os.path.dirname(SRT_GATEWAY_FILE) or ".", mode=0o700, exist_ok=True)
    with _srt_gateway_lock:
        fd = os.open(SRT_GATEWAY_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = _read_srt_gateway_store()
            if data is None: raise RuntimeError("gateway registry unavailable")
            result = mutator(data)
            atomic_write_json(SRT_GATEWAY_FILE, data, mode=0o600)
            return result
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)

def _read_gateway_status():
    try:
        st = os.lstat(SRT_GATEWAY_STATUS_FILE)
        if not os.path.isfile(SRT_GATEWAY_STATUS_FILE) or os.path.islink(SRT_GATEWAY_STATUS_FILE) or st.st_nlink != 1 or (st.st_mode & 0o077):
            return {}
        with open(SRT_GATEWAY_STATUS_FILE, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}

def _srt_gateway_port_ranges():
    """Split the configured dedicated UDP range into non-overlapping Publish/Read pools."""
    midpoint = (SRT_GATEWAY_PORT_MIN + SRT_GATEWAY_PORT_MAX) // 2
    return {
        "publish": {"min": SRT_GATEWAY_PORT_MIN, "max": midpoint},
        "read": {"min": midpoint + 1, "max": SRT_GATEWAY_PORT_MAX},
    }

def _gateway_public_view(ep, statuses=None):
    view = {k: ep.get(k) for k in ("id", "name", "direction", "route_id", "port", "enabled", "created_at", "expires_at", "revoked_at")}
    view["passphrase_configured"] = bool(ep.get("passphrase"))
    runtime = (statuses or {}).get(str(ep.get("id")), {})
    runtime_status = runtime.get("status", "unknown") if isinstance(runtime, dict) else "unknown"
    last_seen = runtime.get("updated_at") if isinstance(runtime, dict) else None
    # Never show a stale supervisor heartbeat as an online process.
    try:
        heartbeat = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - heartbeat).total_seconds() > 15:
            runtime_status = "unknown"
    except (TypeError, ValueError, OverflowError):
        runtime_status = "unknown"
    view["runtime_status"] = runtime_status
    view["pid"] = runtime.get("pid") if isinstance(runtime, dict) and runtime_status == "running" else None
    view["last_seen"] = last_seen
    return view

@app.route("/api/tv-pool/ports", methods=["GET"])
@login_required
def api_tv_pool_ports():
    """Return the dedicated non-overlapping TV Pool UDP port list with live usage."""
    store = _read_srt_gateway_store() or {}
    used_map = {}
    for ep in store.get("endpoints", []):
        if not isinstance(ep, dict) or ep.get("revoked_at"):
            continue
        try:
            p = int(ep.get("port", 0))
        except (TypeError, ValueError):
            continue
        if TV_POOL_PORT_MIN <= p <= TV_POOL_PORT_MAX:
            used_map[p] = {
                "route_id": ep.get("route_id", ""),
                "name": ep.get("name", ""),
                "endpoint_id": ep.get("id", ""),
            }
    ports = []
    for idx, p in enumerate(range(TV_POOL_PORT_MIN, TV_POOL_PORT_MAX + 1), start=1):
        owner = used_map.get(p)
        ports.append({
            "port": p,
            "label": f"TV Pool {idx:02d}",
            "in_use": owner is not None,
            "used_by": owner["name"] if owner else "",
            "route_id": owner["route_id"] if owner else "",
        })
    return jsonify({
        "ok": True,
        "min": TV_POOL_PORT_MIN,
        "max": TV_POOL_PORT_MAX,
        "ports": ports,
    })


@app.route("/api/srt-gateway/ports", methods=["GET"])
@login_required
def api_srt_gateway_ports():
    """Return the configured direction-specific pools and current allocation counts."""
    store = _read_srt_gateway_store()
    if store is None:
        return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
    ranges = _srt_gateway_port_ranges()
    registered = store.get("endpoints", [])
    result = {}
    for direction, bounds in ranges.items():
        # Revoked records remain reserved for audit and are not silently recycled.
        assigned = sorted({int(ep["port"]) for ep in registered
                           if str(ep.get("port", "")).isdigit()
                           and bounds["min"] <= int(ep["port"]) <= bounds["max"]})
        result[direction] = {**bounds, "assigned": assigned,
                             "used": len(assigned), "capacity": max(0, bounds["max"] - bounds["min"] + 1),
                             "available": max(0, bounds["max"] - bounds["min"] + 1 - len(assigned))}
    statuses = _read_gateway_status()
    return jsonify({"ok": True, "ranges": result, "endpoints": [_gateway_public_view(x, statuses) for x in store["endpoints"]]})

@app.route("/api/srt-gateway/endpoints", methods=["GET", "POST"])
@login_required
def api_srt_gateway_endpoints():
    if request.method == "GET":
        data = _read_srt_gateway_store()
        if data is None: return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
        statuses = _read_gateway_status()
        return jsonify({"ok": True, "endpoints": [_gateway_public_view(x, statuses) for x in data["endpoints"]]})
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    direction = str(payload.get("direction", "")).lower()
    route_id = str(payload.get("route_id", ""))
    requested_port_raw = payload.get("port")
    requested_port = None
    if requested_port_raw not in (None, ""):
        try:
            requested_port = int(requested_port_raw)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Requested port must be a valid integer"}), 400
    if not name or len(name) > 80 or direction not in ("publish", "read"):
        return jsonify({"ok": False, "error": "Name and direction (publish/read) are required"}), 400
    routes = {str(r.get("id")): r for r in load_routes() if r.get("id")}
    route = routes.get(route_id)
    if not route: return jsonify({"ok": False, "error": "Unknown route"}), 400
    if direction == "publish":
        source = route.get("primary_source") or {}
        if source.get("type") not in ("srt_listener", "srt_passphrase"):
            return jsonify({"ok": False, "error": "Publish gateway currently requires this route to have a MediaMTX-backed SRT listener or passphrase primary source"}), 400
        media_path = _route_ingest_path(route_id, "primary")
    else:
        media_path = route_id if route_id.startswith("route_") else f"route_{route_id}"
    try:
        def add(store):
            entries = store.setdefault("endpoints", [])
            ranges = _srt_gateway_port_ranges()
            bounds = ranges[direction]
            # Avoid collisions with every registered endpoint, including revoked records
            # retained for audit; a port is reusable only after its old record is removed.
            used = {int(e.get("port")) for e in entries if str(e.get("port", "")).isdigit()}
            if requested_port is not None:
                if not (bounds["min"] <= requested_port <= bounds["max"]):
                    raise ValueError(f"Requested port must be between {bounds['min']} and {bounds['max']} for {direction}")
                if requested_port in used:
                    raise OverflowError(f"Port {requested_port} is already reserved")
                port = requested_port
            else:
                port = next((p for p in range(bounds["min"], bounds["max"] + 1) if p not in used), None)
                if port is None: raise OverflowError("No free dedicated gateway ports")
            ep = {"id": uuid.uuid4().hex, "name": name, "direction": direction, "route_id": route_id,
                  "media_path": media_path, "port": port, "passphrase": secrets.token_urlsafe(24)[:32],
                  "enabled": True, "created_at": now_iso(), "revoked_at": None}
            entries.append(ep)
            return copy.deepcopy(ep)
        ep = _mutate_srt_gateway(add)
    except ValueError as exc: return jsonify({"ok": False, "error": str(exc)}), 400
    except OverflowError as exc: return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception: return jsonify({"ok": False, "error": "Could not securely save gateway endpoint"}), 500
    log_event(route_id, name, "srt_gateway_created", f"Dedicated SRT {direction} endpoint created on UDP {ep['port']}", "info")
    return jsonify({"ok": True, "endpoint": _gateway_public_view(ep), "connection": {
        "server": os.environ.get("PUBLIC_HOST") or os.environ.get("SERVER_PUBLIC_IP") or "",
        "port": ep["port"], "mode": "caller", "passphrase": ep["passphrase"]
    }}), 201

@app.route("/api/srt-gateway/endpoints/<endpoint_id>/toggle", methods=["POST"])
@login_required
def api_srt_gateway_toggle(endpoint_id):
    payload = request.get_json(silent=True) or {}
    explicit = payload.get("enabled") if isinstance(payload, dict) else None
    found = {"endpoint": None}
    def toggle(store):
        for ep in store.get("endpoints", []):
            if ep.get("id") == endpoint_id:
                next_state = (not bool(ep.get("enabled"))) if explicit is None else bool(explicit)
                ep["enabled"] = next_state
                ep["revoked_at"] = None if next_state else ep.get("revoked_at")
                found["endpoint"] = copy.deepcopy(ep)
                return True
        return False
    try:
        ok = _mutate_srt_gateway(toggle)
    except Exception:
        return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
    if not ok or not found["endpoint"]:
        return jsonify({"ok": False, "error": "Endpoint not found"}), 404
    ep = found["endpoint"]
    state_label = "enabled" if ep.get("enabled") else "disabled"
    log_event(ep.get("route_id", "system"), ep.get("name", "Gateway"), f"srt_gateway_{state_label}", f"Dedicated SRT endpoint on UDP {ep.get('port')} turned {state_label.upper()}", "info" if ep.get("enabled") else "warning")
    return jsonify({"ok": True, "endpoint": _gateway_public_view(ep), "enabled": bool(ep.get("enabled"))})


@app.route("/api/srt-gateway/endpoints/<endpoint_id>/passphrase", methods=["GET"])
@login_required
def api_srt_gateway_passphrase(endpoint_id):
    store = _read_srt_gateway_store()
    if store is None:
        return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
    for ep in store.get("endpoints", []):
        if ep.get("id") == endpoint_id:
            return jsonify({
                "ok": True,
                "id": ep.get("id"),
                "name": ep.get("name"),
                "port": ep.get("port"),
                "passphrase": ep.get("passphrase", ""),
            })
    return jsonify({"ok": False, "error": "Endpoint not found"}), 404


@app.route("/api/srt-gateway/endpoints/<endpoint_id>", methods=["DELETE"])
@login_required
def api_srt_gateway_revoke(endpoint_id):
    permanent = str(request.args.get("permanent", "")).lower() in ("1", "true", "yes")
    found = {"endpoint": None}
    if permanent:
        def remove_ep(store):
            endpoints = store.get("endpoints", [])
            for idx, ep in enumerate(endpoints):
                if ep.get("id") == endpoint_id:
                    found["endpoint"] = endpoints.pop(idx)
                    return True
            return False
        try:
            changed = _mutate_srt_gateway(remove_ep)
        except Exception:
            return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
        if not changed:
            return jsonify({"ok": False, "error": "Endpoint not found"}), 404
        log_event(found["endpoint"].get("route_id", "system"), found["endpoint"].get("name", "Gateway"), "srt_gateway_deleted", "Dedicated SRT endpoint permanently deleted", "warning")
        return jsonify({"ok": True, "message": "Endpoint deleted; gateway supervisor will terminate its process if active"})
    def revoke(store):
        for ep in store.get("endpoints", []):
            if ep.get("id") == endpoint_id and not ep.get("revoked_at"):
                ep["enabled"] = False; ep["revoked_at"] = now_iso(); found["endpoint"] = ep
                return True
        return False
    try: changed = _mutate_srt_gateway(revoke)
    except Exception: return jsonify({"ok": False, "error": "Gateway registry unavailable"}), 503
    if not changed: return jsonify({"ok": False, "error": "Endpoint not found or already revoked"}), 404
    log_event(found["endpoint"].get("route_id", "system"), found["endpoint"].get("name", "Gateway"), "srt_gateway_revoked", "Dedicated SRT endpoint revoked", "warning")
    return jsonify({"ok": True, "message": "Endpoint revoked; gateway supervisor will terminate its process"})


def _read_remote_prod_store():
    if not os.path.exists(REMOTE_PROD_FILE):
        return {"version": 1, "endpoints": []}
    try:
        with open(REMOTE_PROD_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), list):
            return None
        return data
    except Exception:
        return None


def _mutate_remote_prod(mutator):
    os.makedirs(os.path.dirname(os.path.abspath(REMOTE_PROD_FILE)), mode=0o700, exist_ok=True)
    with _remote_prod_lock:
        lock_fd = os.open(REMOTE_PROD_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = _read_remote_prod_store()
            if data is None:
                raise RuntimeError("Remote production registry is corrupt or unreadable")
            result = mutator(data)
            atomic_write_json(REMOTE_PROD_FILE, data, mode=0o600)
            return result
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def _read_remote_prod_status():
    try:
        with open(REMOTE_PROD_STATUS_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _remote_prod_ranges():
    return {
        "in": {"min": REMOTE_PROD_IN_MIN, "max": REMOTE_PROD_IN_MAX},
        "out": {"min": REMOTE_PROD_OUT_MIN, "max": REMOTE_PROD_OUT_MAX},
    }


def _remote_prod_public_view(ep, statuses=None, paths_map=None):
    view = _gateway_public_view(ep, statuses)
    rp_dir = ep.get("rp_direction") or ("in" if ep.get("direction") == "publish" else "out")
    media_path = str(ep.get("media_path", ""))
    pinfo = (paths_map or {}).get(media_path, {}) if media_path else {}
    host = get_server_public_ip() or ""
    view["rp_direction"] = rp_dir
    view["media_path"] = media_path
    view["source_label"] = ep.get("source_label") or media_path
    view["batch_id"] = ep.get("batch_id")
    view["batch_name"] = ep.get("batch_name")
    view["camera_index"] = ep.get("camera_index")
    view["audio_mode"] = str(ep.get("audio_mode") or "multitrack")
    view["live"] = {
        "ready": bool(pinfo.get("ready")),
        "tracks": pinfo.get("tracks", []) if isinstance(pinfo, dict) else [],
        "bytes_received": pinfo.get("bytesReceived") if isinstance(pinfo, dict) else None,
        "bytes_sent": pinfo.get("bytesSent") if isinstance(pinfo, dict) else None,
        "reader_count": pinfo.get("readerCount", 0) if isinstance(pinfo, dict) else 0,
    }
    view["internal_rtmp_url"] = f"rtmp://127.0.0.1:1935/{media_path}" if media_path else ""
    view["internal_rtsp_url"] = f"rtsp://127.0.0.1:8554/{media_path}" if media_path else ""
    view["preview_url"] = f"/preview/{media_path}" if media_path else ""
    view["server_host"] = host
    return view


@app.route("/api/remote-prod/ports", methods=["GET", "POST"])
@login_required
def api_remote_prod_ports():
    if request.method == "GET":
        store = _read_remote_prod_store()
        if store is None:
            return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
        ranges = _remote_prod_ranges()
        registered = store.get("endpoints", [])
        summary = {}
        for rp_dir, bounds in ranges.items():
            assigned = sorted({
                int(ep["port"]) for ep in registered
                if (ep.get("rp_direction") or ("in" if ep.get("direction") == "publish" else "out")) == rp_dir
                and str(ep.get("port", "")).isdigit()
                and bounds["min"] <= int(ep["port"]) <= bounds["max"]
            })
            cap = max(0, bounds["max"] - bounds["min"] + 1)
            summary[rp_dir] = {
                **bounds,
                "assigned": assigned,
                "used": len(assigned),
                "capacity": cap,
                "available": max(0, cap - len(assigned)),
            }
        statuses = _read_remote_prod_status()
        paths_map = {p.get("name"): p for p in get_mediamtx_paths() if isinstance(p, dict) and p.get("name")}
        return jsonify({
            "ok": True,
            "ranges": summary,
            "endpoints": [_remote_prod_public_view(ep, statuses, paths_map) for ep in registered],
        })

    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    rp_dir = str(payload.get("rp_direction") or payload.get("direction") or "").lower()
    if rp_dir == "publish":
        rp_dir = "in"
    elif rp_dir == "read":
        rp_dir = "out"
    if not name or len(name) > 80 or rp_dir not in ("in", "out"):
        return jsonify({"ok": False, "error": "Name and direction (in/out) are required"}), 400

    requested_port_raw = payload.get("port")
    requested_port = None
    if requested_port_raw not in (None, ""):
        try:
            requested_port = int(requested_port_raw)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Requested port must be a valid integer"}), 400

    target = str(payload.get("source_target", "")).strip()
    audio_mode = str(payload.get("audio_mode") or "multitrack").lower()
    if audio_mode not in ("multitrack", "single_stereo"):
        audio_mode = "multitrack"
    routes = {str(r.get("id")): r for r in load_routes() if r.get("id")}
    direction = "publish" if rp_dir == "in" else "read"

    try:
        def add(store):
            entries = store.setdefault("endpoints", [])
            bounds = _remote_prod_ranges()[rp_dir]
            used = {int(e.get("port")) for e in entries if str(e.get("port", "")).isdigit()}
            if requested_port is not None:
                if not (bounds["min"] <= requested_port <= bounds["max"]):
                    raise ValueError(f"Requested port must be between {bounds['min']} and {bounds['max']} for {rp_dir.upper()}")
                if requested_port in used:
                    raise OverflowError(f"Port {requested_port} is already reserved")
                port = requested_port
            else:
                port = next((p for p in range(bounds["min"], bounds["max"] + 1) if p not in used), None)
                if port is None:
                    raise OverflowError(f"No free remote production {rp_dir.upper()} ports")

            if rp_dir == "in":
                if target and target in routes:
                    route_id = target
                    media_path = _route_ingest_path(route_id, "primary")
                    source_label = f"Route {routes[route_id].get('name', route_id)}"
                else:
                    route_id = f"rp_in_{port}"
                    media_path = f"rp_in_{port}"
                    source_label = f"Standalone Ingest ({media_path})"
            else:
                if target.startswith("rp_in_"):
                    route_id = target
                    media_path = target
                    source_label = f"From Input ({target})"
                elif target and target in routes:
                    route_id = target
                    media_path = target if target.startswith("route_") else f"route_{target}"
                    source_label = f"From Route {routes[target].get('name', target)}"
                else:
                    raise ValueError("Output port requires selecting an Input port or Route source")

            ep = {
                "id": uuid.uuid4().hex,
                "name": name,
                "rp_direction": rp_dir,
                "direction": direction,
                "route_id": route_id,
                "media_path": media_path,
                "source_label": source_label,
                "port": port,
                "passphrase": secrets.token_urlsafe(24)[:32],
                "audio_mode": audio_mode,
                "enabled": True,
                "created_at": now_iso(),
                "revoked_at": None,
            }
            entries.append(ep)
            return copy.deepcopy(ep)

        ep = _mutate_remote_prod(add)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except OverflowError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception:
        return jsonify({"ok": False, "error": "Could not save remote production port"}), 500

    log_event(ep["route_id"], name, "remote_prod_created", f"Remote Production {rp_dir.upper()} port reserved on UDP {ep['port']}", "info")
    host = get_server_public_ip() or ""
    return jsonify({
        "ok": True,
        "endpoint": _remote_prod_public_view(ep),
        "connection": {
            "server": host,
            "port": ep["port"],
            "mode": "caller",
            "passphrase": ep["passphrase"],
            "media_path": ep["media_path"],
            "srt_url": f"srt://{host}:{ep['port']}?mode=caller&passphrase={ep['passphrase']}" if host else "",
        },
    }), 201


@app.route("/api/remote-prod/ports/<endpoint_id>/toggle", methods=["POST"])
@login_required
def api_remote_prod_toggle(endpoint_id):
    payload = request.get_json(silent=True) or {}
    explicit = payload.get("enabled") if isinstance(payload, dict) else None
    found = {"endpoint": None}
    def toggle(store):
        for ep in store.get("endpoints", []):
            if ep.get("id") == endpoint_id:
                next_state = (not bool(ep.get("enabled"))) if explicit is None else bool(explicit)
                ep["enabled"] = next_state
                ep["revoked_at"] = None if next_state else ep.get("revoked_at")
                found["endpoint"] = copy.deepcopy(ep)
                return True
        return False
    try:
        ok = _mutate_remote_prod(toggle)
    except Exception:
        return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
    if not ok or not found["endpoint"]:
        return jsonify({"ok": False, "error": "Port not found"}), 404
    ep = found["endpoint"]
    state_label = "enabled" if ep.get("enabled") else "disabled"
    log_event(ep.get("route_id", "system"), ep.get("name", "RemoteProd"), f"remote_prod_{state_label}", f"Remote Production UDP {ep.get('port')} turned {state_label.upper()}", "info" if ep.get("enabled") else "warning")
    return jsonify({"ok": True, "endpoint": _remote_prod_public_view(ep), "enabled": bool(ep.get("enabled"))})


@app.route("/api/remote-prod/ports/<endpoint_id>/passphrase", methods=["GET"])
@login_required
def api_remote_prod_passphrase(endpoint_id):
    store = _read_remote_prod_store()
    if store is None:
        return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
    for ep in store.get("endpoints", []):
        if ep.get("id") == endpoint_id:
            return jsonify({
                "ok": True,
                "id": ep.get("id"),
                "name": ep.get("name"),
                "port": ep.get("port"),
                "media_path": ep.get("media_path", ""),
                "passphrase": ep.get("passphrase", ""),
            })
    return jsonify({"ok": False, "error": "Port not found"}), 404


@app.route("/api/remote-prod/ports/<endpoint_id>", methods=["DELETE"])
@login_required
def api_remote_prod_delete(endpoint_id):
    found = {"endpoint": None}
    def remove_ep(store):
        endpoints = store.get("endpoints", [])
        for idx, ep in enumerate(endpoints):
            if ep.get("id") == endpoint_id:
                found["endpoint"] = endpoints.pop(idx)
                return True
        return False
    try:
        changed = _mutate_remote_prod(remove_ep)
    except Exception:
        return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
    if not changed:
        return jsonify({"ok": False, "error": "Port not found"}), 404
    log_event(found["endpoint"].get("route_id", "system"), found["endpoint"].get("name", "RemoteProd"), "remote_prod_deleted", f"Remote Production UDP {found['endpoint'].get('port')} deleted", "warning")
    return jsonify({"ok": True, "message": "Remote production port deleted"})


@app.route("/api/remote-prod/batch", methods=["POST"])
@login_required
def api_remote_prod_batch_create():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip() or "RemoteProd"
    if len(name) > 60:
        return jsonify({"ok": False, "error": "Production name must be 60 characters or fewer"}), 400
    try:
        camera_count = int(payload.get("camera_count", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Camera count must be an integer"}), 400
    if not (1 <= camera_count <= 100):
        return jsonify({"ok": False, "error": "Camera count must be between 1 and 100"}), 400
    initial_enabled = bool(payload.get("enabled", True))
    audio_mode = str(payload.get("audio_mode") or "multitrack").lower()
    if audio_mode not in ("multitrack", "single_stereo"):
        audio_mode = "multitrack"
    batch_id = uuid.uuid4().hex[:8]
    ranges = _remote_prod_ranges()

    try:
        def create_batch(store):
            entries = store.setdefault("endpoints", [])
            used = {int(e.get("port")) for e in entries if str(e.get("port", "")).isdigit()}
            free_in = [p for p in range(ranges["in"]["min"], ranges["in"]["max"] + 1) if p not in used]
            free_out = [p for p in range(ranges["out"]["min"], ranges["out"]["max"] + 1) if p not in used]
            if len(free_in) < camera_count or len(free_out) < camera_count:
                raise OverflowError(
                    f"Not enough free ports (need {camera_count} IN & {camera_count} OUT; "
                    f"available: {len(free_in)} IN, {len(free_out)} OUT)"
                )
            created_pairs = []
            ts = now_iso()
            for idx in range(1, camera_count + 1):
                in_port = free_in[idx - 1]
                out_port = free_out[idx - 1]
                media_path = f"rp_in_{in_port}"
                in_ep = {
                    "id": uuid.uuid4().hex,
                    "name": f"{name} CAM {idx} IN",
                    "rp_direction": "in",
                    "direction": "publish",
                    "route_id": media_path,
                    "media_path": media_path,
                    "source_label": f"{name} · CAM {idx} Ingest",
                    "batch_id": batch_id,
                    "batch_name": name,
                    "camera_index": idx,
                    "port": in_port,
                    "passphrase": secrets.token_urlsafe(24)[:32],
                    "audio_mode": audio_mode,
                    "enabled": initial_enabled,
                    "created_at": ts,
                    "revoked_at": None,
                }
                out_ep = {
                    "id": uuid.uuid4().hex,
                    "name": f"{name} CAM {idx} OUT",
                    "rp_direction": "out",
                    "direction": "read",
                    "route_id": media_path,
                    "media_path": media_path,
                    "source_label": f"{name} · From CAM {idx} (UDP {in_port})",
                    "batch_id": batch_id,
                    "batch_name": name,
                    "camera_index": idx,
                    "port": out_port,
                    "passphrase": secrets.token_urlsafe(24)[:32],
                    "audio_mode": audio_mode,
                    "enabled": initial_enabled,
                    "created_at": ts,
                    "revoked_at": None,
                }
                entries.extend([in_ep, out_ep])
                created_pairs.append((copy.deepcopy(in_ep), copy.deepcopy(out_ep)))
            return created_pairs

        pairs = _mutate_remote_prod(create_batch)
    except OverflowError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception:
        return jsonify({"ok": False, "error": "Could not create remote production batch"}), 500

    host = get_server_public_ip() or ""
    cameras = []
    for in_ep, out_ep in pairs:
        cameras.append({
            "camera_index": in_ep["camera_index"],
            "in_port": in_ep["port"],
            "in_passphrase": in_ep["passphrase"],
            "in_srt_url": f"srt://{host}:{in_ep['port']}?mode=caller&passphrase={in_ep['passphrase']}" if host else "",
            "out_port": out_ep["port"],
            "out_passphrase": out_ep["passphrase"],
            "out_srt_url": f"srt://{host}:{out_ep['port']}?mode=caller&passphrase={out_ep['passphrase']}" if host else "",
            "media_path": in_ep["media_path"],
            "audio_mode": audio_mode,
        })
    log_event("system", name, "remote_prod_batch_created", f"Created {camera_count} IN + {camera_count} OUT ports for '{name}' ({audio_mode})", "info")
    return jsonify({"ok": True, "batch_id": batch_id, "name": name, "camera_count": camera_count, "audio_mode": audio_mode, "server": host, "cameras": cameras}), 201


@app.route("/api/remote-prod/batch/<batch_id>/toggle", methods=["POST"])
@login_required
def api_remote_prod_batch_toggle(batch_id):
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", True))
    def toggle_batch(store):
        count = 0
        for ep in store.get("endpoints", []):
            if ep.get("batch_id") == batch_id:
                ep["enabled"] = enabled
                ep["revoked_at"] = None if enabled else ep.get("revoked_at")
                count += 1
        return count
    try:
        count = _mutate_remote_prod(toggle_batch)
    except Exception:
        return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
    if not count:
        return jsonify({"ok": False, "error": "Production batch not found"}), 404
    log_event("system", f"Batch {batch_id}", "remote_prod_batch_toggled", f"Turned {'ON' if enabled else 'OFF'} {count} ports in batch {batch_id}", "info" if enabled else "warning")
    return jsonify({"ok": True, "updated": count, "enabled": enabled})


@app.route("/api/remote-prod/batch/<batch_id>", methods=["DELETE"])
@login_required
def api_remote_prod_batch_delete(batch_id):
    def delete_batch(store):
        before = len(store.get("endpoints", []))
        store["endpoints"] = [ep for ep in store.get("endpoints", []) if ep.get("batch_id") != batch_id]
        return before - len(store["endpoints"])
    try:
        removed = _mutate_remote_prod(delete_batch)
    except Exception:
        return jsonify({"ok": False, "error": "Remote production registry unavailable"}), 503
    if not removed:
        return jsonify({"ok": False, "error": "Production batch not found"}), 404
    log_event("system", f"Batch {batch_id}", "remote_prod_batch_deleted", f"Deleted {removed} ports in batch {batch_id}", "warning")
    return jsonify({"ok": True, "deleted": removed})


@app.route("/api/devices", methods=["GET"])
@login_required
def api_universal_devices():
    """Unified, secret-free view of native credentials and dedicated gateway devices."""
    clients = _read_client_store_unlocked()
    gateways = _read_srt_gateway_store()
    if clients is None or gateways is None:
        return jsonify({"ok": False, "error": "Device registry unavailable"}), 503
    statuses = _read_gateway_status()
    devices = []
    for client in clients.get("clients", []):
        grants = client.get("grants") if isinstance(client.get("grants"), dict) else {}
        devices.append({"id": client.get("id"), "name": client.get("name"), "username": client.get("username"),
                        "method": "native", "protocols": client.get("protocols", []), "grants": grants,
                        "status": "revoked" if client.get("revoked_at") else ("expired" if _client_is_expired(client) else "provisioned"),
                        "created_at": client.get("created_at"), "expires_at": client.get("expires_at")})
    for ep in gateways.get("endpoints", []):
        public = _gateway_public_view(ep, statuses)
        devices.append({"id": public.get("id"), "name": public.get("name"), "method": "srt_gateway",
                        "protocols": ["srt"], "route_id": public.get("route_id"), "direction": public.get("direction"),
                        "port": public.get("port"), "status": "revoked" if public.get("revoked_at") else public.get("runtime_status"),
                        "enabled": public.get("enabled"), "created_at": public.get("created_at"), "last_seen": public.get("last_seen")})
    return jsonify({"ok": True, "devices": devices})


# =========================================================================
# SRT Live Server (SLS) Telemetry Collector
# =========================================================================
sls_stats_data = []
sls_stats_lock = threading.Lock()
sls_stats_last_update = 0

@app.route("/api/sls/stat", methods=["POST"])
def api_sls_stat():
    # SLS is retained for private/legacy operations only. Its telemetry webhook is
    # local-only so an Internet client cannot forge listener statistics.
    try:
        peer = ipaddress.ip_address(request.remote_addr or "")
        if not peer.is_loopback:
            return "forbidden\n", 403
    except ValueError:
        return "forbidden\n", 403
    raw = request.get_data(as_text=True) or ""
    items = []
    if raw.strip():
        # SLS stat payload is formatted as concatenated JSON objects: {...}{...}{...}
        cleaned = re.sub(r'\}\s*\{', '},{', raw.strip())
        if not cleaned.startswith('['):
            cleaned = '[' + cleaned + ']'
        try:
            items = json.loads(cleaned)
        except Exception:
            matches = re.findall(r'\{[^{}]+\}', raw)
            for m in matches[:500]:
                try:
                    item = json.loads(m)
                    if isinstance(item, dict):
                        items.append(item)
                except Exception:
                    pass
    if not isinstance(items, list):
        return "bad request\n", 400
    items = [item for item in items[:500] if isinstance(item, dict)]
    now_ts = time.time()
    if IS_SUPERVISOR_LEADER:
        _local_update_sls_stats(items, ts=now_ts)
    else:
        try:
            _rpc_call("update_sls_stats", {"items": items, "ts": now_ts}, timeout=5.0)
        except Exception:
            _local_update_sls_stats(items, ts=now_ts)
    return "ok\n", 200


@app.route("/api/srt/inbound", methods=["GET"])
@login_required
def api_srt_inbound():
    srt_conns = get_mediamtx_srt_connections()
    paths = get_mediamtx_paths()
    paths_map = {p.get("name"): p for p in paths if isinstance(p, dict)}
    routes = load_routes()
    # Build bidirectional map of all path names associated with each route
    route_by_path = {}
    for r in routes:
        rid = r.get("id")
        if not rid:
            continue
        route_by_path[rid] = r
        if not rid.startswith("route_"):
            route_by_path[f"route_{rid}"] = r
        for protected_path in _route_path_aliases(r):
            route_by_path[protected_path] = r
        p_sid = r.get("primary_source", {}).get("stream_id", "").strip()
        if p_sid:
            route_by_path[p_sid] = r
        s_sid = r.get("secondary_source", {}).get("stream_id", "").strip()
        if s_sid:
            route_by_path[s_sid] = r
        for d in r.get("destinations", []):
            d_sid = d.get("stream_id", "").strip()
            if d_sid:
                route_by_path[d_sid] = r

    consolidated_pubs = {}
    readers = []
    total_rx_rate = 0.0
    total_tx_rate = 0.0

    now = time.time()
    for c in srt_conns:
        if not isinstance(c, dict):
            continue
        path_name = c.get("path", "")
        remote_addr = c.get("remoteAddr", "")
        state = c.get("state", "publish")
        rtt = round(float(c.get("msRTT", 0)), 2)

        if state == "read":
            tx_rate = round(float(c.get("mbpsSendRate", 0)), 2)
            rx_rate = round(float(c.get("mbpsReceiveRate", 0)), 2)
            loss_pct = round(float(c.get("packetsSendLossRate", 0) or c.get("packetsReceivedLossRate", 0)), 2)
            drops = int(c.get("packetsSendDrop", 0) or c.get("packetsReceivedDrop", 0))
            bytes_count = int(c.get("bytesSent", 0))
            bytes_mb = round(bytes_count / (1024 * 1024), 2)
            total_tx_rate += tx_rate
        else:
            rx_rate = round(float(c.get("mbpsReceiveRate", 0)), 2)
            tx_rate = round(float(c.get("mbpsSendRate", 0)), 2)
            loss_pct = round(float(c.get("packetsReceivedLossRate", 0)), 2)
            drops = int(c.get("packetsReceivedDrop", 0))
            bytes_count = int(c.get("bytesReceived", 0))
            bytes_mb = round(bytes_count / (1024 * 1024), 2)
            total_rx_rate += rx_rate

        path_info = paths_map.get(path_name, {})
        created_str = c.get("created", "")
        duration_sec = 0
        if created_str:
            try:
                clean_str = re.sub(r'(\.\d{6})\d+', r'\1', created_str.replace("Z", "+00:00"))
                dt = datetime.fromisoformat(clean_str)
                duration_sec = int(now - dt.timestamp())
            except Exception:
                pass

        if duration_sec <= 0 and path_info:
            ready_str = path_info.get("readyTime") or path_info.get("onlineTime") or ""
            if ready_str:
                try:
                    clean_ready = re.sub(r'(\.\d{6})\d+', r'\1', ready_str.replace("Z", "+00:00"))
                    dt = datetime.fromisoformat(clean_ready)
                    duration_sec = int(now - dt.timestamp())
                except Exception:
                    pass

        health = classify_health(rtt, loss_pct, drops)
        tracks = path_info.get("tracks", [])
        matched_route = route_by_path.get(path_name)

        if state == "read":
            readers.append({
                "id": c.get("id"),
                "stream_id": path_name,
                "remote_addr": remote_addr,
                "state": "read",
                "mbps_rate": tx_rate,
                "mbps_rx": rx_rate,
                "mbps_tx": tx_rate,
                "rtt_ms": rtt,
                "loss_pct": loss_pct,
                "dropped_packets": drops,
                "retransmitted_packets": int(c.get("packetsRetrans", 0)),
                "packet_loss_count": int(c.get("packetsSendLoss", 0)),
                "buffer_delay_ms": int(c.get("msSendTsbPdDelay", 0)),
                "buffer_current_ms": int(c.get("msSendBuf", 0)),
                "bytes_mb": bytes_mb,
                "bytes_received_mb": bytes_mb,
                "link_capacity_mbps": round(float(c.get("mbpsLinkCapacity", 0)), 2),
                "duration_seconds": max(0, duration_sec),
                "health": health,
                "tracks": tracks,
                "routed": bool(matched_route),
                "route_id": matched_route.get("id") if matched_route else None,
                "route_name": matched_route.get("name") if matched_route else None
            })
        else:
            # Publisher
            if matched_route:
                route_id = matched_route.get("id")
                is_local = "127.0.0.1" in remote_addr or "localhost" in remote_addr
                client_disp = "127.0.0.1 (Route Engine)" if is_local else remote_addr
                if route_id not in consolidated_pubs:
                    consolidated_pubs[route_id] = {
                        "id": c.get("id"),
                        "stream_id": path_name,
                        "preview_stream_id": path_name,
                        "remote_addr": client_disp,
                        "state": "publish",
                        "mbps_rate": rx_rate,
                        "mbps_rx": rx_rate,
                        "mbps_tx": tx_rate,
                        "rtt_ms": rtt,
                        "loss_pct": loss_pct,
                        "dropped_packets": drops,
                        "retransmitted_packets": int(c.get("packetsReceivedRetrans", 0)),
                        "packet_loss_count": int(c.get("packetsReceivedLoss", 0)),
                        "buffer_delay_ms": int(c.get("msReceiveTsbPdDelay", 0)),
                        "buffer_current_ms": int(c.get("msReceiveBuf", 0)),
                        "bytes_mb": bytes_mb,
                        "bytes_received_mb": bytes_mb,
                        "link_capacity_mbps": round(float(c.get("mbpsLinkCapacity", 0)), 2),
                        "duration_seconds": max(0, duration_sec),
                        "health": health,
                        "tracks": tracks,
                        "routed": True,
                        "route_id": route_id,
                        "route_name": matched_route.get("name")
                    }
                else:
                    item = consolidated_pubs[route_id]
                    if rx_rate > item["mbps_rx"]:
                        item["mbps_rx"] = rx_rate
                        item["mbps_rate"] = rx_rate
                        item["stream_id"] = path_name
                        item["rtt_ms"] = rtt
                        item["loss_pct"] = loss_pct
                    item["bytes_received_mb"] = max(item["bytes_received_mb"], bytes_mb)
                    item["duration_seconds"] = max(item["duration_seconds"], duration_sec)
                    if tracks and not item["tracks"]:
                        item["tracks"] = tracks
            else:
                ext_key = f"ext_{c.get('id', path_name)}"
                consolidated_pubs[ext_key] = {
                    "id": c.get("id"),
                    "stream_id": path_name,
                    "preview_stream_id": path_name,
                    "remote_addr": remote_addr,
                    "state": "publish",
                    "mbps_rate": rx_rate,
                    "mbps_rx": rx_rate,
                    "mbps_tx": tx_rate,
                    "rtt_ms": rtt,
                    "loss_pct": loss_pct,
                    "dropped_packets": drops,
                    "retransmitted_packets": int(c.get("packetsReceivedRetrans", 0)),
                    "packet_loss_count": int(c.get("packetsReceivedLoss", 0)),
                    "buffer_delay_ms": int(c.get("msReceiveTsbPdDelay", 0)),
                    "buffer_current_ms": int(c.get("msReceiveBuf", 0)),
                    "bytes_mb": bytes_mb,
                    "bytes_received_mb": bytes_mb,
                    "link_capacity_mbps": round(float(c.get("mbpsLinkCapacity", 0)), 2),
                    "duration_seconds": max(0, duration_sec),
                    "health": health,
                    "tracks": tracks,
                    "routed": False,
                    "route_id": None,
                    "route_name": None
                }

    # Also discover RTMP/RTSP paths (e.g. mobile camera broadcaster or route preview)
    for p in paths:
        if not isinstance(p, dict):
            continue
        p_name = p.get("name", "")
        if not p_name:
            continue
        source = p.get("source", {})
        if not (isinstance(source, dict) and source.get("type")):
            continue

        matched_route = route_by_path.get(p_name)
        if matched_route:
            route_id = matched_route.get("id")
            # If this route is already represented by an active SRT publisher, do not duplicate!
            if route_id in consolidated_pubs:
                continue
            tracks = p.get("tracks", [])
            bytes_count = int(p.get("bytesReceived", 0))
            bytes_mb = round(bytes_count / (1024 * 1024), 2)
            ready_str = p.get("readyTime") or p.get("onlineTime") or ""
            rtmp_duration = 0
            if ready_str:
                try:
                    clean_ready = re.sub(r'(\.\d{6})\d+', r'\1', ready_str.replace("Z", "+00:00"))
                    dt = datetime.fromisoformat(clean_ready)
                    rtmp_duration = max(0, int(now - dt.timestamp()))
                except Exception:
                    pass
            consolidated_pubs[route_id] = {
                "id": source.get("id", p_name),
                "stream_id": p_name,
                "preview_stream_id": p_name,
                "remote_addr": "127.0.0.1 (Route Engine)",
                "state": "publish",
                "mbps_rate": 0.0,
                "mbps_rx": 0.0,
                "mbps_tx": 0.0,
                "rtt_ms": 0,
                "loss_pct": 0.0,
                "dropped_packets": 0,
                "retransmitted_packets": 0,
                "packet_loss_count": 0,
                "buffer_delay_ms": 0,
                "buffer_current_ms": 0,
                "bytes_received_mb": bytes_mb,
                "bytes_sent_mb": 0.0,
                "duration_seconds": rtmp_duration,
                "health": "Healthy",
                "tracks": tracks if tracks else ["H264", "MPEG-4 Audio"],
                "routed": True,
                "route_id": route_id,
                "route_name": matched_route.get("name")
            }
        else:
            # External RTMP publisher (e.g. mobile camera)
            if not any(pub.get("stream_id") == p_name for pub in consolidated_pubs.values()):
                tracks = p.get("tracks", [])
                bytes_count = int(p.get("bytesReceived", 0))
                bytes_mb = round(bytes_count / (1024 * 1024), 2)
                ready_str = p.get("readyTime") or p.get("onlineTime") or ""
                rtmp_duration = 0
                if ready_str:
                    try:
                        clean_ready = re.sub(r'(\.\d{6})\d+', r'\1', ready_str.replace("Z", "+00:00"))
                        dt = datetime.fromisoformat(clean_ready)
                        rtmp_duration = max(0, int(now - dt.timestamp()))
                    except Exception:
                        pass
                consolidated_pubs[f"ext_rtmp_{p_name}"] = {
                    "id": source.get("id", p_name),
                    "stream_id": p_name,
                    "preview_stream_id": p_name,
                    "remote_addr": f"{source.get('type', 'rtmp')}",
                    "state": "publish",
                    "mbps_rate": 0.0,
                    "mbps_rx": 0.0,
                    "mbps_tx": 0.0,
                    "rtt_ms": 0,
                    "loss_pct": 0.0,
                    "dropped_packets": 0,
                    "retransmitted_packets": 0,
                    "packet_loss_count": 0,
                    "buffer_delay_ms": 0,
                    "buffer_current_ms": 0,
                    "bytes_received_mb": bytes_mb,
                    "bytes_sent_mb": 0.0,
                    "duration_seconds": rtmp_duration,
                    "health": "Healthy",
                    "tracks": tracks if tracks else ["Camera Broadcaster"],
                    "routed": False,
                    "route_id": None,
                    "route_name": None
                }

    # Also surface active Hardware SRT Compatibility Gateway endpoints
    gw_store = _read_srt_gateway_store() or {}
    gw_statuses = _read_gateway_status() or {}
    routes_by_id = {str(r.get("id")): r for r in routes if r.get("id")}
    for ep in gw_store.get("endpoints", []):
        if not isinstance(ep, dict) or not ep.get("enabled"):
            continue
        eid = str(ep.get("id", ""))
        st = gw_statuses.get(eid, {})
        if not isinstance(st, dict) or st.get("status") != "running":
            continue
        direction = ep.get("direction")
        media_path = ep.get("media_path", "")
        path_info = paths_map.get(media_path, {})
        if not path_info.get("ready"):
            continue
        ep_route_id = str(ep.get("route_id", ""))
        matched_route = routes_by_id.get(ep_route_id) or route_by_path.get(media_path)
        ep_route_name = matched_route.get("name") if matched_route else ep_route_id
        ep_port = ep.get("port")
        ep_name = ep.get("name") or f"UDP {ep_port}"
        tracks = path_info.get("tracks", [])
        if direction == "publish":
            if ep_route_id in consolidated_pubs:
                consolidated_pubs[ep_route_id]["remote_addr"] = f"Hardware SRT (UDP {ep_port})"
                consolidated_pubs[ep_route_id]["stream_id"] = f"{ep_name} · {media_path}"
        elif direction == "read":
            readers.append({
                "id": f"gw_{eid}",
                "stream_id": f"{ep_name} (UDP {ep_port})",
                "preview_stream_id": media_path,
                "remote_addr": f"Hardware SRT (UDP {ep_port})",
                "state": "read",
                "mbps_rate": 0.0,
                "mbps_rx": 0.0,
                "mbps_tx": 0.0,
                "rtt_ms": 0,
                "loss_pct": 0.0,
                "dropped_packets": 0,
                "retransmitted_packets": 0,
                "packet_loss_count": 0,
                "buffer_delay_ms": 200,
                "buffer_current_ms": 0,
                "bytes_mb": round(int(path_info.get("bytesSent", 0)) / (1024 * 1024), 2),
                "bytes_sent_mb": round(int(path_info.get("bytesSent", 0)) / (1024 * 1024), 2),
                "duration_seconds": 0,
                "health": "Healthy",
                "tracks": tracks,
                "routed": bool(matched_route),
                "route_id": ep_route_id or None,
                "route_name": ep_route_name,
            })

    publishers = list(consolidated_pubs.values())

    # Legacy SLS telemetry is intentionally not merged into route metrics.
    # SLS is retired from public distribution; its webhook remains loopback-only.

    port_info = {"port": 8890}
    try:
        r = requests.get(f"{MEDIAMTX_API}/v3/config/global/get", timeout=2.0)
        addr = r.json().get("srtAddress", ":8890")
        match = re.search(r":(\d+)$", addr)
        port_info["port"] = int(match.group(1)) if match else 8890
    except Exception:
        pass

    host = request.host.split(":")[0]

    return jsonify({
        "ok": True,
        "publishers": publishers,
        "readers": readers,
        "total_publishers": len(publishers),
        "total_readers": len(readers),
        "total_rx_rate_mbps": round(total_rx_rate, 2),
        "total_tx_rate_mbps": round(total_tx_rate, 2),
        "srt_port": port_info["port"],
        "server_host": host
    })


# =========================================================================
@atexit.register
def cleanup_all():
    """Best-effort graceful shutdown for the elected supervisor worker."""
    _SUPERVISOR_STOP.set()
    if IS_SUPERVISOR_LEADER:
        try:
            sock = app.config.get("SUPERVISOR_IPC_SOCK")
            if sock:
                sock.close()
        except Exception:
            pass
        # Let the supervisor leave its current cycle before taking the process snapshot.
        if _SUPERVISOR_THREAD and _SUPERVISOR_THREAD.is_alive():
            _SUPERVISOR_THREAD.join(timeout=5.0)
        # Stop each FFmpeg process group and close its capture thread/file handles.
        with active_routes_lock:
            route_ids = list(active_routes)
        for route_id in route_ids:
            try:
                _local_stop_route_process(route_id)
            except Exception:
                logger.exception("Failed to stop route %s during shutdown", route_id)
        flush_events_to_disk()
        for thread in (_SUPERVISOR_THREAD, _IPC_THREAD):
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        try:
            if os.path.exists(_SUPERVISOR_SOCK_PATH):
                os.unlink(_SUPERVISOR_SOCK_PATH)
        except Exception:
            pass
        try:
            lock_fp = app.config.get("SUPERVISOR_LOCK_FP")
            if lock_fp:
                lock_fp.close()
        except Exception:
            pass
        # Checkpoint only after route/supervisor activity has stopped.
        checkpoint_sqlite_database(SECURITY_DB_FILE)
        checkpoint_sqlite_database(RESOURCE_DB_FILE)



# Start background threads after all module globals & routes are initialized
ensure_supervisor_leader()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Starting Makasna Live Video Transport Gateway on port {port}...")
    app.run(host="0.0.0.0", port=port, threaded=True)
