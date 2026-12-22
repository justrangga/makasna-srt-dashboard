#!/usr/bin/env python3
"""Dedicated SRT compatibility gateway driven by an atomic JSON endpoint registry.

Each endpoint is a single-purpose FFmpeg SRT listener. Publish endpoints remux into
MediaMTX; read endpoints pull a MediaMTX route and expose an SRT listener. This is
not a general UDP forwarder and intentionally supports one connected hardware peer
per endpoint. Endpoint passphrases are stored in a mode-0600 registry because FFmpeg
must read them; the dashboard never returns them after creation.
"""
from __future__ import annotations
import json, os, signal, subprocess, time, logging, tempfile, stat
from pathlib import Path

DATA_DIR = Path(os.environ.get('MAKASNA_DATA_DIR', '/var/lib/makasna'))
REGISTRY = Path(os.environ.get('MAKASNA_SRT_GATEWAY_FILE', str(DATA_DIR / 'srt_gateway.json')))
STATUS_FILE = Path(os.environ.get('MAKASNA_SRT_GATEWAY_STATUS_FILE', str(DATA_DIR / 'srt_gateway_status.json')))
REMOTE_PROD_REGISTRY = Path(os.environ.get('MAKASNA_REMOTE_PROD_FILE', str(DATA_DIR / 'remote_prod_ports.json')))
REMOTE_PROD_STATUS_FILE = Path(os.environ.get('MAKASNA_REMOTE_PROD_STATUS_FILE', str(DATA_DIR / 'remote_prod_status.json')))
LOG_DIR = Path(os.environ.get('MAKASNA_LOG_DIR', '/var/log/makasna'))
FFMPEG = os.environ.get('FFMPEG_BIN', '/usr/bin/ffmpeg')
TVPOOL_RELAY = str(Path(__file__).resolve().parent / 'srt_tvpool_relay.py')
PYTHON = os.environ.get('PYTHON_BIN', '/usr/bin/python3')
TV_POOL_PORT_MIN = int(os.environ.get('MAKASNA_TV_POOL_PORT_MIN', '13001'))
TV_POOL_PORT_MAX = int(os.environ.get('MAKASNA_TV_POOL_PORT_MAX', '13020'))
REMOTE_PROD_LOOPBACK_LATENCY_MS = max(20, min(500, int(os.environ.get('MAKASNA_REMOTE_PROD_LOOPBACK_LATENCY_MS', '30'))))
_flush_env = os.environ.get('MAKASNA_REMOTE_PROD_FLUSH_PACKETS', '').strip().lower()
if _flush_env in ('1', 'true', 'yes', 'on'):
    REMOTE_PROD_FLUSH_PACKETS = True
elif _flush_env in ('0', 'false', 'no', 'off'):
    REMOTE_PROD_FLUSH_PACKETS = False
else:
    # On 1-vCPU hosts, skip per-packet flush syscalls to reduce scheduling overhead.
    REMOTE_PROD_FLUSH_PACKETS = (os.cpu_count() or 1) >= 2
POLL = max(1, min(10, int(os.environ.get('MAKASNA_SRT_GATEWAY_POLL', '2'))))
_handlers = [logging.StreamHandler()]
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _handlers.insert(0, logging.FileHandler(LOG_DIR / 'srt-gateway.log'))
except OSError:
    pass
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=_handlers)
log = logging.getLogger('makasna-srt-gateway')


def read_registry(path=REGISTRY):
    """Read a private registry without following symlinks or trusting a prior lstat."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (st.st_mode & 0o077):
            raise RuntimeError('unsafe gateway registry permissions or file type')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get('endpoints'), list):
            raise ValueError('invalid gateway registry')
        return data['endpoints']
    finally:
        if fd >= 0:
            os.close(fd)


def command_for(ep, low_latency=False):
    if not isinstance(ep, dict) or ep.get('direction') not in ('publish', 'read'):
        raise ValueError('invalid endpoint direction')
    if not isinstance(ep.get('id'), str) or not ep['id'] or len(ep['id']) > 128:
        raise ValueError('invalid endpoint id')
    if not isinstance(ep.get('route_id'), str) or not ep['route_id'] or len(ep['route_id']) > 128:
        raise ValueError('invalid route id')
    if isinstance(ep.get('port'), bool):
        raise ValueError('invalid endpoint port')
    try:
        port = int(ep['port'])
    except (KeyError, TypeError, ValueError):
        raise ValueError('invalid endpoint port') from None
    if not (1024 <= port <= 65535):
        raise ValueError('invalid endpoint port')
    # Only Remote Production Ports (low_latency=True) support optional per-endpoint
    # latency override and trimmed loopback/muxer buffering.
    public_latency_ms = 200
    if low_latency and ep.get('latency') not in (None, ''):
        if isinstance(ep.get('latency'), bool):
            raise ValueError('invalid endpoint latency')
        try:
            public_latency_ms = int(ep['latency'])
        except (TypeError, ValueError):
            raise ValueError('invalid endpoint latency') from None
        if not (20 <= public_latency_ms <= 5000):
            raise ValueError('invalid endpoint latency')
    public_latency_us = public_latency_ms * 1000
    loopback_opts = f"&latency={REMOTE_PROD_LOOPBACK_LATENCY_MS * 1000}" if low_latency else ""
    if low_latency:
        mpegts_ll_opts = ['-muxdelay', '0'] + (['-flush_packets', '1'] if REMOTE_PROD_FLUSH_PACKETS else [])
    else:
        mpegts_ll_opts = []
    phrase = str(ep.get('passphrase') or '').strip()
    if phrase:
        if not (10 <= len(phrase) <= 79 and all(ch.isalnum() or ch in '-_' for ch in phrase)):
            raise ValueError('invalid endpoint parameters')
        # SRT passphrases are URL query values; generated secrets use URL-safe characters.
        srt = f"srt://0.0.0.0:{port}?mode=listener&transtype=live&latency={public_latency_us}&passphrase={phrase}&pbkeylen=16"
    else:
        # IP + Port only (no Stream ID, no Passphrase / cleartext SRT)
        srt = f"srt://0.0.0.0:{port}?mode=listener&transtype=live&latency={public_latency_us}"
    # Use RTSP over TCP loopback with MediaMTX so ALL video and audio tracks
    # (multitrack audio) are preserved end-to-end. RTMP/FLV only supports 1 audio track.
    # Audio mode: 'multitrack' (default) maps all audio tracks ('0:a?').
    # 'single_stereo' maps only the primary program audio track ('0:a:0?').
    audio_mode = str(ep.get('audio_mode') or 'multitrack').lower()
    audio_map = '0:a:0?' if audio_mode in ('single_stereo', 'stereo', 'single') else '0:a?'
    # Use native SRT (MPEG-TS) over loopback with MediaMTX so ALL video/audio codecs
    # and ALL multitrack audio streams are preserved natively without RTSP SDP errors.
    if ep['direction'] == 'publish':
        path = str(ep['media_path'])
        if not path or any(c in path for c in '/?#\r\n'):
            raise ValueError('invalid publish path')
        return [FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'warning', '-fflags', '+genpts',
                '-i', srt, '-map', '0:v?', '-map', audio_map, '-c', 'copy',
                '-pat_period', '0.2', '-sdt_period', '0.5', '-pcr_period', '20',
                *mpegts_ll_opts,
                '-f', 'mpegts',
                f'srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=publish:{path}&pkt_size=1316{loopback_opts}']
    path = str(ep['media_path'])
    if not path or any(c in path for c in '/?#\r\n'):
        raise ValueError('invalid read path')
    # True multi-client SRT fan-out relay for TV Pool ports (13001–13020):
    # Allows 100+ simultaneous SRT callers directly on the same UDP port without Stream ID.
    if (ep.get('multi_client') is True or TV_POOL_PORT_MIN <= port <= TV_POOL_PORT_MAX) and os.path.exists(TVPOOL_RELAY):
        cmd = [PYTHON, TVPOOL_RELAY,
               '--listen-port', str(port),
               '--source-host', '127.0.0.1',
               '--source-port', '8890',
               '--streamid', f'read:{path}',
               '--latency', '200',
               '--max-clients', '128']
        if phrase:
            cmd.extend(['--passphrase', phrase])
        return cmd
    return [FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'warning',
            '-thread_queue_size', '1024',
            '-i', f'srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=read:{path}&pkt_size=1316{loopback_opts}',
            '-map', '0:v?', '-map', audio_map, '-c', 'copy',
            '-pat_period', '0.2', '-sdt_period', '0.5', '-pcr_period', '20',
            *mpegts_ll_opts,
            '-f', 'mpegts', srt]


def write_status(statuses, status_file=None):
    """Atomically publish secret-free process health with a private temp inode."""
    status_file = STATUS_FILE if status_file is None else status_file
    status_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(statuses, separators=(',', ':'), sort_keys=True).encode('utf-8')
    fd, temporary_name = tempfile.mkstemp(prefix=f'.{status_file.name}.', suffix='.tmp', dir=str(status_file.parent))
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, status_file)
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass


class Supervisor:
    def __init__(self): self.children = {}; self.stopping = False; self.failed = {}
    def publish_status(self, desired_gw=None, desired_rp=None):
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        gw_statuses, rp_statuses = {}, {}
        for key, (proc, _signature) in self.children.items():
            entry = {'status': 'running' if proc.poll() is None else 'error', 'pid': proc.pid,
                     'updated_at': now, 'exit_code': proc.poll()}
            if key.startswith('rp:'):
                rp_statuses[key[3:]] = entry
            else:
                eid = key[3:] if key.startswith('gw:') else key
                gw_statuses[eid] = entry
        for eid in (desired_gw or {}):
            gw_statuses.setdefault(eid, {'status': 'error' if f'gw:{eid}' in self.failed else 'starting', 'pid': None,
                                         'updated_at': now, 'exit_code': None})
        for eid in (desired_rp or {}):
            rp_statuses.setdefault(eid, {'status': 'error' if f'rp:{eid}' in self.failed else 'starting', 'pid': None,
                                         'updated_at': now, 'exit_code': None})
        write_status(gw_statuses, STATUS_FILE)
        write_status(rp_statuses, REMOTE_PROD_STATUS_FILE)
    def stop(self, eid):
        item = self.children.pop(eid, None)
        proc = item[0] if isinstance(item, tuple) else item
        if proc and proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait(timeout=2)
    def reconcile(self):
        desired_gw, desired_rp, desired_all = {}, {}, {}
        for ep in read_registry(REGISTRY):
            if isinstance(ep, dict) and ep.get('enabled') is True and isinstance(ep.get('id'), str):
                desired_gw[ep['id']] = ep
                desired_all[f"gw:{ep['id']}"] = ep
        for ep in read_registry(REMOTE_PROD_REGISTRY):
            if isinstance(ep, dict) and ep.get('enabled') is True and isinstance(ep.get('id'), str):
                desired_rp[ep['id']] = ep
                desired_all[f"rp:{ep['id']}"] = ep
        for key in list(self.children):
            proc, signature = self.children[key]
            ep = desired_all.get(key)
            if ep is None or proc.poll() is not None or signature != json.dumps(ep, sort_keys=True): self.stop(key)
        for key, ep in desired_all.items():
            if key in self.children: continue
            try:
                argv = command_for(ep, low_latency=key.startswith('rp:'))
                log.info('starting endpoint id=%s direction=%s port=%s route=%s', key, ep['direction'], ep['port'], ep['route_id'])
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
                self.children[key] = (proc, json.dumps(ep, sort_keys=True))
                self.failed.pop(key, None)
            except Exception as exc:
                self.failed[key] = type(exc).__name__
                log.error('endpoint start rejected id=%s reason=%s', key, type(exc).__name__)
        self.publish_status(desired_gw, desired_rp)
    def shutdown(self, *_):
        self.stopping = True
        for eid in list(self.children): self.stop(eid)
        self.failed.clear()
        try:
            write_status({}, STATUS_FILE)
            write_status({}, REMOTE_PROD_STATUS_FILE)
        except Exception: pass
    def run(self):
        signal.signal(signal.SIGTERM, self.shutdown); signal.signal(signal.SIGINT, self.shutdown)
        while not self.stopping:
            try: self.reconcile()
            except Exception as exc: log.error('registry unavailable; fail closed: %s', type(exc).__name__)
            time.sleep(POLL)
        self.shutdown()

if __name__ == '__main__': Supervisor().run()
