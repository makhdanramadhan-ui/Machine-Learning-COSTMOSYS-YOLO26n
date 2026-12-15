import argparse
import http.client
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

DEFAULT_ESP_RIGHT_MAC = "68:09:47:4C:EA:24"
MIN_FIRMWARE_BYTES = 65536
MAX_FIRMWARE_BYTES = 2 * 1024 * 1024
ESP32_IMAGE_MAGIC = 0xE9
LEFT_OTA_SERVE_TTL_SEC = 180.0
LEFT_OTA_POST_DOWNLOAD_GRACE_SEC = 10.0


def normalize_mac(mac: str) -> str:
    return re.sub(r"[^0-9a-f]", "", (mac or "").lower())


def validate_firmware_bin(data: bytes) -> str | None:
    if not data:
        return "File firmware kosong."
    if len(data) < MIN_FIRMWARE_BYTES:
        return f"Ukuran file terlalu kecil ({len(data)} byte). Pastikan memilih file .bin hasil compile ESP32."
    if len(data) > MAX_FIRMWARE_BYTES:
        return f"Ukuran file melebihi batas 2 MB ({len(data)} byte)."
    if data[0] != ESP32_IMAGE_MAGIC:
        return "Header file tidak valid (bukan binary ESP32 berawalan 0xE9)."
    return None


def parse_arp_mac_map() -> dict[str, str]:
    try:
        out = subprocess.check_output(["arp", "-a"], text=True, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    mapping: dict[str, str] = {}
    for line in out.splitlines():
        m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?:[-:][0-9a-fA-F]{2}){5})", line)
        if m:
            mapping[normalize_mac(m.group(2))] = m.group(1)
    return mapping


def detect_lan_ip_for_target(target_ip: str) -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_ip, 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        return None
    return None


def build_multipart_firmware(data: bytes, filename: str = "firmware.bin") -> tuple[bytes, str]:
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "firmware.bin")
    if not safe_name.lower().endswith(".bin"):
        safe_name += ".bin"
    boundary = "----COSTMOSYSOTA" + secrets.token_hex(12)
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="firmware"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


def _http_post_raw(
    host: str,
    port: int,
    path: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float = 90.0,
) -> tuple[int, str]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        req_headers = {"Content-Length": str(len(body)), "Connection": "close"}
        req_headers.update(headers)
        conn.request("POST", path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, raw
    finally:
        conn.close()


class _OneShotBinServer:
    def __init__(self, bind_ip: str, preferred_port: int, data: bytes, log: logging.Logger | None = None) -> None:
        self._data = data
        self._token = secrets.token_urlsafe(12) + ".bin"
        self._log = log
        self._downloaded = threading.Event()
        self._stop = threading.Event()
        self._server = self._bind(bind_ip, preferred_port)
        self.port = int(self._server.server_address[1])
        self.url = f"http://{bind_ip}:{self.port}/{self._token}"
        self._thread = threading.Thread(target=self._serve_until_done, daemon=True)

    def _bind(self, bind_ip: str, preferred_port: int) -> ThreadingHTTPServer:
        token = self._token
        payload = self._data
        downloaded = self._downloaded

        class BinHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:
                return

            def do_GET(self) -> None:
                if self.path != f"/{token}":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                    self.wfile.flush()
                    downloaded.set()
                except OSError:
                    pass

        class ReuseServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        try:
            return ReuseServer((bind_ip, preferred_port), BinHandler)
        except OSError:
            return ReuseServer((bind_ip, 0), BinHandler)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._server.shutdown()
            self._server.server_close()
        except OSError:
            pass

    def _serve_until_done(self) -> None:
        worker = threading.Thread(target=self._server.serve_forever, daemon=True)
        worker.start()
        deadline = time.monotonic() + LEFT_OTA_SERVE_TTL_SEC
        while not self._stop.is_set() and time.monotonic() < deadline:
            if self._downloaded.wait(timeout=0.5):
                if self._log:
                    self._log.info("ESP Kiri selesai mengunduh firmware %s (%d byte)", self.url, len(self._data))
                self._stop.wait(LEFT_OTA_POST_DOWNLOAD_GRACE_SEC)
                break
        self.stop()


class OtaBridge:
    def __init__(
        self,
        ota_password: str = "",
        esp_right_ip: str = "",
        esp_right_mac: str = DEFAULT_ESP_RIGHT_MAC,
        lan_port: int = 8091,
        wifi_ssid: str = "",
        wifi_pass: str = "",
        firebase_db_url: str = "",
        firebase_db_secret: str = "",
        service_log: logging.Logger | None = None,
        arp_fn: Callable[[], dict[str, str]] = parse_arp_mac_map,
        lan_ip_fn: Callable[[str], str | None] = detect_lan_ip_for_target,
        http_post_fn: Callable[[str, int, str, bytes, dict[str, str], float], tuple[int, str]] = _http_post_raw,
        admin_check_fn: Callable[[str], bool] | None = None,
    ) -> None:
        self._ota_password = (ota_password or "").strip()
        self._esp_right_ip = (esp_right_ip or "").strip()
        self._esp_right_mac = (esp_right_mac or DEFAULT_ESP_RIGHT_MAC).strip()
        self._lan_port = int(lan_port)
        self._wifi_ssid = (wifi_ssid or "").strip()
        self._wifi_pass = wifi_pass or ""
        self._firebase_db_url = (firebase_db_url or "").strip().rstrip("/")
        self._firebase_db_secret = (firebase_db_secret or "").strip()
        self._log = service_log
        self._arp_fn = arp_fn
        self._lan_ip_fn = lan_ip_fn
        self._http_post_fn = http_post_fn
        self._admin_check_fn = admin_check_fn
        self._lock = threading.Lock()
        self._active_target: str | None = None
        self._last_result: dict | None = None
        self._left_server: _OneShotBinServer | None = None

    def is_configured(self) -> bool:
        return bool(self._ota_password) and self._ota_password != "GANTI_OTA_PASSWORD"

    def is_admin(self, uid: str) -> bool:
        if not uid:
            return False
        if self._admin_check_fn is not None:
            return bool(self._admin_check_fn(uid))
        if not self._firebase_db_url or not self._firebase_db_secret:
            return False
        safe_uid = re.sub(r"[^A-Za-z0-9_-]", "", uid)
        if not safe_uid or safe_uid != uid:
            return False
        url = f"{self._firebase_db_url}/access/{safe_uid}.json?auth={self._firebase_db_secret}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError):
            return False
        return isinstance(data, dict) and data.get("role") == "admin" and data.get("enabled") is True

    def resolve_esp_right_ip(self) -> str | None:
        if self._esp_right_ip:
            return self._esp_right_ip
        mac_key = normalize_mac(self._esp_right_mac)
        if not mac_key:
            return None
        return self._arp_fn().get(mac_key)

    def get_status(self) -> dict:
        esp_ip = self.resolve_esp_right_ip()
        lan_ip = self._lan_ip_fn(esp_ip) if esp_ip else None
        return {
            "configured": self.is_configured(),
            "espRightIp": esp_ip,
            "espRightMac": self._esp_right_mac,
            "lanHostIp": lan_ip,
            "busy": self._active_target is not None,
            "activeTarget": self._active_target,
            "lastResult": dict(self._last_result) if self._last_result else None,
        }

    def upload(self, target: str, data: bytes, filename: str = "firmware.bin") -> tuple[int, dict]:
        if target not in ("right", "left"):
            return 400, {"error": "invalid_target", "message": "Target OTA harus right atau left."}
        if not self.is_configured():
            return 503, {
                "error": "ota_not_configured",
                "message": "Token OTA belum diatur di C:\\COSTMOSYS\\.env (ESP_OTA_PASSWORD).",
            }
        validation_err = validate_firmware_bin(data)
        if validation_err:
            return 400, {"error": "invalid_firmware", "message": validation_err}

        if not self._lock.acquire(blocking=False):
            return 409, {
                "error": "ota_busy",
                "message": "Proses OTA lain sedang berjalan. Tunggu hingga selesai.",
            }
        self._active_target = target
        try:
            esp_ip = self.resolve_esp_right_ip()
            if not esp_ip:
                return self._finish(
                    target,
                    503,
                    {
                        "error": "esp_not_found",
                        "message": f"ESP Kanan ({self._esp_right_mac}) tidak ditemukan di LAN kandang.",
                    },
                )
            if target == "right":
                return self._upload_right(esp_ip, data, filename)
            return self._upload_left(esp_ip, data)
        finally:
            self._active_target = None
            self._lock.release()

    def _finish(self, target: str, code: int, payload: dict) -> tuple[int, dict]:
        self._last_result = {
            "target": target,
            "ok": code == 200 and payload.get("ok") is True,
            "message": payload.get("message") or payload.get("error") or "",
            "ts": int(time.time() * 1000),
        }
        return code, payload

    def _upload_right(self, esp_ip: str, data: bytes, filename: str) -> tuple[int, dict]:
        body, content_type = build_multipart_firmware(data, filename or "espkanan.bin")
        try:
            status, raw = self._http_post_fn(
                esp_ip,
                80,
                "/api/ota",
                body,
                {"Content-Type": content_type, "X-OTA-Token": self._ota_password},
                90.0,
            )
        except OSError as err:
            return self._finish(
                "right",
                502,
                {"error": "esp_unreachable", "message": f"Gagal menghubungi ESP Kanan ({esp_ip}): {err}"},
            )
        if status == 401:
            return self._finish(
                "right",
                502,
                {"error": "esp_ota_unauthorized", "message": "Token OTA ditolak oleh ESP Kanan. Periksa ESP_OTA_PASSWORD."},
            )
        if status != 200:
            return self._finish(
                "right",
                502,
                {"error": "esp_ota_failed", "message": f"ESP Kanan mengembalikan HTTP {status}: {raw[:160]}"},
            )
        return self._finish(
            "right",
            200,
            {
                "ok": True,
                "target": "right",
                "restarting": True,
                "size": len(data),
                "espIp": esp_ip,
                "message": "Firmware ESP Kanan berhasil diunggah. Perangkat sedang restart.",
            },
        )

    def _upload_left(self, esp_ip: str, data: bytes) -> tuple[int, dict]:
        lan_ip = self._lan_ip_fn(esp_ip)
        if not lan_ip:
            return self._finish(
                "left",
                503,
                {"error": "lan_ip_unavailable", "message": "Alamat IP LAN PC kandang tidak terdeteksi."},
            )
        if self._left_server is not None:
            self._left_server.stop()
            self._left_server = None
        srv = _OneShotBinServer(lan_ip, self._lan_port, data, log=self._log)
        srv.start()
        self._left_server = srv

        cmd: dict[str, str] = {"url": srv.url}
        if self._wifi_ssid:
            cmd["ssid"] = self._wifi_ssid
            cmd["pass"] = self._wifi_pass
        body = json.dumps(cmd, separators=(",", ":")).encode("utf-8")
        try:
            status, raw = self._http_post_fn(
                esp_ip,
                80,
                "/api/ota-left",
                body,
                {"Content-Type": "application/json", "X-OTA-Token": self._ota_password},
                20.0,
            )
        except OSError as err:
            srv.stop()
            return self._finish(
                "left",
                502,
                {"error": "esp_unreachable", "message": f"Gagal mengirim perintah OTA ESP Kiri ke ESP Kanan ({esp_ip}): {err}"},
            )
        if status == 401:
            srv.stop()
            return self._finish(
                "left",
                502,
                {"error": "esp_ota_unauthorized", "message": "Token OTA ditolak oleh ESP Kanan. Periksa ESP_OTA_PASSWORD."},
            )
        if status != 200:
            srv.stop()
            return self._finish(
                "left",
                502,
                {"error": "esp_ota_left_failed", "message": f"ESP Kanan menolak perintah OTA ESP Kiri (HTTP {status}): {raw[:160]}"},
            )
        return self._finish(
            "left",
            200,
            {
                "ok": True,
                "target": "left",
                "queued": True,
                "size": len(data),
                "espIp": esp_ip,
                "serveUrl": srv.url,
                "message": "Perintah OTA ESP Kiri diterima ESP Kanan. ESP Kiri akan mengunduh firmware lewat LAN lalu restart.",
            },
        )


def _load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload firmware .bin OTA ke ESP Kanan atau ESP Kiri lewat LAN kandang.")
    parser.add_argument("--target", choices=("right", "left"), required=True)
    parser.add_argument("--bin", dest="bin_path", required=True)
    parser.add_argument("--env-file", default=str(Path(__file__).resolve().parent / ".env"))
    parser.add_argument("--esp-ip", default="")
    parser.add_argument("--esp-mac", default="")
    parser.add_argument("--ota-password", default="")
    parser.add_argument("--lan-port", type=int, default=8091)
    parser.add_argument("--wait-left-sec", type=float, default=45.0)
    args = parser.parse_args(argv)

    env = _load_dotenv(Path(args.env_file))
    password = args.ota_password or os.environ.get("ESP_OTA_PASSWORD") or env.get("ESP_OTA_PASSWORD") or env.get("OTA_PASSWORD", "")
    esp_ip = args.esp_ip or os.environ.get("ESP_RIGHT_IP") or env.get("ESP_RIGHT_IP", "")
    esp_mac = args.esp_mac or os.environ.get("ESP_RIGHT_MAC") or env.get("ESP_RIGHT_MAC", DEFAULT_ESP_RIGHT_MAC)
    bin_file = Path(args.bin_path)
    if not bin_file.is_file():
        print(json.dumps({"ok": False, "error": "file_not_found", "message": f"File tidak ditemukan: {bin_file}"}))
        return 1

    bridge = OtaBridge(
        ota_password=password,
        esp_right_ip=esp_ip,
        esp_right_mac=esp_mac,
        lan_port=args.lan_port,
        wifi_ssid=env.get("OTA_WIFI_SSID", ""),
        wifi_pass=env.get("OTA_WIFI_PASS", ""),
    )
    code, result = bridge.upload(args.target, bin_file.read_bytes(), filename=bin_file.name)
    print(json.dumps(result, ensure_ascii=False))
    if code == 200 and args.target == "left" and bridge._left_server is not None:
        srv = bridge._left_server
        if srv._downloaded.wait(timeout=max(5.0, args.wait_left_sec)):
            time.sleep(2.0)
        srv.stop()
    return 0 if code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
