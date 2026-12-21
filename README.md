<p align="center">
  <img src="static/logo-banner.svg" alt="MAKASNA Live Video Transport Gateway" width="100%" />
</p>

<p align="center">
  <b>Enterprise SRT Live Video Transport Gateway, Failover Switching & Multi-Destination Playout Engine</b>
</p>

---

## Architecture Overview

**Makasna Live Video Transport Gateway** is a broadcast transport and routing platform built on Python/Flask (Gunicorn), MediaMTX, FFmpeg, and optional SRT Live Server (SLS). It provides real-time ingest monitoring, interactive SVG route topology, hot-standby failover with `STANDBY_SLATE` fallback, multi-destination fan-out, and sub-second WebRTC/HLS previewing.

```text
                    INBOUND CONTRIBUTION
       OBS / vMix / Hardware Encoders / Direct Stream / RTMP
                             │
                             ▼
                    MEDIAMTX CORE ENGINE
   • SRT Ingest (:8890 UDP)      • RTMP Ingest (:1935 TCP)
   • RTSP Server (:8554 TCP)     • HLS proxy target (127.0.0.1:8888)
   • WHEP signaling (127.0.0.1:8889) • WebRTC ICE media (:8189 UDP)
             │                                │
             │ Telemetry & Preview            │ FFmpeg Route Pipelines
             ▼                                ▼
  MAKASNA DASHBOARD (Gunicorn :8080) ──▶ MULTI-DESTINATION FAN-OUT
  • Overview Operations Console          • Authenticated SRT Gateway Egress (:8890)
  • Interactive SVG Topology & Wizard    • Per-client Publish / Read Authorization
  • Multi-Worker Leader IPC & Failover   • RTMP / RTMPS (Auto MP2/AC3 -> AAC)
  • Event Log & Multi-Operator Auth      • Direct SRT Local (MediaMTX republish)
```

---

## Core Capabilities

### 1. Ingest, Failover & Supervision
* **Guided Input Options (Primary & Secondary):**
  * **A. Push to Server with Stream ID (`srt_listener`):** MediaMTX-backed SRT ingest on `UDP 8890`. Stream ID can be entered manually or auto-generated; clicking **Generate** also creates a secure passphrase automatically.
  * **B. Push to Server with Passphrase (`srt_passphrase`):** Dedicated SRT listener port (`UDP 10001–11000`) with **no Stream ID** required — ideal for hardware encoders that only accept IP + Port + Passphrase. Uses native SRT (MPEG-TS) loopback to preserve all audio codecs and multitrack audio.
  * **C. Pull from External Server (`external_input`):** Pull **SRT**, **RTMP/RTMPS**, or **HLS (.m3u8)** from another server.
  * **D. Pull from YouTube / Streaming Media / Local Playback (`direct_url` / `local_playback`):** Pull public YouTube Live / web live URLs (`yt-dlp`), direct HLS/RTMP/RTSP feeds, or local MediaMTX paths.
  * Legacy `srt_caller`, `rtmp_server`, `srt_rendezvous`, `local_stream`, and `udp` routes remain supported.
* **Broadcast Audio & Multitrack Settings:** Choose **Multitrack Passthrough** (preserve all discrete audio tracks: PGM, M&E, Commentary, IFB), **Single Program Mix** (Track 1 / Stereo L+R), or **Custom Track Routing** per destination, with expected track presets (`Auto-Detect`, `2`, `4`, `8`, `16` tracks).
* **Hot-Standby Failover:** Independent Primary and Secondary inputs with `Auto Failover` or `Manual Switch` policies, exponential backoff circuit breaker, and automatic `STANDBY_SLATE` fallback when sources go offline.
* **Live Probing (`ffprobe`):** Inspect codecs, resolution, and audio streams before starting a route.
* **Multi-Worker Leader IPC:** Gunicorn runs `--workers 3 --threads 4 --worker-class gthread` so HLS/WHEP proxies stay non-blocking while a single elected supervisor leader coordinates FFmpeg lifecycles and event logs over Unix socket RPC.

### 2. Multi-Destination Fan-Out & Transcoding
* **6 Egress Targets (Step 4: Destinations):**
  1. **Output with Stream ID (`srt_listener`):** Manual or auto-generated Stream ID on MediaMTX `UDP 8890`.
  2. **Output with Passphrase Only (`srt_passphrase`):** Auto-generated AES-128 passphrase, no Stream ID (`UDP 11001–11999`), multitrack audio passthrough.
  3. **Output IP & Port Only (`ip_port_only`):** Cleartext SRT listener with no Stream ID and no passphrase for legacy hardware decoders (`UDP 11001–11999`), multitrack audio passthrough.
  4. **Output as TV Pool (`tv_pool`):** Dedicated non-overlapping port list (`TV Pool 01–20` on **`UDP 13001–13020`**) backed by **`srt_tvpool_relay.py`** — accepts up to **128 simultaneous SRT callers on a single UDP port** with no Stream ID required, optional passphrase, and lossless MPEG-TS / multitrack audio fan-out. Live availability is served by `GET /api/tv-pool/ports` to prevent port collisions.
  5. **Output to RTMP (`rtmp`):** RTMP/RTMPS push URL + Stream Key (auto AAC audio).
  6. **Output to External SRT Server (`srt_caller`):** Push SRT caller to a remote IP/domain and port.
* **Zero-Copy & Video Processing:** Default `-c:v copy` passthrough, or optional transcoding (`libx264`/`libx265`, bitrate, scaling `1080p`/`720p`/`576p`/`480p`, `bwdif` deinterlace, FPS conversion).
* **Audio Routing & Multitrack Selection:** `All Tracks / Multitrack Passthrough` (`-map 0:a?` on SRT/UDP/RTSP), discrete track selection (`Track 1 / 2 / 3 Only`), stereo pairs (`Ch 1–2`, `Ch 3–4`, `Ch 5–6`, `Ch 7–8`), and mono mixes (`Ch 1–4`). RTMP/FLV outputs automatically fall back to a single stereo track.

### 3. Dedicated SRT & Remote Production Ports (`srt_gateway.py` + `srt_tvpool_relay.py`)
* **Native SRT (MPEG-TS) Loopback:** `srt_gateway.py` bridges dedicated SRT ports and MediaMTX using native SRT MPEG-TS over loopback (avoiding RTSP SDP negotiation failures on broadcast audio tracks) with `-map 0:v? -map 0:a? -c copy` for multitrack preservation.
* **Remote Production Ports (100 IN / 100 OUT):** Separate pool (`12001–12100` IN, `12101–12200` OUT) with **Quick Setup Multi-Camera Batch** provisioning, per-port ON/OFF toggles, and selectable **Audio Mode** (`Multitrack` vs `Single Stereo PGM`) with live status badges.
* **TV Pool Multi-Client Fan-Out Relay (`srt_tvpool_relay.py`):** Zero-dependency Python relay calling the system `libsrt` library via `ctypes`. Fans out verbatim 1316-byte MPEG-TS packets to up to 128 simultaneous callers per TV Pool port (`13001–13020`), with non-blocking per-client send isolation so a slow/disconnected decoder never stalls other TV stations.

### 4. Operations Console & Security
* **Web UI (English Broadcast Terminology):** `Overview` (live CPU/RAM/network chart, inbound/egress connections, recent events), `Routes` (interactive SVG Topology + List view, Route Inspector, 5-step Guided Route Wizard), `Ports` (Dedicated Standard Ports & Remote Production 100 IN / 100 OUT with Audio Mode), `Event Log`, `Streaming Access`, and `Settings`.
* **Streamlined Codebase:** The unused Timecode and Remote Production Monitor pages (along with 18 unused `clock_service` / `vmix_*` / `timestamp_analysis` / `gateway_*` modules and their tests) have been removed.
* **Preview & Diagnostics:** Admin-only WebRTC (WHEP) and fMP4 HLS previews, plus revocable per-route Private Monitor Links with custom expiry for public HLS and WebRTC playback. Link tokens are stored as hashes and grant access to one route only. Treat each link as a password and share only over HTTPS. ICMP ping diagnostics (`/api/diagnostics/ping`) and authenticated diagnostic details (`/diag`).
* **First-Run Setup & Auth:** `/setup` wizard stores PBKDF2-hashed operator credentials in `auth_config.json` (`0600`).
* **Dashboard Hardening:** all browser state-changing requests require session-bound CSRF tokens; login attempts are rate-limited (5 failures per 15 minutes per IP/account key) in `security_state.sqlite3` (`0600`). Operator sessions use a 30-minute idle timeout and a 12-hour absolute timeout, or 7 days with Remember Me. Password changes revoke existing sessions. A stable `SECRET_KEY` of at least 32 characters is mandatory across all Gunicorn workers.
* **Universal Device Inventory:** The Access workspace combines native client credentials and dedicated SRT gateway endpoints with secret-free status, protocol, route, and direction summaries. RTMP and RTSP media actions use the same MediaMTX external authorization callback and exact per-client protocol grants. RTMPS/RTSPS require separately configured TLS listeners/proxies; an allowlist entry alone does not enable TLS.
* **Per-Client Streaming Access:** Admin-created client identities have unique generated credentials and explicit per-route `publish` / `read` permissions. MediaMTX delegates authentication to the dashboard callback for SRT, RTMP, RTSP, HLS, and WebRTC. Client passwords are hashed in `client_credentials.json` (`0600`) and shown only once; revocation attempts to kick tracked active MediaMTX sessions. Legacy SRT Listener route inputs/outputs are migrated to generated MediaMTX paths; SLS and raw dedicated listener ports are retired from public routing.
* **Outbound API & FFmpeg Security:** External URLs are restricted to supported media protocols and globally routable destinations by default. Private/LAN media sources require an explicit `MAKASNA_ALLOWED_NETWORK_CIDRS` allowlist. FFmpeg codec, preset, scale, frame rate, and audio mapping inputs use fixed allowlists; input protocol whitelists prevent nested playlists from opening local-file protocols. Probe responses and FFmpeg logs redact URL credentials and stream keys.
* **Runtime Separation:** Source and virtualenv remain root-owned/read-only to the service account. Mutable JSON/SQLite state lives under `/var/lib/makasna`; logs live under `/var/log/makasna`. Legacy state files are copied once into the data directory without overwriting existing destination files.
* **Monitoring & Recovery:** Authenticated `/api/system/health` reports SQLite integrity checks and supervisor availability. The supervisor uses bounded shutdown handling for FFmpeg process groups, flushes event state, and checkpoints SQLite WAL databases on clean exit. Operations documentation covers coordinated state/log backup, restore, and post-recovery verification.


## Network Port Allocation

| Port | Protocol | Service | Purpose |
|:---:|:---:|:---|:---|
| **8080** | TCP | Makasna Dashboard (Gunicorn) | Web UI, REST API, HLS & WHEP reverse proxy |
| **8890** | UDP | MediaMTX SRT | Primary native SRT ingest (`publish:`) and egress (`read:`) with Stream ID |
| **10001–11000** | UDP | Dedicated SRT Gateway (IN) | Passphrase-only / no-Stream-ID publish ports (multitrack MPEG-TS) |
| **11001–11999** | UDP | Dedicated SRT Gateway (OUT) | Passphrase-only / IP+Port-only single-peer read ports |
| **12001–12100** | UDP | Remote Production Ports (IN) | 100 dedicated camera ingest ports (Multitrack / Single Stereo) |
| **12101–12200** | UDP | Remote Production Ports (OUT) | 100 dedicated return/output ports (Multitrack / Single Stereo) |
| **13001–13020** | UDP | TV Pool Multi-Client Relay | 20 non-overlapping TV Pool ports (`srt_tvpool_relay.py`, up to 128 simultaneous callers per port, no Stream ID required) |
| **1935** | TCP | MediaMTX RTMP | RTMP ingest |
| **8554** | TCP | MediaMTX RTSP | Internal/local RTSP stream relay |
| **8888** | TCP | MediaMTX HLS | Localhost only; accessed through Private Monitor proxy |
| **8889** | TCP | MediaMTX WHEP | Localhost only; signaling accessed through Private Monitor proxy |
| **8189** | UDP | MediaMTX WebRTC ICE | Public WebRTC media transport after authorized WHEP negotiation |
| **9997** | TCP | MediaMTX Control API | Localhost-only (`127.0.0.1`) telemetry and config API |

---

## Installation

Follow **[INSTALL.md](INSTALL.md)** for full Ubuntu 22.04/24.04 setup, MediaMTX configuration, firewall rules, and client credential provisioning.

```bash
git clone https://github.com/justrangga/makasna-srt-dashboard.git /srv/makasna-dashboard
cd /srv/makasna-dashboard
sudo bash scripts/install.sh
sudoedit /etc/makasna-dashboard.env
sudo systemctl restart makasna-dashboard
```

Complete the one-time `/setup` wizard in the browser before exposing the dashboard, keep MediaMTX API (`9997`) bound to `127.0.0.1`, and configure HTTPS before using the dashboard or issuing streaming credentials over an untrusted network. The installer keeps `/srv/makasna-dashboard` root-owned and creates service-writable state/log directories at `/var/lib/makasna` and `/var/log/makasna`. For private/LAN encoder or destination addresses, explicitly configure `MAKASNA_ALLOWED_NETWORK_CIDRS` with the smallest required CIDRs; do not allow broad ranges such as `0.0.0.0/0` or `::/0`. MediaMTX external auth must point to `http://127.0.0.1:8080/api/mediamtx/auth?key=MEDIAMTX_AUTH_SECRET` (adjust the port if `PORT` changes). Set `PUBLIC_HOST` (or legacy `SERVER_PUBLIC_IP`) to the VPS public IP/DNS hostname used by clients. Create streaming identities from **Streaming Access** in the sidebar, assign each identity to a route, and grant only `Publish` or `Read` as required; do not reuse or share client credentials.

Local validation:

```bash
make check                         # Python compileall + bash syntax check
make test                          # Unit & multi-worker IPC smoke tests
bash scripts/test-media-integration.sh  # Isolated MediaMTX/gateway contract tests
```

The MediaMTX integration script uses temporary local state and does not start a production service, open ports, or contact a live server. A passing software contract test is not a hardware compatibility certification; validate the exact encoder/decoder model and firmware in a separate lab. The Blackmagic Streaming Encoder HD interoperability is not yet hardware-verified.

---

## REST API Reference

| Endpoint | Method | Description |
|:---|:---:|:---|
| `/diag` | `GET` | Authenticated MediaMTX path & SRT connection diagnostic |
| `/api/system/stats` | `GET` | Host CPU, memory, disk, network RX/TX, and uptime |
| `/api/system/health` | `GET` | Aggregated gateway health, SRT counts, and route summary |
| `/api/routes` | `GET`, `POST` | List routes or create a new broadcast route |
| `/api/routes/<id>` | `GET`, `PUT`, `DELETE` | Inspect, update, or delete a route |
| `/api/routes/<id>/start` | `POST` | Start route pipeline |
| `/api/routes/<id>/stop` | `POST` | Stop route pipeline |
| `/api/routes/<id>/restart` | `POST` | Restart route pipeline |
| `/api/routes/<id>/clone` | `POST` | Duplicate a route (disabled by default) |
| `/api/routes/<id>/switch-source` | `POST` | Switch active source (`primary` / `secondary`) |
| `/api/routes/<id>/telemetry` | `GET` | Per-route bitrate, RTT, loss, and destination status |
| `/api/routes/<id>/share-links` | `GET`, `POST` | List or create per-route Private Monitor Links (admin only) |
| `/api/clients` | `GET`, `POST` | List or create per-client streaming identities (admin only) |
| `/api/clients/<client_id>` | `PUT`, `DELETE` | Update route grants or revoke a streaming client (admin only) |
| `/api/mediamtx/auth` | `POST` | Loopback-only MediaMTX external authorization callback |
| `/api/share-links/<link_id>` | `DELETE` | Revoke a Private Monitor Link (admin only) |
| `/share/<token>` | `GET` | Public monitor page for one authorized route |
| `/share/<token>/validate` | `GET` | Revalidate expiry/revocation for active public monitor sessions |
| `/api/probe` | `POST` | Run `ffprobe` on a candidate input stream |
| `/api/srt/inbound` | `GET` | Active MediaMTX SRT connections and SLS hub listeners |
| `/api/sls/stat` | `POST` | Webhook receiver for SLS daemon client statistics |
| `/api/events` | `GET`, `DELETE` | Query or clear gateway audit events |
| `/api/srt/port` | `GET`, `POST` | Read or update MediaMTX SRT listen port |
| `/api/auth/credentials` | `POST` | Update current operator username/password |
| `/api/auth/users` | `GET`, `POST` | List or create operator accounts |
| `/api/auth/users/<username>` | `DELETE` | Remove an operator account |
| `/api/diagnostics/ping` | `GET`, `POST` | ICMP ping latency/loss probe from gateway |
| `/download/sop` | `GET` | Download one-page SOP PDF (`static/Makasna_SOP.pdf`) |

---

## Documentation & Wiki

* **[INSTALL.md](INSTALL.md)** — Server installation, systemd, UFW, updates, and rollback
* **[OPERATIONS_GUIDE.md](OPERATIONS_GUIDE.md)** — Day-to-day broadcast operations quick guide
* **[Technical Wiki](docs/wiki/Home.md)**:
  * [Architecture & Signal Flow](docs/wiki/Architecture-and-Signal-Flow.md)
  * [Operations & Security](docs/wiki/Operations.md)
  * [Ingest Contribution Guide](docs/wiki/Ingest-Contribution-Guide.md)
  * [Playout & Distribution](docs/wiki/Playout-and-Distribution.md)
  * [SLS Hub Setup (Port 12105)](docs/wiki/SLS-Hub-Setup.md)
  * [Port Reference & Firewall](docs/wiki/Port-Reference-and-Firewall.md)
  * [Troubleshooting](docs/wiki/Troubleshooting.md)

---

## License

**MAKASNA GATEWAY** — Proprietary Commercial License (Perpetual, Single Device, On-Site Installation).  
Copyright © 2026 Makasna. All Rights Reserved. Official Contact: `admin@makasna.com`. See [LICENSE](LICENSE) for full terms.


## Resource Guardrails

Makasna applies server-side limits before saving route configurations: 64 routes, 8 destinations per route, 25,000 kbps video bitrate, 512 kbps audio bitrate, and 100,000 kbps buffer size by default. Values can be tuned with the `MAKASNA_MAX_*` environment variables. The route supervisor limits active FFmpeg processes to 32 and concurrent routes requiring transcoding to 8 by default. Each transcoding output is limited to two video encoder threads by default (`MAKASNA_FFMPEG_THREADS_PER_TRANSCODE`). These are application guardrails, not a substitute for sizing the host from measured traffic and CPU/RAM capacity.

MediaMTX authentication failures are throttled per client identity, remote IP, action, and protocol (30 failed attempts per 60-second window, then a 5-minute block). This limits repeated failed authentication attempts; it does not claim to cap the number of already-authenticated concurrent sessions. FFmpeg logs rotate at 5 MiB with three backups, and command arguments are no longer written to logs because they may contain stream credentials.

The dashboard systemd unit applies `TasksMax=512` and `LimitNOFILE=16384` plus systemd accounting and hardening. CPU and memory quotas are intentionally not hard-coded because they must be chosen from the actual VPS capacity.


### Public streaming endpoint address

Set `PUBLIC_HOST` in `/etc/makasna-dashboard.env` to the VPS public IP address or DNS hostname reachable by OBS, vMix, VLC, and other clients. The legacy `SERVER_PUBLIC_IP` variable remains supported for existing installations, but `PUBLIC_HOST` takes precedence. The dashboard no longer queries an external IP-discovery service or falls back to documentation/test IP addresses. If no valid public host is configured, connection URL generation displays a warning rather than presenting an incorrect endpoint. Restart `makasna-dashboard` after changing the environment file.

### Streaming Access Manager

Use **Streaming Access** in the dashboard sidebar to create a dedicated client credential, assign it to one route, select `Publish` and/or `Read`, optionally set an expiry, and revoke it when no longer needed. Passwords are shown only once and stored as password hashes. The MediaMTX external authorization callback enforces route/action grants.


## Central Media Access Authorization

Makasna is the source of truth for MediaMTX client identities and per-route grants. Each client can be granted `publish` and/or `read` on specific Makasna routes and can be restricted to an explicit protocol allowlist (`srt`, `rtmp`, `rtmps`, `rtsp`, `rtsps`, `hls`, `webrtc`). Legacy client records without a protocol list retain the supported-protocol default for backward compatibility.

MediaMTX must use `authMethod: http` and call the loopback-only `/api/mediamtx/auth` callback with a strong shared `MEDIAMTX_AUTH_SECRET`. Keep the callback secret out of public URLs and reverse-proxy routes. The optional `MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS` environment variable can narrow the protocols accepted by the callback; it cannot expand beyond the application-supported protocol set.

This batch provides the central authorization policy only. It does not implement a no-Stream-ID SRT gateway, allocate dedicated public ports, or make unauthenticated hardware safe by itself. Those are separate follow-up work items and must enforce device-to-route/action binding before forwarding media.


## Hardware SRT Compatibility Gateway

Batch 9 adds an optional FFmpeg-based dedicated SRT endpoint service for hardware that cannot send MediaMTX Stream IDs. Endpoints are fixed to one route and one direction and use a unique SRT encryption passphrase. The service is installed separately and is intentionally not enabled or exposed by the installer; review UDP firewall policy and test the exact encoder/decoder firmware before enabling it. Publish currently requires a route with a MediaMTX-backed SRT listener primary source.


### Dedicated Ports Manager (no Stream ID devices)

The dashboard includes a Ports page beside Routes. It groups dedicated SRT compatibility gateway allocations into separate Publish (encoder-to-server) and Read (server-to-decoder) UDP pools. The configured `MAKASNA_SRT_GATEWAY_PORT_MIN..MAX` range is split into two non-overlapping halves; endpoint creation selects a free port from the matching direction. This is logical allocation only: the dashboard does not change firewall rules. Open only exact assigned UDP ports after review.

### 5. Read-only vMix Workstation Integration (Batch 14)
* **Local API polling:** `vmix_agent.py` reads the vMix HTTP API on `127.0.0.1` only. It inventories the reported vMix version, inputs, outputs, and active input; it does not issue commands to vMix or alter video.
* **Two workstation identities:** Run one agent with `MAKASNA_VMIX_AGENT_ID=medan` and one with `MAKASNA_VMIX_AGENT_ID=jakarta`. The agent posts a secret-free allowlisted inventory to `/api/vmix/telemetry` using a shared bearer token of at least 32 characters. Remote transport requires HTTPS.
* **Dashboard:** The Timecode page shows `ONLINE`, `STALE`, or `NOT_SEEN` for each workstation. Telemetry older than 15 seconds is marked stale. The SQLite telemetry registry is stored under `MAKASNA_VMIX_TELEMETRY_DB` with restrictive file permissions.
* **Critical capability boundary:** The standard vMix status XML is not treated as a source of per-frame capture timestamps, frame sequence numbers, or verified frame rate. The agent explicitly reports these as unavailable. Therefore Batch 14 is workstation/API visibility only; it does not synchronize cameras, inject `CAM5_TIMECODE`, measure glass-to-glass latency, or certify vMix 30 / DeckLink Duo 2 hardware compatibility.
* **Local agent setup:** Install the project Python requirements on each workstation, set the agent environment variables, then run `python vmix_agent.py`. Use `--once` for a single test. Do not expose the vMix API port to the Internet.


## Batch 15 — MPEG-TS Timestamp Diagnostics

Makasna includes a read-only local diagnostic for recorded MPEG-TS samples. It extracts available PTS, DTS, PCR, continuity counters, and relative media-clock start offsets. It does **not** establish camera exposure-time alignment, common clock origin, or live SRT playout synchronization.

Example (on a workstation with four recorded samples):

```bash
python srt_timestamp_probe.py cam1.ts cam2.ts cam3.ts cam4.ts --output timestamp-report.json
```

Paste the generated JSON report into the dashboard's Universal Master Timecode → MPEG-TS Timestamp Analysis panel. Samples are local files only; the probe does not connect to SRT URLs or open network ports.

## Gateway-Centric Remote Production Monitor (Batch 16)

The Remote Production page reads the MediaMTX Control API from the Makasna server only. It uses the existing `MEDIAMTX_API` setting (default `http://127.0.0.1:9997`) and rejects non-loopback hosts. The API is read-only: it lists paths and reports readiness, source type, tracks, reader count, and byte counters. It does not connect to a second SRT reader, inspect or modify media packets, start FFmpeg, open ports, or change MediaMTX configuration.

Optionally set `MAKASNA_MONITOR_PATHS=cam1,cam2,cam3,cam4` to identify the expected path names for the all-expected-paths-online indicator. If omitted, the dashboard displays discovered MediaMTX paths.

**Timestamp/synchronization boundary:** the MediaMTX path-list API does not expose per-frame PTS/DTS/PCR or camera capture timestamps. The dashboard therefore reports timestamp capability as `NOT_EXPOSED_BY_MEDIAMTX_PATH_API` and synchronization as `SYNC_UNKNOWN`, even if all four paths are ready. Ready state, `readyTime`, byte counters, and dashboard polling time must not be interpreted as frame alignment. No arrival-alignment claim is made by this batch.

The `/api/gateway/monitor` endpoint is operator-session authenticated. Keep the MediaMTX Control API bound to loopback as in `config/mediamtx.yml.example`.


## Gateway Playout Buffer Policy (Batch 17)

The dashboard exposes a bounded playout policy with a default target of 500 ms
and a maximum of 2,000 ms. The policy validates configuration and computes
monotonic playout deadlines for diagnostic/simulation use.

**Important implementation boundary:** this batch does not intercept MediaMTX
packets, queue live SRT media, delay a reader, or modify the active MediaMTX
routing graph. `media_buffer_active` remains `false`. The synchronization
policy reports `ARRIVAL_ALIGNED` when only stream readiness/arrival information
exists; it reports `FRAME_ALIGNED` only when caller-supplied comparable
timestamps are present and within the configured frame tolerance. Those
timestamps must be independently proven to represent a common capture-time
reference before production use.

Configuration is stored atomically with mode 0600 at
`MAKASNA_PLAYOUT_CONFIG` (default `/var/lib/makasna/playout_buffer.json`).
The authenticated dashboard API is `GET/POST /api/gateway/playout`; the
policy evaluation endpoint is `POST /api/gateway/sync-policy`. No firewall,
service, MediaMTX, or client configuration is changed by this batch.


## Gateway Media Relay Prototype (Batch 18)

Batch 18 adds an isolated FFmpeg SRT MPEG-TS passthrough command builder, a bounded
buffer planning helper, and an in-memory process supervisor. Video/audio are copied
(`-c copy`) and transport timestamps are passed through when present; this does not
create capture timestamps or prove camera synchronization.

Live relay is **disabled by default**. The supervisor requires
`MAKASNA_ENABLE_MEDIA_RELAY=true` and an explicit caller invocation. The dashboard
endpoint `GET /api/gateway/relay` is read-only and does not start or stop processes.
No relay is connected to the existing MediaMTX routes in this batch. Do not enable
this prototype on production paths before isolated end-to-end testing, resource
measurement, and a separately approved deployment.

## Multi-Camera Timeline & Synchronization Engine (Batch 19)

Batch 19 adds gateway-side diagnostic processing for independent CAM1-CAM4
observation timelines. `POST /api/gateway/camera-sync` accepts operator-supplied
sample observations and optional per-camera calibration points. The default
frame-rate model is 50 fps (20 ms/frame), with a configurable tolerance.

The engine reports `ARRIVAL_ALIGNED` when only gateway receive-arrival samples
are supplied. It can report `FRAME_ALIGNED` only when every active camera has
capture-kind timestamps from the same declared clock domain and their measured
spread is within tolerance. PTS/DTS/PCR values, matching numeric values, stream
readiness, and API polling times are not sufficient proof of sensor capture
alignment. Calibration reports offset, drift and residual jitter as estimates;
no correction is applied.

This is a sample-analysis prototype, not a live SRT packet parser, clock servo,
frame scheduler, packet queue, or active playout buffer. It does not change
MediaMTX routes, start processes, or require client-side software. Real capture
clock provenance and four-camera end-to-end validation remain prerequisites
before any production synchronization claim.

## Adaptive Per-Camera Buffer Controller (Batch 20)

Batch 20 adds an isolated diagnostic pipeline that estimates arrival jitter for
CAM1-CAM4 and recommends a separate buffer target for each camera. The default
starting target is 500 ms and the configured hard ceiling is 2,000 ms. A
recommendation changes by at most 100 ms per evaluation to reduce abrupt
oscillation. The controller accepts operator-supplied `arrival_ms` observations
through authenticated `POST /api/gateway/adaptive-buffer`.

This is not an active media buffer or a closed-loop controller. It does not
intercept SRT packets, delay or drop frames, alter timestamps, re-encode video,
or modify MediaMTX routes. Arrival jitter is measured at the gateway and does
not prove camera capture-time synchronization. Live stream integration and
hardware validation require separate work and approval.
