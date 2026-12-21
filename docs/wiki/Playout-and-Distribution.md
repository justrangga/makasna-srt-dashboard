# Playout & Distribution Guide

Makasna supports authenticated SRT egress through MediaMTX, external SRT Caller destinations, RTMP/RTMPS destinations, and browser monitoring through revocable Private Monitor Links.

## 1. Authenticated SRT Output

1. Add **SRT Gateway Output (Authenticated Read)** to the route. This output publishes to a route-specific MediaMTX path on UDP `8890`; it does not open a dedicated listener port.
2. Open **Settings → Streaming Client Access**, create a separate client identity for each receiver, select the route, and grant **Read** only.
3. Copy the generated receiver Stream ID. Its format is:

   ```text
   read:ROUTE_PATH:USERNAME:PASSWORD
   ```

4. Configure the receiver as SRT Caller to `SERVER_IP:8890` using that exact Stream ID.

A receiver with a Publish-only credential is rejected. A receiver without a Read grant for the route is rejected even if it knows the path.

## 2. Direct SRT Local

The `srt_local` destination republishes a processed route output to a custom local MediaMTX path. External receivers still require a client identity with `Read` permission for that route. The dashboard displays the exact path/Stream ID when the receiver credential is created.

## 3. External SRT Caller and RTMP/RTMPS

- **SRT Caller:** pushes the route to a remote SRT server configured by the operator. The remote server's credentials and admission rules remain the operator's responsibility.
- **RTMP/RTMPS:** pushes to the configured target URL and stream key. Protect those destination secrets and rotate them if exposed.

## 4. Browser Monitoring

Use **Routes → Share Monitor** to create a route-specific HLS/WebRTC link with a custom expiry. The bearer link is separate from streaming client credentials; anyone holding it can view until expiry or revocation. Share only over HTTPS.

## 5. Legacy SLS and Dedicated Listener Ports

SLS `12105/UDP` and FFmpeg dedicated listeners `12106–12150/UDP` are retired from public distribution because they do not enforce Makasna per-client identity and route/action permissions. Do not open these ports or provide their old empty-Stream-ID receiver URLs. See [SLS Hub Setup](SLS-Hub-Setup.md) for migration guidance.

## 6. Media Processing

- Video defaults to `-c:v copy` where possible; optional transcoding supports scaling, deinterlacing, FPS conversion, and bitrate control.
- Audio supports track selection, channel mapping, and AAC encoding for RTMP/FLV compatibility.
