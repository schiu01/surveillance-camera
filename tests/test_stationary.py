import unittest

from surveillance.detection import Detection
from surveillance.stationary import (
    PARKED_FORGET_MISSES, PARKED_FORGET_SECONDS, STATIONARY_SECONDS, StationaryVehicles,
    iou, matches_parked,
)

# The parked SUV on the front-door camera, as seen on a 1280x712 analysis frame.
SUV = (729, 231, 1202, 697)


def car(box, label="car"):
    return Detection(label, "vehicle", 0.9, tuple(box))


def person(box=(100, 100, 150, 300)):
    return Detection("person", "person", 0.9, box)


def shifted(box, dx=0, dy=0, grow=0):
    x1, y1, x2, y2 = box
    return (x1 + dx - grow, y1 + dy - grow, x2 + dx + grow, y2 + dy + grow)


def park(tracker, box=SUV, start=0.0, step=0.5):
    """Feed the same vehicle until it is parked; return the time of the last inference."""
    now = start
    while now - start <= STATIONARY_SECONDS:
        tracker.filter([car(box)], now)
        now += step
    return now - step


class MatchTests(unittest.TestCase):
    def test_iou(self):
        self.assertEqual(iou((0, 0, 10, 10), (0, 0, 10, 10)), 1.0)
        self.assertEqual(iou((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)
        self.assertAlmostEqual(iou((0, 0, 10, 10), (5, 0, 15, 10)), 1 / 3)

    def test_jitter_and_partial_boxes_still_match_the_parked_vehicle(self):
        self.assertTrue(matches_parked(shifted(SUV, dx=25, dy=-20, grow=10), SUV))
        # A damaged frame or a passer-by hides the right half of the car.
        left_half = (SUV[0], SUV[1], (SUV[0] + SUV[2]) // 2, SUV[3])
        self.assertTrue(matches_parked(left_half, SUV))

    def test_a_small_car_passing_behind_does_not_match(self):
        self.assertFalse(matches_parked((760, 220, 900, 280), SUV))

    def test_a_car_that_has_pulled_out_does_not_match(self):
        self.assertFalse(matches_parked(shifted(SUV, dx=-300), SUV))


class StationaryVehiclesTests(unittest.TestCase):
    def setUp(self):
        self.tracker = StationaryVehicles("front-door")

    def test_a_new_vehicle_is_kept_until_it_has_stood_still_long_enough(self):
        kept = self.tracker.filter([car(SUV)], 0.0)
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(self.tracker.filter([car(SUV)], 5.0)), 1)
        self.assertEqual(self.tracker.parked_count, 0)

    def test_a_vehicle_still_for_long_enough_becomes_parked_and_is_dropped(self):
        now = park(self.tracker)
        self.assertEqual(self.tracker.parked_count, 1)
        self.assertEqual(self.tracker.filter([car(SUV)], now + 0.5), [])

    def test_sparse_inferences_still_count_as_standing_still(self):
        # Inference only runs while something moves: the car is seen now and then.
        for now in (0.0, 4.0, 60.0):
            self.tracker.filter([car(SUV)], now)
        self.assertEqual(self.tracker.parked_count, 1)

    def test_jitter_occlusion_and_label_flips_do_not_wake_a_parked_vehicle(self):
        now = park(self.tracker)
        left_half = (SUV[0], SUV[1], (SUV[0] + SUV[2]) // 2, SUV[3])
        for box, label in (
            (shifted(SUV, dx=20, dy=15, grow=-8), "car"),
            (left_half, "car"),
            (shifted(SUV, dx=-12, grow=12), "truck"),
        ):
            now += 0.5
            self.assertEqual(self.tracker.filter([car(box, label)], now), [])

    def test_other_objects_pass_through(self):
        now = park(self.tracker)
        passing = car((100, 200, 300, 280))
        visitor = person()
        kept = self.tracker.filter([car(SUV), passing, visitor], now + 0.5)
        self.assertEqual(kept, [passing, visitor])

    def test_a_moving_vehicle_never_becomes_parked(self):
        for step in range(60):
            box = shifted((0, 300, 200, 400), dx=20 * step)
            self.assertEqual(len(self.tracker.filter([car(box)], step * 0.5)), 1)
        self.assertEqual(self.tracker.parked_count, 0)

    def test_a_car_creeping_forward_is_not_parked_while_it_creeps(self):
        for step in range(30):  # 15 seconds, 8 px per half second
            self.tracker.filter([car(shifted(SUV, dx=-8 * step))], step * 0.5)
        self.assertEqual(self.tracker.parked_count, 0)

    def test_a_departing_vehicle_is_kept_once_it_leaves_its_spot(self):
        now = park(self.tracker)
        now += 0.5
        self.assertEqual(self.tracker.filter([car(shifted(SUV, dx=-40))], now), [])
        now += 0.5
        departing = car(shifted(SUV, dx=-350))
        self.assertEqual(self.tracker.filter([departing], now), [departing])

    def test_parked_vehicle_survives_brief_detection_gaps(self):
        now = park(self.tracker)
        for _ in range(PARKED_FORGET_MISSES + 5):  # missed often, but only for a few seconds
            now += 0.5
            self.tracker.filter([], now)
        self.assertEqual(self.tracker.parked_count, 1)
        self.assertEqual(self.tracker.filter([car(SUV)], now + 0.5), [])

    def test_parked_vehicle_is_forgotten_after_it_has_been_gone_a_while(self):
        now = park(self.tracker)
        end = now + PARKED_FORGET_SECONDS + 1
        while now < end:
            now += 1.0
            self.tracker.filter([], now)
        self.assertEqual(self.tracker.parked_count, 0)
        # A vehicle arriving at the same spot later is new again.
        self.assertEqual(len(self.tracker.filter([car(SUV)], now + 1)), 1)

    def test_two_parked_vehicles_are_tracked_separately(self):
        other = (100, 300, 500, 650)
        now = 0.0
        while now <= STATIONARY_SECONDS:
            self.tracker.filter([car(SUV), car(other)], now)
            now += 0.5
        self.assertEqual(self.tracker.parked_count, 2)
        self.assertEqual(self.tracker.filter([car(other), car(SUV)], now), [])

    def test_reset_forgets_parked_vehicles(self):
        park(self.tracker)
        self.tracker.reset()
        self.assertEqual(self.tracker.parked_count, 0)


if __name__ == "__main__":
    unittest.main()
