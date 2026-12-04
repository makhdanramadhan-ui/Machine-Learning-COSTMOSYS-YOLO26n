import importlib.util
import logging
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))


def _ensure_stub_modules() -> None:
    if importlib.util.find_spec("cv2") is None and "cv2" not in sys.modules:
        cv2_mod = types.ModuleType("cv2")
        cv2_mod.CAP_FFMPEG = 1900
        cv2_mod.CAP_PROP_BUFFERSIZE = 38
        cv2_mod.CAP_PROP_OPEN_TIMEOUT_MSEC = 53
        cv2_mod.CAP_PROP_READ_TIMEOUT_MSEC = 54
        cv2_mod.VideoCapture = mock.MagicMock()
        cv2_mod.imwrite = mock.MagicMock(return_value=True)
        sys.modules["cv2"] = cv2_mod

    if importlib.util.find_spec("torch") is None and "torch" not in sys.modules:
        torch_mod = types.ModuleType("torch")
        torch_mod.set_num_threads = mock.MagicMock()
        sys.modules["torch"] = torch_mod

    if importlib.util.find_spec("ultralytics") is None and "ultralytics" not in sys.modules:
        ultra_mod = types.ModuleType("ultralytics")
        ultra_mod.YOLO = mock.MagicMock()
        sys.modules["ultralytics"] = ultra_mod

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


_ensure_stub_modules()
import infer_rtsp


def _mk_addr(ip: str, netmask: str = "255.255.255.0"):
    return SimpleNamespace(family=socket.AF_INET, address=ip, netmask=netmask)


def _mk_stat(isup: bool = True):
    return SimpleNamespace(isup=isup)


class TestInferRtsp(unittest.TestCase):
    def setUp(self) -> None:
        self.log = logging.getLogger("test.infer_rtsp")
        self.log.handlers.clear()
        self.log.addHandler(logging.NullHandler())

    def test_tailscale_link_local_and_down_excluded(self) -> None:
        addrs = {
            "Tailscale": [_mk_addr("100.65.15.86", "255.255.255.255")],
            "Local Area Connection* 13": [_mk_addr("169.254.46.107", "255.255.0.0")],
            "Loopback": [_mk_addr("127.0.0.1", "255.0.0.0")],
            "Wi-Fi Down": [_mk_addr("192.168.99.5", "255.255.255.0")],
            "Wi-Fi 3": [_mk_addr("192.168.8.10", "255.255.0.0")],
            "Ethernet 2": [_mk_addr("192.168.8.11", "255.255.255.0")],
        }
        stats = {
            "Tailscale": _mk_stat(True),
            "Local Area Connection* 13": _mk_stat(True),
            "Loopback": _mk_stat(True),
            "Wi-Fi Down": _mk_stat(False),
            "Wi-Fi 3": _mk_stat(True),
            "Ethernet 2": _mk_stat(True),
        }
        with mock.patch.object(infer_rtsp.psutil, "net_if_addrs", return_value=addrs), \
             mock.patch.object(infer_rtsp.psutil, "net_if_stats", return_value=stats), \
             mock.patch.object(infer_rtsp, "get_default_gateway_ips", return_value={"192.168.8.10"}):
            res = infer_rtsp.detect_lan_subnets()
        self.assertEqual([i.ip for i in res], ["192.168.8.10", "192.168.8.11"])
        self.assertTrue(all(i.subnet == "192.168.8.0/24" for i in res))
        self.assertTrue(res[0].has_gateway)
        self.assertFalse(res[1].has_gateway)

    def test_subnet_detection_8_and_11_and_override(self) -> None:
        addrs = {
            "Wi-Fi 3": [_mk_addr("192.168.11.20", "255.255.255.0")],
            "Ethernet 2": [_mk_addr("192.168.8.11", "255.255.255.0")],
        }
        stats = {"Wi-Fi 3": _mk_stat(True), "Ethernet 2": _mk_stat(True)}
        with mock.patch.object(infer_rtsp.psutil, "net_if_addrs", return_value=addrs), \
             mock.patch.object(infer_rtsp.psutil, "net_if_stats", return_value=stats), \
             mock.patch.object(infer_rtsp, "get_default_gateway_ips", return_value={"192.168.11.20"}):
            res = infer_rtsp.detect_lan_subnets()
        self.assertEqual([i.subnet for i in res], ["192.168.11.0/24", "192.168.8.0/24"])

        override = infer_rtsp.detect_lan_subnets(override_cidr="192.168.11.0/16")
        self.assertEqual([i.subnet for i in override], ["192.168.0.0/24"])

    def test_network_not_ready_waits_for_gateway(self) -> None:
        reader = infer_rtsp.RtspReader(
            user="u",
            password="p",
            preferred_ip="192.168.8.16",
            mac="8C-86-DD-60-66-A5",
            subnet="192.168.8.0/24",
            port=554,
            primary_stream="stream1",
            fallback_stream="stream2",
            service_log=self.log,
        )
        calls = [
            [],
            [],
            [infer_rtsp.LanInterface("Wi-Fi 3", "192.168.8.10", "192.168.8.0/24", True)],
        ]
        with mock.patch.object(infer_rtsp, "detect_lan_subnets", side_effect=calls), \
             mock.patch.object(reader._stop, "wait", return_value=False) as wait_mock:
            subnets = reader._wait_for_network()
        self.assertEqual(subnets, ["192.168.8.0/24"])
        self.assertEqual(wait_mock.call_count, 2)

    def test_parse_arp_table_handles_timeout(self) -> None:
        with mock.patch.object(
            infer_rtsp.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["arp", "-a"], timeout=5),
        ):
            self.assertEqual(infer_rtsp.parse_arp_table(), {})

    def test_wrong_mac_rejected_and_fresh_mac_beats_stale_ip(self) -> None:
        arp_table = {
            "001122334455": "192.168.8.16",
            "8c86dd6066a5": "192.168.8.6",
        }
        with mock.patch.object(infer_rtsp, "parse_arp_table", return_value=arp_table), \
             mock.patch.object(infer_rtsp, "probe_tcp", side_effect=lambda ip, port, timeout=0.5: ip in {"192.168.8.16", "192.168.8.6"}):
            ip = infer_rtsp.resolve_camera_ip(
                mac="8C-86-DD-60-66-A5",
                subnets=["192.168.8.0/24"],
                port=554,
                service_log=self.log,
                user="u",
                password="p",
            )
        self.assertEqual(ip, "192.168.8.6")

        wrong_arp = {"001122334455": "192.168.8.16"}
        with mock.patch.object(infer_rtsp, "parse_arp_table", return_value=wrong_arp), \
             mock.patch.object(infer_rtsp, "probe_tcp", side_effect=lambda ip, port, timeout=0.5: ip == "192.168.8.16"), \
             mock.patch.object(infer_rtsp, "probe_rtsp_options", return_value=False):
            ip_none = infer_rtsp.resolve_camera_ip(
                mac="8C-86-DD-60-66-A5",
                subnets=["192.168.8.0/24"],
                port=554,
                service_log=self.log,
                user="u",
                password="p",
            )
        self.assertIsNone(ip_none)

    def test_runtime_wifi_switch_8_to_11_rediscovers(self) -> None:
        reader = infer_rtsp.RtspReader(
            user="u",
            password="p",
            preferred_ip="192.168.8.16",
            mac="8C-86-DD-60-66-A5",
            subnet="192.168.8.0/24",
            port=554,
            primary_stream="stream1",
            fallback_stream="stream2",
            service_log=self.log,
            reconnect_sec=0.01,
        )
        current_subnet = ["192.168.8.0/24"]
        connected_urls: list[str] = []

        def fake_detect(override_cidr="", require_gateway=False):
            s = current_subnet[0]
            ip = "192.168.8.10" if s.startswith("192.168.8.") else "192.168.11.10"
            return [infer_rtsp.LanInterface("Wi-Fi 3", ip, s, True)]

        def fake_resolve(mac, subnets, port, service_log, user="", password="", stream="stream1"):
            if "192.168.11.0/24" in subnets:
                return "192.168.11.50"
            return "192.168.8.6"

        class FakeCap:
            def __init__(self, url: str) -> None:
                self.url = url
                self.opened = True
                self.reads = 0

            def isOpened(self) -> bool:
                return self.opened

            def set(self, *_args) -> bool:
                return True

            def read(self):
                self.reads += 1
                if "192.168.8.6" in self.url and self.reads >= 2:
                    current_subnet[0] = "192.168.11.0/24"
                    reader._last_net_check = 0.0
                    return False, None
                if "192.168.11.50" in self.url and self.reads >= 2:
                    reader._stop.set()
                return True, object()

            def release(self) -> None:
                self.opened = False

        def fake_open(url: str, **_kwargs):
            connected_urls.append(url)
            return FakeCap(url)

        with mock.patch.object(infer_rtsp, "detect_lan_subnets", side_effect=fake_detect), \
             mock.patch.object(infer_rtsp, "resolve_camera_ip", side_effect=fake_resolve), \
             mock.patch.object(infer_rtsp, "open_rtsp_capture", side_effect=fake_open):
            reader._run()

        self.assertTrue(any("192.168.8.6" in u for u in connected_urls))
        self.assertTrue(any("192.168.11.50" in u for u in connected_urls))

    def test_watchdog_exits_nonzero_when_no_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_path = tmp_path / ".env"
            env_path.write_text("TAPO_USERNAME=u\nTAPO_PASSWORD=p\n", encoding="utf-8")
            weights_path = tmp_path / "best.pt"
            weights_path.write_bytes(b"weights")
            log_dir = tmp_path / "logs"

            fake_model = mock.MagicMock()
            fake_model.names = {0: "cow_standing", 1: "cow_lying", 2: "person"}

            argv = [
                "infer_rtsp.py",
                "--env",
                str(env_path),
                "--weights",
                str(weights_path),
                "--log-dir",
                str(log_dir),
                "--snapshot-path",
                str(tmp_path / "latest.jpg"),
                "--no-firebase",
                "--no-viewer",
                "--watchdog-sec",
                "0.15",
            ]
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(infer_rtsp, "YOLO", return_value=fake_model), \
                 mock.patch.object(infer_rtsp.RtspReader, "start", return_value=None), \
                 mock.patch.object(infer_rtsp.RtspReader, "stop", return_value=None), \
                 mock.patch.object(infer_rtsp.RtspReader, "latest", return_value=(0, 0.0, None, "", "stream1")):
                rc = infer_rtsp.main()

            self.assertEqual(rc, 1)
            log_text = (log_dir / "service.log").read_text(encoding="utf-8")
            self.assertIn("Watchdog timeout", log_text)
            for name in ("costmosys.service", "costmosys.detections"):
                lg = logging.getLogger(name)
                for h in list(lg.handlers):
                    h.close()
                    lg.removeHandler(h)

    def test_reader_exception_guard_recovers(self) -> None:
        reader = infer_rtsp.RtspReader(
            user="u",
            password="p",
            preferred_ip=None,
            mac="8C-86-DD-60-66-A5",
            subnet="192.168.8.0/24",
            port=554,
            primary_stream="stream1",
            fallback_stream="stream2",
            service_log=self.log,
            reconnect_sec=0.01,
        )
        attempts = [0]

        class BoomCap:
            def isOpened(self) -> bool:
                return True

            def set(self, *_args) -> bool:
                return True

            def read(self):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise RuntimeError("boom")
                reader._stop.set()
                return True, object()

            def release(self) -> None:
                pass

        with mock.patch.object(
            infer_rtsp,
            "detect_lan_subnets",
            return_value=[infer_rtsp.LanInterface("Wi-Fi 3", "192.168.8.10", "192.168.8.0/24", True)],
        ), mock.patch.object(infer_rtsp, "resolve_camera_ip", return_value="192.168.8.6"), \
             mock.patch.object(infer_rtsp, "open_rtsp_capture", return_value=BoomCap()):
            reader._run()

        self.assertGreaterEqual(attempts[0], 2)


if __name__ == "__main__":
    unittest.main()
