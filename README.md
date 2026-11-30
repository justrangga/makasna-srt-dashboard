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
   • RTSP Server (:8554 TCP)     • HLS fMP4 (:8888 TCP)
   • WebRTC WHEP (:8889 TCP/UDP) • Control API (127.0.0.1:9997)
             │                                │
             │ Telemetry & Preview            │ FFmpeg Route Pipelines
             ▼                                ▼
  MAKASNA DASHBOARD (Gunicorn :8080) ──▶ MULTI-DESTINATION FAN-OUT
  • Overview Operations Console          • SRT Caller / Dedicated Listeners (12106+)
  • Interactive SVG Topology & Wizard    • SLS TV Pool Hub (:12105 UDP, no Stream ID)
  • Multi-Worker Leader IPC & Failover   • RTMP / RTMPS (Auto MP2/AC3 -> AAC)
  • Event Log & Multi-Operator Auth      • Direct SRT Local (MediaMTX republish)
```

---

## Core Capabilities

### 1. Ingest, Failover & Supervision
* **Input Modes:** `SRT Caller`, `Direct Stream` (HLS, RTMP, RTSP, HTTP-TS, plus YouTube/Twitch via `yt-dlp`), `Server RTMP` (`:1935` with generated stream key), plus API support for `SRT Listener`, `SRT Rendezvous`, `Local MediaMTX`, and `UDP`.
* **Hot-Standby Failover:** Independent Primary and Secondary inputs with `Auto Failover` or `Manual Switch` policies, exponential backoff circuit breaker, and automatic `STANDBY_SLATE` (`sls-slate.service`) idle-graphics fallback when sources go offline.
* **Live Probing (`ffprobe`):** Inspect codecs, resolution, and audio streams before starting a route.
* **Multi-Worker Leader IPC:** Gunicorn runs `--workers 3 --threads 4 --worker-class gthread` so HLS/WHEP proxies stay non-blocking while a single elected supervisor leader coordinates FFmpeg lifecycles, SLS telemetry, and event logs over Unix socket RPC.

### 2. Multi-Destination Fan-Out & Transcoding
* **Egress Targets:** Simultaneous fan-out to `SRT Caller`, `SRT Listener` (SLS TV Pool `:12105` or dedicated 1:1 listeners `12106–12150`), `Direct SRT Local`, and `RTMP / RTMPS`.
* **Zero-Copy & Video Processing:** Default `-c:v copy` passthrough, or optional transcoding (`libx264`/codec, bitrate, scaling `1080p`/`720p`/`576p`/`480p`, `bwdif` deinterlace, FPS conversion).
* **Audio Track & Channel Mapping:** Multi-track selection (`audio_track`), stereo/mono channel extraction (`ch1_ch2`, `ch3_ch4`, `ch5_ch6`, `ch7_ch8`, `ch1_mono`–`ch4_mono`, custom `pan=`), and automatic AAC transcoding for RTMP/FLV outputs.
* **SLS TV Pool Hub (`12105`):** Serves concurrent hardware decoders that lack SRT `Stream ID` support via empty-streamid fallback (`live/live/stream`) and live player telemetry (`/api/sls/stat`).

### 3. Operations Console & Security
* **Web UI:** `Overview` (live CPU/RAM/network chart, inbound/egress connections, recent events), `Routes` (interactive SVG Topology + List view, Route Inspector, 5-step Guided Route Wizard, Clone/Restart/Switch Source), `Event Log`, and `Settings` (MediaMTX SRT port, multi-operator accounts, SOP PDF download).
* **Preview & Diagnostics:** Built-in WebRTC (WHEP) and fMP4 HLS players (`/preview/<stream>` and Telemetry modal), ICMP ping diagnostics (`/api/diagnostics/ping`), and public read-only health check (`/diag`).
* **First-Run Setup & Auth:** `/setup` wizard stores Scrypt/PBKDF2 hashed credentials in `auth_config.json` (`0600`) with support for multiple operator accounts.

---

## Network Port Allocation

| Port | Protocol | Service | Purpose |
|:---:|:---:|:---|:---|
| **8080** | TCP | Makasna Dashboard (Gunicorn) | Web UI, REST API, HLS & WHEP reverse proxy |
| **8890** | UDP | MediaMTX SRT | Primary SRT ingest (`publish:`) and egress (`read:`) |
| **1935** | TCP | MediaMTX RTMP | RTMP ingest |
| **8554** | TCP | MediaMTX RTSP | Internal/local RTSP stream relay |
| **8888** | TCP | MediaMTX HLS | Low-latency fMP4 HLS engine |
| **8889** | TCP/UDP | MediaMTX WebRTC | WHEP signaling (TCP) and media transport (UDP) |
| **9997** | TCP | MediaMTX Control API | Localhost-only (`127.0.0.1`) telemetry and config API |
| **12105** | UDP | SLS Multi-Client Hub | Concurrent decoder pulls without Stream ID (TV Pool) |
| **12106–12150** | UDP | Dedicated Route Listeners | 1:1 point-to-point SRT listener sockets |

---

## Installation

Follow **[INSTALL.md](INSTALL.md)** for full Ubuntu 22.04/24.04 setup, MediaMTX configuration, firewall rules, and optional SLS installation.

```bash
git clone https://github.com/justrangga/makasna-srt-dashboard.git /srv/makasna-dashboard
cd /srv/makasna-dashboard
sudo bash scripts/install.sh
sudoedit /etc/makasna-dashboard.env
sudo systemctl restart makasna-dashboard
```

Complete the one-time `/setup` wizard in the browser before exposing the dashboard, and keep MediaMTX API (`9997`) bound to `127.0.0.1`.

Local validation:

```bash
make check   # Python compileall + bash syntax check
make test    # Unit & multi-worker IPC smoke tests
```

---

## REST API Reference

| Endpoint | Method | Description |
|:---|:---:|:---|
| `/diag` | `GET` | Public read-only MediaMTX path & SRT connection diagnostic |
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
