# Port Reference & Network Security

## Port Allocation Matrix

| Port | Protocol | Service | Direction | Purpose |
|:---:|:---:|:---|:---:|:---|
| **8080** | TCP | Makasna Dashboard | Inbound | Web UI, REST API, HLS & WHEP proxy |
| **8890** | UDP | MediaMTX SRT | Inbound / Egress | Primary SRT ingest (`publish:`) and egress (`read:`) |
| **1935** | TCP | MediaMTX RTMP | Inbound | RTMP ingest |
| **8554** | TCP | MediaMTX RTSP | Local / Optional | RTSP stream relay |
| **8888** | TCP | MediaMTX HLS | Inbound (optional) | Direct fMP4 HLS engine |
| **8889** | TCP / UDP | MediaMTX WebRTC | Inbound (optional) | Direct WHEP signaling (TCP) and media (UDP) |
| **9997** | TCP | MediaMTX Control API | **Localhost only** | Internal telemetry (`127.0.0.1`, never expose publicly) |
| **12105** | UDP | SLS Multi-Client Hub | Inbound / Egress | TV Pool concurrent pull without Stream ID |
| **12106–12150** | UDP | Dedicated Route Listeners | Inbound / Egress | 1:1 dedicated SRT listener ports |

---

## Ubuntu UFW Rules

```bash
sudo ufw allow 22/tcp
sudo ufw allow 8080/tcp
sudo ufw allow 8890/udp
sudo ufw allow 12105:12150/udp
sudo ufw allow 8888/tcp
sudo ufw allow 8889/tcp
sudo ufw allow 8889/udp
sudo ufw allow 1935/tcp    # only if RTMP ingest is used
sudo ufw enable
sudo ufw status verbose
```

---

## SRT Latency Sizing

Rule of thumb: set SRT latency to at least `4 × RTT` (minimum `200 ms`):

| Network Profile | Typical RTT | Packet Loss | Recommended Latency |
|:---|:---|:---|:---|
| LAN / Fiber Intranet | < 5 ms | 0% | `120 – 200 ms` |
| Domestic Broadband / WAN | 20 – 50 ms | 0.5% – 2% | `500 – 1000 ms` |
| 4G / 5G Cellular Bonding | 50 – 120 ms | 2% – 8% | `1500 – 2500 ms` |
| Transcontinental / Satellite | 150 – 300 ms | 5% – 15% | `3000 – 5000 ms` |
