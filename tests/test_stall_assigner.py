import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from herd_publisher import HerdAggregator
from stall_assigner import StallTracker, assign_stalls, load_stall_zones


class TestStallAssigner(unittest.TestCase):
    def setUp(self) -> None:
        self.zones = load_stall_zones(RUNTIME_DIR / "stall_zones.json")

    def test_overlapping_zones_and_one_detection_per_stall(self) -> None:
        dets = [
            (286, 622, 902, 1063, 1, "cow_standing", 0.95),
            (235, 412, 543, 665, 3, "cow_standing", 0.79),
            (119, 345, 394, 524, 5, "cow_standing", 0.82),
            (452, 250, 616, 405, 1385, "cow_standing", 0.44),
            (566, 267, 682, 424, 1369, "cow_standing", 0.45),
        ]
        assigned, unassigned = assign_stalls(dets, self.zones)
        self.assertEqual(assigned["S01"][0], 0)
        self.assertEqual(assigned["S02"][0], 1)
        self.assertEqual(assigned["S03"][0], 2)
        self.assertIn("S05", assigned)
        self.assertEqual(len(unassigned), 1)

    def test_unassigned_detection_outside_zones(self) -> None:
        dets = [
            (950, 750, 1100, 950, 99, "cow_lying", 0.80),
        ]
        assigned, unassigned = assign_stalls(dets, self.zones)
        self.assertEqual(assigned, {})
        self.assertEqual(unassigned, [0])

    def test_posture_smoothing_ignores_single_frame_flicker(self) -> None:
        tracker = StallTracker(self.zones, smooth_window=5)
        standing_box = (286, 622, 902, 1063, 1, "cow_standing", 0.95)
        lying_box = (286, 622, 902, 1063, 1, "cow_lying", 0.65)
        for i in range(3):
            postures, _, _ = tracker.observe([standing_box], 1000 + i * 200)
            self.assertEqual(postures["S01"], "standing")
        postures, _, labels = tracker.observe([lying_box], 1600)
        self.assertEqual(postures["S01"], "standing")
        self.assertEqual(labels[0], "Sapi 1 - berdiri")

    def test_published_herd_payload_includes_stalls_and_preserves_counts(self) -> None:
        agg = HerdAggregator(
            weights_name="best.pt",
            weights_sha256="abcdef0123456789",
            model_names={"0": "cow_standing", "1": "cow_lying", "2": "person"},
            conf=0.25,
            imgsz=640,
            every_s=0.2,
            window_sec=10.0,
            stall_zones=self.zones,
        )
        t0 = agg.start_mono
        ms0 = agg.start_epoch_ms
        agg.add_sample(
            t0 + 5.0,
            ms0 + 5000,
            "stream1",
            cow_standing=2,
            cow_lying=1,
            person=0,
            cow_confs=[0.9, 0.8, 0.7],
            stall_postures={"S01": "standing", "S02": "lying"},
            unassigned_postures=["standing"],
        )
        res = agg.flush(t0 + 10.0, ms0 + 10000)
        self.assertIsNotNone(res)
        _day, _run_id, payload = res
        self.assertEqual(payload["countsVersion"], 1)
        self.assertEqual(payload["stallVersion"], 1)
        self.assertIn("counts", payload)
        self.assertIn("stalls", payload)
        self.assertEqual(len(payload["stalls"]), 10)
        s01 = payload["stalls"]["S01"]
        self.assertEqual(s01["label"], "Sapi 1")
        self.assertEqual(s01["name"], "")
        self.assertEqual(s01["latestPosture"], "standing")
        self.assertGreater(s01["observedS"], 0.0)
        self.assertGreater(s01["standingS"], 0.0)
        self.assertEqual(s01["lyingS"], 0.0)
        self.assertGreater(s01["lastSeenTs"], 0)
        self.assertGreater(payload["unassigned"]["standingS"], 0.0)


if __name__ == "__main__":
    unittest.main()
