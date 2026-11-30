# Architecture and Signal Flow

## Core Components

- **MediaMTX (`:8890` SRT, `:1935` RTMP, `:8554` RTSP, `:8888` HLS, `:8889` WebRTC)** accepts field contributions and exposes live path/connection telemetry on `127.0.0.1:9997`.
- **Makasna Dashboard (`:8080` Gunicorn)** serves the web UI, REST API, and same-origin `/hls` + `/whep` preview proxies across `--workers 3 --threads 4 --worker-class gthread`.
- **Leader IPC & Route Supervisor** elects one Gunicorn worker via `supervisor.lock` to run the background supervision loop and Unix socket RPC server (`supervisor.sock`), ensuring all workers share one authoritative view of running FFmpeg processes, SLS stats, and events.
- **FFmpeg Pipelines** ingest from Primary/Secondary sources (falling back to local `STANDBY_SLATE` when MediaMTX inputs are offline) and fan out to SRT, SLS, and RTMP targets.
- **SLS (`:12105` UDP, optional)** serves concurrent hardware decoders that cannot pass an SRT Stream ID.

## Signal Path

```text
Field Encoder / Direct URL / RTMP ──▶ MediaMTX (:8890 / :1935)
                                             │
                 127.0.0.1:9997 (API) ◀──────┴──────▶ Supervisor Leader (FFmpeg)
                         │                                   │
                         ▼                                   ├──▶ Dedicated SRT (12106+)
               Dashboard (:8080 UI/API)                      ├──▶ RTMP / RTMPS / CDN
               & Preview (/hls, /whep)                       └──▶ SLS (:12105) ──▶ TV Pool Decoders
```

## Boundary Rules

- MediaMTX must be installed and reachable at `127.0.0.1:9997` before live ingest telemetry and local MediaMTX routing work.
- Never expose port `9997` publicly; keep MediaMTX API bound to localhost and protect operator access behind dashboard authentication (or HTTPS reverse proxy).
- `sls` and `sls-slate` are optional standalone systemd services installed separately from the dashboard process.
