import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse

import cv2
import google.auth.transport.requests
from google.oauth2 import id_token

ALLOWED_ORIGINS = frozenset(
    {
        "https://costmosys.web.app",
        "https://costmosys.firebaseapp.com",
        "https://smartcow-de25f.web.app",
        "https://smartcow-de25f.firebaseapp.com",
        "http://127.0.0.1:8766",
    }
)

CLASS_COLORS = {
    "cow_standing": (220, 190, 40),
    "cow_lying": (50, 175, 250),
    "person": (70, 85, 240),
}

HTML_PAGE = """<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>COSTMOSYS Live YOLO26n</title>
<style>
  :root { color-scheme: dark; --bg:#0d131d; --card:#151e2c; --border:#243247; --fg:#e8eef7; --muted:#93a4bd; --ok:#3dd68c; --warn:#f5b747; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--bg); color:var(--fg); font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; padding:16px; }
  .wrap { max-width:1120px; margin:0 auto; display:grid; gap:14px; }
  header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; }
  h1 { font-size:18px; font-weight:600; letter-spacing:.2px; }
  .pill { font-size:12px; padding:4px 10px; border-radius:999px; background:var(--card); border:1px solid var(--border); color:var(--muted); }
  .pill.ok { color:var(--ok); border-color:rgba(61,214,140,.35); }
  .stage { background:#06090f; border:1px solid var(--border); border-radius:10px; overflow:hidden; aspect-ratio:16/9; display:flex; align-items:center; justify-content:center; }
  .stage img { width:100%; height:100%; object-fit:contain; display:block; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }
  .k { font-size:12px; color:var(--muted); margin-bottom:4px; }
  .v { font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; }
  .sub { font-size:12px; color:var(--muted); margin-top:4px; word-break:break-word; }
</style>
</head>
<body>
<main class="wrap">
  <header>
    <h1>COSTMOSYS · Live Tracking YOLO26n</h1>
    <span id="camPill" class="pill">Menghubungkan…</span>
  </header>
  <section class="stage">
    <img id="stream" src="/stream.mjpg" alt="COSTMOSYS Live Stream">
  </section>
  <section class="grid">
    <article class="card"><div class="k">Sapi Berdiri</div><div id="standing" class="v">-</div><div class="sub" id="ids">ID aktif: -</div></article>
    <article class="card"><div class="k">Sapi Berbaring</div><div id="lying" class="v">-</div><div class="sub">Total terdeteksi: <span id="total">-</span></div></article>
    <article class="card"><div class="k">Orang</div><div id="person" class="v">-</div><div class="sub">Stream: <span id="streamInfo">-</span></div></article>
    <article class="card"><div class="k">Kecepatan Analisis</div><div id="fps" class="v">-</div><div class="sub">Inferensi: <span id="inferMs">-</span></div></article>
    <article class="card"><div class="k">Beban PC Kandang</div><div id="cpu" class="v">-</div><div class="sub">RAM proses: <span id="ram">-</span></div></article>
    <article class="card"><div class="k">Firebase RTDB</div><div id="fbStatus" class="v">-</div><div class="sub" id="fbDetail">Menunggu jendela 60s…</div></article>
  </section>
</main>
<script>
async function poll() {
  try {
    const r = await fetch('/stats.json', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('standing').textContent = d.cow_standing ?? '-';
    document.getElementById('lying').textContent = d.cow_lying ?? '-';
    document.getElementById('person').textContent = d.person ?? '-';
    document.getElementById('total').textContent = d.total ?? '-';
    document.getElementById('ids').textContent = 'ID aktif: ' + (d.track_ids && d.track_ids.length ? d.track_ids.join(', ') : '-');
    document.getElementById('fps').textContent = d.fps != null ? d.fps.toFixed(2) + ' FPS' : '-';
    document.getElementById('inferMs').textContent = d.infer_ms != null ? d.infer_ms.toFixed(1) + ' ms' : '-';
    document.getElementById('cpu').textContent = d.sys_cpu_pct != null ? d.sys_cpu_pct.toFixed(1) + '%' : '-';
    document.getElementById('ram').textContent = d.ram_mb != null ? d.ram_mb.toFixed(0) + ' MB' : '-';
    document.getElementById('streamInfo').textContent = (d.ip || '-') + '/' + (d.stream || '-');
    const pill = document.getElementById('camPill');
    pill.textContent = (d.ip ? 'LIVE · ' + d.ip + '/' + d.stream : 'Menunggu kamera…') + ' · ' + (d.ts || '');
    pill.className = d.ip ? 'pill ok' : 'pill';
    const fb = d.fb || {};
    document.getElementById('fbStatus').textContent = fb.status != null ? 'HTTP ' + fb.status : (fb.error || 'Pending');
    document.getElementById('fbDetail').textContent = fb.last_ts ? (fb.last_ts + ' · ' + (fb.path || '')) : 'Menunggu jendela 60s…';
  } catch {}
}
poll();
setInterval(poll, 1000);
</script>
</body>
</html>
"""


class CachedGoogleRequest(google.auth.transport.requests.Request):
    def __init__(self) -> None:
        super().__init__()
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[float, object]] = {}

    def __call__(self, url, method="GET", body=None, headers=None, timeout=10, **kwargs):
        if method == "GET" and body is None:
            now = time.monotonic()
            with self._cache_lock:
                entry = self._cache.get(url)
                if entry and now < entry[0]:
                    return entry[1]
        resp = super().__call__(url, method=method, body=body, headers=headers, timeout=timeout, **kwargs)
        if method == "GET" and body is None and getattr(resp, "status", 0) == 200:
            cc = str(resp.headers.get("cache-control", "") or "")
            m = re.search(r"max-age=(\d+)", cc)
            ttl = min(max(int(m.group(1)), 60), 21600) if m else 300
            with self._cache_lock:
                self._cache[url] = (time.monotonic() + ttl, resp)
        return resp


class FirebaseTokenVerifier:
    def __init__(self, project_id: str, request=None) -> None:
        self._project_id = project_id
        self._expected_iss = f"https://securetoken.google.com/{project_id}"
        self._request = request if request is not None else CachedGoogleRequest()

    def verify(self, token: str) -> dict:
        claims = id_token.verify_firebase_token(token, self._request, audience=self._project_id)
        if claims.get("aud") != self._project_id or claims.get("iss") != self._expected_iss:
            raise ValueError("Invalid audience or issuer")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or time.time() >= float(exp):
            raise ValueError("Token expired")
        if not claims.get("sub"):
            raise ValueError("Missing subject")
        return claims


def draw_tracks(frame, boxes: list[tuple], src_w: int, src_h: int, stall_zones: list | None = None):
    h, w = frame.shape[:2]
    sx = w / src_w if src_w > 0 else 1.0
    sy = h / src_h if src_h > 0 else 1.0
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = 0.55 if w <= 1100 else 0.7
    thick = 2
    if stall_zones:
        import numpy as np
        for z in stall_zones:
            pts = np.array([[int(round(px * sx)), int(round(py * sy))] for px, py in z.polygon], dtype=np.int32)
            cv2.polylines(frame, [pts], True, (110, 140, 150), 1, cv2.LINE_AA)
    for box in boxes:
        x1, y1, x2, y2, tid, label, conf = box[:7]
        display_label = box[7] if len(box) > 7 and box[7] else None
        bx1 = max(0, min(w - 1, int(round(x1 * sx))))
        by1 = max(0, min(h - 1, int(round(y1 * sy))))
        bx2 = max(0, min(w - 1, int(round(x2 * sx))))
        by2 = max(0, min(h - 1, int(round(y2 * sy))))
        color = CLASS_COLORS.get(label, (180, 220, 100))
        cv2.rectangle(frame, (bx1, by1), (bx2, by2), color, thick)
        if display_label:
            text = f"{display_label} {conf:.2f}"
        elif tid is not None:
            text = f"{tid} {label} {conf:.2f}"
        else:
            text = f"{label} {conf:.2f}"
        (tw, th), base = cv2.getTextSize(text, font, scale, 1)
        ty = max(th + 6, by1)
        cv2.rectangle(frame, (bx1, ty - th - 6), (min(w, bx1 + tw + 6), ty + base - 2), color, -1)
        cv2.putText(frame, text, (bx1 + 3, ty - 3), font, scale, (10, 14, 20), 1, cv2.LINE_AA)
    return frame


STREAM_WRITE_TIMEOUT_S = 10.0
STREAM_RESEND_INTERVAL_S = 2.0
DEFAULT_MAX_PUBLIC_VIEWERS = 3
DEFAULT_PUBLIC_FPS = 10.0


class JpegChannel:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jpeg: bytes | None = None
        self._seq = 0
        self._clients = 0

    def publish(self, data: bytes) -> None:
        with self._cond:
            self._jpeg = data
            self._seq += 1
            self._cond.notify_all()

    def wait(self, last_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._seq, self._jpeg

    def try_acquire(self, max_clients: int | None = None) -> bool:
        with self._lock:
            if max_clients is not None and self._clients >= max_clients:
                return False
            self._clients += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._clients = max(0, self._clients - 1)

    def client_count(self) -> int:
        with self._lock:
            return self._clients


class LiveState:
    def __init__(self, max_public_viewers: int = DEFAULT_MAX_PUBLIC_VIEWERS, public_fps: float = DEFAULT_PUBLIC_FPS) -> None:
        self._lock = threading.Lock()
        self._boxes: list[tuple[int, int, int, int, int | None, str, float]] = []
        self._src_w = 0
        self._src_h = 0
        self._stats: dict = {"fb": {"status": None, "last_ts": None, "last_ts_ms": None, "path": None, "error": None}}
        self._stalls: dict[str, str] = {}
        self._last_frame_epoch_ms = 0
        self._public_fps = public_fps
        self._max_public_viewers = max_public_viewers
        self.tailnet_stream = JpegChannel()
        self.public_stream = JpegChannel()

    def update_tracks(
        self,
        boxes: list[tuple[int, int, int, int, int | None, str, float]],
        src_w: int,
        src_h: int,
        stats: dict,
        stalls: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            self._boxes = boxes
            self._src_w = src_w
            self._src_h = src_h
            fb = self._stats.get("fb", {})
            merged = dict(stats)
            merged["fb"] = fb
            self._stats = merged
            self._stalls = dict(stalls) if stalls else {}

    def update_frame_ts(self, epoch_ms: int) -> None:
        with self._lock:
            if epoch_ms > self._last_frame_epoch_ms:
                self._last_frame_epoch_ms = epoch_ms

    def update_fb(self, fb_status: dict) -> None:
        with self._lock:
            self._stats["fb"] = dict(fb_status)

    def snapshot_overlay(self) -> tuple[list[tuple[int, int, int, int, int | None, str, float]], int, int]:
        with self._lock:
            return list(self._boxes), self._src_w, self._src_h

    def get_stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    def get_public_status(self, last_frame_epoch_ms: int = 0) -> dict:
        with self._lock:
            stats = dict(self._stats)
            stalls = dict(self._stalls)
            frame_ms = max(self._last_frame_epoch_ms, last_frame_epoch_ms)
        now_ms = int(time.time() * 1000)
        connected = bool(stats.get("ip")) and frame_ms > 0 and (now_ms - frame_ms) < 10000
        fb = stats.get("fb") or {}
        return {
            "ok": connected,
            "fps": round(self._public_fps, 2),
            "analysedFps": round(float(stats.get("fps") or 0.0), 2),
            "counts": {
                "cow_standing": int(stats.get("cow_standing") or 0),
                "cow_lying": int(stats.get("cow_lying") or 0),
                "person": int(stats.get("person") or 0),
            },
            "stalls": stalls,
            "cameraConnected": connected,
            "lastFrameTs": int(frame_ms),
            "viewers": self.public_stream.client_count(),
            "maxViewers": self._max_public_viewers,
            "lastFirebaseWrite": {
                "status": fb.get("status"),
                "ts": fb.get("last_ts_ms"),
            },
        }

    def max_public_viewers(self) -> int:
        return self._max_public_viewers


class _ReuseServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_handler(
    state: LiveState,
    verifier: FirebaseTokenVerifier,
    latest_frame_epoch_fn: Callable[[], int],
    ota_bridge=None,
):
    html_bytes = HTML_PAGE.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _send_cors_headers(self) -> None:
            origin = self.headers.get("Origin", "")
            if origin in ALLOWED_ORIGINS:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Firmware-Name")

        def _send_json(self, code: int, payload: dict, cors: bool = False) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if cors:
                self._send_cors_headers()
            self.end_headers()
            self.wfile.write(body)

        def _extract_token(self, parsed) -> str:
            qs = parse_qs(parsed.query, keep_blank_values=False)
            vals = qs.get("token")
            if vals and vals[0]:
                return vals[0].strip()
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return ""

        def _stream_channel(self, channel: JpegChannel, cors: bool = False, exp_epoch: float | None = None) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            if cors:
                self._send_cors_headers()
            self.end_headers()
            self.connection.settimeout(STREAM_WRITE_TIMEOUT_S)
            last_seq = 0
            last_sent = 0.0
            try:
                while True:
                    if exp_epoch is not None and time.time() >= exp_epoch:
                        break
                    seq, jpg = channel.wait(last_seq, timeout=1.0)
                    if jpg is None:
                        continue
                    sent_at = time.monotonic()
                    if seq == last_seq and sent_at - last_sent < STREAM_RESEND_INTERVAL_S:
                        continue
                    last_seq = seq
                    last_sent = sent_at
                    hdr = (
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(jpg)).encode("ascii")
                        + b"\r\n\r\n"
                    )
                    self.wfile.write(hdr)
                    self.wfile.write(jpg)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

        def _require_admin(self, parsed):
            token = self._extract_token(parsed)
            if not token:
                self._send_json(401, {"error": "unauthorized", "message": "Sesi login tidak valid."}, cors=True)
                return None
            try:
                claims = verifier.verify(token)
            except Exception:
                self._send_json(401, {"error": "unauthorized", "message": "Sesi login tidak valid atau kedaluwarsa."}, cors=True)
                return None
            if ota_bridge is None:
                self._send_json(503, {"error": "ota_unavailable", "message": "Bridge OTA belum aktif di PC kandang."}, cors=True)
                return None
            if not ota_bridge.is_admin(str(claims.get("sub") or "")):
                self._send_json(403, {"error": "forbidden", "message": "Hanya akun Admin yang diizinkan mengunggah firmware OTA."}, cors=True)
                return None
            return claims

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path not in ("/live/ota/right", "/live/ota/left"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            claims = self._require_admin(parsed)
            if claims is None:
                return
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid_length", "message": "Header Content-Length tidak valid."}, cors=True)
                return
            if content_length <= 0:
                self._send_json(400, {"error": "empty_body", "message": "File firmware kosong."}, cors=True)
                return
            if content_length > 2 * 1024 * 1024:
                self._send_json(413, {"error": "payload_too_large", "message": "Ukuran file melebihi batas 2 MB."}, cors=True)
                return
            try:
                data = self.rfile.read(content_length)
            except OSError:
                self._send_json(400, {"error": "read_error", "message": "Gagal membaca body upload."}, cors=True)
                return
            target = "right" if path == "/live/ota/right" else "left"
            filename = self.headers.get("X-Firmware-Name", "") or f"esp-{target}.bin"
            code, payload = ota_bridge.upload(target, data, filename=filename)
            self._send_json(code, payload, cors=True)

        def do_OPTIONS(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/live/"):
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._send_cors_headers()
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if path == "/stats.json":
                self._send_json(200, state.get_stats(), cors=False)
                return

            if path == "/stream.mjpg":
                state.tailnet_stream.try_acquire(max_clients=None)
                try:
                    self._stream_channel(state.tailnet_stream, cors=False, exp_epoch=None)
                finally:
                    state.tailnet_stream.release()
                return

            if path == "/live/ota/status":
                claims = self._require_admin(parsed)
                if claims is None:
                    return
                self._send_json(200, ota_bridge.get_status(), cors=True)
                return

            if path in ("/live/status.json", "/live/stream.mjpg"):
                token = self._extract_token(parsed)
                if not token:
                    self._send_json(401, {"error": "unauthorized"}, cors=True)
                    return
                try:
                    claims = verifier.verify(token)
                except Exception:
                    self._send_json(401, {"error": "unauthorized"}, cors=True)
                    return

                if path == "/live/status.json":
                    self._send_json(200, state.get_public_status(latest_frame_epoch_fn()), cors=True)
                    return

                if not state.public_stream.try_acquire(max_clients=state.max_public_viewers()):
                    self._send_json(
                        503,
                        {
                            "error": "busy",
                            "reason": "viewer_limit_reached",
                            "viewers": state.public_stream.client_count(),
                            "maxViewers": state.max_public_viewers(),
                        },
                        cors=True,
                    )
                    return
                try:
                    self._stream_channel(
                        state.public_stream,
                        cors=True,
                        exp_epoch=float(claims["exp"]),
                    )
                finally:
                    state.public_stream.release()
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


class LiveViewerServer:
    def __init__(
        self,
        hosts: list[str],
        port: int,
        state: LiveState,
        latest_frame_fn: Callable[[], tuple[int, float, object | None, str, str]],
        service_log: logging.Logger,
        verifier: FirebaseTokenVerifier,
        latest_frame_epoch_fn: Callable[[], int] = lambda: 0,
        tailnet_fps: float = 15.0,
        tailnet_quality: int = 80,
        public_fps: float = DEFAULT_PUBLIC_FPS,
        public_quality: int = 50,
        max_width: int = 960,
        stall_zones: list | None = None,
        ota_bridge=None,
    ) -> None:
        self._hosts = hosts
        self._port = port
        self._state = state
        self._latest_frame = latest_frame_fn
        self._log = service_log
        self._tailnet_period = 1.0 / max(tailnet_fps, 1.0)
        self._tailnet_quality = tailnet_quality
        self._public_period = 1.0 / max(public_fps, 0.5)
        self._public_quality = public_quality
        self._max_width = max_width
        self._stall_zones = list(stall_zones or [])
        self._stop = threading.Event()
        self._servers: dict[str, ThreadingHTTPServer] = {}
        self._handler_cls = _make_handler(state, verifier, latest_frame_epoch_fn, ota_bridge=ota_bridge)
        self._bind_thread = threading.Thread(target=self._bind_loop, daemon=True)
        self._render_thread = threading.Thread(target=self._render_loop, daemon=True)

    def start(self) -> None:
        self._try_bind_all()
        self._bind_thread.start()
        self._render_thread.start()

    def stop(self) -> None:
        self._stop.set()
        for srv in list(self._servers.values()):
            try:
                srv.shutdown()
                srv.server_close()
            except OSError:
                pass
        self._servers.clear()
        self._bind_thread.join(timeout=2.0)
        self._render_thread.join(timeout=2.0)

    def _try_bind_all(self) -> None:
        for host in self._hosts:
            if host in self._servers:
                continue
            try:
                srv = _ReuseServer((host, self._port), self._handler_cls)
            except OSError as err:
                self._log.warning("Live viewer bind deferred host=%s port=%d err=%s", host, self._port, err)
                continue
            self._servers[host] = srv
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self._log.info("Live viewer listening http://%s:%d/", host, self._port)

    def _bind_loop(self) -> None:
        while not self._stop.is_set() and len(self._servers) < len(self._hosts):
            if self._stop.wait(5.0):
                break
            self._try_bind_all()

    def _render_annotated(self, frame):
        h, w = frame.shape[:2]
        if self._max_width > 0 and w > self._max_width:
            nh = max(1, int(round(h * (self._max_width / w))))
            disp = cv2.resize(frame, (self._max_width, nh), interpolation=cv2.INTER_LINEAR)
        else:
            disp = frame.copy()
        boxes, src_w, src_h = self._state.snapshot_overlay()
        if boxes or self._stall_zones:
            draw_tracks(disp, boxes, src_w or w, src_h or h, stall_zones=self._stall_zones)
        return disp

    def _render_loop(self) -> None:
        last_tailnet_seq = -1
        last_public_seq = -1
        next_tailnet_ts = 0.0
        next_public_ts = 0.0
        while not self._stop.is_set():
            need_tailnet = self._state.tailnet_stream.client_count() > 0
            need_public = self._state.public_stream.client_count() > 0
            if not need_tailnet and not need_public:
                self._stop.wait(0.15)
                continue

            now = time.monotonic()
            due_tailnet = need_tailnet and now >= next_tailnet_ts
            due_public = need_public and now >= next_public_ts
            if not due_tailnet and not due_public:
                waits = []
                if need_tailnet:
                    waits.append(max(0.01, next_tailnet_ts - now))
                if need_public:
                    waits.append(max(0.01, next_public_ts - now))
                self._stop.wait(min(waits))
                continue

            seq, _, frame, _, _ = self._latest_frame()
            if frame is None:
                self._stop.wait(0.05)
                continue

            disp = None
            if due_tailnet and seq != last_tailnet_seq:
                last_tailnet_seq = seq
                next_tailnet_ts = now + self._tailnet_period
                disp = self._render_annotated(frame)
                ok, buf = cv2.imencode(".jpg", disp, [int(cv2.IMWRITE_JPEG_QUALITY), self._tailnet_quality])
                if ok:
                    self._state.tailnet_stream.publish(buf.tobytes())

            if due_public and seq != last_public_seq:
                last_public_seq = seq
                next_public_ts = now + self._public_period
                if disp is None:
                    disp = self._render_annotated(frame)
                ok, buf = cv2.imencode(".jpg", disp, [int(cv2.IMWRITE_JPEG_QUALITY), self._public_quality])
                if ok:
                    self._state.public_stream.publish(buf.tobytes())
