# Architecture and Signal Flow

## Core Components

- **MediaMTX** (`:8890` SRT, `:1935` RTMP, `:8554` RTSP, `127.0.0.1:8888` HLS, `127.0.0.1:8889` WebRTC) accepts media connections and exposes telemetry/control on `127.0.0.1:9997`. Media actions are authorized through the dashboard's loopback HTTP callback.
- **Makasna Dashboard** (`:8080` Gunicorn) serves the admin UI, REST API, Private Monitor proxies, and `/api/mediamtx/auth` callback. The callback delegates policy decisions to the central access-control module and checks client identity, protocol, action, expiry, revocation, and route grants.
- **Leader IPC & Route Supervisor** coordinates FFmpeg lifecycles, telemetry, failover, and event logs across Gunicorn workers.
- **FFmpeg Pipelines** read authorized MediaMTX ingest paths, publish route-specific preview/egress paths, and fan out only to configured external destinations such as SRT Caller and RTMP/RTMPS.
- **Legacy SLS and raw listener ports** are retired from public routing.

## Signal Path

```text
SRT Encoder ── publish:PATH:USER:PASS ──▶ MediaMTX SRT (:8890/UDP)
                                                   │
                                                   ▼
                                    Dashboard Auth Callback (loopback)
                                                   │
                                                   ▼
                                         Route Supervisor / FFmpeg
                                           │               │
                           RTSP read from local path       ├──▶ SRT Caller / RTMP destinations
                                           │               │
                                           ▼               ▼
                                  MediaMTX preview      MediaMTX SRT egress path
                                  route_<id>             read:PATH:USER:PASS
                                                           │
                                                           ▼
                                                    Authorized Receiver
```

## Boundary Rules

- MediaMTX Control API `9997` must remain bound to localhost.
- HLS `8888` and WebRTC signaling `8889` remain loopback-only behind Makasna's proxy.
- MediaMTX `authMethod: http` must call `http://127.0.0.1:8080/api/mediamtx/auth?key=MEDIAMTX_AUTH_SECRET`; do not publish this callback through a reverse proxy.
- Every external client receives a unique identity and explicit route/action grants (`publish` and/or `read`), plus an optional protocol allowlist. A guessed Stream ID does not grant access.
- `MAKASNA_MEDIA_AUTH_ALLOWED_PROTOCOLS` can narrow the callback protocol set. It cannot enable protocols outside the application allowlist.
- Native clients use per-device credentials and exact route/action/protocol grants. Devices without Stream ID support may use the dedicated SRT gateway, which bridges one hardware peer per endpoint through a fixed local MediaMTX RTMP path. A dedicated UDP port or SRT passphrase alone is not a durable user identity.
- SRT Stream IDs use `publish:PATH:USERNAME:PASSWORD` or `read:PATH:USERNAME:PASSWORD`. Do not share credentials across devices.
- `overridePublisher: no` prevents a second publisher from replacing an active publisher on the same path. Grant `Publish` only to the designated encoder.
- Local Makasna pipelines may use known route paths from loopback; MediaMTX supplies the remote peer IP to the callback, and forwarded HTTP headers are not trusted.
- SLS `12105` and FFmpeg listener ports `12106–12150` are retired from public distribution. Do not open them in the firewall.
- The `sls-slate.service` unit is a legacy-named local FFmpeg standby publisher for `STANDBY_SLATE`, not the SLS daemon.


## Resource Protection

The dashboard validates route, destination, bitrate, and buffer limits before saving configuration. The supervisor enforces active FFmpeg process and concurrent transcode-route caps, applies exponential restart backoff up to five minutes, and writes FFmpeg output to bounded rotating logs. MediaMTX failed-authentication attempts are throttled. These controls reduce accidental or abusive resource exhaustion; they do not replace host-level capacity planning or a separate limit on already-authenticated concurrent media sessions.


## API, FFmpeg & Runtime Trust Boundaries

- The dashboard validates outbound source and destination URLs against a protocol allowlist and checks resolved IP addresses. Public addresses are allowed by default; private/LAN destinations require an explicit, narrow `MAKASNA_ALLOWED_NETWORK_CIDRS` entry. Network egress filtering remains necessary because DNS can change after validation and an HLS playlist can reference additional hosts.
- `/api/probe` rejects local-file and unsupported FFmpeg protocols. FFmpeg input protocol whitelists exclude `file`; codec, preset, scaling, frame-rate, and audio channel-map options are fixed allowlists rather than arbitrary filter expressions.
- URL credentials, SRT Stream IDs/passphrases, and RTMP keys are redacted from probe responses and FFmpeg logs.
- `/srv/makasna-dashboard` and its virtualenv are root-owned and read-only to the service. Mutable state is stored under `/var/lib/makasna`, logs under `/var/log/makasna`, and the systemd unit grants write access only to those runtime directories.
- Legacy JSON/SQLite state files are copied to the configured data directory once, without overwriting existing destination files. Operators should back up `/var/lib/makasna` before upgrades.


## Dedicated SRT hardware compatibility path

Hardware without Stream ID can use an optional per-device SRT listener managed by `makasna-srt-gateway.service`. Publish endpoints receive SRT and republish to a fixed MediaMTX route ingest path; Read endpoints pull a fixed MediaMTX route path and emit MPEG-TS over SRT. Each endpoint is restricted to one route and one direction. This is an FFmpeg media bridge, not a general UDP proxy.


## Universal device inventory and protocol authorization

The dashboard's `/api/devices` endpoint provides a secret-free inventory by combining native client grants with dedicated SRT gateway endpoint metadata. The SRT gateway supervisor publishes process status atomically to `srt_gateway_status.json` (mode `0600`); missing status is reported as `unknown`, not inferred as online. RTMP and RTSP actions use the same MediaMTX HTTP authorization callback as SRT and are checked against exact per-client protocol grants, route path, and `publish`/`read` action. RTMPS/RTSPS require explicit TLS listener or trusted-proxy configuration; protocol allowlisting does not enable encryption.


## Integration verification boundary

The local contract suite (`bash scripts/test-media-integration.sh`) checks callback policy behavior, route/action/protocol separation, gateway command construction, registry file safety, and private status-file creation. It uses temporary state and does not launch a MediaMTX daemon or contact production. Real transport interoperability still requires a separate lab MediaMTX instance and the exact encoder/decoder firmware under test. In particular, do not infer Blackmagic Streaming Encoder HD Stream ID compatibility from software-only tests.


## Universal Master Timecode Foundation (Batch 13R)

Makasna now provides a sport-agnostic production reference clock. State and audit events are stored in a dedicated SQLite database shared by dashboard workers. The service anchors a UTC epoch to the host monotonic clock and derives a frame index using a configurable rational frame rate (default 50/1). Each production session has a unique session ID, revision, and audit history. If the host boot identifier changes, the service creates a new epoch because a monotonic anchor cannot safely survive reboot.

This service is only a common reference. It is not SMPTE LTC/VITC, does not know when a camera sensor exposed a frame, and does not add timestamps to SRT packets. For actual multi-camera synchronization, each stream must expose trustworthy capture/frame timestamps that can be mapped to this reference. vMix source/output timestamp extraction, SRT metadata carriage, Jakarta buffering/frame matching, and DeckLink output alignment remain future integration work.

## vMix Workstation Telemetry — Batch 14

Makasna uses one read-only `vmix_agent.py` instance on each vMix workstation. The agent polls the local vMix HTTP API over loopback, parses the status XML, and posts an allowlisted inventory to `/api/vmix/telemetry`. The server authenticates the callback with `MAKASNA_VMIX_AGENT_TOKEN` (Bearer, minimum 32 characters), persists the latest Medan/Jakarta state in a separate SQLite telemetry database, and exposes it to authenticated operators through `/api/vmix/status`.

The integration is intentionally observational: it does not control vMix, modify inputs/outputs, inspect media payloads, or expose the local vMix API to the network. Staleness is determined from server-side monotonic receipt time (15-second threshold).

**Synchronization boundary:** vMix's standard status XML is not treated as a per-frame capture timestamp or frame sequence API. The agent reports `capture_timestamps_available=false` and `frame_sequence_available=false`. Thus this component proves workstation API reachability and inventories inputs/outputs; it does not provide frame synchronization, SMPTE timecode, SRT metadata injection, or DeckLink output validation. A separate capability test using the exact vMix version and actual Medan/Jakarta configurations is required before selecting a frame timestamp source.


## MPEG-TS timestamp discovery and synchronization evidence (Batch 15)

The local `srt_timestamp_probe.py` diagnostic parses recorded MPEG-TS packet headers and extracts PTS/DTS from PES headers and PCR from adaptation fields where present. `timestamp_analysis.py` compares first-observed values only when all supplied streams expose the same clock family and scale. Relative offsets are expressed in milliseconds and estimated frames using the selected rational frame rate.

These are **media-clock observations**, not verified camera capture timestamps. Transport timestamps can have independent origins, may be rewritten by encoders/muxers, and do not establish sensor exposure alignment. The analyzer therefore always sets `capture_alignment_verified` to false and uses `MEDIA_CLOCK_COMPARABLE_CAPTURE_ALIGNMENT_UNVERIFIED` when clocks are comparable. This is an evidence-gathering stage, not a live frame synchronizer. Samples are local files; no SRT network listener or remote URL fetch is introduced.
