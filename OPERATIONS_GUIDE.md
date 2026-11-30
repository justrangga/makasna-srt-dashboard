# Makasna Live Video Transport Gateway — Operations Guide

This guide covers day-to-day broadcast operations: field contribution, studio playout, route management, failover, and troubleshooting.

> **New server?** Follow [INSTALL.md](INSTALL.md) first. This guide assumes the gateway is already installed and reachable.

---

## Table of Contents

1. [Signal Flow Overview](#1-signal-flow-overview)
2. [Field Contribution (Ingest Encoders)](#2-field-contribution-ingest-encoders)
3. [Studio Playout (Downstream Receivers)](#3-studio-playout-downstream-receivers)
4. [Route Management, Failover & Audio Mapping](#4-route-management-failover--audio-mapping)
5. [Ports & Troubleshooting](#5-ports--troubleshooting)

---

## 1. Signal Flow Overview

1. **Ingest:** Field encoders push SRT caller streams to port `8890` using `streamid=publish:STREAM_NAME`, push RTMP to `:1935`, or supply a Direct Stream URL.
2. **Core & Supervision:** MediaMTX receives local feeds and exposes telemetry on `127.0.0.1:9997`. The dashboard's elected supervisor leader runs FFmpeg pipelines, monitors health, and manages failover (`Auto Failover` / `Manual Switch` / `STANDBY_SLATE`).
3. **Egress:** Each route fans out simultaneously to studio receivers (SRT caller/listener), the SLS TV Pool (`:12105`), and RTMP/RTMPS platforms.

---

## 2. Field Contribution (Ingest Encoders)

### A. OBS Studio
1. Open **Settings** > **Stream** and set **Service** to `Custom...`.
2. In **Server**, enter:
   ```text
   srt://SERVER_IP:8890?streamid=publish:STREAM_NAME&latency=2000000
   ```
   Replace `SERVER_IP` with the gateway IP and `STREAM_NAME` with your feed identifier (e.g., `CAM1` or `MAKASNA`).
3. Leave **Stream Key** empty, click **Apply**, then **Start Streaming**.

### B. vMix
1. Click the gear icon next to **External / Stream** and set **Destination** to `SRT`.
2. Configure **Type:** `Caller`, **Hostname:** `SERVER_IP`, **Port:** `8890`, **Latency:** `2000` ms, **Stream ID:** `publish:STREAM_NAME` (do not include `streamid=`).
3. Click **Start**.

### C. Encoder Standards
* **Video codec:** H.264 or H.265 (8-bit Main Profile), **Rate control:** CBR.
* **Keyframe GOP:** 1 or 2 seconds (strict closed GOP; never Auto).
* **B-frames:** `0` (zero latency).
* **Audio:** AAC stereo, 48 kHz, 128–192 kbps.

---

## 3. Studio Playout (Downstream Receivers)

### A. vMix Studio
1. **Add Input** > **Stream / SRT** > **Type:** `Caller`.
2. Set **Hostname:** `SERVER_IP`, **Port:** `8890`, **Latency:** `2000` ms, **Stream ID:** `read:STREAM_NAME`.

### B. VLC Media Player
Open **Media** > **Open Network Stream** (`Ctrl+N`) and play:
```text
srt://SERVER_IP:8890?streamid=read:STREAM_NAME
```

### C. Hardware Decoders / SLS TV Pool (Port `12105`, No Stream ID)
For legacy hardware decoders without a Stream ID field:
* **Protocol:** `SRT (Caller)`
* **Hostname:** `SERVER_IP` · **Port:** `12105`
* **Stream ID / Passphrase:** *(leave empty)*
* **Latency:** `200` ms (increase to `1000–2000` ms on public WAN)

Dozens of decoders can pull concurrently and appear under **Active Listeners** (`HUB_SLS:12105`) while the feeding route is running.

### D. Dedicated 1:1 Listener (Ports `12106–12150`)
Create a route destination on a dedicated port (e.g., `12106`) and point the single receiver to `SERVER_IP:12106` in `Caller` mode with an empty Stream ID.

### E. Live Browser Preview
* **Telemetry Modal (WebRTC / HLS toggle)** directly in the dashboard, or standalone `/preview/<STREAM_NAME>`.
* **Direct HLS:** `http://SERVER_IP:8080/hls/STREAM_NAME/index.m3u8`
* **Direct WebRTC:** `http://SERVER_IP:8889/STREAM_NAME/`

---

## 4. Route Management, Failover & Audio Mapping

1. **Guided Route Wizard & Topology:** Use **Create Route** in the **Routes** workspace (`Topology` or `List` view) to configure General settings, Primary Input (`SRT Caller`, `Direct Stream`, or `Server RTMP`), Secondary Failover, and Destinations.
2. **Failover & Standby Slate:**
   * With a Secondary source enabled and `Auto Failover` selected, the supervisor switches automatically on source loss; `Manual Switch` lets operators switch via the Telemetry modal (`Select Primary` / `Select Secondary`).
   * If local MediaMTX inputs are offline, routes fall back to `STANDBY_SLATE` (`sls-slate.service`) so downstream decoders do not drop.
3. **Zero-Copy & Audio Mapping:**
   * Default `copy` mode keeps CPU near zero.
   * Per-destination options support video scaling (`1080p`–`480p`), deinterlacing (`bwdif`), FPS conversion, audio track selection, stereo/mono channel mapping (`ch1_ch2`–`ch7_ch8`, `ch1_mono`–`ch4_mono`), and automatic AAC transcoding for RTMP/FLV targets.

---

## 5. Ports & Troubleshooting

| Port | Protocol | Service | Purpose |
|:---:|:---:|:---|:---|
| **8080** | TCP | Makasna Dashboard | Web UI, REST API, HLS & WHEP proxy |
| **8890** | UDP | MediaMTX SRT | Primary ingest (`publish:`) and egress (`read:`) |
| **1935** | TCP | MediaMTX RTMP | RTMP ingest |
| **8554** | TCP | MediaMTX RTSP | Internal RTSP server |
| **8888** | TCP | MediaMTX HLS | fMP4 HLS engine |
| **8889** | TCP/UDP | MediaMTX WebRTC | WHEP signaling (TCP) and media (UDP) |
| **12105** | UDP | SLS Multi-Client Hub | TV Pool concurrent pull without Stream ID |
| **12106–12150** | UDP | Dedicated Listeners | 1:1 SRT listener ports |

### Common Checks
* **Blank video / stuttering:** Enforce closed GOP (1–2 s) and `B-frames = 0` on the encoder.
* **Connection refused / timeout:** Check UFW/cloud firewall for `8080/tcp`, `8890/udp`, and `12105:12150/udp`.
* **SLS clients missing:** Confirm the feeding route to port `12105` is `RUNNING` and `sls` is active; see [SLS Hub Setup](docs/wiki/SLS-Hub-Setup.md).

For installation, updates, and deeper diagnostics, see [INSTALL.md](INSTALL.md) and the [Technical Wiki](docs/wiki/Home.md).

---

*MAKASNA GATEWAY — Proprietary Commercial License (Perpetual, Single Device, On-Site Installation). Copyright © 2026 Makasna. All Rights Reserved. Official Contact: admin@makasna.com.*
