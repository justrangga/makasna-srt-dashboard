# Port Reference & Network Security

## Port Allocation Matrix

| Port | Protocol | Service | Direction | Purpose |
|:---:|:---:|:---|:---:|:---|
| **8080** | TCP | Makasna Dashboard | Inbound | Admin UI, REST API, authentication callback (callback itself is loopback-only) |
| **8890** | UDP | MediaMTX SRT | Inbound / Egress | All SRT ingest (`publish:`) and egress (`read:`), protected by per-client route/action credentials |
| **1935** | TCP | MediaMTX RTMP | Inbound / Optional | Authenticated RTMP ingest/read; expose only when required. TLS is not implied. |
| **8554** | TCP | MediaMTX RTSP | Local / Optional | RTSP over TCP; authenticated through the loopback callback. Expose only when required. |
| **8888** | TCP | MediaMTX HLS | Localhost only | Private Monitor HLS proxy target; never expose publicly |
| **8889** | TCP | MediaMTX WebRTC signaling | Localhost only | WHEP signaling proxy target; never expose publicly |
| **8189** | UDP | MediaMTX WebRTC ICE | Inbound / Optional | WebRTC media transport after authorized signaling |
| **9997** | TCP | MediaMTX Control API | **Localhost only** | Internal telemetry and control; never expose publicly |
| **12105** | UDP | Legacy SLS Hub | **Retired from public routing** | Do not open in firewall; disable the SLS service for public client traffic |
| **12106–12150** | UDP | Legacy FFmpeg listeners | **Retired** | No longer opened by the route engine; close these ports |

## Ubuntu UFW Rules

```bash
sudo ufw allow 22/tcp
sudo ufw allow 8080/tcp
sudo ufw allow 8890/udp
sudo ufw allow 8189/udp  # only when WebRTC is used
# Optional protocol ports; expose only if required by your client workflows.
# sudo ufw allow 1935/tcp
# sudo ufw allow 8554/tcp
# Do not open 12105/udp or 12106:12150/udp.
# Keep 8888/tcp, 8889/tcp, and 9997/tcp bound to localhost.
sudo ufw enable
sudo ufw status verbose
```

## SRT Authentication and Stream Takeover

Every SRT client must use a unique Makasna client identity. SRT Stream IDs use the MediaMTX format `publish:PATH:USERNAME:PASSWORD` or `read:PATH:USERNAME:PASSWORD`. The action and path are checked against the client's explicit route grant; a path name by itself is not a credential.

MediaMTX `overridePublisher: no` prevents a second publisher from replacing an already active publisher on the same path. Only grant `Publish` to the designated encoder for a route; any other client with that grant is also an authorized publisher.

Legacy SLS and dedicated listener ports are not protected by MediaMTX client identity. They are therefore retired from public distribution. SLS may only be retained for an isolated, private compatibility network after a separate network-level review.

## SRT Latency Sizing

Rule of thumb: set SRT latency to at least `4 × RTT` (minimum `200 ms`):

| Network Profile | Typical RTT | Packet Loss | Recommended Latency |
|:---|:---|:---|:---|
| LAN / Fiber Intranet | < 5 ms | 0% | `120 – 200 ms` |
| Domestic Broadband / WAN | 20 – 50 ms | 0.5% – 2% | `500 – 1000 ms` |
| 4G / 5G Cellular Bonding | 50 – 120 ms | 2% – 8% | `1500 – 2500 ms` |
| Transcontinental / Satellite | 150 – 300 ms | 5% – 15% | `3000 – 5000 ms` |


## Resource and Connection Abuse Controls

Makasna applies configurable route and destination caps, bitrate validation, active FFmpeg/transcode process limits, and exponential restart backoff. MediaMTX failed-authentication attempts are throttled. This does not impose a guaranteed cap on already-authenticated concurrent readers/publishers per client; verify live MediaMTX session telemetry and host capacity separately before exposing high-volume service.


## Outbound Endpoint Policy

Makasna rejects unsupported URL schemes and blocks loopback, link-local, private, multicast, and reserved destinations by default. Private/LAN media endpoints must be explicitly allowed with a narrow `MAKASNA_ALLOWED_NETWORK_CIDRS` value. Do not use broad catch-all CIDRs. Hostname resolution is checked before a route starts, but DNS validation alone cannot eliminate rebinding, later DNS changes, or internal hosts referenced by a remote HLS playlist; enforce outbound firewall/egress policy as an additional boundary.

The `/api/probe` endpoint does not accept `file:`, concat, or other non-media protocols. FFmpeg input protocol whitelists exclude local-file access. URL credentials and stream keys are redacted from diagnostic responses and FFmpeg logs.

## Runtime Directory Permissions

The source tree `/srv/makasna-dashboard` and its `.venv` must be root-owned and not writable by the `makasna` service account. The service writes mutable state only to `/var/lib/makasna` and logs only to `/var/log/makasna`; the systemd unit uses `ProtectSystem=strict` and explicit `ReadWritePaths` for those locations. Never restore recursive ownership of the source tree to the service account.


## Central Media Authorization

MediaMTX media actions are authorized by Makasna through the loopback-only HTTP callback on `127.0.0.1:8080`. The callback is protected by `MEDIAMTX_AUTH_SECRET`; do not expose it through the public reverse proxy or firewall. Public media ports remain the explicitly configured MediaMTX protocol ports. Dedicated no-Stream-ID gateway ports are allocated separately from the optional UDP range documented below.

Do not open speculative per-device SRT ports. A no-Stream-ID device uses the dedicated SRT compatibility gateway with each endpoint bound to one route and one direction; use the Ports page to review assignments. The page allocates metadata only and never changes UFW or cloud firewall rules.


## Optional dedicated SRT compatibility range

`MAKASNA_SRT_GATEWAY_PORT_MIN..MAKASNA_SRT_GATEWAY_PORT_MAX` (default UDP 10001-11999) is reserved for optional FFmpeg-based dedicated hardware endpoints. The dashboard Ports page splits the configured range into two non-overlapping pools: the lower half for Publish (encoder to server) and the upper half for Read (server to decoder). For the default range, Publish is UDP 10001-11000 and Read is UDP 11001-11999. The installer does not open this range or start the service. Only open the exact assigned UDP ports after reviewing device and network restrictions. Avoid broad exposure of the entire range.

RTMPS/RTSPS are not enabled by the authorization allowlist alone. Configure and verify TLS termination separately before exposing encrypted variants. The dashboard device inventory is metadata-only; it does not open ports or change firewall policy.
