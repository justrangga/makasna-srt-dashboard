# Makasna SRT Video Transport Gateway Wiki

Technical documentation for operating, configuring, and troubleshooting the **Makasna Live Video Transport Gateway**.

---

## Documentation Index

* **[Server Installation, Updates & Rollback](../../INSTALL.md)** *(canonical setup guide)*
  * Clean Ubuntu 22.04/24.04 deployment (`scripts/install.sh`), MediaMTX setup, systemd, UFW, backups, updates, and rollback.

1. **[Architecture & Signal Flow](Architecture-and-Signal-Flow.md)**
   * MediaMTX core, Gunicorn multi-worker Leader IPC, FFmpeg supervision, `STANDBY_SLATE` failover, and preview proxies.
2. **[Operations & Security](Operations.md)**
   * Overview console, SVG Route Topology & Guided Wizard, Event Log, multi-operator accounts, daily checks, backups, and hardening rules.
3. **[Ingest Contribution Guide](Ingest-Contribution-Guide.md)**
   * OBS Studio, vMix, hardware encoders, Direct Stream URLs, and Server RTMP ingest.
4. **[Playout & Distribution](Playout-and-Distribution.md)**
   * SLS TV Pool (`12105`), dedicated 1:1 listeners (`12106–12150`), MediaMTX `read:` pulls (`8890`), RTMP push, video transcoding, and audio channel mapping.
5. **[SLS Hub Setup (Port 12105)](SLS-Hub-Setup.md)**
   * Building patched `srt-live-server` (`scripts/patch-sls.sh`), `/etc/sls/sls.conf`, `sls-slate.service`, and live stats webhook verification.
6. **[Port Reference & Firewall](Port-Reference-and-Firewall.md)**
   * Complete TCP/UDP port matrix, UFW rules, and RTT-based SRT latency sizing.
7. **[Troubleshooting](Troubleshooting.md)**
   * Diagnosing dashboard, MediaMTX ingest, route startup, multi-worker IPC, and SLS hub issues.
