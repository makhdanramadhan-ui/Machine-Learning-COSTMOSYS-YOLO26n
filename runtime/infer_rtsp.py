import argparse
import hashlib
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|timeout;5000000")
os.environ.setdefault("YOLO_CONFIG_DIR", str(BASE_DIR / "cache" / "ultralytics"))
os.environ.setdefault("ULTRALYTICS_CONFIG_DIR", str(BASE_DIR / "cache" / "ultralytics"))

import cv2
import psutil
import torch
from ultralytics import YOLO

from herd_publisher import FirebaseHerdPublisher, HerdAggregator, file_sha256
from live_viewer import DEFAULT_MAX_PUBLIC_VIEWERS, DEFAULT_PUBLIC_FPS, FirebaseTokenVerifier, LiveState, LiveViewerServer, draw_tracks
from ota_bridge import DEFAULT_ESP_RIGHT_MAC, OtaBridge
from stall_assigner import StallTracker, load_stall_zones

WIB = timezone(timedelta(hours=7))
ARP_ENTRY_RE = re.compile(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F:-]{11,17})\s+\w+")
CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")


@dataclass(frozen=True)
class LanInterface:
    name: str
    ip: str
    subnet: str
    has_gateway: bool


def load_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip("\r\n")
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v
    return data


def normalize_mac(mac: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", mac).lower()


def probe_tcp(ip: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_arp_table() -> dict[str, str]:
    try:
        proc = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    mapping: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        m = ARP_ENTRY_RE.match(line)
        if not m:
            continue
        ip_str, mac_raw = m.group(1), m.group(2)
        mac_norm = normalize_mac(mac_raw)
        if len(mac_norm) != 12 or mac_norm in {"000000000000", "ffffffffffff"}:
            continue
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if addr.is_multicast or ip_str.endswith(".255"):
            continue
        mapping[mac_norm] = ip_str
    return mapping


def get_default_gateway_ips() -> set[str]:
    cmd = ["route", "print", "0.0.0.0"] if sys.platform.startswith("win") else ["ip", "route", "show", "default"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return set()
    ips: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if sys.platform.startswith("win"):
            if len(parts) >= 4 and parts[0] == "0.0.0.0" and parts[1] == "0.0.0.0":
                try:
                    ipaddress.IPv4Address(parts[3])
                    ips.add(parts[3])
                except ValueError:
                    continue
        else:
            if "dev" in parts and "src" in parts:
                idx = parts.index("src")
                if idx + 1 < len(parts):
                    ips.add(parts[idx + 1])
    return ips


def detect_lan_subnets(override_cidr: str = "", require_gateway: bool = False) -> list[LanInterface]:
    if override_cidr.strip():
        out: list[LanInterface] = []
        for raw in override_cidr.split(","):
            text = raw.strip()
            if not text:
                continue
            try:
                net = ipaddress.IPv4Network(text, strict=False)
            except ValueError:
                continue
            if net.prefixlen < 24:
                net = ipaddress.IPv4Network(f"{net.network_address}/24", strict=False)
            out.append(LanInterface(name="override", ip="", subnet=str(net), has_gateway=True))
        return out

    gw_ips = get_default_gateway_ips()
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    found: list[LanInterface] = []
    for ifname, ifaddrs in addrs.items():
        st = stats.get(ifname)
        if st is not None and not st.isup:
            continue
        for addr in ifaddrs:
            if addr.family != socket.AF_INET:
                continue
            try:
                ip_obj = ipaddress.IPv4Address(addr.address)
            except ValueError:
                continue
            if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj in CGNAT_NET:
                continue
            has_gw = addr.address in gw_ips
            if require_gateway and not has_gw:
                continue
            netmask = addr.netmask or "255.255.255.0"
            try:
                raw_net = ipaddress.IPv4Network(f"{addr.address}/{netmask}", strict=False)
            except ValueError:
                raw_net = ipaddress.IPv4Network(f"{addr.address}/24", strict=False)
            prefix = max(raw_net.prefixlen, 24)
            scan_net = ipaddress.IPv4Network(f"{addr.address}/{prefix}", strict=False)
            found.append(LanInterface(name=ifname, ip=addr.address, subnet=str(scan_net), has_gateway=has_gw))

    found.sort(key=lambda x: (not x.has_gateway, x.name, x.ip))
    return found


def _ip_in_subnets(ip: str, subnets: list[str]) -> bool:
    if not subnets:
        return True
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    for subnet in subnets:
        try:
            if addr in ipaddress.IPv4Network(subnet, strict=False):
                return True
        except ValueError:
            continue
    return False


def probe_rtsp_options(user: str, password: str, ip: str, port: int, stream: str, timeout: float = 2.0) -> bool:
    uri = f"rtsp://{ip}:{port}/{stream}"
    req1 = f"OPTIONS {uri} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: COSTMOSYS\r\n\r\n".encode("ascii")
    try:
        with socket.create_connection((ip, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(req1)
            resp1 = sock.recv(2048).decode("latin-1", errors="ignore")
            if resp1.startswith("RTSP/1.0 200"):
                return True
            if " 401 " not in resp1:
                return False
            realm_m = re.search(r'realm="([^"]+)"', resp1)
            nonce_m = re.search(r'nonce="([^"]+)"', resp1)
            if not (realm_m and nonce_m):
                return False
            realm, nonce = realm_m.group(1), nonce_m.group(1)
            ha1 = hashlib.md5(f"{user}:{realm}:{password}".encode("utf-8")).hexdigest()
            ha2 = hashlib.md5(f"OPTIONS:{uri}".encode("utf-8")).hexdigest()
            digest = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
            auth = f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{digest}"'
            req2 = f"OPTIONS {uri} RTSP/1.0\r\nCSeq: 2\r\nAuthorization: {auth}\r\nUser-Agent: COSTMOSYS\r\n\r\n".encode("ascii")
            sock.sendall(req2)
            resp2 = sock.recv(2048).decode("latin-1", errors="ignore")
            return resp2.startswith("RTSP/1.0 200")
    except OSError:
        return False


def resolve_camera_ip(
    mac: str,
    subnets: list[str],
    port: int,
    service_log: logging.Logger,
    user: str = "",
    password: str = "",
    stream: str = "stream1",
) -> str | None:
    target_mac = normalize_mac(mac) if mac else ""
    unique_subnets = list(dict.fromkeys(subnets))
    arp = parse_arp_table()
    if target_mac and target_mac in arp:
        candidate = arp[target_mac]
        if _ip_in_subnets(candidate, unique_subnets) and probe_tcp(candidate, port, timeout=0.8):
            service_log.info("Resolved camera via ARP mac=%s ip=%s", mac, candidate)
            return candidate

    for subnet in unique_subnets:
        try:
            hosts = [str(h) for h in ipaddress.IPv4Network(subnet, strict=False).hosts()]
        except ValueError:
            hosts = []
        if not hosts:
            continue

        service_log.info("Scanning subnet=%s port=%d for camera mac=%s", subnet, port, mac)
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=64) as pool:
            results = list(pool.map(lambda ip: (ip, probe_tcp(ip, port, timeout=0.35)), hosts))
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        open_ips = [ip for ip, ok in results if ok]
        service_log.info("Scan finished subnet=%s open=%d elapsedMs=%d", subnet, len(open_ips), elapsed_ms)

        if target_mac:
            arp = parse_arp_table()
            candidate = arp.get(target_mac)
            if candidate and _ip_in_subnets(candidate, [subnet]) and (candidate in open_ips or probe_tcp(candidate, port, timeout=0.8)):
                service_log.info("Resolved camera after scan mac=%s ip=%s subnet=%s", mac, candidate, subnet)
                return candidate

        for ip in open_ips:
            if user and password and probe_rtsp_options(user, password, ip, port, stream):
                service_log.info("Resolved camera via RTSP auth ip=%s subnet=%s", ip, subnet)
                return ip

    service_log.warning("Camera resolution failed mac=%s subnets=%s", mac, ",".join(unique_subnets))
    return None


def build_rtsp_url(user: str, password: str, ip: str, port: int, stream: str) -> str:
    u = quote(user, safe="")
    p = quote(password, safe="")
    return f"rtsp://{u}:{p}@{ip}:{port}/{stream}"


def setup_logger(name: str, path: Path, max_bytes: int, backups: int, fmt: str) -> logging.Logger:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    handler.setFormatter(logging.Formatter(fmt))
    logger.addHandler(handler)
    return logger


def open_rtsp_capture(rtsp_url: str, open_timeout_ms: int = 8000, read_timeout_ms: int = 8000):
    params = []
    if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
        params.extend([cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, open_timeout_ms])
    if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
        params.extend([cv2.CAP_PROP_READ_TIMEOUT_MSEC, read_timeout_ms])
    if params:
        try:
            cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG, params)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return cap
        except TypeError:
            pass
    cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, open_timeout_ms)
    if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, read_timeout_ms)
    return cap


class RtspReader:
    def __init__(
        self,
        user: str,
        password: str,
        preferred_ip: str | None,
        mac: str,
        subnet: str,
        port: int,
        primary_stream: str,
        fallback_stream: str | None,
        service_log: logging.Logger,
        reconnect_sec: float = 5.0,
        scan_cidr: str = "",
    ) -> None:
        self._user = user
        self._password = password
        self._preferred_ip = preferred_ip
        self._mac = mac
        self._subnet = subnet
        self._port = port
        self._primary_stream = primary_stream
        self._fallback_stream = fallback_stream if fallback_stream and fallback_stream != primary_stream else None
        self._current_ip: str | None = None
        self._current_stream = primary_stream
        self._log = service_log
        self._reconnect_sec = reconnect_sec
        self._scan_cidr = scan_cidr.strip()
        self._active_subnets: tuple[str, ...] = ()
        self._last_net_check = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._frame = None
        self._seq = 0
        self._last_ts = 0.0
        self._last_epoch_ms = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)

    def latest_epoch_ms(self) -> int:
        with self._lock:
            return self._last_epoch_ms

    def latest(self) -> tuple[int, float, object | None, str, str]:
        with self._lock:
            ip = self._current_ip or ""
            stream = self._current_stream
            if self._frame is None:
                return self._seq, self._last_ts, None, ip, stream
            return self._seq, self._last_ts, self._frame.copy(), ip, stream

    def _safe_url(self, ip: str, stream: str) -> str:
        return f"rtsp://<redacted>@{ip}:{self._port}/{stream}"

    def _current_subnets(self, require_gateway: bool = False) -> list[str]:
        if self._scan_cidr:
            if require_gateway and not detect_lan_subnets(require_gateway=True):
                return []
            return [s.subnet for s in detect_lan_subnets(override_cidr=self._scan_cidr)]
        ifaces = detect_lan_subnets(require_gateway=require_gateway)
        return list(dict.fromkeys(i.subnet for i in ifaces))

    def _wait_for_network(self) -> list[str]:
        backoff = 2.0
        while not self._stop.is_set():
            subnets = self._current_subnets(require_gateway=True)
            if subnets:
                return subnets
            self._log.warning("Network not ready; waiting %.1fs for active LAN interface", backoff)
            self._stop.wait(backoff)
            backoff = min(backoff * 2.0, 15.0)
        return []

    def _ensure_ip(self) -> str | None:
        subnets = self._wait_for_network()
        if not subnets:
            return None
        self._active_subnets = tuple(subnets)
        ip = resolve_camera_ip(
            mac=self._mac,
            subnets=subnets,
            port=self._port,
            service_log=self._log,
            user=self._user,
            password=self._password,
            stream=self._current_stream,
        )
        with self._lock:
            self._current_ip = ip
        return ip

    def _subnets_changed(self) -> bool:
        now = time.monotonic()
        if (now - self._last_net_check) < 5.0:
            return False
        self._last_net_check = now
        if not self._active_subnets:
            return False
        current = tuple(self._current_subnets(require_gateway=False))
        if current and current != self._active_subnets:
            self._log.warning(
                "LAN subnet changed old=%s new=%s; rediscovering camera",
                ",".join(self._active_subnets),
                ",".join(current),
            )
            return True
        return False

    def _run(self) -> None:
        cap = None
        read_fails = 0
        open_fails = 0

        while not self._stop.is_set():
            try:
                if cap is not None and self._subnets_changed():
                    cap.release()
                    cap = None
                    read_fails = 0
                    open_fails = 0
                    with self._lock:
                        self._current_ip = None
                        self._current_stream = self._primary_stream

                if cap is None or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                        cap = None

                    ip = self._current_ip or self._ensure_ip()
                    if not ip:
                        self._stop.wait(min(self._reconnect_sec * 3, 30.0))
                        continue

                    stream = self._current_stream
                    safe_url = self._safe_url(ip, stream)
                    rtsp_url = build_rtsp_url(self._user, self._password, ip, self._port, stream)
                    self._log.info("Connecting RTSP %s", safe_url)
                    cap = open_rtsp_capture(rtsp_url)
                    if not cap.isOpened():
                        open_fails += 1
                        cap.release()
                        cap = None
                        wait_sec = min(self._reconnect_sec * open_fails, 30.0)
                        self._log.warning("RTSP open failed (%d) for %s; retry in %.1fs", open_fails, safe_url, wait_sec)
                        if open_fails >= 3:
                            if self._fallback_stream and self._current_stream != self._fallback_stream:
                                with self._lock:
                                    self._current_stream = self._fallback_stream
                                open_fails = 0
                                self._log.warning("Switching RTSP stream to fallback %s", self._fallback_stream)
                            else:
                                with self._lock:
                                    self._current_ip = None
                                    self._current_stream = self._primary_stream
                                open_fails = 0
                        self._stop.wait(wait_sec)
                        continue

                    self._log.info("RTSP connected %s", safe_url)
                    read_fails = 0
                    open_fails = 0

                ok, frame = cap.read()
                if not ok or frame is None:
                    read_fails += 1
                    if self._subnets_changed() or read_fails >= 5:
                        safe_url = self._safe_url(self._current_ip or "unknown", self._current_stream)
                        self._log.warning("RTSP read dropped (%d failures) on %s; reconnecting", read_fails, safe_url)
                        cap.release()
                        cap = None
                        read_fails = 0
                        with self._lock:
                            self._current_ip = None
                            self._current_stream = self._primary_stream
                        self._stop.wait(self._reconnect_sec)
                    else:
                        time.sleep(0.05)
                    continue

                read_fails = 0
                now = time.monotonic()
                now_ms = int(time.time() * 1000)
                with self._lock:
                    self._frame = frame
                    self._seq += 1
                    self._last_ts = now
                    self._last_epoch_ms = now_ms
            except Exception:
                self._log.exception("RTSP reader loop error; retrying")
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                read_fails = 0
                open_fails = 0
                with self._lock:
                    self._current_ip = None
                self._stop.wait(self._reconnect_sec)

        if cap is not None:
            cap.release()


def save_snapshot_atomic(path: Path, image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.tmp{path.suffix}")
    if cv2.imwrite(str(tmp), image):
        os.replace(tmp, path)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default="192.168.8.16")
    ap.add_argument("--mac", default="8C-86-DD-60-66-A5")
    ap.add_argument("--subnet", default="192.168.8.0/24")
    ap.add_argument("--port", type=int, default=554)
    ap.add_argument("--stream", default="stream1")
    ap.add_argument("--fallback-stream", default="stream2")
    ap.add_argument("--env", default=str(BASE_DIR / ".env"))
    ap.add_argument(
        "--weights",
        default=str(BASE_DIR / "Machine-Learning-COSTMOSYS-YOLO26n" / "weights" / "yolo26n_640_s0_best.pt"),
    )
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--person-conf", type=float, default=0.5)
    ap.add_argument("--fps", type=float, default=5.0)
    ap.add_argument("--threads", type=int, default=3)
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--snapshot-interval", type=float, default=30.0)
    ap.add_argument("--log-dir", default=str(BASE_DIR / "logs"))
    ap.add_argument("--snapshot-path", default=str(BASE_DIR / "snapshots" / "latest.jpg"))
    ap.add_argument("--dataset-dir", default=str(BASE_DIR / "dataset"))
    ap.add_argument("--dataset-interval", type=float, default=300.0)
    ap.add_argument("--firebase-interval", type=float, default=60.0)
    ap.add_argument("--zone", default="Kamera_Kandang")
    ap.add_argument("--no-firebase", action="store_true")
    ap.add_argument("--viewer-hosts", default="127.0.0.1,100.65.15.86")
    ap.add_argument("--viewer-port", type=int, default=8090)
    ap.add_argument("--stream-fps", type=float, default=15.0)
    ap.add_argument("--public-fps", type=float, default=DEFAULT_PUBLIC_FPS)
    ap.add_argument("--public-quality", type=int, default=50)
    ap.add_argument("--max-public-viewers", type=int, default=DEFAULT_MAX_PUBLIC_VIEWERS)
    ap.add_argument("--firebase-project-id", default="smartcow-de25f")
    ap.add_argument("--no-viewer", action="store_true")
    ap.add_argument("--stall-zones", default=str(BASE_DIR / "stall_zones.json"))
    ap.add_argument("--watchdog-sec", type=float, default=120.0)
    ap.add_argument("--max-iters", type=int, default=0)
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    env = load_env(Path(args.env))
    user = env.get("TAPO_USERNAME", "")
    password = env.get("TAPO_PASSWORD", "")
    if not user or not password:
        print("Missing TAPO_USERNAME or TAPO_PASSWORD in env file", file=sys.stderr)
        return 2

    log_dir = Path(args.log_dir)
    service_log = setup_logger(
        "costmosys.service",
        log_dir / "service.log",
        max_bytes=5 * 1024 * 1024,
        backups=3,
        fmt="%(asctime)s %(levelname)s %(message)s",
    )
    det_log = setup_logger(
        "costmosys.detections",
        log_dir / "detections.jsonl",
        max_bytes=10 * 1024 * 1024,
        backups=5,
        fmt="%(message)s",
    )

    stop_event = threading.Event()

    def _on_signal(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    torch.set_num_threads(args.threads)
    weights_path = Path(args.weights)
    weights_sha256 = file_sha256(weights_path)
    model = YOLO(str(weights_path))
    names = {int(k): str(v) for k, v in model.names.items()}
    class_keys = ["cow_standing", "cow_lying", "person"]

    zones_path = Path(args.stall_zones)
    stall_zones = load_stall_zones(zones_path) if zones_path.is_file() else []
    stall_tracker = StallTracker(stall_zones) if stall_zones else None

    live_state = LiveState(max_public_viewers=args.max_public_viewers, public_fps=args.public_fps)
    publisher = None
    agg = None
    fb_url = env.get("FIREBASE_DATABASE_URL", "").strip()
    fb_secret = env.get("FIREBASE_DATABASE_SECRET", "").strip()
    fb_device = env.get("FIREBASE_DEVICE_ID", "cow-sprinkler-01").strip() or "cow-sprinkler-01"
    if not args.no_firebase and fb_url and fb_secret:
        publisher = FirebaseHerdPublisher(fb_url, fb_secret, fb_device, service_log, on_status=live_state.update_fb)
        publisher.start()
        agg = HerdAggregator(
            weights_name=weights_path.name,
            weights_sha256=weights_sha256,
            model_names={str(k): v for k, v in names.items()},
            conf=args.conf,
            imgsz=args.imgsz,
            every_s=round(1.0 / max(args.fps, 0.1), 2),
            window_sec=args.firebase_interval,
            zone_name=args.zone,
            stall_zones=stall_zones,
        )

    reader = RtspReader(
        user=user,
        password=password,
        preferred_ip=args.ip,
        mac=args.mac,
        subnet=args.subnet,
        port=args.port,
        primary_stream=args.stream,
        fallback_stream=args.fallback_stream,
        service_log=service_log,
        scan_cidr=env.get("CAMERA_SCAN_CIDR", ""),
    )
    reader.start()

    viewer = None
    if not args.no_viewer:
        hosts = [h.strip() for h in args.viewer_hosts.split(",") if h.strip()]
        if hosts:
            verifier = FirebaseTokenVerifier(args.firebase_project_id)
            ota_bridge = OtaBridge(
                ota_password=env.get("ESP_OTA_PASSWORD") or env.get("OTA_PASSWORD", ""),
                esp_right_ip=env.get("ESP_RIGHT_IP", ""),
                esp_right_mac=env.get("ESP_RIGHT_MAC", DEFAULT_ESP_RIGHT_MAC),
                lan_port=int(env.get("OTA_LAN_PORT", "8091") or "8091"),
                wifi_ssid=env.get("OTA_WIFI_SSID", ""),
                wifi_pass=env.get("OTA_WIFI_PASS", ""),
                firebase_db_url=fb_url,
                firebase_db_secret=fb_secret,
                service_log=service_log,
            )
            viewer = LiveViewerServer(
                hosts=hosts,
                port=args.viewer_port,
                state=live_state,
                latest_frame_fn=reader.latest,
                service_log=service_log,
                verifier=verifier,
                latest_frame_epoch_fn=reader.latest_epoch_ms,
                tailnet_fps=args.stream_fps,
                public_fps=args.public_fps,
                public_quality=args.public_quality,
                stall_zones=stall_zones,
                ota_bridge=ota_bridge,
            )
            viewer.start()

    proc = psutil.Process()
    proc.cpu_percent(interval=None)
    psutil.cpu_percent(interval=None)

    period = 1.0 / max(args.fps, 0.1)
    last_seq = -1
    last_infer_ts = 0.0
    last_snap_ts = 0.0
    last_dataset_ts = 0.0
    start_mono = time.monotonic()
    last_frame_mono: float | None = None
    snapshot_path = Path(args.snapshot_path)
    iters = 0

    service_log.info(
        "Inference service started pid=%d mac=%s stream=%s fallback=%s imgsz=%d fps=%.2f threads=%d device=%s",
        os.getpid(),
        args.mac,
        args.stream,
        args.fallback_stream,
        args.imgsz,
        args.fps,
        args.threads,
        args.device,
    )

    try:
        while not stop_event.is_set():
            tick_start = time.monotonic()
            seq, frame_ts, frame, active_ip, active_stream = reader.latest()
            if frame is None or seq == last_seq or (tick_start - frame_ts) > 10.0:
                if publisher and agg and (tick_start - agg.start_mono) >= agg.window_sec:
                    flushed = agg.flush(tick_start, int(time.time() * 1000))
                    if flushed:
                        publisher.enqueue(*flushed)
                ref_mono = last_frame_mono if last_frame_mono is not None else start_mono
                if args.watchdog_sec > 0 and (tick_start - ref_mono) >= args.watchdog_sec:
                    service_log.error("Watchdog timeout: no frames for %.1fs; exiting", tick_start - ref_mono)
                    return 1
                stop_event.wait(0.2)
                continue

            t0 = time.perf_counter()
            res = model.track(
                source=frame,
                imgsz=args.imgsz,
                conf=args.conf,
                device=args.device,
                persist=True,
                tracker="bytetrack.yaml",
                verbose=False,
            )[0]
            infer_ms = (time.perf_counter() - t0) * 1000.0
            last_seq = seq

            counts = {k: 0 for k in class_keys}
            cow_confs: list[float] = []
            boxes: list[tuple[int, int, int, int, int | None, str, float]] = []
            track_ids: list[int] = []
            if res.boxes is not None and res.boxes.cls is not None:
                cls_list = res.boxes.cls.tolist()
                conf_list = res.boxes.conf.tolist() if res.boxes.conf is not None else [0.0] * len(cls_list)
                xyxy_list = res.boxes.xyxy.tolist() if res.boxes.xyxy is not None else []
                id_list = res.boxes.id.tolist() if res.boxes.id is not None else [None] * len(cls_list)
                for idx, (cls_idx, box_conf, raw_tid) in enumerate(zip(cls_list, conf_list, id_list)):
                    label = names.get(int(cls_idx), str(int(cls_idx)))
                    if label == "person" and box_conf < args.person_conf:
                        continue
                    counts[label] = counts.get(label, 0) + 1
                    tid = int(raw_tid) if raw_tid is not None else None
                    if tid is not None:
                        track_ids.append(tid)
                    if label in ("cow_standing", "cow_lying"):
                        cow_confs.append(float(box_conf))
                    if idx < len(xyxy_list):
                        x1, y1, x2, y2 = [int(round(v)) for v in xyxy_list[idx]]
                        boxes.append((x1, y1, x2, y2, tid, label, float(box_conf)))

            h, w = frame.shape[:2]
            now_mono = time.monotonic()
            now_epoch_ms = int(time.time() * 1000)
            last_frame_mono = now_mono

            stall_postures: dict[str, str] = {}
            unassigned_postures: list[str] = []
            labeled_boxes: list[tuple] = list(boxes)
            if stall_tracker:
                stall_postures, unassigned_postures, box_labels = stall_tracker.observe(boxes, now_epoch_ms)
                labeled_boxes = [(*b, box_labels.get(idx)) for idx, b in enumerate(boxes)]
            fps_achieved = 0.0 if last_infer_ts == 0.0 else 1.0 / max(now_mono - last_infer_ts, 1e-6)
            last_infer_ts = now_mono

            proc_cpu_pct = proc.cpu_percent(interval=None)
            sys_cpu_pct = psutil.cpu_percent(interval=None)
            sys_ram_pct = psutil.virtual_memory().percent
            ram_mb = proc.memory_info().rss / (1024.0 * 1024.0)

            record = {
                "ts": datetime.now(WIB).isoformat(timespec="seconds"),
                "ip": active_ip,
                "stream": active_stream,
                "frame_w": int(w),
                "frame_h": int(h),
                "cow_standing": counts.get("cow_standing", 0),
                "cow_lying": counts.get("cow_lying", 0),
                "person": counts.get("person", 0),
                "total": int(sum(counts.values())),
                "track_ids": sorted(track_ids),
                "infer_ms": round(infer_ms, 1),
                "fps": round(fps_achieved, 2),
                "proc_cpu_pct": round(proc_cpu_pct, 1),
                "sys_cpu_pct": round(sys_cpu_pct, 1),
                "ram_mb": round(ram_mb, 1),
                "sys_ram_pct": round(sys_ram_pct, 1),
            }
            det_log.info(json.dumps(record, separators=(",", ":")))
            live_state.update_frame_ts(now_epoch_ms)
            live_state.update_tracks(labeled_boxes, int(w), int(h), record, stalls=stall_postures)

            if publisher and agg:
                for day_key, run_id, payload in agg.add_sample(
                    now_mono,
                    now_epoch_ms,
                    active_stream,
                    counts.get("cow_standing", 0),
                    counts.get("cow_lying", 0),
                    counts.get("person", 0),
                    cow_confs,
                    stall_postures=stall_postures,
                    unassigned_postures=unassigned_postures,
                ):
                    publisher.enqueue(day_key, run_id, payload)

            if args.dataset_interval > 0 and (last_dataset_ts == 0.0 or (now_mono - last_dataset_ts) >= args.dataset_interval):
                stamp = datetime.now()
                save_snapshot_atomic(Path(args.dataset_dir) / stamp.strftime("%Y%m%d") / f"{stamp:%Y%m%d_%H%M%S}.jpg", frame)
                last_dataset_ts = now_mono

            if last_snap_ts == 0.0 or (now_mono - last_snap_ts) >= args.snapshot_interval:
                annotated = draw_tracks(frame.copy(), labeled_boxes, int(w), int(h), stall_zones=stall_zones)
                save_snapshot_atomic(snapshot_path, annotated)
                last_snap_ts = now_mono

            iters += 1
            if args.max_iters > 0 and iters >= args.max_iters:
                break

            sleep_for = period - (time.monotonic() - tick_start)
            if sleep_for > 0:
                stop_event.wait(sleep_for)
    except Exception:
        service_log.exception("Unhandled error in inference service")
        return 1
    finally:
        if viewer:
            viewer.stop()
        if publisher and agg:
            flushed = agg.flush(time.monotonic(), int(time.time() * 1000))
            if flushed:
                publisher.enqueue(*flushed)
            publisher.stop()
        reader.stop()
        service_log.info("Inference service stopped pid=%d", os.getpid())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
