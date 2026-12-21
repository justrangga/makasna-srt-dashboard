# Self-Hosted Installation Guide

This guide installs the Makasna dashboard from a clean Ubuntu server. Prerequisites, MediaMTX, systemd, firewall rules, updates, and troubleshooting are covered in order.

## 1. Server Requirements

- Ubuntu 22.04 or 24.04 (amd64 or arm64).
- Minimum 2 vCPU, 4 GB RAM.
- A public IP or firewall forwarding for SRT.
- Root access via sudo.
- MediaMTX v1.11+ installed and running with its API on `127.0.0.1:9997`.
- FFmpeg 6.0+.
- Python 3.10+.

## 2. System Dependencies

```bash
sudo apt update
sudo apt install -y git python3 python3-venv python3-pip ffmpeg curl jq ca-certificates
```

Verify tools:

```bash
ffmpeg -version | head -1
python3 --version
git --version
```

## 3. Clone the Repository

```bash
sudo mkdir -p /srv
sudo git clone https://github.com/justrangga/makasna-srt-dashboard.git /srv/makasna-dashboard
cd /srv/makasna-dashboard
```

## 4. Create the Python Virtual Environment

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip wheel
python -m pip install -r requirements.txt
python -m compileall -q app.py
```

`compileall` must finish without errors before continuing.

## 5. Create the Service User and Environment

```bash
sudo useradd --system --home /srv/makasna-dashboard --shell /usr/sbin/nologin makasna 2>/dev/null || true
# Do not chown the source tree to the service user. install.sh keeps code/.venv root-owned.
sudo install -d -o makasna -g makasna -m 0750 /var/lib/makasna /var/log/makasna
```

Create the environment file. Replace all example values before starting the service:

```bash
sudo install -m 600 -o root -g root .env.example /etc/makasna-dashboard.env
sudoedit /etc/makasna-dashboard.env
```

Minimum contents:

```ini
PORT=8080
MAKASNA_DATA_DIR=/var/lib/makasna
MAKASNA_LOG_DIR=/var/log/makasna
MAKASNA_SECURITY_DB=/var/lib/makasna/security_state.sqlite3
MAKASNA_RESOURCE_DB=/var/lib/makasna/resource_state.sqlite3
MAKASNA_CLIENT_CREDENTIALS_FILE=/var/lib/makasna/client_credentials.json
MAKASNA_ALLOWED_NETWORK_CIDRS=
SECRET_KEY=
DASHBOARD_USER=admin
DASHBOARD_PASS=
MEDIAMTX_API=http://127.0.0.1:9997
MEDIAMTX_AUTH_SECRET=replace-with-random-64-character-hex-secret
MEDIAMTX_CONF=/etc/mediamtx/mediamtx.yml
# Public IP or DNS hostname clients use to reach this VPS.
PUBLIC_HOST=your-vps-public-ip-or-hostname
SESSION_COOKIE_SECURE=true
```

Leave `DASHBOARD_PASS` empty: the first dashboard visit opens a one-time setup wizard that asks for the operator username and password. The account is stored hashed in `/var/lib/makasna/auth_config.json` (mode `600`) and is used for every login afterwards; the wizard never appears again. Mutable state and logs are stored outside the source tree: `/var/lib/makasna` and `/var/log/makasna`. The installer migrates legacy JSON/SQLite state files once when the new destination does not already exist; it does not overwrite an existing data file.

Generate `SECRET_KEY` and `MEDIAMTX_AUTH_SECRET` independently with `openssl rand -hex 32`. `SECRET_KEY` is mandatory, must be at least 32 characters, and must remain identical across every Gunicorn worker and service restart; the application refuses to start if it is missing or too short. Do not use the placeholder from the example. The dashboard creates `security_state.sqlite3` and `resource_state.sqlite3` automatically with mode `600` under `/var/lib/makasna` to persist security throttling across workers. The service account may write only to the data and log directories; it must not own or write the source tree or virtual environment. `install.sh` enforces root ownership of `/srv/makasna-dashboard` and service ownership of `/var/lib/makasna` and `/var/log/makasna`. Login is limited to five failed attempts per 15-minute window per IP/account key; operator sessions expire after 30 minutes idle and 12 hours absolute, or 7 days when Remember Me is selected. Password changes revoke all sessions for that account. All browser state-changing requests require CSRF tokens. `SESSION_COOKIE_SECURE=true` requires HTTPS; keep it enabled in production. Copy the exact `MEDIAMTX_AUTH_SECRET` value into the `key=` query parameter of MediaMTX `authHTTPAddress`. The callback checks both this secret and loopback origin; without the secret, MediaMTX authorization fails closed. Protect `/etc/mediamtx/mediamtx.yml` because it contains the callback secret; make it readable only by root and the MediaMTX service account. Never commit the real `.env` or reuse example values in production. Set `SESSION_COOKIE_SECURE=true` only when the dashboard is served through HTTPS; use `false` only for isolated local development over HTTP. The sample uses `true` for production-safe cookie handling.

### Outbound URL and private network policy

Makasna blocks URL schemes outside the supported media protocols and rejects loopback, link-local, private, multicast, and reserved destinations by default. This applies to source probes and route source/destination configuration. If an encoder or media endpoint is intentionally on a private LAN, set `MAKASNA_ALLOWED_NETWORK_CIDRS` to the exact CIDR(s) required, for example `10.24.8.0/24`; avoid broad ranges. DNS names are resolved and every returned address is checked before FFmpeg is started. This DNS check is not a substitute for host/network egress filtering because a remote DNS answer can change after validation and an HLS playlist may reference additional hosts. Keep outbound firewall policy restrictive; block access to internal control-plane addresses except the exact local MediaMTX ports the application requires.

The probe endpoint does not accept local-file (`file:`), concat, or other non-media FFmpeg protocols. HLS/HTTP inputs use a restricted FFmpeg protocol whitelist that excludes `file`. FFmpeg codec/preset/audio-map values are allowlisted; arbitrary `pan=` filter expressions are not accepted.

## 6. Configure MediaMTX

Install MediaMTX and keep its API bound to localhost. A baseline configuration is provided in `config/mediamtx.yml.example`:

- SRT address `:8890` (ingest and listener pull).
- API address `127.0.0.1:9997` (required by the dashboard monitor; do not expose publicly).
- HLS (`127.0.0.1:8888`) and WebRTC signaling (`127.0.0.1:8889`) enabled behind the Makasna proxy. WebRTC media uses UDP `8189`. Public clients use revocable Private Monitor Links; do not expose MediaMTX HLS/WHEP signaling ports directly.
- `authMethod: http` delegates media authentication to `http://127.0.0.1:8080/api/mediamtx/auth?key=MEDIAMTX_AUTH_SECRET`. Replace the placeholder with the exact `MEDIAMTX_AUTH_SECRET` from `/etc/makasna-dashboard.env`. Keep the callback on loopback and ensure its port matches `PORT`. The config excludes only the MediaMTX Control API action; media publish/read actions remain authenticated.

For public client monitoring, keep HLS and WHEP signaling bound to loopback and expose only the WebRTC ICE media UDP port. The example configuration sets `hlsAddress: 127.0.0.1:8888`, `webrtcAddress: 127.0.0.1:8889`, and `webrtcLocalUDPAddress: :8189`. Do not publish ports 8888 or 8889 in the firewall. Clients access HLS and WHEP through per-route Private Monitor Links on the dashboard port.

After editing the configuration:

```bash
sudo systemctl restart mediamtx
curl -fsS http://127.0.0.1:9997/v3/paths/list
```

The API call must return JSON before continuing.

## 7. Install the systemd Service

```bash
sudo install -m 644 systemd/makasna-dashboard.service /etc/systemd/system/makasna-dashboard.service
sudo systemctl daemon-reload
sudo systemctl enable --now makasna-dashboard
sudo systemctl status makasna-dashboard --no-pager
```

Validate from the server:

```bash
curl -fsI http://127.0.0.1:8080/login | head -1
curl -fsS http://127.0.0.1:9997/v3/paths/list | head -c 200; echo
sudo ss -ltnp | grep ':8080'
sudo ss -lunp | grep ':8890'
sudo ss -lunp | grep ':8189'
sudo journalctl -u makasna-dashboard -n 100 --no-pager
```

## 8. Firewall

Allow only the ports actually used:

```bash
sudo ufw allow 22/tcp    # administration
sudo ufw allow 8080/tcp  # dashboard
sudo ufw allow 8890/udp  # SRT ingest/egress
sudo ufw allow 8189/udp  # WebRTC ICE media; WHEP signaling stays on localhost behind dashboard
# Do NOT expose 8888/tcp or 8889/tcp: HLS and WHEP are proxied through authenticated/tokenized dashboard routes.
sudo ufw allow 1935/tcp  # only if RTMP ingest is used
sudo ufw enable
sudo ufw status verbose
```

## 9. Private Monitor Links

From the dashboard Routes page, choose **Share Monitor** for a route, select a custom expiry date/time, and generate the link. Each link grants access to that route only and supports both HLS and WebRTC. The token is shown only once; copy it immediately. Admins can revoke links at any time. Treat the URL as a password: anyone who has it can view the stream until it expires or is revoked. Configure HTTPS before sharing links outside a trusted network; plain HTTP does not encrypt bearer tokens in transit.

## 10. Client Credentials and First Route

1. Log in to the dashboard and create the route first.
2. Open **Streaming Access** in the sidebar, create a client identity, select the route, and grant only `Publish` or `Read` as required.
3. Copy the generated username/password immediately; the password is displayed only once. Deliver credentials securely and do not reuse them for another client.
4. For SRT publishing, use `srt://PUBLIC_HOST:8890?streamid=publish:ROUTE_PATH:USERNAME:PASSWORD`. For SRT reading, use `streamid=read:ROUTE_PATH:USERNAME:PASSWORD`.
5. For RTMP, use `rtmp://PUBLIC_HOST:1935/ROUTE_PATH?user=USERNAME&pass=PASSWORD`. For RTSP, use `rtsp://USERNAME:PASSWORD@PUBLIC_HOST:8554/ROUTE_PATH`.
6. HLS/WebRTC clients must send HTTP Basic authentication (`Authorization: Basic base64(USERNAME:PASSWORD)`) when connecting directly to MediaMTX; the dashboard Private Monitor Link remains a separate, tokenized viewer mechanism.
7. Verify that a client with the wrong action or route is rejected. Revoke the client from Streaming Access when access is no longer needed.

The callback uses MediaMTX's external HTTP authentication. Its request must reach the dashboard over loopback. The local Makasna pipeline is permitted to access known route aliases from loopback; remote client identity and route grants are checked against the credential store. Revocation blocks new authentication and attempts to disconnect tracked active sessions through the MediaMTX Control API.

## 11. Legacy SLS Migration

Do not install or expose the legacy SLS Hub (`12105/UDP`) or FFmpeg dedicated listener ports (`12106–12150/UDP`) for public clients. They do not enforce Makasna per-client route/action authorization. Use authenticated MediaMTX SRT on `8890/UDP`; each encoder/receiver must have a unique client identity and an explicit Publish/Read grant. Existing installations should follow [SLS Hub Setup](docs/wiki/SLS-Hub-Setup.md) to disable the public legacy service.

## 12. Backup and Update

Back up runtime state before changes:

```bash
sudo tar --ignore-failed-read -C /srv -czf /root/makasna-dashboard-backup-$(date +%F).tgz \
  makasna-dashboard/routes.json \
  makasna-dashboard/events.json \
  makasna-dashboard/share_links.json \
  makasna-dashboard/client_credentials.json
sudo cp -a /etc/makasna-dashboard.env /root/makasna-dashboard.env.backup
```

Apply updates:

```bash
cd /srv/makasna-dashboard
sudo systemctl stop makasna-dashboard
sudo git pull --ff-only origin main
sudo -u makasna .venv/bin/pip install -r requirements.txt
sudo systemctl start makasna-dashboard
sudo journalctl -u makasna-dashboard -n 100 --no-pager
```

## 13. Uninstall and Rollback

```bash
sudo systemctl disable --now makasna-dashboard
sudo rm -f /etc/systemd/system/makasna-dashboard.service /etc/makasna-dashboard.env
sudo rm -rf /srv/makasna-dashboard
```

To roll back an update instead, check out the last known-good commit, reinstall requirements, and restart the service. Keep the backup archive from step 11 until the rollback is verified.

## Quick Troubleshooting

| Symptom | Check |
|:---|:---|
| Dashboard unreachable | `sudo systemctl status makasna-dashboard`, `sudo ss -ltnp | grep ':8080'` |
| Ingest monitor empty | MediaMTX API on `127.0.0.1:9997`, UDP `8890` allowed, encoder stream ID format |
| Media publish/read rejected | Dashboard auth callback is reachable at `127.0.0.1:8080`, `PORT` matches MediaMTX config, client route/action grants match the requested path |
| Route exits immediately | `sudo journalctl -u makasna-dashboard -f`, FFmpeg version, output URL |
| Legacy SLS receiver cannot connect | Migrate to MediaMTX SRT `:8890` and provision a client identity with Read permission; do not reopen `12105` |


## Resource Guardrail Configuration

The `.env.example` file lists the optional `MAKASNA_MAX_*` settings. Defaults are 64 routes, 8 destinations per route, 25,000 kbps video, 512 kbps audio, 100,000 kbps buffer, 32 active FFmpeg processes, 8 concurrent transcoding routes, and 2 video encoder threads per transcode output. Adjust only after measuring the host and expected broadcast load. The resource-attempt database is stored at `/var/lib/makasna/resource_state.sqlite3`; the installer creates the data directory with service ownership and mode `0750`.

The systemd unit includes task/file-descriptor limits and accounting. It deliberately does not set a fixed CPUQuota or MemoryMax because those values depend on the actual server capacity. Apply the updated unit with `systemctl daemon-reload` during a planned deployment, then inspect `systemctl show makasna-dashboard -p TasksCurrent -p TasksMax -p CPUUsageNSec -p MemoryCurrent`.
