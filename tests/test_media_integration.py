"""Local, isolated MediaMTX callback and gateway contract tests.

No sockets, MediaMTX daemon, VPS, firewall, or production state are touched.
"""
import json
import os
import stat
import tempfile
import unittest
from unittest.mock import patch


class AccessPolicyIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import werkzeug.security  # noqa: F401
            import access_control  # noqa: F401
        except ModuleNotFoundError as exc:
            raise unittest.SkipTest(f"authorization dependencies unavailable: {exc.name}")

    def test_route_action_and_protocol_grants_are_exact(self):
        from werkzeug.security import generate_password_hash
        from access_control import authorize_client
        client = {
            "username": "encoder-a",
            "password_hash": generate_password_hash("test-password"),
            "protocols": ["srt", "rtmp"],
            "grants": {"route-1": ["publish"]},
        }
        self.assertTrue(authorize_client([client], username="encoder-a", password="test-password",
                                         route_id="route-1", action="publish", protocol="rtmp")[0])
        for kwargs in (
            {"route_id": "route-2", "action": "publish", "protocol": "rtmp"},
            {"route_id": "route-1", "action": "read", "protocol": "rtmp"},
            {"route_id": "route-1", "action": "publish", "protocol": "rtmps"},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(authorize_client([client], username="encoder-a", password="test-password",
                                                   **kwargs)[0])

    def test_expired_and_revoked_credentials_fail_closed(self):
        from werkzeug.security import generate_password_hash
        from access_control import authorize_client
        base = {"username": "encoder-a", "password_hash": generate_password_hash("test-password"),
                "protocols": ["srt"], "grants": {"route-1": ["publish"]}}
        for extra in ({"revoked_at": "2026-01-01T00:00:00Z"},
                      {"expires_at": "invalid-date"}):
            client = dict(base, **extra)
            self.assertFalse(authorize_client([client], username="encoder-a", password="test-password",
                                               route_id="route-1", action="publish", protocol="srt")[0])


class GatewayIntegrationContractTests(unittest.TestCase):
    def test_publish_and_read_port_pools_are_separate(self):
        # Execute the actual pure helper from app.py without importing Flask.
        import ast
        from pathlib import Path
        source = Path(__file__).resolve().parents[1] / "app.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        helper = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == "_srt_gateway_port_ranges")
        namespace = {"SRT_GATEWAY_PORT_MIN": 14000, "SRT_GATEWAY_PORT_MAX": 14007}
        exec(compile(ast.Module(body=[helper], type_ignores=[]), str(source), "exec"), namespace)
        pools = namespace["_srt_gateway_port_ranges"]()
        self.assertEqual(pools["publish"], {"min": 14000, "max": 14003})
        self.assertEqual(pools["read"], {"min": 14004, "max": 14007})
        self.assertLess(pools["publish"]["max"], pools["read"]["min"])
    def test_gateway_commands_are_scoped_to_valid_publish_and_read_routes(self):
        import srt_gateway
        common = {"id": "device-1", "route_id": "route-1", "port": 12000,
                  "passphrase": "Abcdefghij_123", "media_path": "route_1"}
        publish = srt_gateway.command_for(dict(common, direction="publish"))
        read = srt_gateway.command_for(dict(common, direction="read"))
        self.assertIn("srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=publish:route_1&pkt_size=1316", publish)
        self.assertIn("0:a?", publish)
        self.assertIn("srt://127.0.0.1:8890?mode=caller&transtype=live&streamid=read:route_1&pkt_size=1316", read)
        self.assertIn("0:a?", read)
        self.assertIn("mpegts", read)
        for invalid in (
            dict(common, direction="duplex"),
            dict(common, direction="publish", passphrase="contains&query"),
            dict(common, direction="publish", media_path="../escape"),
            dict(common, direction="publish", port=True),
        ):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, KeyError)):
                srt_gateway.command_for(invalid)

    def test_registry_rejects_symlink_and_status_file_is_private(self):
        import srt_gateway
        with tempfile.TemporaryDirectory(prefix="makasna-gateway-test-") as temp:
            root = os.path.join(temp, "registry.json")
            outside = os.path.join(temp, "outside.json")
            with open(outside, "w", encoding="utf-8") as handle:
                json.dump({"endpoints": []}, handle)
            os.chmod(outside, 0o600)
            with patch.object(srt_gateway, "REGISTRY", __import__("pathlib").Path(root)):
                os.symlink(outside, root)
                with self.assertRaises(OSError):
                    srt_gateway.read_registry()
            status_path = __import__("pathlib").Path(temp) / "status.json"
            with patch.object(srt_gateway, "STATUS_FILE", status_path):
                srt_gateway.write_status({"device-1": {"status": "running", "pid": 123}})
                self.assertEqual(stat.S_IMODE(status_path.stat().st_mode), 0o600)
                self.assertEqual(json.loads(status_path.read_text())["device-1"]["status"], "running")


class MediaMTXCallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import only when the application dependencies are installed. The test
        # runner reports an explicit skip otherwise; policy/gateway tests still run.
        os.environ.setdefault("SECRET_KEY", "integration-test-secret-key-0123456789abcdef")
        os.environ.setdefault("MAKASNA_DATA_DIR", tempfile.mkdtemp(prefix="makasna-callback-test-"))
        os.environ.setdefault("MAKASNA_LOG_DIR", os.path.join(os.environ["MAKASNA_DATA_DIR"], "logs"))
        try:
            import app as app_module
            cls.app_module = app_module
        except ModuleNotFoundError as exc:
            raise unittest.SkipTest(f"dashboard dependencies unavailable: {exc.name}")

    def test_loopback_callback_accepts_only_matching_grant(self):
        from werkzeug.security import generate_password_hash
        module = self.app_module
        client_record = {"username": "encoder-a", "password_hash": generate_password_hash("test-password"),
                         "protocols": ["rtmp"], "grants": {"route-1": ["publish"]}, "sessions": []}
        def mutate(callback):
            return callback({"clients": [client_record]})
        patches = [
            patch.object(module, "MEDIAMTX_AUTH_SECRET", "callback-test-secret"),
            patch.object(module, "MEDIAMTX_ALLOWED_PROTOCOLS", {"rtmp", "rtmps", "rtsp", "rtsps", "srt", "hls", "webrtc"}),
            patch.object(module, "load_routes", return_value=[{"id": "route-1", "primary_source": {"type": "rtmp_server", "stream_key": "ingest-a"}}]),
            patch.object(module, "_mutate_client_store", side_effect=mutate),
            patch.object(module, "media_auth_allowed", return_value=(True, 0)),
            patch.object(module, "record_media_auth_failure", return_value=(1, 0)),
            patch.object(module, "clear_media_auth_failures"),
        ]
        for item in patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(patches)])
        response = module.app.test_client().post(
            "/api/mediamtx/auth?key=callback-test-secret",
            json={"action": "publish", "protocol": "rtmp", "path": "ingest-a",
                  "ip": "198.51.100.10", "user": "encoder-a", "password": "test-password", "id": "session-1"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(response.status_code, 200)
        denied = module.app.test_client().post(
            "/api/mediamtx/auth?key=wrong-secret",
            json={"action": "publish", "protocol": "rtmp", "path": "ingest-a"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(denied.status_code, 403)
        malformed = module.app.test_client().post(
            "/api/mediamtx/auth?key=callback-test-secret", json=["not", "an", "object"],
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(malformed.status_code, 400)
        traversal = module.app.test_client().post(
            "/api/mediamtx/auth?key=callback-test-secret",
            json={"action": "publish", "protocol": "rtmp", "path": "../ingest-a"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(traversal.status_code, 403)


if __name__ == "__main__":
    unittest.main()
