# Troubleshooting

## Dashboard Service Fails or Login Issues

```bash
sudo systemctl status makasna-dashboard --no-pager
sudo journalctl -u makasna-dashboard -n 100 --no-pager
curl -fsS http://127.0.0.1:8080/diag | jq .
```

Check that `/etc/makasna-dashboard.env` exists with `PORT` and `SECRET_KEY`, `/srv/makasna-dashboard/.venv/bin/gunicorn` is executable, and file ownership under `/srv/makasna-dashboard` belongs to `makasna:makasna`. On a fresh install, visit `/setup` to create `auth_config.json`.

## No Ingest Appears

```bash
curl -fsS http://127.0.0.1:9997/v3/srtconns/list | jq .
sudo journalctl -u mediamtx -n 100 --no-pager
sudo ss -lunp | grep ':8890'
```

Verify encoder `Caller` mode, gateway public IP, UDP `8890` firewall rule, Stream ID format (`publish:NAME`), and SRT latency.

## Route Starts Then Exits (or Falls Back to Standby Slate)

- Inspect the per-route FFmpeg log in `/srv/makasna-dashboard/logs/` or via `journalctl -u makasna-dashboard`.
- Verify `ffmpeg` and `ffprobe` are installed and test the input via the wizard's **Probe** button.
- Ensure `sls-slate.service` is active so `STANDBY_SLATE` is ready in `/diag` (`mediamtx_paths`) when local inputs go offline.
- If multiple FFmpeg processes fight over one SLS stream (`publisher is not NULL` in `/etc/sls/logs/error.log`), verify Gunicorn workers share `supervisor.lock` and `supervisor.sock` in `/srv/makasna-dashboard` with `makasna:makasna` ownership.

## SLS Clients Missing

Verify the feeding route to port `12105` is `RUNNING`, `sls.service` is active on UDP `12105`, and `/etc/sls/sls.conf` posts stats to `http://127.0.0.1:8080/api/sls/stat`. Check `/etc/sls/logs/error.log`.

## Port Already in Use

```bash
sudo ss -ltnup
sudo lsof -nP -iUDP:12105
```

Stop any conflicting process or assign a different dedicated port (`12106–12150`). Never bind two listeners to the same UDP port.
