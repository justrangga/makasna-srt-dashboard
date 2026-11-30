# Operations & Security

## Dashboard Workspace

- **Overview:** Host CPU/RAM/network chart, gateway uptime, live SRT publishers/listeners table, and recent events.
- **Routes:** Switch between interactive **Topology** (SVG signal map + Route Inspector) and **List** view. Use the 5-step **Create Route** wizard to configure Primary input, Secondary failover, and Destinations, or clone/restart/switch sources directly.
- **Event Log:** Audit trail of logins, user changes, route starts/stops, and failover transitions.
- **Settings:** Configure the MediaMTX SRT ingest port (`/api/srt/port`), manage multiple operator accounts (`/api/auth/users`), and download the SOP PDF (`/download/sop`).

## Daily Health Checks

```bash
sudo systemctl status mediamtx makasna-dashboard sls sls-slate --no-pager
curl -fsS http://127.0.0.1:8080/diag | jq .
curl -fsS http://127.0.0.1:9997/v3/paths/list | jq .
sudo ss -lunp | grep -E ':(8890|12105|12106|12107)'
```

## Route Lifecycle

- Confirm the inbound stream is visible in **Live SRT Inbound Monitor** (or verify external URLs with **Probe** in the wizard) before starting a route.
- Use the dashboard **Start / Stop / Restart** controls so `routes.json` state and the supervisor leader remain synchronized.

## Backups & Updates

Back up runtime files before upgrading:

```bash
sudo tar -C /srv -czf /root/makasna-dashboard-backup-$(date +%F).tgz \
  makasna-dashboard/auth_config.json \
  makasna-dashboard/routes.json \
  makasna-dashboard/events.json
sudo cp -a /etc/makasna-dashboard.env /root/makasna-dashboard.env.backup
```

Update and validate:

```bash
cd /srv/makasna-dashboard
sudo systemctl stop makasna-dashboard
sudo git pull --ff-only origin main
sudo -u makasna .venv/bin/pip install -r requirements.txt
sudo -u makasna make check
sudo systemctl start makasna-dashboard
```

See [INSTALL.md](../../INSTALL.md) for full rollback and uninstall commands.

## Security Practices

- Complete the one-time `/setup` wizard immediately after deployment; credentials are stored hashed in `auth_config.json` (mode `0600`).
- Generate a unique `SECRET_KEY` per server in `/etc/makasna-dashboard.env` (mode `0600`, owned by `root`).
- Bind MediaMTX API (`9997`) to `127.0.0.1` only.
- Place the dashboard behind an HTTPS reverse proxy when accessed over untrusted networks, and use SRT AES passphrases on public contribution links.
- Never commit `.env`, `auth_config.json`, `routes.json`, stream keys, or SSH private keys.
