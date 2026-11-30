import os
import tempfile
import unittest


class DashboardSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Redirect auth config to a temp dir so tests never touch production credentials
        cls._tmp_dir = tempfile.mkdtemp(prefix="makasna_test_")
        os.environ["MAKASNA_AUTH_CONFIG_OVERRIDE"] = os.path.join(cls._tmp_dir, "auth_config.json")
        os.environ.setdefault("SECRET_KEY", "test-only-secret")
        os.environ.setdefault("DASHBOARD_USER", "test-admin")
        os.environ.setdefault("DASHBOARD_PASS", "test-password")
        import app as app_module
        # Point mutable state files to the temp dir so tests never touch repo/production files
        app_module.AUTH_CONFIG_FILE = os.path.join(cls._tmp_dir, "auth_config.json")
        app_module.ROUTES_FILE = os.path.join(cls._tmp_dir, "routes.json")
        app_module.ROUTES_LOCK_FILE = app_module.ROUTES_FILE + ".lock"
        app_module.EVENTS_FILE = os.path.join(cls._tmp_dir, "events.json")
        cls.app = app_module.app
        cls.client = app_module.app.test_client()

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)
        os.environ.pop("MAKASNA_AUTH_CONFIG_OVERRIDE", None)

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
        response = self.client.get("/api/routes")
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


if __name__ == "__main__":
    unittest.main()
