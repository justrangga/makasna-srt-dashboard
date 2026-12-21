import os
import tempfile
import unittest
import secrets

from flask.testing import FlaskClient


class AutoCSRFTestClient(FlaskClient):
    """Simulate browser forms/fetch by attaching the session CSRF token."""
    def open(self, *args, **kwargs):
        skip_csrf = kwargs.pop("_skip_test_csrf", False)
        method = str(kwargs.get("method", "GET")).upper()
        if method not in ("GET", "HEAD", "OPTIONS", "TRACE") and not skip_csrf:
            with self.session_transaction() as sess:
                token = sess.get("csrf_token")
                if not token:
                    token = secrets.token_urlsafe(32)
                    sess["csrf_token"] = token
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("X-CSRF-Token", token)
            kwargs["headers"] = headers
        return super().open(*args, **kwargs)


class DashboardSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Redirect auth config to a temp dir so tests never touch production credentials
        cls._tmp_dir = tempfile.mkdtemp(prefix="makasna_test_")
        os.environ["MAKASNA_AUTH_CONFIG_OVERRIDE"] = os.path.join(cls._tmp_dir, "auth_config.json")
        os.environ["MAKASNA_DATA_DIR"] = cls._tmp_dir
        os.environ["MAKASNA_LOG_DIR"] = os.path.join(cls._tmp_dir, "logs")
        os.environ["MAKASNA_SECURITY_DB"] = os.path.join(cls._tmp_dir, "security_state.sqlite3")
        os.environ["SECRET_KEY"] = "test-only-secret-key-0123456789abcdef0123456789abcdef"
        os.environ.setdefault("DASHBOARD_USER", "test-admin")
        os.environ.setdefault("DASHBOARD_PASS", "test-password")
        os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
        os.environ.setdefault("MEDIAMTX_AUTH_SECRET", "test-auth-secret")
        import app as app_module
        # Point mutable state files to the temp dir so tests never touch repo/production files
        app_module.AUTH_CONFIG_FILE = os.path.join(cls._tmp_dir, "auth_config.json")
        app_module.ROUTES_FILE = os.path.join(cls._tmp_dir, "routes.json")
        app_module.ROUTES_LOCK_FILE = app_module.ROUTES_FILE + ".lock"
        app_module.EVENTS_FILE = os.path.join(cls._tmp_dir, "events.json")
        app_module.SHARE_LINKS_FILE = os.path.join(cls._tmp_dir, "share_links.json")
        app_module.SHARE_LINKS_LOCK_FILE = app_module.SHARE_LINKS_FILE + ".lock"
        app_module.CLIENT_CREDENTIALS_FILE = os.path.join(cls._tmp_dir, "client_credentials.json")
        app_module.CLIENT_CREDENTIALS_LOCK_FILE = app_module.CLIENT_CREDENTIALS_FILE + ".lock"
        app_module.SECURITY_DB_FILE = os.path.join(cls._tmp_dir, "security_state.sqlite3")
        app_module.app.test_client_class = AutoCSRFTestClient
        cls.app = app_module.app
        cls.client = app_module.app.test_client()

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)
        os.environ.pop("MAKASNA_AUTH_CONFIG_OVERRIDE", None)
        os.environ.pop("MAKASNA_DATA_DIR", None)
        os.environ.pop("MAKASNA_LOG_DIR", None)
        os.environ.pop("MAKASNA_SECURITY_DB", None)

    def test_csrf_is_required_for_browser_mutations(self):
        import app as app_module
        raw = app_module.app.test_client()
        raw.get("/login")
        response = raw.post("/login", data={"username": "admin", "password": "wrong"}, _skip_test_csrf=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"CSRF validation failed", response.data)

    def test_login_rate_limit_blocks_after_five_failures(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        self.client.post("/setup", data={"username": "ratelimit", "password": "correctpass123", "confirm_password": "correctpass123"})
        for attempt in range(5):
            response = self.client.post("/login", data={"username": "ratelimit", "password": "wrong-password"})
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response.headers.get("Retry-After"))
        blocked = self.client.post("/login", data={"username": "ratelimit", "password": "correctpass123"})
        self.assertEqual(blocked.status_code, 429)

    def test_password_change_revokes_existing_session(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        self.client.post("/setup", data={"username": "rotateadmin", "password": "oldpassword123", "confirm_password": "oldpassword123"})
        self.client.post("/login", data={"username": "rotateadmin", "password": "oldpassword123"})
        changed = self.client.post("/api/auth/credentials", json={
            "username": "rotateadmin", "current_password": "oldpassword123", "new_password": "newpassword123"
        })
        self.assertEqual(changed.status_code, 200)
        self.assertTrue(changed.json.get("reauth_required"))
        self.assertEqual(self.client.get("/api/routes").status_code, 401)
        relogin = self.client.post("/login", data={"username": "rotateadmin", "password": "newpassword123"})
        self.assertEqual(relogin.status_code, 302)

    def test_idle_session_timeout_requires_sign_in_again(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        self.client.post("/setup", data={"username": "idleadmin", "password": "idlepassword123", "confirm_password": "idlepassword123"})
        self.client.post("/login", data={"username": "idleadmin", "password": "idlepassword123"})
        with self.client.session_transaction() as sess:
            sess["auth_last_seen"] = 1
        response = self.client.get("/api/routes")
        self.assertEqual(response.status_code, 401)

    def test_internal_probe_allowlist_is_bound_to_exact_media_port(self):
        import app as app_module
        cfg = {"type": "srt_caller", "address": "127.0.0.1", "port": 8890}
        self.assertTrue(app_module._is_trusted_internal_probe(cfg, "srt://127.0.0.1:8890?streamid=read:demo"))
        self.assertFalse(app_module._is_trusted_internal_probe(cfg, "http://127.0.0.1:9997/v3/paths/list"))
        self.assertFalse(app_module._is_trusted_internal_probe(cfg, "srt://10.0.0.2:8890?streamid=read:demo"))

    def test_sop_download_requires_authentication(self):
        import app as app_module
        anon = app_module.app.test_client()
        response = anon.get("/download/sop")
        self.assertIn(response.status_code, (302, 401, 403))


    def test_route_resource_limits_reject_excessive_destination_and_bitrate(self):
        import app as app_module
        too_many = {"destinations": [{} for _ in range(app_module.MAX_DESTINATIONS_PER_ROUTE + 1)]}
        with self.assertRaises(ValueError):
            app_module.validate_route_resource_limits(too_many)
        excessive = {"destinations": [{"video_bitrate": app_module.MAX_VIDEO_BITRATE_KBPS + 1}]}
        with self.assertRaises(ValueError):
            app_module.validate_route_resource_limits(excessive)

    def test_route_count_limit_is_enforced(self):
        import app as app_module
        with self.assertRaises(ValueError):
            app_module.validate_route_resource_limits(
                {"destinations": []}, existing_routes=[{} for _ in range(app_module.MAX_ROUTES)], creating=True
            )

    def test_route_resource_limits_accept_default_destination(self):
        import app as app_module
        self.assertTrue(app_module.validate_route_resource_limits({"destinations": [{}]}))

    def test_media_auth_attempt_throttle_is_persistent(self):
        from security import initialize_resource_db, media_auth_allowed, record_media_auth_failure
        db_path = os.path.join(self._tmp_dir, "resource_state.sqlite3")
        initialize_resource_db(db_path)
        identity = "test-client|127.0.0.1|publish|srt"
        for _ in range(30):
            record_media_auth_failure(db_path, identity, now=1000)
        allowed, retry_after = media_auth_allowed(db_path, identity, now=1001)
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)

    def test_network_security_rejects_local_and_non_network_protocols(self):
        from network_security import NetworkTargetError, validate_url
        with self.assertRaises(NetworkTargetError):
            validate_url("file:///etc/passwd")
        with self.assertRaises(NetworkTargetError):
            validate_url("http://127.0.0.1:8080/internal")
        with self.assertRaises(NetworkTargetError):
            validate_url("http://169.254.169.254/latest/meta-data/")

    def test_network_security_rejects_dns_answers_that_resolve_to_loopback(self):
        from unittest.mock import patch
        from network_security import NetworkTargetError, validate_url
        fake_record = (2, 1, 6, "", ("127.0.0.1", 0))
        with patch("network_security.socket.getaddrinfo", return_value=[fake_record]):
            with self.assertRaises(NetworkTargetError):
                validate_url("https://media.example.invalid/live.m3u8")

    def test_network_security_allows_explicit_private_cidr(self):
        from network_security import validate_host, allowed_networks
        networks = allowed_networks("10.20.0.0/16")
        self.assertEqual(validate_host("10.20.1.10", networks=networks, resolve_dns=False), ["10.20.1.10"])

    def test_redact_url_removes_stream_credentials(self):
        from network_security import redact_url
        value = redact_url("srt://example.com:8890?streamid=publish:path:user:secret&latency=200000")
        self.assertNotIn("secret", value)
        self.assertIn("[redacted]", value)
        self.assertIn("latency=200000", value)

    def test_atomic_json_and_safe_tail_refuse_symlinks(self):
        from security import atomic_write_json, safe_tail_file
        import json
        target = os.path.join(self._tmp_dir, "atomic.json")
        atomic_write_json(target, {"safe": True})
        with open(target, encoding="utf-8") as handle:
            self.assertTrue(json.load(handle)["safe"])
        outside = os.path.join(self._tmp_dir, "outside.log")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("secret\n")
        link = os.path.join(self._tmp_dir, "linked.log")
        os.symlink(outside, link)
        with self.assertRaises(OSError):
            safe_tail_file(link)

    def test_route_network_policy_checks_every_effective_rtmp_url(self):
        import app as app_module
        route = {
            "primary_source": {"type": "srt_listener"},
            "destinations": [{
                "type": "rtmp", "url": "rtmp://8.8.8.8/live",
                "rtmp_url": "rtmp://10.0.0.10/private", "stream_key": "safe-key"
            }]
        }
        with self.assertRaises(app_module.NetworkTargetError):
            app_module.validate_route_network_config(route)

    def test_ffmpeg_log_redaction_removes_stream_keys_and_signed_query(self):
        import app as app_module
        line = "Opening srt://8.8.8.8:8890?streamid=publish:path:user:secret&X-Amz-Signature=xyz\n"
        safe = app_module._redact_ffmpeg_log_line(line)
        self.assertNotIn("secret", safe)
        self.assertNotIn("xyz", safe)

    def test_route_validation_rejects_unapproved_filter_values(self):
        import app as app_module
        invalid = {"destinations": [{"audio_channel_map": "pan=anoise=all"}]}
        with self.assertRaises(ValueError):
            app_module.validate_route_resource_limits(invalid)
        invalid_codec = {"destinations": [{"video_mode": "transcode", "video_codec": "concat"}]}
        with self.assertRaises(ValueError):
            app_module.validate_route_resource_limits(invalid_codec)

    def test_sqlite_health_reports_integrity_and_missing_database(self):
        from security import initialize_security_db, inspect_sqlite_database
        db_path = os.path.join(self._tmp_dir, "health.sqlite3")
        missing = inspect_sqlite_database(db_path)
        self.assertFalse(missing["ok"])
        initialize_security_db(db_path)
        report = inspect_sqlite_database(db_path)
        self.assertTrue(report["ok"])
        self.assertEqual(report["integrity"], "ok")
        self.assertGreater(report["size_bytes"], 0)

    def test_sqlite_online_backup_is_consistent_and_private(self):
        import sqlite3
        import stat
        from security import initialize_security_db, backup_sqlite_database, inspect_sqlite_database
        source = os.path.join(self._tmp_dir, "source.sqlite3")
        target = os.path.join(self._tmp_dir, "backups", "source-backup.sqlite3")
        initialize_security_db(source)
        conn = sqlite3.connect(source)
        try:
            conn.execute("INSERT INTO login_attempts(identity_key, window_started, failures, blocked_until, updated_at) VALUES(?, ?, ?, ?, ?)", ("fixture", 100, 2, 0, 100))
            conn.commit()
        finally:
            conn.close()
        result = backup_sqlite_database(source, target)
        self.assertEqual(result["integrity"], "ok")
        self.assertTrue(inspect_sqlite_database(target)["ok"])
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        copy = sqlite3.connect(target)
        try:
            row = copy.execute("SELECT failures FROM login_attempts WHERE identity_key = ?", ("fixture",)).fetchone()
            self.assertEqual(row[0], 2)
        finally:
            copy.close()

    def test_sqlite_checkpoint_is_safe_for_existing_and_missing_files(self):
        from security import initialize_resource_db, checkpoint_sqlite_database
        db_path = os.path.join(self._tmp_dir, "checkpoint.sqlite3")
        self.assertFalse(checkpoint_sqlite_database(db_path))
        initialize_resource_db(db_path)
        self.assertTrue(checkpoint_sqlite_database(db_path))

    def test_access_control_requires_exact_route_action_and_protocol(self):
        from werkzeug.security import generate_password_hash
        from access_control import authorize_client
        client = {"username": "test-device", "password_hash": generate_password_hash("secret-pass"),
                  "protocols": ["srt", "rtmp"], "grants": {"route-a": ["publish"]}}
        self.assertTrue(authorize_client([client], username="test-device", password="secret-pass",
                                         route_id="route-a", action="publish", protocol="rtmp")[0])
        self.assertFalse(authorize_client([client], username="test-device", password="secret-pass",
                                          route_id="route-a", action="read", protocol="rtmp")[0])
        self.assertFalse(authorize_client([client], username="test-device", password="secret-pass",
                                          route_id="route-a", action="publish", protocol="rtmps")[0])

    def test_access_control_rejects_oversized_or_incomplete_identity(self):
        from access_control import authorize_client
        self.assertFalse(authorize_client([], username="x" * 129, password="secret",
                                          route_id="route-a", action="publish", protocol="srt")[0])
        self.assertFalse(authorize_client([], username="device", password="secret",
                                          route_id="", action="publish", protocol="srt")[0])

    def test_login_page_is_available(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)

    def test_multi_user_lifecycle(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        # setup creates user1
        self.client.post("/setup", data={"username": "admin", "password": "adminpass123", "confirm_password": "adminpass123"})
        self.client.post("/login", data={"username": "admin", "password": "adminpass123"})
        # add user2 (requires admin password)
        r = self.client.post("/api/auth/users", json={"username": "operator2", "new_password": "operpass123", "admin_password": "adminpass123"})
        self.assertEqual(r.status_code, 200)
        # duplicate username rejected
        r = self.client.post("/api/auth/users", json={"username": "OPERATOR2", "new_password": "operpass123", "admin_password": "adminpass123"})
        self.assertEqual(r.status_code, 400)
        # list shows both
        r = self.client.get("/api/auth/users")
        names = [u["username"] for u in r.json["users"]]
        self.assertIn("admin", names)
        self.assertIn("operator2", names)
        # user2 can log in
        c2 = app_module.app.test_client()
        r = c2.post("/login", data={"username": "operator2", "password": "operpass123"})
        self.assertEqual(r.status_code, 302)
        # cannot delete self
        r = self.client.delete("/api/auth/users/admin")
        self.assertEqual(r.status_code, 400)
        # delete user2 works
        r = self.client.delete("/api/auth/users/operator2")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(c2.get("/api/auth/users").status_code, 401)
        # user2 login now fails
        r = c2.post("/login", data={"username": "operator2", "password": "operpass123"})
        self.assertIn(b"Invalid username or password", r.data)
        # legacy single-account shape migrates
        import json
        legacy = {"username": "legacy", "password_hash": app_module.generate_password_hash("legacy123"), "setup_complete": True, "updated_at": "x"}
        with open(app_module.AUTH_CONFIG_FILE, "w") as f:
            json.dump(legacy, f)
        cfg = app_module.load_auth_config()
        self.assertEqual(len(cfg["users"]), 1)
        self.assertEqual(cfg["users"][0]["username"], "legacy")
        c3 = app_module.app.test_client()
        r = c3.post("/login", data={"username": "legacy", "password": "legacy123"})
        self.assertEqual(r.status_code, 302)

    def test_unauthenticated_api_is_rejected(self):
        import app as app_module
        fresh_client = app_module.app.test_client()
        response = fresh_client.get("/api/routes")
        self.assertIn(response.status_code, (401, 403))
        if response.status_code == 403:
            self.assertTrue(response.json.get("setup_required"))

    def test_setup_wizard_shown_before_first_run(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/setup"))
        page = self.client.get("/setup")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Secure Your Gateway", page.data)

    def test_setup_wizard_creates_credentials_and_login_works(self):
        import app as app_module
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        response = self.client.post("/setup", data={
            "username": "operator",
            "password": "supersecret123",
            "confirm_password": "supersecret123",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        cfg = app_module.load_auth_config()
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["users"][0]["username"], "operator")
        # login with new credentials
        login = self.client.post("/login", data={
            "username": "operator",
            "password": "supersecret123",
        })
        self.assertEqual(login.status_code, 302)
        # wizard no longer reachable
        self.assertEqual(self.client.get("/setup").status_code, 302)
        # dashboard template compiles and renders after login
        dash = self.client.get("/")
        self.assertEqual(dash.status_code, 200)

    def test_private_monitor_link_lifecycle_and_access_boundaries(self):
        import json
        import app as app_module
        from datetime import datetime, timezone, timedelta

        # Isolate auth/session and route state for this test.
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        self.client.post("/setup", data={
            "username": "shareadmin", "password": "shareadmin123", "confirm_password": "shareadmin123"
        })
        self.client.post("/login", data={"username": "shareadmin", "password": "shareadmin123"})
        app_module.save_routes([{"id": "route_sharetest", "name": "Share Test", "primary_source": {"type": "local_stream"}, "destinations": []}])

        # Direct MediaMTX proxies must not be public without an authenticated dashboard session.
        anon = app_module.app.test_client()
        self.assertEqual(anon.get("/hls/route_sharetest/index.m3u8").status_code, 401)
        self.assertEqual(anon.post("/whep/route_sharetest/whep").status_code, 401)

        expiry = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        created = self.client.post("/api/routes/route_sharetest/share-links", json={
            "expires_at": expiry, "protocols": ["hls", "webrtc"]
        })
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        self.assertIn("monitor_path", created.json)
        self.assertNotIn("token_hash", created.json["link"])
        self.assertNotIn("token", created.json["link"])
        with open(app_module.SHARE_LINKS_FILE, "r", encoding="utf-8") as store_file:
            saved_store = json.load(store_file)
        self.assertNotIn(created.json["monitor_path"].split("/", 2)[2], json.dumps(saved_store))
        token = created.json["monitor_path"].split("/", 2)[2]

        # Public monitor page is available without a dashboard login.
        public = anon.get(created.json["monitor_path"])
        self.assertEqual(public.status_code, 200)
        self.assertIn(b"shareToken", public.data)
        self.assertEqual(anon.get(created.json["monitor_path"] + "/validate").status_code, 200)
        self.assertEqual(anon.get("/share/invalid-token").status_code, 404)
        self.assertEqual(anon.get(f"/share/{token}/hls/route_other/index.m3u8").status_code, 404)

        # HLS playlists and WHEP session URLs must remain behind the tokenized proxy.
        from unittest.mock import Mock, patch
        playlist = Mock(status_code=200, headers={"Content-Type": "application/vnd.apple.mpegurl"},
                        content=b"#EXTM3U\nsegment_01.m4s\n")
        with patch("app.requests.get", return_value=playlist):
            hls = anon.get(f"/share/{token}/hls/route_sharetest/index.m3u8")
        self.assertEqual(hls.status_code, 200)
        self.assertIn(f"/share/{token}/hls/route_sharetest/segment_01.m4s".encode(), hls.data)

        whep_upstream = Mock(status_code=201,
                             headers={"Location": "/route_sharetest/whep/session-123", "Content-Type": "application/sdp"},
                             content=b"v=0\r\n")
        with patch("app.requests.request", return_value=whep_upstream):
            whep = anon.post(f"/share/{token}/whep/route_sharetest/whep", data="v=0", content_type="application/sdp")
        self.assertEqual(whep.status_code, 201)
        self.assertEqual(whep.headers.get("Location"), f"/share/{token}/whep/route_sharetest/whep/session-123")

        past_expiry = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        bad_expiry = self.client.post("/api/routes/route_sharetest/share-links", json={
            "expires_at": past_expiry, "protocols": ["hls", "webrtc"]
        })
        self.assertEqual(bad_expiry.status_code, 400)

        # Revocation immediately blocks future page and media requests.
        with patch("app.requests.delete"):
            revoked = self.client.delete("/api/share-links/" + created.json["link"]["id"])
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(anon.get(created.json["monitor_path"]).status_code, 404)
        self.assertEqual(anon.get(created.json["monitor_path"] + "/validate").status_code, 404)
        self.assertEqual(anon.get(f"/share/{token}/hls/route_sharetest/index.m3u8").status_code, 404)

    def test_streaming_client_identity_route_action_and_revocation(self):
        import json
        import app as app_module
        from unittest.mock import patch

        # Ensure an authenticated admin session and a route with a known ingest path.
        if os.path.exists(app_module.AUTH_CONFIG_FILE):
            os.remove(app_module.AUTH_CONFIG_FILE)
        self.client.post("/setup", data={"username": "clientadmin", "password": "clientadmin123", "confirm_password": "clientadmin123"})
        self.client.post("/login", data={"username": "clientadmin", "password": "clientadmin123"})
        app_module.save_routes([{
            "id": "route_clienttest", "name": "Client Test",
            "primary_source": {"type": "local_stream", "stream_id": "studio_alpha"},
            "secondary_source": {"type": "local_stream", "stream_id": "studio_alpha_backup", "enabled": True},
            "destinations": []
        }])

        anon = app_module.app.test_client()
        self.assertEqual(anon.get("/api/clients").status_code, 401)
        created = self.client.post("/api/clients", json={
            "name": "Encoder Alpha",
            "grants": [{"route_id": "route_clienttest", "actions": ["publish"]}]
        })
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        creds = created.json["credentials"]
        client_id = created.json["client"]["id"]
        self.assertNotIn("password", created.json["client"])

        # The callback secret is mandatory; direct/public callers cannot forge a MediaMTX callback.
        missing_key = anon.post("/api/mediamtx/auth", json={"action": "publish", "protocol": "srt", "path": "studio_alpha"})
        self.assertEqual(missing_key.status_code, 403)
        internal_pipeline = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "action": "publish", "protocol": "srt", "path": "studio_alpha", "ip": "127.0.0.1"
        })
        self.assertEqual(internal_pipeline.status_code, 200)
        internal_slate = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "action": "publish", "protocol": "srt", "path": "STANDBY_SLATE", "ip": "127.0.0.1"
        })
        self.assertEqual(internal_slate.status_code, 200)

        # The external callback only accepts loopback calls from MediaMTX and checks path + action.
        publish = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": creds["password"],
            "action": "publish", "protocol": "srt", "path": "studio_alpha", "ip": "198.51.100.10", "id": "srt-session-1"
        })
        self.assertEqual(publish.status_code, 200)
        read_denied = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": creds["password"],
            "action": "read", "protocol": "srt", "path": "route_clienttest", "ip": "198.51.100.10"
        })
        self.assertEqual(read_denied.status_code, 403)
        random_path_denied = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": creds["password"],
            "action": "publish", "protocol": "srt", "path": "random_guess", "ip": "198.51.100.10"
        })
        self.assertEqual(random_path_denied.status_code, 403)
        wrong_password = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": "wrong-password",
            "action": "publish", "protocol": "srt", "path": "studio_alpha", "ip": "198.51.100.10"
        })
        self.assertEqual(wrong_password.status_code, 403)
        outside_callback = app_module.app.test_client().post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": creds["password"],
            "action": "publish", "protocol": "srt", "path": "studio_alpha", "ip": "198.51.100.10"
        }, environ_base={"REMOTE_ADDR": "203.0.113.44"})
        self.assertEqual(outside_callback.status_code, 403)

        with open(app_module.CLIENT_CREDENTIALS_FILE, "r", encoding="utf-8") as fp:
            stored = json.load(fp)
        self.assertNotIn(creds["password"], json.dumps(stored))
        self.assertEqual(os.stat(app_module.CLIENT_CREDENTIALS_FILE).st_mode & 0o777, 0o600)

        with patch("app.requests.post") as kick:
            kick.return_value.status_code = 200
            revoked = self.client.delete(f"/api/clients/{client_id}")
        self.assertEqual(revoked.status_code, 200)
        self.assertTrue(kick.called)
        after_revoke = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": creds["username"], "password": creds["password"],
            "action": "publish", "protocol": "srt", "path": "studio_alpha", "ip": "198.51.100.10"
        })
        self.assertEqual(after_revoke.status_code, 403)

        # Legacy direct-listener routes are migrated to generated MediaMTX paths.
        listener_route = {
            "id": "route_direct_listener", "name": "Authenticated Listener",
            "primary_source": {"type": "srt_listener", "stream_id": "legacy_direct_input", "address": "0.0.0.0", "port": 12100},
            "secondary_source": {"enabled": False, "type": "srt_listener"},
            "destinations": [{"type": "srt_listener", "port": 12105, "url": "srt://0.0.0.0:12105?mode=listener"}]
        }
        app_module.save_routes([listener_route])
        listener_paths = app_module._route_action_paths(listener_route, "publish")
        egress_paths = app_module._route_action_paths(listener_route, "read")
        self.assertEqual(listener_paths, {"route_direct_listener_ingest_primary"})
        self.assertIn("route_direct_listener_egress_1", egress_paths)
        self.assertNotIn("12105", " ".join(listener_paths | egress_paths))

        migrated = self.client.post("/api/clients", json={
            "name": "Authenticated SRT Encoder",
            "grants": [{"route_id": "route_direct_listener", "actions": ["publish"]}]
        })
        self.assertEqual(migrated.status_code, 201, migrated.get_data(as_text=True))
        migrated_sid = migrated.json["connection_info"]["route_direct_listener"]["publish_stream_ids"][0]
        self.assertTrue(migrated_sid.startswith("publish:route_direct_listener_ingest_primary:"))
        migrated_auth = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": migrated.json["credentials"]["username"],
            "password": migrated.json["credentials"]["password"],
            "action": "publish", "protocol": "srt", "path": "route_direct_listener_ingest_primary",
            "ip": "198.51.100.22"
        })
        self.assertEqual(migrated_auth.status_code, 200)
        reader = self.client.post("/api/clients", json={
            "name": "Authenticated SRT Receiver",
            "grants": [{"route_id": "route_direct_listener", "actions": ["read"]}]
        })
        self.assertEqual(reader.status_code, 201, reader.get_data(as_text=True))
        read_sids = reader.json["connection_info"]["route_direct_listener"]["read_stream_ids"]
        self.assertIn("read:route_direct_listener_egress_1:" + reader.json["credentials"]["username"] + ":" + reader.json["credentials"]["password"], read_sids)
        read_auth = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": reader.json["credentials"]["username"],
            "password": reader.json["credentials"]["password"],
            "action": "read", "protocol": "srt", "path": "route_direct_listener_egress_1",
            "ip": "198.51.100.23"
        })
        self.assertEqual(read_auth.status_code, 200)
        read_wrong_path = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": reader.json["credentials"]["username"],
            "password": reader.json["credentials"]["password"],
            "action": "read", "protocol": "srt", "path": "route_another_route_egress_1",
            "ip": "198.51.100.23"
        })
        self.assertEqual(read_wrong_path.status_code, 403)
        random_migrated = anon.post("/api/mediamtx/auth?key=test-auth-secret", json={
            "user": migrated.json["credentials"]["username"],
            "password": migrated.json["credentials"]["password"],
            "action": "publish", "protocol": "srt", "path": "random_listener_path",
            "ip": "198.51.100.22"
        })
        self.assertEqual(random_migrated.status_code, 403)

        self.assertEqual(app_module._route_ingest_path("route_direct_listener", "secondary"), "route_direct_listener_ingest_secondary")
        self.assertIn("route_direct_listener_ingest_secondary", app_module._route_action_paths({
            "id": "route_direct_listener", "primary_source": {"type": "srt_caller"},
            "secondary_source": {"type": "srt_listener", "enabled": True}, "destinations": []
        }, "publish"))
        command = app_module.build_ffmpeg_cmd(listener_route, listener_route["primary_source"])
        command_text = " ".join(command)
        self.assertIn("rtsp://127.0.0.1:8554/route_direct_listener_ingest_primary", command_text)
        self.assertIn("streamid=publish:route_direct_listener_egress_1", command_text)
        self.assertNotIn("0.0.0.0:12105", command_text)
        self.assertNotIn("0.0.0.0:12100", command_text)

    def test_sls_telemetry_webhook_is_loopback_only(self):
        import app as app_module
        external = app_module.app.test_client().post(
            "/api/sls/stat", data='{"role":"player"}',
            environ_base={"REMOTE_ADDR": "198.51.100.99"}
        )
        self.assertEqual(external.status_code, 403)
        local = app_module.app.test_client().post(
            "/api/sls/stat", data='{"role":"player","remote_ip":"127.0.0.1"}'
        )
        self.assertEqual(local.status_code, 200)

    def test_multi_worker_ipc_coordination(self):
        import subprocess
        import sys
        import time
        import app as app_module

        self.assertTrue(app_module.IS_SUPERVISOR_LEADER)

        # Spawn a dummy long-lived child process tracked by the leader in active_routes
        dummy_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        route_snapshot = {
            "id": "route_ipc_test",
            "name": "IPC Test Route",
            "destinations": [{"type": "srt_listener", "port": 12105}],
        }
        with app_module.active_routes_lock:
            app_module.active_routes["route_ipc_test"] = {
                "proc": dummy_proc,
                "started_at": time.time(),
                "active_source": "primary",
                "route": route_snapshot,
                "status": "RUNNING",
                "stats": {"health": "Healthy"},
            }

        try:
            # Launch a second worker process that shares the same BASE_DIR & supervisor.lock
            worker_code = """
import json, time
import app as worker_app
assert worker_app.IS_SUPERVISOR_LEADER is False, "Expected non-leader worker"
snap = worker_app.get_active_routes_snapshot()
assert "route_ipc_test" in snap and snap["route_ipc_test"]["running"] is True
assert snap["route_ipc_test"]["route"]["id"] == "route_ipc_test"
with worker_app.app.test_client() as wc:
    resp = wc.post("/api/sls/stat", data=json.dumps({
        "role": "player", "remote_ip": "10.0.0.2", "remote_port": 51234, "port": "12105", "kbitrate": 3500
    }))
    assert resp.status_code == 200
sls_before, _ = worker_app.get_sls_stats_snapshot()
assert any(it.get("remote_ip") == "10.0.0.2" for it in sls_before)
worker_app.log_event("route_ipc_test", "IPC Test Route", "ipc_worker", "logged from secondary worker")
assert worker_app.stop_route_process("route_ipc_test") is True
snap_after = worker_app.get_active_routes_snapshot()
assert "route_ipc_test" not in snap_after
"""
            res = subprocess.run(
                [sys.executable, "-c", worker_code],
                cwd=app_module.BASE_DIR,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=f"stderr:\n{res.stderr}\nstdout:\n{res.stdout}")

            # Verify leader cleared SLS stats on last SLS route stop, logged event, and stopped process
            sls_items, _ = app_module.get_sls_stats_snapshot()
            self.assertEqual(sls_items, [])
            events = app_module._local_get_events(limit=20)
            self.assertTrue(any(ev.get("type") == "ipc_worker" for ev in events))
            self.assertNotIn("route_ipc_test", app_module.get_active_routes_snapshot())
            self.assertIsNotNone(dummy_proc.poll())

            # Verify load_routes returns deep copies so API mutations don't corrupt _routes_cache
            app_module.save_routes([{"id": "r_cache", "name": "Cache Test", "running": True, "enabled": True}])
            r1 = app_module.load_routes()
            r1[0]["running"] = False
            r2 = app_module.load_routes()
            self.assertTrue(r2[0]["running"])
        finally:
            if dummy_proc.poll() is None:
                dummy_proc.terminate()
                dummy_proc.wait(timeout=3)
            with app_module.active_routes_lock:
                app_module.active_routes.pop("route_ipc_test", None)
            app_module._local_update_sls_stats([], ts=0)


    def test_public_host_configuration_has_no_example_or_loopback_fallback(self):
        import app as app_module
        previous_public = os.environ.pop("PUBLIC_HOST", None)
        previous_legacy = os.environ.pop("SERVER_PUBLIC_IP", None)
        try:
            self.assertEqual(app_module.get_server_public_ip(), "")
            os.environ["PUBLIC_HOST"] = "203.0.113.10"
            self.assertEqual(app_module.get_server_public_ip(), "")
            os.environ["PUBLIC_HOST"] = "127.0.0.1"
            self.assertEqual(app_module.get_server_public_ip(), "")
            os.environ["PUBLIC_HOST"] = "198.51.100.20"
            self.assertEqual(app_module.get_server_public_ip(), "")
            os.environ["PUBLIC_HOST"] = "stream.example.com"
            self.assertEqual(app_module.get_server_public_ip(), "stream.example.com")
            os.environ.pop("PUBLIC_HOST", None)
            os.environ["SERVER_PUBLIC_IP"] = "139.190.106.52"
            self.assertEqual(app_module.get_server_public_ip(), "139.190.106.52")
        finally:
            os.environ.pop("PUBLIC_HOST", None)
            os.environ.pop("SERVER_PUBLIC_IP", None)
            if previous_public is not None:
                os.environ["PUBLIC_HOST"] = previous_public
            if previous_legacy is not None:
                os.environ["SERVER_PUBLIC_IP"] = previous_legacy

    def test_streaming_access_is_a_dedicated_dashboard_view(self):
        import app as app_module
        with app_module.app.test_request_context('/'):
            from flask import render_template
            rendered = render_template('dashboard.html', user='tester', server_public_ip='', public_host_configured=False)
        self.assertIn('id="view-access"', rendered)
        self.assertIn('id="side-access"', rendered)
        self.assertIn('PUBLIC_HOST_NOT_CONFIGURED', rendered)


if __name__ == "__main__":
    unittest.main()


class CentralAccessPolicyTest(unittest.TestCase):
    def test_central_authorizer_enforces_action_route_protocol_expiry_and_revoke(self):
        from access_control import authorize_client
        from werkzeug.security import generate_password_hash
        from datetime import datetime, timezone, timedelta

        client = {
            "username": "encoder-a",
            "password_hash": generate_password_hash("test-password"),
            "grants": {"route-a": ["publish"], "route-b": ["read"]},
            "protocols": ["srt", "rtmp"],
            "revoked_at": None,
            "expires_at": None,
        }
        clients = [client]
        self.assertTrue(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-a", action="publish", protocol="srt")[0])
        self.assertFalse(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-a", action="read", protocol="srt")[0])
        self.assertFalse(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-b", action="publish", protocol="srt")[0])
        self.assertFalse(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-a", action="publish", protocol="rtsp")[0])
        self.assertFalse(authorize_client(clients, username="encoder-a", password="wrong", route_id="route-a", action="publish", protocol="srt")[0])
        client["revoked_at"] = "2026-12-08T00:00:00+00:00"
        self.assertFalse(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-a", action="publish", protocol="srt")[0])
        client["revoked_at"] = None
        client["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.assertFalse(authorize_client(clients, username="encoder-a", password="test-password", route_id="route-a", action="publish", protocol="srt")[0])

    def test_protocol_and_action_allowlists_reject_unknown_values(self):
        from access_control import normalize_protocols
        from security import normalize_media_actions
        self.assertEqual(normalize_protocols(["SRT", "rtmp"]), ["rtmp", "srt"])
        with self.assertRaises(ValueError):
            normalize_protocols(["srt", "telnet"])
        self.assertEqual(normalize_media_actions(["read", "publish", "publish"]), ["publish", "read"])
        with self.assertRaises(ValueError):
            normalize_media_actions(["admin"])


class SrtGatewayCommandTest(unittest.TestCase):
    def test_universal_device_inventory_does_not_expose_gateway_secrets(self):
        import app as app_module
        sample = {"id": "endpoint-1", "name": "Decoder A", "direction": "read", "route_id": "demo",
                  "port": 11001, "enabled": True, "passphrase": "never-return-this-secret"}
        view = app_module._gateway_public_view(sample, {"endpoint-1": {"status": "running", "pid": 123, "updated_at": "2026-01-01T00:00:00Z"}})
        self.assertEqual(view["runtime_status"], "unknown")  # stale fixture must never appear online
        self.assertNotIn("passphrase", view)
        self.assertNotIn("never-return-this-secret", repr(view))

    def test_route_read_authorization_includes_shared_media_path_for_rtmp_rtsp(self):
        import app as app_module
        route = {"id": "studio-a", "destinations": [
            {"type": "rtmp", "path": "live/studio-a"},
            {"type": "rtsp", "path": "monitor/studio-a"},
        ]}
        paths = app_module._route_action_paths(route, "read")
        self.assertIn("route_studio-a", paths)
        self.assertIn("live/studio-a", paths)
        self.assertIn("monitor/studio-a", paths)

    def test_gateway_direction_ranges_are_disjoint_and_cover_configured_pool(self):
        from unittest.mock import patch
        import app as app_module
        with patch.object(app_module, "SRT_GATEWAY_PORT_MIN", 12000), patch.object(app_module, "SRT_GATEWAY_PORT_MAX", 12009):
            pools = app_module._srt_gateway_port_ranges()
        self.assertEqual(pools["publish"], {"min": 12000, "max": 12004})
        self.assertEqual(pools["read"], {"min": 12005, "max": 12009})
        self.assertLess(pools["publish"]["max"], pools["read"]["min"])

    def test_gateway_status_writer_is_atomic_and_secret_free(self):
        import srt_gateway, json, tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "gateway-status.json")
            with patch.object(srt_gateway, "STATUS_FILE", __import__('pathlib').Path(target)):
                srt_gateway.write_status({"endpoint-1": {"status": "running", "pid": 42}})
            with open(target, encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["endpoint-1"]["status"], "running")
            self.assertNotIn("passphrase", repr(payload))
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    def test_protocol_grants_are_exact_for_rtmp_and_rtsp_tls_variants(self):
        from access_control import authorize_client
        from werkzeug.security import generate_password_hash
        client = {"username": "encoder", "password_hash": generate_password_hash("secret"),
                  "grants": {"studio": ["publish"]}, "protocols": ["rtmp"]}
        self.assertTrue(authorize_client([client], username="encoder", password="secret", route_id="studio", action="publish", protocol="rtmp")[0])
        self.assertFalse(authorize_client([client], username="encoder", password="secret", route_id="studio", action="publish", protocol="rtmps")[0])

    def test_gateway_command_rejects_unsafe_paths(self):
        import srt_gateway
        with self.assertRaises(ValueError):
            srt_gateway.command_for({"port": 10001, "passphrase": "abcdefghij", "direction": "publish", "media_path": "../evil"})

    def test_gateway_command_is_argument_list_not_shell(self):
        import srt_gateway
        cmd = srt_gateway.command_for({"id": "ep1", "route_id": "route_abc", "port": 10001, "passphrase": "abcdefghij", "direction": "publish", "media_path": "route_abc_ingest_primary"})
        self.assertIsInstance(cmd, list)
        self.assertIn("srt://0.0.0.0:10001?mode=listener", cmd[cmd.index("-i") + 1])
        self.assertFalse(any("shell=True" in str(x) for x in cmd))
