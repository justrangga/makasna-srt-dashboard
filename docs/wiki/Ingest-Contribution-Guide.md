# Ingest Contribution Guide

Field encoders and external feeds can enter the gateway via SRT, RTMP, or Direct Stream URLs.

---

## 1. OBS Studio (SRT Push)

1. Open **Settings** > **Stream** and select **Service:** `Custom...`.
2. Set **Server** to:
   ```text
   srt://SERVER_IP:8890?streamid=publish:STREAM_NAME&latency=2000000
   ```
3. Leave **Stream Key** blank.
4. In **Output** > **Streaming**:
   * **Rate Control:** `CBR`
   * **Keyframe Interval:** `2 s` (strict closed GOP)
   * **CPU Preset:** `veryfast` (x264) or `P4/P5` (NVENC)
   * **B-frames:** `0`

---

## 2. vMix (SRT Push)

1. Open **External / Stream** settings and choose **Destination:** `SRT`.
2. Set **Type:** `Caller`, **Hostname:** `SERVER_IP`, **Port:** `8890`, **Latency:** `2000` ms, **Stream ID:** `publish:STREAM_NAME` *(omit `streamid=`)*.

---

## 3. Hardware Encoders (Kiloview, Haivision, LiveU, Teradek)

| Field | Value |
|:---|:---|
| **Protocol** | SRT Caller (Push) |
| **Server Address** | `SERVER_IP` |
| **Port** | `8890` |
| **Stream ID** | `publish:STREAM_NAME` |
| **Passphrase** | *(Optional AES passphrase)* |
| **Latency** | `1500 – 2500 ms` (adjust per RTT) |
| **Payload Size** | `1316` bytes |

---

## 4. Direct Stream & Server RTMP Inputs

* **Direct Stream (`direct_url`):** Pulls public HLS (`.m3u8`), RTMP, RTSP, HTTP-TS, or supported web live URLs (YouTube Live, Twitch, Vimeo, Dailymotion via `yt-dlp`).
* **Server RTMP (`rtmp_server`):** Push from OBS/encoder to `rtmp://SERVER_IP:1935/live` using the route's generated Stream Key.
