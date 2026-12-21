# Troubleshooting — Dedicated Ports

## No-Stream-ID encoder cannot publish

1. In **Ports**, confirm the endpoint direction is **PUBLISH**, the assigned UDP port is correct, and its route matches the encoder destination.
2. Confirm the route has a MediaMTX-backed SRT Listener primary source; the Publish gateway requires this route configuration.
3. Confirm the SRT gateway supervisor is running and the endpoint status is not `unknown` or `stopped`. A stale heartbeat is deliberately reported as `unknown`.
4. Check that the exact assigned UDP port is allowed through the host and cloud firewalls. The Ports page never edits firewall rules.
5. Verify the encoder uses the server host, assigned port, SRT caller mode, and the one-time passphrase shown when the endpoint was created.

## Decoder cannot read

1. Confirm the endpoint direction is **READ** and is assigned to the intended route.
2. Confirm that route is actively producing media in MediaMTX.
3. Verify the decoder is configured for the assigned UDP port and the generated SRT passphrase.
4. Check the gateway supervisor and exact-port firewall policy.

## Port allocation or conflict

The configured `MAKASNA_SRT_GATEWAY_PORT_MIN..MAX` range is split into a lower Publish pool and an upper Read pool. With the default range, Publish is UDP `10001–11000` and Read is UDP `11001–11999`. If a pool is full, increase the configured range only after reviewing host services and network policy. Existing registry entries, including revoked records, are not automatically recycled; this preserves audit history and avoids silently assigning a previously issued port.

The application checks its own registry for duplicate allocations. It does not prove that an unrelated process is not already bound to a candidate UDP port. If FFmpeg cannot bind, inspect the gateway service log and choose a conflict-free range after review. Do not expose the entire range by default; allow only exact assigned UDP ports.

## Status says UNKNOWN

The dashboard requires a recent gateway supervisor heartbeat. If the status file is absent, inaccessible, has unsafe permissions, or is older than the freshness window, the UI reports `unknown` rather than assuming a process is running. Check the service status and private status file permissions.
