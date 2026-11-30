#!/usr/bin/env python3
"""
Makasna Live Video Transport Gateway
Route-based live streaming gateway with multi-destination fan-out,
failover policies, real-time SRT/IP telemetry, and process supervision.
"""

import os
import sys
import secrets

os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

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
from urllib.parse import urlsplit, parse_qs
from flask import Flask, render_template, request, jsonify, send_from_directory, session, redirect, url_for, Response
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_urlsafe(32)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=60)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "admin")
DASHBOARD_PASS = os.environ.get("DASHBOARD_PASS")
if not os.environ.get("SECRET_KEY"):
    logging.getLogger(__name__).warning("SECRET_KEY is not set; sessions will be invalidated on restart.")
if not DASHBOARD_PASS:
    logging.getLogger(__name__).warning("DASHBOARD_PASS is not set; first-run setup will be required.")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

from werkzeug.security import generate_password_hash, check_password_hash
import hashlib

# First-run setup: credentials are stored hashed in auth_config.json after the
# operator completes the setup wizard. Until then, env defaults (if any) apply.
AUTH_CONFIG_FILE = os.path.join(BASE_DIR, "auth_config.json")
_auth_state_lock = threading.Lock()

def _write_auth_config(data):
    with _auth_state_lock:
        tmp = AUTH_CONFIG_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, AUTH_CONFIG_FILE)
        try:
            os.chmod(AUTH_CONFIG_FILE, 0o600)
        except Exception:
            pass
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
                            "created_at": data.get("updated_at", now_iso())
                        }]
                        data.pop("username", None)
                        data.pop("password_hash", None)
                        return _write_auth_config(data)
                    return None
                if data.get("users"):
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
            "created_at": now_iso()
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

ROUTES_FILE = os.path.join(BASE_DIR, "routes.json")
ROUTES_LOCK_FILE = ROUTES_FILE + ".lock"
LEGACY_FORWARDS_FILE = os.path.join(BASE_DIR, "forwards.json")
EVENTS_FILE = os.path.join(BASE_DIR, "events.json")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOGS_DIR, exist_ok=True)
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
            tmp = EVENTS_FILE + f".tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump([], f)
            os.replace(tmp, EVENTS_FILE)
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
                tmp = EVENTS_FILE + f".tmp.{os.getpid()}"
                with open(tmp, "w") as f:
                    json.dump(_events_cache, f, indent=2)
                os.replace(tmp, EVENTS_FILE)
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
            tmp = ROUTES_FILE + f".tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(routes, f, indent=2)
            os.replace(tmp, ROUTES_FILE)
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
            tmp = ROUTES_FILE + f".tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(routes, f, indent=2)
            os.replace(tmp, ROUTES_FILE)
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


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not load_auth_config():
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Setup required", "setup_required": True}), 403
            return redirect(url_for("first_run_setup"))
        if session.get("logged_in"):
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return redirect(url_for("login"))
    return wrapped


# =========================================================================
# System & SRT Metrics
# =========================================================================
_last_net = None
_last_net_time = 0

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
    # Check if a YouTube, Twitch, or web video page URL was provided
    url_lower = url.lower()
    if any(k in url_lower for k in ("youtube.com", "youtu.be", "twitch.tv", "dailymotion.com", "vimeo.com")):
        try:
            import yt_dlp
            ydl_opts = {
                "format": "best[protocol^=m3u8]/best[protocol^=http]/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and "url" in info:
                    logger.info(f"Resolved direct stream URL for {url} -> {info['url'][:80]}...")
                    return info["url"]
        except Exception as e:
            logger.warning(f"yt-dlp resolution failed for {url}: {e}")
    return url


def build_source_url(source_config):
    stype = source_config.get("type", "srt_caller")

    # 1. Direct Stream URL (YouTube, Web Live, HLS, or direct link)
    if stype == "direct_url":
        raw_url = str(source_config.get("url") or source_config.get("address") or source_config.get("stream_id") or "").strip()
        return resolve_direct_stream_url(raw_url)

    # 2. Server RTMP (Push from client with Stream Key)
    if stype in ("rtmp_server", "rtmp_ingest"):
        stream_key = str(source_config.get("stream_key") or source_config.get("stream_id") or "live").strip()
        # MediaMTX exposes RTMP ingest locally on 1935 and 8554
        return f"rtmp://127.0.0.1:1935/live/{stream_key}"

    # Check if a direct URL was provided in url, address, or stream_id
    for key in ("url", "address", "stream_id"):
        val = str(source_config.get(key) or "").strip()
        if val.startswith(("srt://", "udp://", "rtmp://", "rtsp://", "http://", "https://")):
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
    elif stype == "srt_listener":
        # Bind SRT listener on specified port (listen for incoming push)
        bind_addr = "0.0.0.0" if (not addr or addr in ("127.0.0.1", "localhost")) else addr
        opts = [f"mode=listener", f"latency={int(latency) * 1000}"]
        if stream_id:
            opts.append(f"streamid={stream_id}")
        if passphrase:
            opts.append(f"passphrase={passphrase}")
        return f"srt://{bind_addr}:{port}?" + "&".join(opts)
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


def build_ffmpeg_cmd(route, source_config):
    input_url = build_source_url(source_config) or ""
    route_id = str(route["id"]).strip()
    stream_path = route_id if route_id.startswith("route_") else f"route_{route_id}"

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y"]

    # Input specific flags
    stype = source_config.get("type", "srt_caller")
    if stype in ("local_stream", "rtmp_server") or input_url.startswith("rtsp://"):
        cmd.extend(["-rtsp_transport", "tcp"])
    elif stype in ("srt_listener", "srt_caller", "srt_rendezvous") or input_url.startswith("srt://"):
        cmd.extend(["-thread_queue_size", "1024"])
    elif input_url.startswith(("http://", "https://")):
        cmd.extend(["-reconnect", "1", "-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])

    cmd.extend(["-i", input_url])

    dests = [d for d in route.get("destinations", []) if d.get("url", "").strip() or d.get("address", "").strip()]
    if not dests:
        # Local Preview Sink -> Publish to MediaMTX RTMP (FLV) with AAC audio when no external fan-out is configured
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

        # SRT Dedicated Listener / SLS Hub (No Stream ID needed, custom port for receivers to pull directly)
        if dtype == "srt_listener" and (not durl or not durl.startswith("srt://")):
            d_port = int(dest.get("port", 12105))
            d_lat = int(dest.get("latency", 200))
            d_pass = dest.get("passphrase", "").strip()

            if d_port == 12105:
                # Port 12105 is the SLS Multi-Client Hub
                # Route engine pushes to local SLS ingest so SLS can serve dozens of concurrent callers
                opts = ["mode=caller", f"latency={d_lat * 1000}", "streamid=uplive/live/stream", "pkt_size=1316"]
                durl = f"srt://127.0.0.1:12105?" + "&".join(opts)
            else:
                # Other ports (12106, 12107, etc.) run as single 1:1 dedicated SRT listeners
                opts = ["mode=listener", f"latency={d_lat * 1000}"]
                if d_pass:
                    opts.append(f"passphrase={d_pass}")
                durl = f"srt://0.0.0.0:{d_port}?" + "&".join(opts)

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

        # Normalize SRT Listener destinations: must bind to 0.0.0.0 and have mode=listener
        # Note: Do NOT normalize port 12105 if it targets local SLS ingest (mode=caller)
        if durl.startswith("srt://") and (dtype == "srt_listener" or "mode=listener" in durl):
            if "127.0.0.1:12105" in durl or ":12105?streamid=uplive" in durl:
                pass
            else:
                try:
                    from urllib.parse import urlparse, parse_qs, urlencode
                    p = urlparse(durl)
                    port = p.port or 8890
                    qs = parse_qs(p.query)
                    qs["mode"] = ["listener"]
                    lat_raw = qs.get("latency", ["1000000"])[0]
                    try:
                        lat_int = int(lat_raw)
                        # Convert ms to us if user entered e.g. 1000 or 200
                        if lat_int < 10000:
                            lat_int = lat_int * 1000
                        # Minimum 1000ms (1000000 us) buffer for internet stability
                        if lat_int < 1000000:
                            lat_int = 1000000
                        qs["latency"] = [str(lat_int)]
                    except Exception:
                        qs["latency"] = ["1000000"]
                    qs["pkt_size"] = ["1316"]
                    qs["tlpktdrop"] = ["0"]
                    qs["listen_timeout"] = ["-1"]
                    query_str = urlencode({k: v[0] for k, v in qs.items()})
                    durl = f"srt://0.0.0.0:{port}?{query_str}"
                except Exception:
                    if "mode=listener" not in durl:
                        sep = "&" if "?" in durl else "?"
                        durl = f"{durl}{sep}mode=listener&latency=1000000&pkt_size=1316&tlpktdrop=0"

        v_mode = dest.get("video_mode", dest.get("mode", "copy"))
        a_mode = dest.get("audio_mode", dest.get("audio_codec", "copy"))
        v_bitrate = int(dest.get("video_bitrate", 4500))
        a_bitrate = int(dest.get("audio_bitrate", 192))
        a_channel_map = dest.get("audio_channel_map", "all")
        a_idx = int(dest.get("audio_track", 0))

        if a_channel_map == "track_2":
            a_idx = 1
        elif a_channel_map == "track_3":
            a_idx = 2

        # Map video and selected audio track
        cmd.extend(["-map", "0:v:0?"])
        if a_idx >= 0:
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
        elif a_channel_map and a_channel_map.startswith("pan="):
            af_filters.append(a_channel_map)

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


def _local_stop_route_process_unlocked(route_id):
    with active_routes_lock:
        info = active_routes.pop(route_id, None)
        has_other_sls = any("12105" in str(v) for v in active_routes.values())
    route_backoffs.pop(route_id, None)
    if not info:
        if not has_other_sls:
            with sls_stats_lock:
                sls_stats_data.clear()
        return True

    proc = info.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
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

    if not has_other_sls:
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

        _local_stop_route_process_unlocked(route_id)
        if stop_delay and stop_delay > 0:
            time.sleep(stop_delay)

        source_cfg = route["primary_source"] if source_type == "primary" else route.get("secondary_source", {})
        actual_source = source_type
        # If source is primary and offline, fallback to STANDBY_SLATE.
        # Only check MediaMTX paths for local streams (local_stream type pulling from 127.0.0.1:8890).
        # SRT listeners, remote callers, RTMP, UDP, and HLS sources are managed externally
        # and are never registered in the local MediaMTX path list; forcing readiness check
        # against those source types incorrectly forces every route to standby slate on startup.
        if source_type == "primary":
            p_src = route.get("primary_source", {})
            p_type = p_src.get("type", "srt_caller")
            p_addr = str(p_src.get("address", "")).strip()
            p_port = int(p_src.get("port") or 0)
            is_local_mediamtx = (p_type == "local_stream") or (
                p_type == "srt_caller" and p_addr in ("127.0.0.1", "localhost") and p_port == 8890
            )
            is_ready = not is_local_mediamtx  # non-local sources are always considered ready
            if is_local_mediamtx:
                p_sid = p_src.get("stream_id", "").strip()
                p_clean = p_sid.replace("read:", "").replace("publish:", "").strip()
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

        cmd = build_ffmpeg_cmd(route, source_cfg)

        log_file_path = os.path.join(LOGS_DIR, f"route_{route_id}.log")
        log_fp = open(log_file_path, "a")
        log_fp.write(f"\n--- Starting Route '{route['name']}' ({source_type} source) at {now_iso()} ---\n")
        log_fp.write("CMD: " + " ".join(cmd) + "\n\n")
        log_fp.flush()

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True
            )
        except Exception as e:
            log_fp.close()
            _local_log_event(route_id, route["name"], "start_failed", f"Failed to spawn FFmpeg process: {e}", "error")
            return False, str(e)

        with active_routes_lock:
            active_routes[route_id] = {
                "proc": proc,
                "started_at": time.time(),
                "active_source": actual_source,
                "route": route,
                "log_file": log_file_path,
                "log_fp": log_fp,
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
    time.sleep(1)
    while True:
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
                            proc.wait(timeout=0.1) # Clean up zombie process
                        except Exception:
                            pass

                        bo = route_backoffs.setdefault(rid, {"failures": 0, "next_retry": 0, "last_code": None})
                        if bo["last_code"] != exit_code:
                            _local_log_event(rid, route["name"], "process_exited", f"Process stopped (exit code {exit_code})", "warning")
                            bo["last_code"] = exit_code

                        bo["failures"] += 1
                        # Backoff delay: fast retry (2s to max 5s) for broadcast responsiveness
                        backoff = min(5, 2 + min(bo["failures"] - 1, 3))
                        bo["next_retry"] = now + backoff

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
                                if info.get("active_source") == "secondary":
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
                    route_stream_ids = set()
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
                        p_sid_clean = p_sid.replace("read:", "").replace("publish:", "").strip()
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
            _local_start_route_process(r, source_type=src_type)
        time.sleep(2)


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
        app.config["SUPERVISOR_IPC_SOCK"] = srv
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=_handle_ipc_client, args=(conn,), daemon=True).start()
    except Exception as exc:
        logger.error(f"Supervisor IPC server exited: {exc}")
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
    global IS_SUPERVISOR_LEADER
    with _leader_init_lock:
        if IS_SUPERVISOR_LEADER:
            return True
        if try_acquire_supervisor_lock():
            IS_SUPERVISOR_LEADER = True
            ipc_srv = threading.Thread(target=_ipc_server_loop, daemon=True)
            ipc_srv.start()
            supervisor = threading.Thread(target=supervisor_thread, daemon=True)
            supervisor.start()
            logger.info(f"Supervisor leader started on worker PID {os.getpid()}")
            return True
        return False


# =========================================================================
# Web Application Routes & Auth
# =========================================================================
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
        password = request.form.get("password", "").strip()
        remember = request.form.get("remember")
        client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        ok = verify_login(username, password)
        if ok:
            session.permanent = bool(remember is not None)
            session["logged_in"] = True
            session["username"] = username
            log_event("system", "Auth", "login_success", f"User '{username}' logged in successfully from {client_ip}", "info")
            return redirect(url_for("index"))
        log_event("system", "Auth", "login_failed", f"Failed login attempt for user '{username}' from {client_ip}", "warning")
        return render_template("login.html", error="Invalid username or password")
    if session.get("logged_in"):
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


@app.route("/logout")
def logout():
    user = session.get("username", "admin")
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    log_event("system", "Auth", "logout", f"User '{user}' logged out from {client_ip}", "info")
    session.clear()
    return redirect(url_for("login"))


_cached_public_ip = None

def get_server_public_ip():
    global _cached_public_ip
    if _cached_public_ip:
        return _cached_public_ip
    env_ip = os.environ.get("SERVER_PUBLIC_IP", "").strip()
    if env_ip:
        _cached_public_ip = env_ip
        return _cached_public_ip
    try:
        r = requests.get("https://api.ipify.org", timeout=2)
        if r.status_code == 200 and r.text.strip():
            _cached_public_ip = r.text.strip()
            return _cached_public_ip
    except Exception:
        pass
    _cached_public_ip = "127.0.0.1"
    return _cached_public_ip


@app.route("/")
@login_required
def index():
    pub_ip = get_server_public_ip()
    return render_template("dashboard.html", user=session.get("username", "admin"), server_public_ip=pub_ip)


@app.route("/diag")
def diag_live():
    """Public read-only diagnostic: shows what THIS server currently sees."""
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
    data = request.json or {}
    name = data.get("name", "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Route name is required"}), 400

    rid = f"route_{str(uuid.uuid4())[:8]}"

    def _build_and_append(routes):
        # Primary source
        ps = data.get("primary_source", {})
        primary_source = {
            "type": ps.get("type", "srt_listener"),
            "url": ps.get("url", "").strip(),
            "stream_id": ps.get("stream_id", f"feed_{rid[-4:]}"),
            "address": ps.get("address", "0.0.0.0"),
            "port": int(ps.get("port", 12100 + len(routes))),
            "latency": int(ps.get("latency", 200)),
            "passphrase": ps.get("passphrase", "").strip()
        }

        # Secondary source for failover
        ss = data.get("secondary_source", {})
        secondary_source = {
            "enabled": bool(ss.get("enabled", False)),
            "type": ss.get("type", "srt_listener"),
            "url": ss.get("url", "").strip(),
            "stream_id": ss.get("stream_id", f"feed_{rid[-4:]}_sec"),
            "address": ss.get("address", "0.0.0.0"),
            "port": int(ss.get("port", 13100 + len(routes))),
            "latency": int(ss.get("latency", 200)),
            "passphrase": ss.get("passphrase", "").strip()
        }

        # Destinations (Fan-out)
        destinations = []
        for d in data.get("destinations", []):
            dest_type = d.get("type", "srt_caller")
            destinations.append({
                "id": d.get("id", f"dest_{uuid.uuid4().hex[:8]}"),
                "label": d.get("label", "").strip(),
                "type": dest_type,
                "url": d.get("url", "").strip(),
                "address": d.get("address", "").strip(),
                "port": int(d.get("port", 12105 if dest_type == "srt_listener" else 9000)) if d.get("port") else (12105 if dest_type == "srt_listener" else 9000),
                "stream_id": d.get("stream_id", "").strip(),
                "latency": int(d.get("latency", 200)) if d.get("latency") else 200,
                "passphrase": d.get("passphrase", "").strip(),
                "rtmp_url": d.get("rtmp_url", "").strip(),
                "stream_key": d.get("stream_key", "").strip(),
                "mode": d.get("mode", "copy"),
                "video_mode": d.get("video_mode", d.get("mode", "copy")),
                "video_bitrate": int(d.get("video_bitrate", 4500)),
                "max_bitrate": int(d.get("max_bitrate", 5000)),
                "buffer_size": int(d.get("buffer_size", 9000)),
                "audio_mode": d.get("audio_mode", d.get("audio_codec", "copy")),
                "audio_codec": d.get("audio_codec", "copy"),
                "audio_bitrate": int(d.get("audio_bitrate", 192)),
                "audio_channel_map": d.get("audio_channel_map", "all"),
                "encoder_preset": d.get("encoder_preset", "veryfast"),
                "audio_track": int(d.get("audio_track", 0))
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

    _, new_route = _mutate_routes(_build_and_append)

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
    data = request.json or {}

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

        # Adjust ports if listener
        if cloned["primary_source"].get("type") == "srt_listener":
            cloned["primary_source"]["port"] = int(cloned["primary_source"]["port"]) + 10

        routes.append(cloned)
        return r["name"], cloned

    _, (src_name, cloned) = _mutate_routes(_clone)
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


@app.route("/hls/<path:subpath>", methods=["GET"])
def proxy_hls(subpath):
    target_url = f"http://127.0.0.1:8888/{subpath}"
    if request.query_string:
        target_url = f"{target_url}?{request.query_string.decode('utf-8', errors='ignore')}"

    req_headers = {}
    for h in ["User-Agent", "Accept"]:
        if h in request.headers:
            req_headers[h] = request.headers[h]

    try:
        # HLS playlists use blocking reload (CAN-BLOCK-RELOAD); allow the wait.
        r = requests.get(target_url, headers=req_headers, timeout=(5, 30), stream=True)
        excluded_headers = ['content-encoding', 'content-length', 'transfer-encoding', 'connection', 'set-cookie']
        headers = [(name, value) for name, value in r.headers.items() if name.lower() not in excluded_headers]
        headers.append(('Access-Control-Allow-Origin', '*'))
        headers.append(('Access-Control-Allow-Headers', '*'))
        if ".mp4" in subpath:
            # segments/init parts: stream through without buffering whole body
            return Response(r.iter_content(chunk_size=64 * 1024), r.status_code, headers)
        return Response(r.content, r.status_code, headers)
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 502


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


@app.route("/whep/<path:subpath>", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
def proxy_whep(subpath):
    if request.method == "OPTIONS":
        resp = Response("", 204)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, If-Match, Authorization"
        resp.headers["Access-Control-Expose-Headers"] = "Location, Link"
        return resp

    target_url = f"http://127.0.0.1:8889/{subpath}"
    if request.query_string:
        target_url += f"?{request.query_string.decode('utf-8')}"

    try:
        req_headers = {k: v for k, v in request.headers if k.lower() not in ["host", "content-length"]}
        r = requests.request(
            method=request.method,
            url=target_url,
            headers=req_headers,
            data=request.get_data(),
            timeout=10,
            allow_redirects=False,
        )
        excluded_headers = ["content-encoding", "content-length", "transfer-encoding", "connection"]
        resp_headers = [(name, value) for (name, value) in r.headers.items() if name.lower() not in excluded_headers]
        resp_headers.append(("Access-Control-Allow-Origin", "*"))
        resp_headers.append(("Access-Control-Allow-Headers", "*"))
        resp_headers.append(("Access-Control-Expose-Headers", "Location, Link"))
        return Response(r.content, r.status_code, resp_headers)
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/routes/<route_id>/preview", methods=["GET"])
@login_required
def api_route_preview(route_id):
    host = request.host.split(":")[0]
    raw_rid = str(route_id).strip()
    stream_path = raw_rid if raw_rid.startswith("route_") else f"route_{raw_rid}"
    return jsonify({
        "ok": True,
        "stream_name": stream_path,
        "hls_url": f"/hls/{stream_path}/index.m3u8",
        "hls_direct_url": f"http://{host}:8888/{stream_path}/index.m3u8",
        "webrtc_url": f"http://{host}:8889/{stream_path}"
    })


@app.route("/preview/<path:stream_name>", methods=["GET"])
@login_required
def view_stream_preview(stream_name):
    safe_name = os.path.basename(stream_name).strip()
    return render_template("preview.html", stream_name=safe_name)


@app.route("/api/probe", methods=["POST"])
@login_required
def api_probe_source():
    data = request.json or {}
    source_cfg = data.get("source", {})
    if isinstance(source_cfg, str):
        input_url = source_cfg.strip()
    else:
        input_url = build_source_url(source_cfg)

    if not input_url:
        return jsonify({"ok": False, "error": "Source URL or configuration is required"}), 400

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels:stream_tags=language,title",
        "-of", "json",
        "-analyzeduration", "2000000",
        "-probesize", "2000000"
    ]
    if input_url.startswith("rtsp://"):
        cmd.extend(["-rtsp_transport", "tcp"])
    cmd.extend(["-i", input_url])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            err = proc.stderr.strip() or "Connection timed out or peer not broadcasting"
            return jsonify({"ok": False, "error": f"Stream probe failed: {err}", "input_url": input_url})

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
        return jsonify({"ok": True, "video_streams": video, "audio_streams": audio, "input_url": input_url})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "Stream probe timed out (remote server not broadcasting or unreachable)", "input_url": input_url})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "input_url": input_url})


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
    return jsonify({
        "ok": True,
        "status": "healthy",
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
    lines_count = request.args.get("lines", 100, type=int)
    log_name = request.args.get("file", "system_audit.log")
    safe_name = os.path.basename(log_name)
    target_path = os.path.join(LOGS_DIR, safe_name)

    available_files = []
    if os.path.exists(LOGS_DIR):
        available_files = sorted(os.listdir(LOGS_DIR))

    if not os.path.exists(target_path):
        return jsonify({"ok": False, "error": f"Log file '{safe_name}' not found", "available_files": available_files}), 404

    try:
        with open(target_path, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            tail_lines = all_lines[-lines_count:] if lines_count > 0 else all_lines
        return jsonify({
            "ok": True,
            "filename": safe_name,
            "lines": [line.rstrip("\r\n") for line in tail_lines],
            "total_lines": len(all_lines),
            "available_files": available_files
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/events", methods=["GET"])
@login_required
def api_events():
    limit = int(request.args.get("limit", 100))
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
    if new_password:
        user["password_hash"] = generate_password_hash(new_password)
    cfg["updated_at"] = now_iso()
    _write_auth_config(cfg)
    session["username"] = username
    log_event("system", "Auth", "credentials_updated", f"Operator account updated: username='{username}'", "info")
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
        "created_at": now_iso()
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
# SRT Live Server (SLS) Telemetry Collector
# =========================================================================
sls_stats_data = []
sls_stats_lock = threading.Lock()
sls_stats_last_update = 0

@app.route("/api/sls/stat", methods=["POST"])
def api_sls_stat():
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
            for m in matches:
                try:
                    items.append(json.loads(m))
                except Exception:
                    pass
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

    publishers = list(consolidated_pubs.values())

    # Merge SLS Connected Players into readers list ONLY when there is an active route feeding SLS
    # or if SLS actually has active players streaming data
    active_sls_route_running = False
    active_snap = get_active_routes_snapshot()
    for rid, rinfo in active_snap.items():
        if rinfo.get("running"):
            rdata = rinfo.get("route") or get_route(rid) or {}
            for dst in rdata.get("destinations", []):
                dst_url = str(dst.get("url", ""))
                dst_type = str(dst.get("type", ""))
                if dst_type == "srt_listener" and str(dst.get("port", "")) == "12105":
                    active_sls_route_running = True
                    break
                if "12105" in dst_url:
                    active_sls_route_running = True
                    break
        if active_sls_route_running:
            break

    now_ts = time.time()
    sls_items, sls_last_ts = get_sls_stats_snapshot()
    if active_sls_route_running and (now_ts - sls_last_ts) <= 15:
        for item in sls_items:
            role = str(item.get("role", "")).lower()
            if "player" in role:
                r_ip = item.get("remote_ip", "0.0.0.0")
                r_port = item.get("remote_port", 0)
                r_listen = item.get("port", "12105")
                try:
                    kbps = float(item.get("kbitrate", 0))
                except Exception:
                    kbps = 0.0
                mbps = round(kbps / 1000.0, 2)
                total_tx_rate += mbps
                readers.append({
                    "id": f"sls_{r_ip}_{r_port}",
                    "stream_id": f"HUB_SLS:{r_listen}",
                    "remote_addr": f"{r_ip}:{r_port}",
                    "state": "read",
                    "mbps_rate": mbps,
                    "mbps_rx": 0.0,
                    "mbps_tx": mbps,
                    "rtt_ms": 0.0,
                    "loss_pct": 0.0,
                    "dropped_packets": 0,
                    "retransmitted_packets": 0,
                    "packet_loss_count": 0,
                    "buffer_delay_ms": 200,
                    "buffer_current_ms": 200,
                    "bytes_mb": 0.0,
                    "bytes_received_mb": 0.0,
                    "link_capacity_mbps": 0.0,
                    "duration_seconds": 0,
                    "health": "Healthy",
                    "tracks": ["H264", "MPEG-4 Audio"],
                    "routed": True,
                    "route_id": "sls_hub",
                    "route_name": f"SLS TV Pool (Port {r_listen})"
                })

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
    with active_routes_lock:
        for rid, info in list(active_routes.items()):
            proc = info.get("proc")
            if proc:
                try:
                    proc.terminate()
                except Exception:
                    pass
    if IS_SUPERVISOR_LEADER:
        flush_events_to_disk()
        try:
            sock = app.config.get("SUPERVISOR_IPC_SOCK")
            if sock:
                sock.close()
        except Exception:
            pass
        try:
            if os.path.exists(_SUPERVISOR_SOCK_PATH):
                os.unlink(_SUPERVISOR_SOCK_PATH)
        except Exception:
            pass


# Start background threads after all module globals & routes are initialized
ensure_supervisor_leader()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Starting Makasna Live Video Transport Gateway on port {port}...")
    app.run(host="0.0.0.0", port=port, threaded=True)
