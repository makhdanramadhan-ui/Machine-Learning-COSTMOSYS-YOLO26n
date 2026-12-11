import http.client
import json
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import live_viewer
import ota_bridge


def _fake_esp_bin(size: int = 70000) -> bytes:
    return bytes([0xE9]) + (b"\x42" * (size - 1))


class TestOtaBridge(unittest.TestCase):
    def test_validate_firmware_bin_checks_size_and_magic(self) -> None:
        self.assertIsNotNone(ota_bridge.validate_firmware_bin(b""))
        self.assertIsNotNone(ota_bridge.validate_firmware_bin(b"\xE9" * 100))
        self.assertIsNotNone(ota_bridge.validate_firmware_bin(b"\x00" * 70000))
        self.assertIsNotNone(ota_bridge.validate_firmware_bin(b"\xE9" * (2 * 1024 * 1024 + 1)))
        self.assertIsNone(ota_bridge.validate_firmware_bin(_fake_esp_bin()))

    def test_upload_right_forwards_multipart_and_token(self) -> None:
        captured = {}

        def fake_post(host, port, path, body, headers, timeout):
            captured.update(host=host, port=port, path=path, body=body, headers=headers, timeout=timeout)
            return 200, '{"ok":true,"restarting":true}'

        bridge = ota_bridge.OtaBridge(
            ota_password="secret-ota-token",
            arp_fn=lambda: {"6809474cea24": "192.168.8.40"},
            lan_ip_fn=lambda _: "192.168.8.10",
            http_post_fn=fake_post,
            admin_check_fn=lambda uid: uid == "admin-1",
        )
        payload = _fake_esp_bin()
        code, res = bridge.upload("right", payload, filename="espkanan.bin")
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(captured["host"], "192.168.8.40")
        self.assertEqual(captured["path"], "/api/ota")
        self.assertEqual(captured["headers"]["X-OTA-Token"], "secret-ota-token")
        self.assertIn("multipart/form-data; boundary=", captured["headers"]["Content-Type"])
        self.assertIn(payload, captured["body"])

    def test_upload_left_serves_bin_and_queues_esp_now(self) -> None:
        served = {}

        def fake_post(host, port, path, body, headers, timeout):
            self.assertEqual(host, "192.168.8.40")
            self.assertEqual(path, "/api/ota-left")
            self.assertEqual(headers["X-OTA-Token"], "secret-ota-token")
            cmd = json.loads(body.decode("utf-8"))
            served["url"] = cmd["url"]
            with urllib.request.urlopen(cmd["url"], timeout=5) as resp:
                served["bytes"] = resp.read()
            return 200, '{"queued":true}'

        bridge = ota_bridge.OtaBridge(
            ota_password="secret-ota-token",
            esp_right_ip="192.168.8.40",
            lan_port=0,
            lan_ip_fn=lambda _: "127.0.0.1",
            http_post_fn=fake_post,
            admin_check_fn=lambda uid: uid == "admin-1",
        )
        payload = _fake_esp_bin()
        code, res = bridge.upload("left", payload, filename="espkiri.bin")
        try:
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"])
            self.assertTrue(res["queued"])
            self.assertEqual(served["bytes"], payload)
        finally:
            if bridge._left_server is not None:
                bridge._left_server.stop()

    def test_http_endpoints_enforce_admin_and_cors(self) -> None:
        state = live_viewer.LiveState(max_public_viewers=1, public_fps=2.0)

        class FakeVerifier:
            def verify(self, token: str) -> dict:
                if token == "admin-token":
                    return {"sub": "uid-admin", "exp": time.time() + 3600}
                if token == "user-token":
                    return {"sub": "uid-user", "exp": time.time() + 3600}
                raise ValueError("bad token")

        bridge = ota_bridge.OtaBridge(
            ota_password="secret-ota-token",
            esp_right_ip="192.168.8.40",
            lan_ip_fn=lambda _: "127.0.0.1",
            http_post_fn=lambda *a, **kw: (200, '{"ok":true}'),
            admin_check_fn=lambda uid: uid == "uid-admin",
        )
        handler_cls = live_viewer._make_handler(state, FakeVerifier(), lambda: 0, ota_bridge=bridge)
        srv = live_viewer._ReuseServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/live/ota/status", headers={"Origin": "https://costmosys.web.app"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 401)
            self.assertEqual(r.getheader("Access-Control-Allow-Origin"), "https://costmosys.web.app")

            conn.request("GET", "/live/ota/status", headers={"Authorization": "Bearer user-token", "Origin": "https://costmosys.web.app"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 403)

            conn.request("GET", "/live/ota/status", headers={"Authorization": "Bearer admin-token", "Origin": "https://costmosys.web.app"})
            r = conn.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertTrue(body["configured"])
            self.assertEqual(body["espRightIp"], "192.168.8.40")

            conn.request(
                "POST",
                "/live/ota/right",
                body=_fake_esp_bin(),
                headers={
                    "Authorization": "Bearer admin-token",
                    "Content-Type": "application/octet-stream",
                    "X-Firmware-Name": "espkanan.bin",
                    "Origin": "https://costmosys.web.app",
                },
            )
            r = conn.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["target"], "right")
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
