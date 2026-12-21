# Legacy SLS Hub — Retired from Public Distribution

The SLS Hub (`12105/UDP`) and the FFmpeg dedicated listener range (`12106–12150/UDP`) are legacy distribution paths. They do not use Makasna's MediaMTX per-client identity and route/action authorization. **Do not expose these ports to the Internet and do not use them for untrusted clients.**

## Current supported replacement

Use MediaMTX SRT on UDP `8890` for both publishing and reading. Create one client identity per encoder or receiver, grant only the required route action, and use the exact Stream ID returned by the dashboard when the credential is created:

- Publisher: `publish:ROUTE_PATH:USERNAME:PASSWORD`
- Receiver: `read:ROUTE_PATH:USERNAME:PASSWORD`

The dashboard's route output type formerly named `SRT Listener` now publishes to a route-specific MediaMTX path. It no longer opens a raw FFmpeg listener or forwards to SLS. `overridePublisher: no` prevents concurrent publishers from replacing an active publisher on the same MediaMTX path.

## Existing SLS installations

If SLS was installed previously, stop and disable its service unless it is needed on a physically or logically isolated private network:

```bash
sudo systemctl disable --now sls 2>/dev/null || true
sudo ufw delete allow 12105/udp 2>/dev/null || true
sudo ufw delete allow 12105:12150/udp 2>/dev/null || true
sudo ss -lunp | grep -E ':(12105|1210[6-9]|121[1-4][0-9]|12150)\b' || true
```

Do not assume that an SRT AES passphrase or an empty-Stream-ID fallback is equivalent to per-client authorization. If legacy SLS must remain in a private environment, isolate it from public interfaces and perform a separate review of its bind address, firewall, telemetry callback, and client admission behavior before enabling it.

## Standby Slate

The bundled `sls-slate.service` name is retained for compatibility, but it is an FFmpeg standby graphics publisher, not the SLS daemon. It publishes the reserved `STANDBY_SLATE` path to MediaMTX over loopback. The dashboard permits this reserved local pipeline path only from loopback.
