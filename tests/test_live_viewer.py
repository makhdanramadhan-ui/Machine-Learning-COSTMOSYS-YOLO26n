import importlib.util
import socket
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))


def _ensure_stubs() -> None:
    if "cv2" not in sys.modules and importlib.util.find_spec("cv2") is None:
        cv2_mod = types.ModuleType("cv2")
        sys.modules["cv2"] = cv2_mod
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token
    except ImportError:
        google_mod = sys.modules.get("google") or types.ModuleType("google")
        auth_mod = types.ModuleType("google.auth")
        trans_mod = types.ModuleType("google.auth.transport")
        req_mod = types.ModuleType("google.auth.transport.requests")
        req_mod.Request = object
        oauth_mod = types.ModuleType("google.oauth2")
        id_mod = types.ModuleType("google.oauth2.id_token")
        id_mod.verify_firebase_token = mock.MagicMock()
        google_mod.auth = auth_mod
        google_mod.oauth2 = oauth_mod
        auth_mod.transport = trans_mod
        trans_mod.requests = req_mod
        oauth_mod.id_token = id_mod
        sys.modules["google"] = google_mod
        sys.modules["google.auth"] = auth_mod
        sys.modules["google.auth.transport"] = trans_mod
        sys.modules["google.auth.transport.requests"] = req_mod
        sys.modules["google.oauth2"] = oauth_mod
        sys.modules["google.oauth2.id_token"] = id_mod


_ensure_stubs()
import live_viewer


class TestLiveViewer(unittest.TestCase):
    def test_public_status_exposes_viewers_and_max_viewers(self) -> None:
        state = live_viewer.LiveState(max_public_viewers=1, public_fps=2.0)
        s0 = state.get_public_status(0)
        self.assertEqual(s0["viewers"], 0)
        self.assertEqual(s0["maxViewers"], 1)
        self.assertNotIn("password", s0)
        self.assertNotIn("secret", s0)

        self.assertTrue(state.public_stream.try_acquire(max_clients=state.max_public_viewers()))
        s1 = state.get_public_status(0)
        self.assertEqual(s1["viewers"], 1)
        self.assertEqual(s1["maxViewers"], 1)
        self.assertFalse(state.public_stream.try_acquire(max_clients=state.max_public_viewers()))
        state.public_stream.release()
        self.assertEqual(state.get_public_status(0)["viewers"], 0)

    def test_public_status_exposes_stall_postures(self) -> None:
        state = live_viewer.LiveState(max_public_viewers=1, public_fps=2.0)
        state.update_tracks([], 1920, 1080, {"ip": "192.168.8.6", "fps": 5.0}, stalls={"S01": "standing", "S02": "lying"})
        status = state.get_public_status(int(live_viewer.time.time() * 1000))
        self.assertEqual(status["stalls"], {"S01": "standing", "S02": "lying"})

    def test_default_allows_three_public_viewers(self) -> None:
        state = live_viewer.LiveState()
        for _ in range(3):
            self.assertTrue(state.public_stream.try_acquire(max_clients=state.max_public_viewers()))
        self.assertFalse(state.public_stream.try_acquire(max_clients=state.max_public_viewers()))
        status = state.get_public_status(0)
        self.assertEqual(status["maxViewers"], 3)
        self.assertEqual(status["fps"], 10.0)

    def test_viewer_slot_released_after_client_leaves_while_frame_is_stale(self) -> None:
        state = live_viewer.LiveState()
        state.public_stream.publish(b"\xff\xd8stale-frame\xff\xd9")
        verifier = mock.Mock()
        verifier.verify.return_value = {"exp": time.time() + 3600}
        handler = live_viewer._make_handler(state, verifier, lambda: 0)
        server = live_viewer._ReuseServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def open_stream() -> socket.socket:
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(b"GET /live/stream.mjpg?token=t HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            return sock

        viewers = [open_stream() for _ in range(3)]
        for sock in viewers:
            self.assertIn(b"200", sock.recv(64))
        rejected = open_stream()
        self.assertIn(b"503", rejected.recv(64))
        rejected.close()

        for sock in viewers:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            sock.close()

        deadline = time.monotonic() + 10
        while state.public_stream.client_count() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(state.public_stream.client_count(), 0)

    def test_allowed_origins_includes_costmosys_and_legacy(self) -> None:
        self.assertIn("https://costmosys.web.app", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://costmosys.firebaseapp.com", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://smartcow-de25f.web.app", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://smartcow-de25f.firebaseapp.com", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("http://127.0.0.1:8766", live_viewer.ALLOWED_ORIGINS)


if __name__ == "__main__":
    unittest.main()
