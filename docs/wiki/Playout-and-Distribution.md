# Playout & Distribution Guide

Makasna Gateway supports concurrent multi-destination egress with zero-copy passthrough or selective transcoding and audio channel mapping.

---

## 1. SLS Multi-Client Hub (Port `12105` — TV Pool)

Use when hardware decoders lack an SRT `Stream ID` field or when many receivers pull simultaneously:
* **Route Destination:** `SRT Listener` on port `12105` (the engine feeds local SLS via `srt://127.0.0.1:12105?mode=caller&streamid=uplive/live/stream`).
* **Decoder Setup:** `SRT Caller`, **Host:** `SERVER_IP`, **Port:** `12105`, **Stream ID:** *(empty)*, **Passphrase:** *(empty)*, **Latency:** `200–2000 ms`.
* **Live Telemetry:** SLS reports active receivers every 2 seconds to `/api/sls/stat`; clients appear under **Active Listeners** (`HUB_SLS:12105`) only while a hub route is running.

---

## 2. Dedicated 1:1 Listeners (Ports `12106–12150`)

For isolated point-to-point receivers:
* **Route Destination:** `SRT Listener` on a dedicated port (`12106+`, optional AES passphrase).
* **Decoder Setup:** `SRT Caller` to `SERVER_IP:<PORT>` with an empty Stream ID.

---

## 3. MediaMTX Stream ID Pull (Port `8890`) & Direct SRT Local

* **vMix / VLC / Software Receivers:** Pull directly from MediaMTX using `srt://SERVER_IP:8890?streamid=read:STREAM_NAME`.
* **Direct SRT Local (`srt_local`):** Republishes a processed route output back into local MediaMTX (`publish:<stream_id>`) so browsers (WebRTC/HLS) and `read:` clients can consume the routed stream.

---

## 4. RTMP / RTMPS & Media Processing

* **Video:** Defaults to `-c:v copy` (zero-copy). Optional transcode supports bitrate control, resolution scaling (`1080p`, `720p`, `576p`, `480p`), deinterlacing (`bwdif=mode=1`), and FPS conversion (`25`, `30`, `50`, `60`).
* **Audio Track & Channel Mapping:** Select `audio_track` index or extract stereo pairs / split mono channels (`ch1_ch2`, `ch3_ch4`, `ch5_ch6`, `ch7_ch8`, `ch1_mono`–`ch4_mono`, or custom `pan=`).
* **RTMP Audio Compatibility:** FLV/RTMP targets automatically transcode audio to AAC (`48 kHz`) when needed so MP2/AC3 broadcast feeds do not break CDN muxing.
