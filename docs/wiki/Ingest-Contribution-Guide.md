# Ingest Contribution Guide

Field encoders and external feeds can enter the gateway via authenticated SRT, RTMP, RTSP, or configured Direct Stream URLs.

## 1. Authenticated SRT Push

1. Create the route in Makasna and select **SRT Listener (Authenticated Client Push)** as the input mode. The route creates a dedicated MediaMTX ingest path; no direct FFmpeg listener socket is opened.
2. Open **Settings → Streaming Client Access**, create a unique client identity, select the route, and grant **Publish** only.
3. Copy the username, password, and exact SRT Stream ID returned by the dashboard. The password is shown only once.
4. Configure the encoder as SRT Caller to `SERVER_IP:8890` with the supplied Stream ID. Its format is:

   ```text
   publish:ROUTE_PATH:USERNAME:PASSWORD
   ```

   Example URL format: `srt://SERVER_IP:8890?streamid=publish:ROUTE_PATH:USERNAME:PASSWORD&latency=2000000`.

5. Do not reuse credentials on another encoder. A client with only `Read` permission cannot publish.

## 2. OBS Studio and vMix

- **OBS:** Service `Custom`; server URL `srt://SERVER_IP:8890?streamid=publish:ROUTE_PATH:USERNAME:PASSWORD&latency=2000000`.
- **vMix:** Type `Caller`, Hostname `SERVER_IP`, Port `8890`, Stream ID `publish:ROUTE_PATH:USERNAME:PASSWORD`.
- **Hardware encoders:** use SRT Caller, UDP `8890`, the exact dashboard-issued Stream ID, and a latency appropriate to the network RTT.

## 3. Other Input Types

- **SRT Caller:** pulls an external SRT source. This is a server-side source configuration, not a client publish grant.
- **Direct Stream:** pulls configured HLS, RTMP, RTSP, HTTP-TS, or supported web live URLs.
- **Server RTMP:** use the route's generated RTMP path and a client identity with `Publish` permission.
- **SRT Listener:** this legacy input type is now a MediaMTX-backed authenticated path. It no longer binds a raw FFmpeg UDP listener.

## 4. Client Access Rules

- Each encoder gets its own generated username/password and route/action grant.
- `ROUTE_PATH` must match the exact Stream ID shown by the dashboard. Random paths and guessed names are rejected.
- Publish-only credentials cannot read; read-only credentials cannot publish.
- `overridePublisher: no` prevents a second publisher from replacing a currently active publisher. Admins should grant Publish to only the designated encoder for each route.
- RTMP/RTSP access is also checked by MediaMTX's external authorization callback.
- Private Monitor Links are separate viewer links; they do not replace client ingest credentials.
- Never send credentials over plain HTTP or an untrusted network. Use an encrypted VPN or secure transport.
