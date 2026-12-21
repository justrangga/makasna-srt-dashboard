# Makasna Live Video Transport Gateway — Operations Guide

This guide covers day-to-day broadcast operations: field contribution, studio playout, route management, failover, and troubleshooting.

> **New server?** Follow [INSTALL.md](INSTALL.md) first. This guide assumes the gateway is already installed and reachable.

---

## Table of Contents

1. [Signal Flow Overview](#1-signal-flow-overview)
2. [Field Contribution (Ingest Encoders)](#2-field-contribution-ingest-encoders)
3. [Studio Playout (Downstream Receivers)](#3-studio-playout-downstream-receivers)
4. [Route Management, Failover & Audio Mapping](#4-route-management-failover--audio-mapping)
5. [Dashboard Security Operations](#5-dashboard-security-operations)
6. [Ports & Troubleshooting](#6-ports--troubleshooting)

---

## 1. Signal Flow Overview

1. **Ingest:** Field encoders use a unique client credential created by the admin and push to an explicitly authorized MediaMTX route using SRT (`publish:ROUTE_PATH:USERNAME:PASSWORD`), RTMP, or RTSP.
2. **Core & Supervision:** MediaMTX receives local feeds and exposes telemetry on `127.0.0.1:9997`. The dashboard's elected supervisor leader runs FFmpeg pipelines, monitors health, and manages failover (`Auto Failover` / `Manual Switch` / `STANDBY_SLATE`).
3. **Egress:** Each route fans out to authenticated MediaMTX SRT paths on `:8890`, external SRT Caller destinations, and RTMP/RTMPS platforms. Legacy SLS and dedicated listener ports are retired from public distribution.

---

## 2. Field Contribution (Ingest Encoders)

### A. Register the encoder first
1. Create the route in Makasna before issuing credentials.
2. Open **Settings → Streaming Client Access** and create a unique client identity.
3. Select the route and grant `Publish` only. Copy the username/password when shown; the password cannot be retrieved later.

### B. OBS Studio (SRT Push)
1. Open **Settings** > **Stream** and set **Service** to `Custom...`.
2. In **Server**, enter the authorized route path and assigned credentials:
   ```text
   srt://SERVER_IP:8890?streamid=publish:ROUTE_PATH:USERNAME:PASSWORD&latency=2000000
   ```
3. Leave **Stream Key** empty, click **Apply**, then **Start Streaming**.

### C. vMix
1. Click the gear icon next to **External / Stream** and set **Destination** to `SRT`.
2. Configure **Type:** `Caller`, **Hostname:** `SERVER_IP`, **Port:** `8890`, **Latency:** `2000` ms, **Stream ID:** `publish:ROUTE_PATH:USERNAME:PASSWORD` (do not include `streamid=`).
3. Click **Start**.

### D. Encoder Standards
* **Video codec:** H.264 or H.265 (8-bit Main Profile), **Rate control:** CBR.
* **Keyframe GOP:** 1 or 2 seconds (strict closed GOP; never Auto).
* **B-frames:** `0` (zero latency).
* **Audio:** AAC stereo, 48 kHz, 128–192 kbps.

RTMP publish uses `rtmp://SERVER_IP:1935/ROUTE_PATH?user=USERNAME&pass=PASSWORD`. RTSP uses `rtsp://USERNAME:PASSWORD@SERVER_IP:8554/ROUTE_PATH`. Use only the route and action granted by the admin.

---

## 3. Studio Playout (Downstream Receivers)

### A. Register the receiver
Create a separate client identity in **Settings → Streaming Client Access**, select the route, and grant `Read` only.

### B. SRT / vMix / VLC
- vMix **Stream ID:** `read:ROUTE_PATH:USERNAME:PASSWORD`
- VLC URL: `srt://SERVER_IP:8890?streamid=read:ROUTE_PATH:USERNAME:PASSWORD`

### Universal Device Inventory and RTMP/RTSP authorization
- The Streaming Access workspace includes a secret-free **Universal Device Manager** view that combines native client credentials with dedicated SRT gateway endpoints.
- RTMP (`:1935/tcp`) and RTSP (`:8554/tcp`, TCP transport in the example configuration) use the same loopback MediaMTX HTTP authorization callback. Grant the exact `rtmp` or `rtsp` protocol to each client; grants are not automatically widened to TLS variants.
- RTMPS/RTSPS are not enabled merely by listing them in `MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS`. Configure TLS explicitly at a trusted reverse proxy or the deployed MediaMTX TLS listener, then verify the protocol value seen by the authorization callback before enabling those grants.
- Gateway runtime status is written to `srt_gateway_status.json` with mode `0600`; it contains process metadata only and never includes SRT passphrases. If the gateway service is stopped or the status file is unavailable, the dashboard reports `unknown`, not `online`.

### C. RTMP / RTSP
- RTMP: `rtmp://SERVER_IP:1935/ROUTE_PATH?user=USERNAME&pass=PASSWORD`
- RTSP: `rtsp://USERNAME:PASSWORD@SERVER_IP:8554/ROUTE_PATH`

### D. Private Monitor
Use **Routes → Share Monitor** for browser playback with a separate revocable monitor link. Do not confuse monitor links with streaming client credentials.

### E. Legacy SLS / Direct Listener Retirement
SLS hub (`12105`) and FFmpeg dedicated listener ports (`12106–12150`) are no longer used by the route engine. Do not expose or re-enable them for public distribution. Existing SLS installations should be disabled unless isolated on a private compatibility network. Use MediaMTX SRT `:8890` and client-issued `read:` Stream IDs instead.

---

## 4. Route Management, Failover & Audio Mapping

1. **Guided Route Wizard & Topology:** Use **Create Route** in the **Routes** workspace (`Topology` or `List` view) to configure General settings, Primary Input (`SRT Caller`, authenticated `SRT Listener`, `Direct Stream`, or `Server RTMP`), Secondary Failover, and Destinations.
2. **Failover & Standby Slate:**
   * With a Secondary source enabled and `Auto Failover` selected, the supervisor switches automatically on source loss; `Manual Switch` lets operators switch via the Telemetry modal (`Select Primary` / `Select Secondary`).
   * If local MediaMTX inputs are offline, routes fall back to `STANDBY_SLATE` (`sls-slate.service`) so downstream decoders do not drop.
3. **Zero-Copy & Audio Mapping:**
   * Default `copy` mode keeps CPU near zero.
   * Per-destination options support video scaling (`1080p`–`480p`), deinterlacing (`bwdif`), FPS conversion, audio track selection, stereo/mono channel mapping (`ch1_ch2`–`ch7_ch8`, `ch1_mono`–`ch4_mono`), and automatic AAC transcoding for RTMP/FLV targets.

---


## Client Identity and Access Control

- Register each encoder/receiver separately from **Settings → Streaming Client Access**.
- Grant only the minimum route action (`Publish` or `Read`); do not share one credential across operators or devices.
- Credentials are generated once. The password is stored only as a password hash and cannot be displayed again. If lost, revoke the old client and create a replacement.
- Revoke a client immediately when a device is retired or a credential may have leaked. The dashboard attempts to kick active sessions recorded by MediaMTX; verify the connection list after revocation.
- MediaMTX validates SRT, RTMP, RTSP, HLS, and WebRTC media actions through the loopback callback `/api/mediamtx/auth`. Do not expose that callback through a public reverse-proxy route.
- Do not treat Stream ID secrecy as authentication. A client with no matching route/action grant must be rejected even if it guesses a valid path.
- Legacy `srt_listener` route inputs are migrated to generated MediaMTX ingest paths; FFmpeg reads those paths locally over RTSP. Legacy `srt_listener` destinations are migrated to route-specific MediaMTX SRT egress paths. No raw listener sockets are opened by the route engine.

## 5. Dashboard Security Operations

- Keep a stable `SECRET_KEY` (at least 32 characters) in `/etc/makasna-dashboard.env`; all Gunicorn workers must use the same value. Back it up securely. Rotating it invalidates all signed browser sessions.
- Keep `SESSION_COOKIE_SECURE=true` when serving the dashboard through HTTPS. Do not expose the login form over plain public HTTP.
- Login protection allows five failed attempts per 15-minute window for each IP/account key. The throttle state is persisted in `security_state.sqlite3` with mode `0600`; preserve its owner and write access for the dashboard service account.
- Operator sessions expire after 30 minutes idle and 12 hours absolute. Remember Me extends the absolute limit to seven days. Password changes revoke all existing sessions for that operator; users must sign in again.
- Browser POST/PUT/PATCH/DELETE requests require CSRF tokens. Do not disable the middleware or add public exceptions for dashboard endpoints. MediaMTX and SLS callbacks are separately protected by their shared-secret/loopback controls.
- The SOP download is operator-authenticated. Do not publish the PDF through a separate static web server if it is intended to remain private.

### Backup, Restore & Crash Recovery

**Before an upgrade or planned maintenance** (run on the VPS; these commands are guidance only and are not executed by the dashboard):

1. Stop the dashboard and any dependent route activity cleanly:
   ```bash
   sudo systemctl stop makasna-dashboard
   ```
2. Create a private, timestamped backup of the mutable state and logs. Keep the backup outside both live directories and restrict access because state includes authentication and streaming-client metadata:
   ```bash
   stamp=$(date -u +%Y%m%dT%H%M%SZ)
   sudo install -d -m 0700 /var/backups/makasna
   sudo tar --numeric-owner -czf "/var/backups/makasna/state-$stamp.tar.gz" \
     -C /var/lib makasna -C /var/log makasna
   sudo chmod 0600 "/var/backups/makasna/state-$stamp.tar.gz"
   ```
3. Verify the archive before proceeding:
   ```bash
   sudo tar -tzf "/var/backups/makasna/state-$stamp.tar.gz" >/dev/null
   ```
4. Restart the dashboard and verify `/api/system/health` from an authenticated session. The endpoint reports SQLite quick-check status and supervisor availability; `degraded` requires investigation before resuming production.

**Restore after corruption or an unsuccessful upgrade:**

1. Stop the dashboard first. Never replace a live SQLite database or copy only its main `.sqlite3` file while WAL activity may be in progress.
2. Preserve the current failed state for investigation, then extract the selected backup into a temporary directory and inspect its contents before restoring.
3. Restore the archived `var/lib/makasna` and `var/log/makasna` directories to their original locations, preserving numeric ownership and restrictive permissions. Do not merge an untrusted archive into a live directory.
4. Confirm ownership and modes (state files should remain private, typically `0600`; state directory `0700`; logs directory `0750`), then start the dashboard.
5. Check service logs and authenticated `/api/system/health`; confirm database integrity, supervisor availability, and expected route states. Route processes are recreated from enabled/running route definitions after the elected supervisor starts. Verify each output independently before declaring recovery complete.

**Important:** JSON state and SQLite databases form one logical backup set. Back up and restore them together. Store at least one encrypted/off-host copy, restrict who can read backups, and periodically perform a restore drill on a separate test host. Do not restore a database from a newer application version into an older release without a tested rollback plan.


## 7. API, FFmpeg & Runtime Security

- Route source/destination URLs must use supported media protocols. Public destinations are allowed by default; loopback, link-local, private, multicast, and reserved ranges are denied unless an operator explicitly lists the required CIDR in `MAKASNA_ALLOWED_NETWORK_CIDRS`.
- Keep the CIDR allowlist as narrow as possible. Do not use `0.0.0.0/0` or `::/0`. DNS answers are checked before a route starts, but network egress controls are still required to mitigate DNS changes and remote HLS playlists that reference additional internal hosts.
- The `/api/probe` endpoint rejects local-file and unsupported FFmpeg protocols. FFmpeg inputs use a protocol whitelist; arbitrary filter expressions, codecs, presets, and channel maps are rejected.
- Probe responses and FFmpeg log lines redact URL credentials, SRT Stream IDs, passphrases, and RTMP stream keys. Do not paste raw credentials into incident reports.
- `/srv/makasna-dashboard` and `.venv` must remain root-owned and not writable by the `makasna` service account. Runtime JSON/SQLite files belong under `/var/lib/makasna`; logs belong under `/var/log/makasna`.
- The installer copies legacy state into the new data directory only when the destination file does not exist. Back up `/var/lib/makasna` before upgrades or manual migrations.
- Log retrieval is limited to regular `.log` files in the configured log directory, refuses symlinks, and returns at most 1 MiB / 1,000 lines per request.

## 6. Ports & Troubleshooting

| Port | Protocol | Service | Purpose |
|:---:|:---:|:---|:---|
| **8080** | TCP | Makasna Dashboard | Web UI, REST API, HLS & WHEP proxy |
| **8890** | UDP | MediaMTX SRT | Primary ingest (`publish:`) and egress (`read:`) |
| **1935** | TCP | MediaMTX RTMP | RTMP ingest |
| **8554** | TCP | MediaMTX RTSP | Internal RTSP server |
| **8888** | TCP | MediaMTX HLS | fMP4 HLS engine |
| **8889** | TCP/UDP | MediaMTX WebRTC | WHEP signaling (TCP) and media (UDP) |
| **12105** | UDP | Legacy SLS | Retired; do not expose |
| **12106–12150** | UDP | Legacy FFmpeg listeners | Retired; do not expose |

### Common Checks
* **Blank video / stuttering:** Enforce closed GOP (1–2 s) and `B-frames = 0` on the encoder.
* **Connection refused / timeout:** Check UFW/cloud firewall for `8080/tcp` and `8890/udp`; do not open `12105:12150/udp`.
* **Legacy SLS clients:** Migrate them to MediaMTX SRT `:8890` and issue individual Read credentials; do not reopen public SLS ports.

For installation, updates, and deeper diagnostics, see [INSTALL.md](INSTALL.md) and the [Technical Wiki](docs/wiki/Home.md).

---

*MAKASNA GATEWAY — Proprietary Commercial License (Perpetual, Single Device, On-Site Installation). Copyright © 2026 Makasna. All Rights Reserved. Official Contact: admin@makasna.com.*


## 7. Anti-Abuse and Resource Limits

- Route creation is limited to `MAKASNA_MAX_ROUTES` (default 64). Cloning is subject to the same cap.
- Each route supports at most `MAKASNA_MAX_DESTINATIONS_PER_ROUTE` outputs (default 8).
- Destination bitrate and buffer values are validated server-side; defaults are 25,000 kbps video, 512 kbps audio, and 100,000 kbps buffer maximums.
- The supervisor caps active FFmpeg processes (default 32) and concurrent routes requiring transcoding (default 8), with two encoder threads per transcode output by default. A route over the cap is deferred and logged instead of spawning another process.
- MediaMTX authentication failures are throttled after 30 failed attempts in 60 seconds, followed by a 5-minute block for that identity/IP/action/protocol key. This is failed-authentication throttling, not a cap on authenticated concurrent sessions.
- FFmpeg output is captured through a bounded rotating log: 5 MiB per file with three backups by default. Raw FFmpeg command lines are omitted from logs to avoid leaking SRT passwords or RTMP keys.
- Route process restarts use exponential backoff up to 300 seconds. Check route events for `restart_backoff` and `resource_limit`.
- `resource_state.sqlite3` stores hashed authentication-throttle keys. Keep it writable only by the Makasna service account and exclude it from source control.
- The systemd unit limits tasks to 512 and file descriptors to 16,384. CPU and RAM quotas must be selected after measuring the actual host; do not copy arbitrary quota values.

Useful checks after deployment:

```bash
systemctl show makasna-dashboard -p TasksCurrent -p TasksMax -p CPUUsageNSec -p MemoryCurrent
ps -eo pid,ppid,%cpu,%mem,nlwp,args | grep '[f]fmpeg'
du -h /srv/makasna-dashboard/logs/route_*.log*
```


## Central Media Access Authorization

- Create one client identity per encoder/decoder and grant only the required route and action (`publish` or `read`).
- Client records may restrict allowed protocols. Existing records without a protocol list remain compatible and use the application-supported protocol set.
- Configure `MEDIAMTX_AUTH_SECRET` identically in the dashboard environment and MediaMTX `authHTTPAddress` query parameter. Use a long random secret and keep the callback bound to loopback.
- Optionally narrow `MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS`; unsupported values prevent the dashboard from starting rather than silently weakening policy.
- Revocation and permission changes attempt to kick tracked active MediaMTX sessions. Verify the MediaMTX Control API is loopback-only and reachable by the dashboard service.
- A dedicated port alone is not user authentication. Do not expose a no-Stream-ID endpoint publicly until a protocol-aware gateway or VPN/network restriction enforces a fixed device, route, and direction. SRT passphrase provides transport encryption, not per-user authorization.


## Dedicated SRT Compatibility Gateway (Batch 9)

The installer places `makasna-srt-gateway.service` but does not enable it, start it, or open firewall ports. Review `/etc/makasna-dashboard.env` (`MAKASNA_SRT_GATEWAY_PORT_MIN` and `MAKASNA_SRT_GATEWAY_PORT_MAX`), ensure the UDP range is explicitly permitted only as intended, then enable the service manually. Each endpoint uses a single FFmpeg process and accepts one hardware peer. The generated passphrase is shown once and stored in the mode-0600 endpoint registry because the gateway must use it. Protect backups of this registry as secrets.

Publish endpoint support requires a route whose primary source is an SRT listener. The gateway receives the hardware SRT caller and republishes to that route's internal MediaMTX ingest path. Read endpoint support pulls the route path from MediaMTX and exposes an SRT listener. Validate actual codec/container compatibility on the target hardware; the current read path emits MPEG-TS.

Revocation disables the registry entry; the supervisor observes the change on its polling interval and terminates its FFmpeg process. This is not instantaneous. Do not describe port possession as user authentication: the passphrase encrypts SRT transport but does not provide a per-user identity. Restrict source networks where practical and use VPN for devices that cannot protect credentials.

### Local MediaMTX / Device Compatibility Validation (Batch 11)

Run the isolated contract suite from the repository root before scheduling a maintenance window:

```bash
bash scripts/test-media-integration.sh
```

The script creates a temporary data/log directory and removes it on exit. It does not start MediaMTX, bind network ports, contact a VPS, change firewall rules, or edit systemd units. It validates the callback authorization contract when Flask dependencies are installed, plus the route/action/protocol policy and SRT gateway command/registry contracts. A skipped callback test means application dependencies are missing; install the pinned project requirements in a disposable virtual environment and rerun.

For a real lab test, use a separate MediaMTX instance and non-production credentials. Verify one case at a time: authorized Publish, unauthorized Publish, authorized Read, wrong route, wrong action, expired/revoked identity, and each transport actually supported by the test encoder/decoder. Confirm MediaMTX callback logs and Makasna event logs without recording passwords, Stream IDs, or passphrases. Stop the lab instance and revoke the test identities after validation.

**Hardware qualification is not implied by software tests.** Record device model, firmware, selected transport, whether it supports Stream ID or only SRT passphrase, codec/container, direction, and observed result. The Blackmagic Streaming Encoder HD compatibility remains unverified until tested against the exact firmware and configuration. Do not open new public ports or deploy a gateway based only on a passing local test.


## Dedicated Ports Manager

Use **Ports** beside **Routes** for devices that cannot send an SRT Stream ID. Choose Publish for encoders sending media into a route, or Read for decoders receiving a route. Makasna allocates from separate halves of `MAKASNA_SRT_GATEWAY_PORT_MIN..MAX` (default `10001–11999`): Publish uses the lower half and Read the upper half. Existing registered allocations, including revoked audit records, are not reused automatically.

The Ports page is an inventory and allocator; it does not bind firewall policy or open ports. Review the assigned UDP port and expose only that exact port if required. Revoke an endpoint from the Ports page to disable its registry entry; the gateway supervisor terminates its process on its next reconciliation cycle.


## Universal Master Timecode (Batch 13R)

- The time reference is sport-agnostic. No scoreboard, period, score, shot-clock, or game-clock logic is included.
- State is stored in `MAKASNA_CLOCK_DB` (default: `$MAKASNA_DATA_DIR/clock_state.sqlite3`) and shared by all dashboard workers. Keep the database on local persistent storage, not a network filesystem.
- The service uses a UTC epoch plus a host monotonic anchor. The rational frame rate defaults to `50/1` and can be configured with `MAKASNA_TIMECODE_FPS_NUM` and `MAKASNA_TIMECODE_FPS_DEN`.
- A host reboot invalidates the monotonic anchor. The service creates a new session epoch and records the change; it does not claim uninterrupted timecode continuity across reboot.
- API endpoints: `GET/POST /api/timecode` and `GET /api/timecode/audit`. Mutating calls require an authenticated operator session and CSRF token. `POST` actions are `configure` and `new_session`.
- The generated frame index is derived from the server reference clock. It is not a camera frame counter, SMPTE timecode, or proof of capture-time alignment. Do not use it to claim camera synchronization until source timestamps are verified.
- No SRT metadata injection, vMix integration, Jakarta playout buffer, frame matching, or DeckLink output changes are included in this batch.

## vMix Workstation Telemetry (Batch 14)

This integration is read-only. On each vMix workstation, ensure the vMix HTTP API is enabled and bound to localhost. Do not expose its API port publicly. Install the Python requirements and make `vmix_agent.py` and `vmix_integration.py` available in the project directory.

Configure the same randomly generated `MAKASNA_VMIX_AGENT_TOKEN` (at least 32 characters) on the Makasna server and both workstations. Configure the workstation-specific values:

- Medan: `MAKASNA_VMIX_AGENT_ID=medan`
- Jakarta: `MAKASNA_VMIX_AGENT_ID=jakarta`
- `VMIX_API_URL=http://127.0.0.1:8088`
- `MAKASNA_VMIX_SERVER_URL=https://<your-dashboard-host>`
- `MAKASNA_VMIX_AGENT_INTERVAL=5`

Run `python vmix_agent.py --once` for a single connectivity check, or `python vmix_agent.py` for periodic telemetry. The agent sends only a limited input/output inventory and version data; it never sends stream keys, passwords, media URLs, or video frames. The dashboard marks a workstation stale after 15 seconds without a heartbeat.

The endpoint `/api/vmix/telemetry` uses a dedicated bearer secret and is exempt from browser CSRF because it is a machine-to-machine callback. `/api/vmix/status` remains operator-session authenticated. Keep the bearer secret private and rotate it if exposed. Remote agent traffic must use HTTPS; HTTP is permitted only for localhost tests.

**Do not interpret ONLINE as synchronized.** The standard vMix status API does not provide verified live frame-capture timestamps or per-frame sequence data. Batch 14 is telemetry/capability discovery only. A separate lab test with the actual vMix build, output configuration, SRT streams, and DeckLink Duo 2 is required before designing or claiming frame alignment.


## MPEG-TS Timestamp Diagnostic (Batch 15)

1. Record a short local MPEG-TS sample from each vMix SRT output using an approved receiver/recording workflow. Keep the four recordings from the same test interval and do not change production firewall or service settings for this diagnostic.
2. Copy the four `.ts`, `.m2ts`, or `.mts` files to a trusted workstation containing the Makasna project.
3. Run `python srt_timestamp_probe.py cam1.ts cam2.ts cam3.ts cam4.ts --output timestamp-report.json`. Each sample is limited to 256 MiB; use short samples for the first test.
4. Paste the report JSON into the dashboard's MPEG-TS Timestamp Analysis panel and select the configured rational frame rate (50/1 for the current target).
5. Review PTS/DTS/PCR counts, continuity errors, and relative offsets. Missing or incomparable clocks must remain `INSUFFICIENT_COMPARABLE_TIMESTAMPS`.

**Interpretation warning:** MPEG-TS PTS/DTS/PCR are transport/media clock values. Equal or comparable values do not prove that camera sensors exposed frames at the same instant. A common clock origin and the vMix/encoder timestamp behavior must be independently verified before using offsets to drive live playout. The diagnostic does not ingest live SRT, modify media, open ports, or change VPS configuration.

## Gateway-Centric Remote Production Monitor (Batch 16)

- Open **Remote Production** in the dashboard and select Refresh. The page polls the server-local MediaMTX Control API every five seconds while the tab is open.
- The monitor uses `MEDIAMTX_API` (default `http://127.0.0.1:9997`). The URL must be plain HTTP on a loopback IP; remote hosts, credentials, query strings, and HTTPS URLs are rejected. Keep MediaMTX API bound to `127.0.0.1`.
- Optionally configure `MAKASNA_MONITOR_PATHS=cam1,cam2,cam3,cam4` with the exact MediaMTX path names. This controls the expected-path inventory indicator only; it does not create or rename paths.
- The monitor reads MediaMTX `/v3/paths/list` only. It does not attach a second media reader, capture video, inspect packet-level SRT telemetry, measure end-to-end latency, calculate bitrate deltas, or alter MediaMTX.
- `ONLINE` means the MediaMTX path reports ready. It does not mean the camera frames are synchronized.
- MediaMTX path-list data does not expose per-frame PTS/DTS/PCR or camera exposure timestamps. Timestamp status therefore remains `NOT_EXPOSED_BY_MEDIAMTX_PATH_API`; synchronization remains `SYNC_UNKNOWN`. Do not change these labels to `FRAME_ALIGNED` or `ARRIVAL_ALIGNED` without a separately validated source of comparable per-frame timestamps or arrival measurements.
- A 503 from `/api/gateway/monitor` usually means the MediaMTX API is stopped, unreachable on loopback, or configured with an invalid URL. This monitor does not start/restart MediaMTX or change firewall/service settings.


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

Batch 18 provides a local prototype for an SRT-to-SRT MPEG-TS passthrough relay.
It builds FFmpeg commands with stream copy (no video/audio re-encode), exposes a
read-only dashboard status endpoint, and includes a disabled-by-default process
supervisor. No client-side agent is required.

Important limitations:
- The relay is not wired into MediaMTX route lifecycle or existing production SRT
  paths in this batch.
- `GET /api/gateway/relay` only reports prototype capability and supervisor state.
- The dashboard does not provide start/stop controls.
- `MAKASNA_ENABLE_MEDIA_RELAY` defaults to false. Enabling it is only for a separately
  approved isolated lab test, not production.
- MPEG-TS PTS/DTS/PCR passthrough does not prove camera sensor capture-time alignment.
- Buffer planning is telemetry/planning only; no packet queue or playout delay is
  applied to active MediaMTX streams yet.

Before any live test, use four isolated test routes, confirm SRT URL credentials are
stored outside command/config strings, measure CPU/RAM/network and end-to-end latency,
and verify clean video and timestamp continuity. Production deployment requires
separate explicit approval.

## Four-Camera Timeline & Sync Analysis (Batch 19)

The authenticated `POST /api/gateway/camera-sync` endpoint analyzes caller-
supplied JSON samples. Each observation requires `camera_id` (`CAM1` through
`CAM4`) and finite `arrival_ms`. Optional source fields are
`source_timestamp_ms`, `timestamp_kind` (`CAPTURE` for trusted capture samples),
and `source_clock_id`. A frame-alignment assessment requires comparable
capture-time values and the same non-empty clock ID across every active camera.
Otherwise the result remains arrival-only or unknown.

At 50 fps one frame is 20 ms. The default tolerance is three frames. Calibration
samples use `reference_ms` and `camera_ms`; results are diagnostic estimates of
offset, drift (ppm), and residual RMS jitter. Corrections are never applied.

Do not paste credentials, SRT URLs, or secrets into the diagnostic payload.
This endpoint does not capture live SRT packets, inspect the actual DeckLink SDI
outputs, buffer media, or verify camera sensor genlock. Treat sample results as
laboratory diagnostics only until independently validated against real source
clock metadata and physical output measurements. No VPS deployment, firewall
change, service restart, or production configuration change is part of Batch 19.

## Adaptive Per-Camera Buffer Controller (Batch 20)

Use the dashboard's **Adaptive Per-Camera Buffer Controller** panel or the
authenticated `POST /api/gateway/adaptive-buffer` endpoint with JSON containing
`observations` (`camera_id` and finite `arrival_ms`), optional `target_ms`
(default 500), `max_ms` (default 2000), `fps_num`/`fps_den` (default 50/1), and
optional `current_buffers` keyed by CAM1-CAM4. Each camera is evaluated
independently. At least two arrival samples are needed for a jitter estimate;
otherwise the safe initial target is returned with `INSUFFICIENT_SAMPLES`.

The p95 absolute deviation from the nominal frame interval informs a desired
buffer of target plus four times that deviation, rounded to 10 ms. The output
is rate-limited to a maximum 100 ms step per evaluation and never exceeds the
configured 2,000 ms ceiling. Treat these values as recommendations only:
`controller_active=false` and `media_buffer_active=false`. No packets are
queued or modified, and arrival jitter is not capture-time or genlock proof.
No VPS deployment, firewall change, service restart, or production change is
included in Batch 20.
