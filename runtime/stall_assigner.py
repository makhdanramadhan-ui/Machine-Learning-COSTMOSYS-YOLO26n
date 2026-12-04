import json
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path

POSTURE_BY_LABEL = {
    "cow_standing": "standing",
    "cow_lying": "lying",
}
POSTURE_TEXT_ID = {
    "standing": "berdiri",
    "lying": "berbaring",
}


@dataclass(frozen=True)
class StallZone:
    id: str
    label: str
    name: str
    polygon: tuple[tuple[int, int], ...]
    bbox: tuple[int, int, int, int]
    center: tuple[float, float]


def load_stall_zones(path: Path) -> list[StallZone]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    zones: list[StallZone] = []
    for item in raw.get("stalls", []):
        pts = tuple((int(p[0]), int(p[1])) for p in item["polygon"])
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bbox = (min(xs), min(ys), max(xs), max(ys))
        center = ((bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5)
        zones.append(
            StallZone(
                id=str(item["id"]),
                label=str(item["label"]),
                name=str(item.get("name", "") or ""),
                polygon=pts,
                bbox=bbox,
                center=center,
            )
        )
    return zones


def point_in_polygon(x: float, y: float, polygon: tuple[tuple[int, int], ...]) -> bool:
    inside = False
    n = len(polygon)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi):
            inside = not inside
        j = i
    return inside


def _lower_box_overlap(x1: int, y1: int, x2: int, y2: int, bbox: tuple[int, int, int, int]) -> float:
    h = max(1, y2 - y1)
    ly1 = y1 + 0.55 * h
    ly2 = float(y2)
    bx1, by1, bx2, by2 = bbox
    ix1 = max(float(x1), float(bx1))
    iy1 = max(ly1, float(by1))
    ix2 = min(float(x2), float(bx2))
    iy2 = min(ly2, float(by2))
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    lower_area = max(1.0, float(x2 - x1) * (ly2 - ly1))
    return inter / lower_area


def assign_stalls(
    detections: list[tuple[int, int, int, int, int | None, str, float]],
    zones: list[StallZone],
) -> tuple[dict[str, tuple[int, str]], list[int]]:
    candidates: list[tuple[float, int, str, str]] = []
    cow_indices: list[int] = []
    for idx, (x1, y1, x2, y2, _tid, label, _conf) in enumerate(detections):
        posture = POSTURE_BY_LABEL.get(label)
        if posture is None:
            continue
        cow_indices.append(idx)
        cx = (x1 + x2) * 0.5
        ay = y1 + 0.85 * max(1, y2 - y1)
        for z in zones:
            in_poly = point_in_polygon(cx, ay, z.polygon)
            overlap = _lower_box_overlap(x1, y1, x2, y2, z.bbox)
            if not in_poly and overlap < 0.25:
                continue
            dx = cx - z.center[0]
            dy = ay - z.center[1]
            dist_pen = (dx * dx + dy * dy) * 1e-7
            score = (1.0 if in_poly else 0.0) + overlap - dist_pen
            candidates.append((score, idx, z.id, posture))

    candidates.sort(key=lambda item: item[0], reverse=True)
    assigned_stalls: dict[str, tuple[int, str]] = {}
    used_dets: set[int] = set()
    for _score, det_idx, stall_id, posture in candidates:
        if det_idx in used_dets or stall_id in assigned_stalls:
            continue
        used_dets.add(det_idx)
        assigned_stalls[stall_id] = (det_idx, posture)

    unassigned = [idx for idx in cow_indices if idx not in used_dets]
    return assigned_stalls, unassigned


def display_label_for(zone: StallZone) -> str:
    return zone.name.strip() or zone.label


class StallTracker:
    def __init__(self, zones: list[StallZone], smooth_window: int = 5) -> None:
        self.zones = zones
        self.zone_by_id = {z.id: z for z in zones}
        self._history: dict[str, deque[str]] = {z.id: deque(maxlen=max(1, smooth_window)) for z in zones}
        self._last_smoothed: dict[str, str] = {}
        self._last_seen_ms: dict[str, int] = {}

    def observe(
        self,
        detections: list[tuple[int, int, int, int, int | None, str, float]],
        now_epoch_ms: int,
    ) -> tuple[dict[str, str], list[str], dict[int, str]]:
        assigned, unassigned = assign_stalls(detections, self.zones)
        frame_postures: dict[str, str] = {}
        box_labels: dict[int, str] = {}

        for stall_id, (det_idx, raw_posture) in assigned.items():
            hist = self._history[stall_id]
            hist.append(raw_posture)
            counts = Counter(hist)
            smoothed = max(("standing", "lying"), key=lambda p: (counts.get(p, 0), p == raw_posture))
            frame_postures[stall_id] = smoothed
            self._last_smoothed[stall_id] = smoothed
            self._last_seen_ms[stall_id] = now_epoch_ms
            z = self.zone_by_id[stall_id]
            box_labels[det_idx] = f"{display_label_for(z)} - {POSTURE_TEXT_ID[smoothed]}"

        unassigned_postures: list[str] = []
        for det_idx in unassigned:
            label = detections[det_idx][5]
            posture = POSTURE_BY_LABEL[label]
            unassigned_postures.append(posture)
            box_labels[det_idx] = f"Sapi? - {POSTURE_TEXT_ID[posture]}"

        for idx, det in enumerate(detections):
            if idx not in box_labels and det[5] == "person":
                box_labels[idx] = "Orang"

        return frame_postures, unassigned_postures, box_labels

    def last_seen_ms(self, stall_id: str) -> int:
        return self._last_seen_ms.get(stall_id, 0)

    def last_posture(self, stall_id: str) -> str:
        return self._last_smoothed.get(stall_id, "unobserved")
