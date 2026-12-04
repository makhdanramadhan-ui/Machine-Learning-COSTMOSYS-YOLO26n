import hashlib
import json
import logging
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

WIB = timezone(timedelta(hours=7))
DURATION_KEYS = ("standing", "lying", "mixed", "partial", "unobserved", "gap")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def iso_wib(epoch_ms: int) -> str:
    dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=WIB)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}+07:00"


def wib_day(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=WIB).strftime("%Y-%m-%d")


def next_wib_midnight_ms(epoch_ms: int) -> int:
    dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=WIB)
    nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp() * 1000)


def round_durations(durations: dict[str, float], window_s: float) -> dict[str, float]:
    target_total = round(window_s, 1)
    raw_total = sum(max(0.0, durations.get(k, 0.0)) for k in DURATION_KEYS)
    scaled = {}
    if raw_total > 0:
        scale = target_total / raw_total
        for k in DURATION_KEYS:
            scaled[k] = round(max(0.0, durations.get(k, 0.0)) * scale, 1)
    else:
        for k in DURATION_KEYS:
            scaled[k] = target_total if k == "gap" else 0.0
    residual = round(target_total - sum(scaled.values()), 1)
    if residual != 0.0:
        largest = max(DURATION_KEYS, key=lambda k: scaled[k])
        scaled[largest] = round(max(0.0, scaled[largest] + residual), 1)
    return scaled


class HerdAggregator:
    def __init__(
        self,
        weights_name: str,
        weights_sha256: str,
        model_names: dict[str, str],
        conf: float,
        imgsz: int,
        every_s: float,
        window_sec: float = 60.0,
        max_gap_s: float = 6.0,
        zone_name: str = "Kamera_Kandang",
        stall_zones: list | None = None,
    ) -> None:
        self.weights_name = weights_name
        self.weights_sha256 = weights_sha256
        self.model_names = model_names
        self.conf = conf
        self.imgsz = imgsz
        self.every_s = every_s
        self.window_sec = max(10.0, window_sec)
        self.max_gap_s = max_gap_s
        self.zone_name = zone_name
        self.stall_zones = list(stall_zones or [])
        self._reset(time.monotonic(), int(time.time() * 1000), "stream1")

    def _reset(self, start_mono: float, start_epoch_ms: int, stream_name: str) -> None:
        self.start_mono = start_mono
        self.start_epoch_ms = start_epoch_ms
        self.last_sample_mono = start_mono
        self.last_state: str | None = None
        self.stream_name = stream_name
        self.durations = {k: 0.0 for k in DURATION_KEYS}
        self.reasons: dict[str, float] = {}
        self.samples = 0
        self.frames_with_person = 0
        self.cows_total = 0
        self.samples_without_cow = 0
        self.cow_confs: list[float] = []
        self.observed_dt = 0.0
        self.cow_sec_standing = 0.0
        self.cow_sec_lying = 0.0
        self.person_sec_weighted = 0.0
        self.person_present_s = 0.0
        self.max_cow_standing = 0
        self.max_cow_lying = 0
        self.max_person = 0
        self.last_counts: tuple[int, int, int] | None = None
        self._stall_acc = {
            z.id: {
                "observed": 0.0,
                "standing": 0.0,
                "lying": 0.0,
                "unobserved": 0.0,
                "last_posture": "unobserved",
                "last_seen_ms": 0,
            }
            for z in self.stall_zones
        }
        self._last_stall_postures: dict[str, str] = {}
        self._unassigned_acc = {"standing": 0.0, "lying": 0.0, "samples": 0}
        self._last_unassigned: list[str] = []

    def add_sample(
        self,
        now_mono: float,
        now_epoch_ms: int,
        stream_name: str,
        cow_standing: int,
        cow_lying: int,
        person: int,
        cow_confs: list[float],
        stall_postures: dict[str, str] | None = None,
        unassigned_postures: list[str] | None = None,
    ) -> list[tuple[str, str, dict]]:
        emitted: list[tuple[str, str, dict]] = []
        midnight_ms = next_wib_midnight_ms(self.start_epoch_ms)
        if now_epoch_ms >= midnight_ms:
            frac = 0.0
            span_ms = now_epoch_ms - self.start_epoch_ms
            if span_ms > 0:
                frac = max(0.0, min(1.0, (midnight_ms - self.start_epoch_ms) / span_ms))
            mid_mono = self.start_mono + (now_mono - self.start_mono) * frac
            item = self._build_window(mid_mono, midnight_ms, min_window_s=5.0)
            if item:
                emitted.append(item)
            self._reset(mid_mono, midnight_ms, stream_name)

        self.stream_name = stream_name
        if cow_standing > 0 and cow_lying == 0:
            state = "standing"
        elif cow_lying > 0 and cow_standing == 0:
            state = "lying"
        elif cow_standing > 0 and cow_lying > 0:
            state = "mixed"
        else:
            state = "unobserved"

        dt = max(0.0, now_mono - self.last_sample_mono)
        if dt > self.max_gap_s:
            sample_dt = min(dt, self.every_s)
            self.durations["gap"] += dt - sample_dt
            self.durations[state] += sample_dt
        else:
            sample_dt = dt
            self.durations[state] += sample_dt

        if state == "unobserved":
            self.reasons["no_cow_detected"] = self.reasons.get("no_cow_detected", 0.0) + sample_dt

        self.last_sample_mono = now_mono
        self.last_state = state
        self.samples += 1
        self.observed_dt += sample_dt
        self.cow_sec_standing += cow_standing * sample_dt
        self.cow_sec_lying += cow_lying * sample_dt
        self.person_sec_weighted += person * sample_dt
        if person > 0:
            self.frames_with_person += 1
            self.person_present_s += sample_dt
        if cow_standing > self.max_cow_standing:
            self.max_cow_standing = cow_standing
        if cow_lying > self.max_cow_lying:
            self.max_cow_lying = cow_lying
        if person > self.max_person:
            self.max_person = person
        self.last_counts = (cow_standing, cow_lying, person)
        if self.stall_zones:
            sp = stall_postures or {}
            up = list(unassigned_postures or [])
            for z in self.stall_zones:
                acc = self._stall_acc[z.id]
                posture = sp.get(z.id)
                if posture in ("standing", "lying"):
                    acc["observed"] += sample_dt
                    acc[posture] += sample_dt
                    acc["last_posture"] = posture
                    acc["last_seen_ms"] = now_epoch_ms
                else:
                    acc["unobserved"] += sample_dt
            self._last_stall_postures = dict(sp)
            if up:
                self._unassigned_acc["samples"] += 1
                for posture in up:
                    if posture in ("standing", "lying"):
                        self._unassigned_acc[posture] += sample_dt
            self._last_unassigned = up
        cows = cow_standing + cow_lying
        self.cows_total += cows
        if cows == 0:
            self.samples_without_cow += 1
        self.cow_confs.extend(cow_confs)

        if (now_mono - self.start_mono) >= self.window_sec:
            item = self._build_window(now_mono, now_epoch_ms, min_window_s=5.0)
            if item:
                emitted.append(item)
            self._reset(now_mono, now_epoch_ms, stream_name)

        return emitted

    def flush(self, now_mono: float, now_epoch_ms: int, min_window_s: float = 5.0) -> tuple[str, str, dict] | None:
        midnight_ms = next_wib_midnight_ms(self.start_epoch_ms)
        end_ms = min(now_epoch_ms, midnight_ms)
        item = self._build_window(now_mono, end_ms, min_window_s=min_window_s)
        self._reset(now_mono, now_epoch_ms, self.stream_name)
        return item

    def _build_window(self, end_mono: float, end_epoch_ms: int, min_window_s: float) -> tuple[str, str, dict] | None:
        if end_epoch_ms <= self.start_epoch_ms:
            return None
        window_s = round((end_epoch_ms - self.start_epoch_ms) / 1000.0, 1)
        if window_s < min_window_s:
            return None

        durations = dict(self.durations)
        observed_dt = self.observed_dt
        cow_sec_standing = self.cow_sec_standing
        cow_sec_lying = self.cow_sec_lying
        person_sec_weighted = self.person_sec_weighted
        person_present_s = self.person_present_s
        stall_acc = {k: dict(v) for k, v in self._stall_acc.items()}
        unassigned_acc = dict(self._unassigned_acc)
        tail_dt = max(0.0, end_mono - self.last_sample_mono)
        if tail_dt > 0:
            if self.samples == 0 or tail_dt > self.max_gap_s:
                durations["gap"] += tail_dt
            else:
                durations[self.last_state or "unobserved"] += tail_dt
                if self.last_counts is not None:
                    cs, cl, ps = self.last_counts
                    observed_dt += tail_dt
                    cow_sec_standing += cs * tail_dt
                    cow_sec_lying += cl * tail_dt
                    person_sec_weighted += ps * tail_dt
                    if ps > 0:
                        person_present_s += tail_dt
                if self.stall_zones:
                    for z in self.stall_zones:
                        acc = stall_acc[z.id]
                        posture = self._last_stall_postures.get(z.id)
                        if posture in ("standing", "lying"):
                            acc["observed"] += tail_dt
                            acc[posture] += tail_dt
                        else:
                            acc["unobserved"] += tail_dt
                    for posture in self._last_unassigned:
                        if posture in ("standing", "lying"):
                            unassigned_acc[posture] += tail_dt

        raw_total = sum(max(0.0, durations.get(k, 0.0)) for k in DURATION_KEYS)
        scale = (round(window_s, 1) / raw_total) if raw_total > 0 else 1.0
        rounded = round_durations(durations, window_s)
        observed = round(rounded["standing"] + rounded["lying"] + rounded["mixed"], 1)
        reasons = {k: round(v, 1) for k, v in self.reasons.items() if round(v, 1) > 0}
        day_key = wib_day(self.start_epoch_ms)
        start_tag = datetime.fromtimestamp(self.start_epoch_ms / 1000.0, tz=WIB).strftime("%Y%m%d_%H%M%S")
        run_id = f"live_{start_tag}__{self.weights_sha256[:8]}"

        payload = {
            "schemaVersion": 1,
            "video": f"live_rtsp_{self.stream_name}",
            "windowStartTs": int(self.start_epoch_ms),
            "windowEndTs": int(end_epoch_ms),
            "startLocal": iso_wib(self.start_epoch_ms),
            "tzOffsetH": 7,
            "windowS": window_s,
            "samples": int(self.samples),
            "everyS": round(self.every_s, 2),
            "maxGapS": round(self.max_gap_s, 1),
            "weightsName": self.weights_name,
            "weightsSha256": self.weights_sha256,
            "modelNames": self.model_names,
            "conf": round(self.conf, 3),
            "imgsz": int(self.imgsz),
            "ts": {".sv": "timestamp"},
            "boundary": "exact",
            "zones": {
                self.zone_name: {
                    "durationsS": rounded,
                    "windowS": window_s,
                    "observedPct": round(100.0 * observed / window_s, 1),
                    "partialPct": round(100.0 * rounded["partial"] / window_s, 1),
                    "unobservedReasons": reasons,
                    "nCowsMax": None,
                    "personPresentS": None,
                }
            },
            "person": {
                "presentS": None,
                "framesWithPerson": int(self.frames_with_person),
                "samplesTotal": int(self.samples),
            },
            "quality": {
                "cowsPerSampleMean": round(self.cows_total / self.samples, 2) if self.samples > 0 else 0.0,
                "cowConfMean": round(sum(self.cow_confs) / len(self.cow_confs), 3) if self.cow_confs else None,
                "samplesWithoutCow": int(self.samples_without_cow),
            },
        }
        if self.samples > 0 and observed_dt > 0:
            payload["counts"] = {
                "cow_standing": {
                    "mean": round(cow_sec_standing / observed_dt, 2),
                    "max": int(self.max_cow_standing),
                },
                "cow_lying": {
                    "mean": round(cow_sec_lying / observed_dt, 2),
                    "max": int(self.max_cow_lying),
                },
                "person": {
                    "mean": round(person_sec_weighted / observed_dt, 2),
                    "max": int(self.max_person),
                },
            }
            payload["cowSeconds"] = {
                "standing": round(cow_sec_standing * scale, 1),
                "lying": round(cow_sec_lying * scale, 1),
            }
            payload["personSeconds"] = round(person_present_s * scale, 1)
            payload["countsVersion"] = 1
            if self.stall_zones:
                payload["stallVersion"] = 1
                payload["stalls"] = {
                    z.id: {
                        "label": z.label,
                        "name": z.name,
                        "observedS": round(stall_acc[z.id]["observed"] * scale, 1),
                        "standingS": round(stall_acc[z.id]["standing"] * scale, 1),
                        "lyingS": round(stall_acc[z.id]["lying"] * scale, 1),
                        "unobservedS": round(stall_acc[z.id]["unobserved"] * scale, 1),
                        "latestPosture": stall_acc[z.id]["last_posture"],
                        "lastSeenTs": int(stall_acc[z.id]["last_seen_ms"]),
                    }
                    for z in self.stall_zones
                }
                payload["unassigned"] = {
                    "standingS": round(unassigned_acc["standing"] * scale, 1),
                    "lyingS": round(unassigned_acc["lying"] * scale, 1),
                    "samples": int(unassigned_acc["samples"]),
                }
        return day_key, run_id, payload


class FirebaseHerdPublisher:
    def __init__(
        self,
        db_url: str,
        db_secret: str,
        device_id: str,
        service_log: logging.Logger,
        on_status=None,
    ) -> None:
        self._db_url = db_url.rstrip("/")
        self._db_secret = db_secret
        self._device_id = device_id
        self._log = service_log
        self._on_status = on_status
        self._queue: queue.Queue[tuple[str, str, dict] | None] = queue.Queue(maxsize=60)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def enqueue(self, day_key: str, run_id: str, payload: dict) -> None:
        try:
            self._queue.put_nowait((day_key, run_id, payload))
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait((day_key, run_id, payload))
            except queue.Full:
                pass
            self._log.warning("Firebase queue full; dropped oldest window")

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=timeout)

    def _put_once(self, day_key: str, run_id: str, payload: dict) -> tuple[int, str]:
        leaf = f"devices/{self._device_id}/herd/days/{day_key}/{run_id}"
        url = f"{self._db_url}/{leaf}.json?auth={quote(self._db_secret, safe='')}"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req = Request(url, data=body, method="PUT", headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=10) as resp:
            return resp.status, leaf

    def _run(self) -> None:
        backoffs = (5.0, 15.0, 30.0)
        while True:
            item = self._queue.get()
            if item is None:
                break
            day_key, run_id, payload = item
            leaf = f"devices/{self._device_id}/herd/days/{day_key}/{run_id}"
            for attempt in range(len(backoffs) + 1):
                try:
                    status, _ = self._put_once(day_key, run_id, payload)
                    z = next(iter(payload["zones"].values()))["durationsS"]
                    self._log.info(
                        "Firebase write ok status=%d path=%s windowS=%.1f samples=%d standing=%.1f lying=%.1f mixed=%.1f unobs=%.1f gap=%.1f",
                        status,
                        leaf,
                        payload["windowS"],
                        payload["samples"],
                        z["standing"],
                        z["lying"],
                        z["mixed"],
                        z["unobserved"],
                        z["gap"],
                    )
                    if self._on_status:
                        self._on_status(
                            {
                                "status": status,
                                "last_ts": datetime.now(WIB).isoformat(timespec="seconds"),
                                "last_ts_ms": int(time.time() * 1000),
                                "path": leaf,
                                "error": None,
                            }
                        )
                    break
                except HTTPError as err:
                    self._log.warning(
                        "Firebase write HTTP error status=%d path=%s attempt=%d",
                        err.code,
                        leaf,
                        attempt + 1,
                    )
                    if self._on_status:
                        self._on_status(
                            {
                                "status": err.code,
                                "last_ts": datetime.now(WIB).isoformat(timespec="seconds"),
                                "last_ts_ms": int(time.time() * 1000),
                                "path": leaf,
                                "error": f"HTTP {err.code}",
                            }
                        )
                except (URLError, OSError, TimeoutError) as err:
                    self._log.warning(
                        "Firebase write network error path=%s attempt=%d err=%s",
                        leaf,
                        attempt + 1,
                        type(err).__name__,
                    )
                    if self._on_status:
                        self._on_status(
                            {
                                "status": None,
                                "last_ts": datetime.now(WIB).isoformat(timespec="seconds"),
                                "last_ts_ms": int(time.time() * 1000),
                                "path": leaf,
                                "error": type(err).__name__,
                            }
                        )
                if attempt < len(backoffs):
                    if self._stop.wait(backoffs[attempt]):
                        break
