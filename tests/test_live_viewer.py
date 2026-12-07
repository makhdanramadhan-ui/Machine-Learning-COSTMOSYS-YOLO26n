import importlib.util
import sys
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

    def test_allowed_origins_includes_costmosys_and_legacy(self) -> None:
        self.assertIn("https://costmosys.web.app", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://costmosys.firebaseapp.com", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://smartcow-de25f.web.app", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("https://smartcow-de25f.firebaseapp.com", live_viewer.ALLOWED_ORIGINS)
        self.assertIn("http://127.0.0.1:8766", live_viewer.ALLOWED_ORIGINS)


if __name__ == "__main__":
    unittest.main()
