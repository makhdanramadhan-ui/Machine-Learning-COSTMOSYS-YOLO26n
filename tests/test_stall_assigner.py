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
            (546, 250, 648, 405, 1385, "cow_standing", 0.44),
            (546, 267, 650, 424, 1369, "cow_standing", 0.45),
        ]
        assigned, unassigned = assign_stalls(dets, self.zones)
        self.assertEqual(assigned["S01"][0], 0)
        self.assertEqual(assigned["S12"][0], 1)
        self.assertEqual(assigned["S13"][0], 2)
        self.assertIn("S05", assigned)
        self.assertEqual(len(unassigned), 1)

    def test_night_frame_keeps_lying_cow_behind_rail_in_stall_three(self) -> None:
        lying_behind_rail = (272, 505, 607, 650, 21, "cow_lying", 0.78)
        _postures, unknown, labels = StallTracker(self.zones).observe([lying_behind_rail], 1000)
        self.assertEqual(labels[0], "Sapi 3 - berbaring")
        self.assertEqual(unknown, [])

    def test_unassigned_detection_outside_zones(self) -> None:
        dets = [
            (950, 750, 1100, 950, 99, "cow_lying", 0.80),
        ]
        assigned, unassigned = assign_stalls(dets, self.zones)
        self.assertEqual(assigned, {})
        self.assertEqual(unassigned, [0])

    def test_night_frame_assigns_lying_cows_in_front_and_at_right_edge(self) -> None:
        standing_behind = (233, 419, 501, 707, 11, "cow_standing", 0.85)
        lying_behind = (306, 708, 704, 905, 12, "cow_lying", 0.49)
        lying_in_front = (373, 811, 984, 1080, 13, "cow_lying", 0.91)
        lying_right_edge = (1708, 721, 1920, 1050, 14, "cow_lying", 0.63)
        for dets in (
            [standing_behind, lying_behind, lying_in_front, lying_right_edge],
            [lying_right_edge, lying_in_front, lying_behind, standing_behind],
        ):
            with self.subTest(first_track=dets[0][4]):
                postures, unknown, labels = StallTracker(self.zones).observe(dets, 1000)
                self.assertEqual(
                    {dets[i][4]: label for i, label in labels.items()},
                    {11: "Sapi 3 - berdiri", 12: "Sapi 2 - berbaring", 13: "Sapi 1 - berbaring", 14: "Sapi 15 - berbaring"},
                )
                self.assertEqual(postures, {"S01": "lying", "S11": "lying", "S12": "standing", "S10": "lying"})
                self.assertEqual(unknown, [])

    def test_labels_fifteen_cows_without_assigning_a_person(self) -> None:
        anchors = [
            (600, 950), (540, 800), (260, 615), (245, 505), (390, 407),
            (237, 398), (205, 305), (484, 318), (590, 335), (699, 371),
            (790, 398), (950, 450), (1350, 690), (1660, 674), (1850, 783),
        ]
        dets = [
            (x - 32, y - 68, x + 32, y + 12, idx, "cow_standing", 0.85)
            for idx, (x, y) in enumerate(anchors)
        ]
        dets.append((452, 250, 516, 330, 99, "person", 0.95))

        postures, unassigned, labels = StallTracker(self.zones).observe(dets, 1000)

        self.assertEqual(list(labels.get(i) for i in range(16)),
                         [f"Sapi {i} - berdiri" for i in range(1, 16)] + ["Orang"])
        self.assertEqual(postures["S11"], "standing")
        self.assertEqual(unassigned, [])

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
        self.assertEqual(set(payload["stalls"]), {f"S{i:02}" for i in range(1, 16)})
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
