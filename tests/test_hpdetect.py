import copy
import unittest

import cv2
import numpy as np

from config import DEFAULT_CONFIG
from hpdetect import (
    HPStateMachine,
    build_hsv_mask,
    compute_hp_ratio,
)


class MaskTests(unittest.TestCase):
    def test_red_bar_ratio(self) -> None:
        image = np.zeros((20, 100, 3), dtype=np.uint8)
        image[:, :60] = (0, 0, 255)
        ratio, mask = compute_hp_ratio(image, [0, 120, 120], [10, 255, 255], 0.3)
        self.assertAlmostEqual(ratio, 0.6, delta=0.02)
        self.assertEqual(mask.shape, image.shape[:2])

    def test_white_bar_ratio(self) -> None:
        image = np.zeros((10, 100, 3), dtype=np.uint8)
        image[:, :30] = (255, 255, 255)
        ratio, _ = compute_hp_ratio(image, [0, 0, 200], [180, 30, 255], 0.3)
        self.assertAlmostEqual(ratio, 0.3, delta=0.02)

    def test_column_threshold_rejects_noise(self) -> None:
        image = np.zeros((20, 100, 3), dtype=np.uint8)
        image[:4, :60] = (0, 0, 255)
        ratio, _ = compute_hp_ratio(image, [0, 120, 120], [10, 255, 255], 0.3)
        self.assertEqual(ratio, 0.0)

    def test_hue_wrap_around_red(self) -> None:
        hsv = np.zeros((2, 12, 3), dtype=np.uint8)
        hsv[:, :4] = (178, 200, 200)
        hsv[:, 4:8] = (5, 200, 200)
        hsv[:, 8:] = (90, 200, 200)
        mask = build_hsv_mask(hsv, [170, 100, 100], [10, 255, 255])
        self.assertGreater(int(mask[0, 0]), 0)
        self.assertGreater(int(mask[0, 5]), 0)
        self.assertEqual(int(mask[0, 10]), 0)

    def test_invalid_image_rejected(self) -> None:
        with self.assertRaises(ValueError):
            compute_hp_ratio(np.zeros((0, 0, 3), dtype=np.uint8), [0, 0, 0], [1, 1, 1])


class StateTests(unittest.TestCase):
    def make_state(self, *, cooldown: float = 0.0):
        cfg = copy.deepcopy(DEFAULT_CONFIG["vision"])
        cfg.update(
            {
                "smoothing_frames": 1,
                "min_delta": 0.01,
                "event_cooldown_s": cooldown,
                "death_threshold": 0.02,
                "respawn_jump": 0.3,
                "reset_after_invalid_s": 1.0,
            }
        )
        return HPStateMachine(cfg, wall_clock=lambda: 1000.0)

    def test_first_frame_is_baseline(self) -> None:
        state = self.make_state()
        self.assertEqual(state.update(1.0, 0.0), [])
        event = state.update(0.9, 1.0)[0]
        self.assertEqual(event.type, "hp_drop")
        self.assertAlmostEqual(event.delta, -0.1)
        self.assertAlmostEqual(event.hp_ratio, 0.9)
        self.assertAlmostEqual(event.prev_ratio, 1.0)

    def test_heal_event(self) -> None:
        state = self.make_state()
        state.update(0.5, 0.0)
        event = state.update(0.6, 1.0)[0]
        self.assertEqual(event.type, "hp_restore")
        self.assertAlmostEqual(event.delta, 0.1)

    def test_cooldown_batches_damage(self) -> None:
        state = self.make_state(cooldown=0.5)
        state.update(1.0, 0.0)
        first = state.update(0.9, 0.1)[0]
        self.assertAlmostEqual(first.delta, -0.1)
        self.assertEqual(state.update(0.7, 0.2), [])
        second = state.update(0.7, 0.7)[0]
        self.assertAlmostEqual(second.delta, -0.2)
        self.assertAlmostEqual(second.prev_ratio, 0.9)

    def test_small_change_accumulates(self) -> None:
        state = self.make_state()
        state.update(1.0, 0.0)
        self.assertEqual(state.update(0.995, 1.0), [])
        event = state.update(0.98, 2.0)[0]
        self.assertAlmostEqual(event.delta, -0.02)

    def test_large_restore_is_treated_as_respawn(self) -> None:
        state = self.make_state()
        state.update(0.2, 0.0)
        self.assertEqual(state.update(1.0, 1.0), [])
        event = state.update(0.9, 2.0)[0]
        self.assertEqual(event.type, "hp_drop")
        self.assertAlmostEqual(event.prev_ratio, 1.0)

    def test_death_drop_then_respawn_no_restore_event(self) -> None:
        state = self.make_state()
        state.update(0.5, 0.0)
        death = state.update(0.0, 1.0)[0]
        self.assertEqual(death.type, "hp_drop")
        self.assertEqual(state.update(0.0, 2.0), [])
        self.assertEqual(state.update(1.0, 3.0), [])
        event = state.update(0.9, 4.0)[0]
        self.assertEqual(event.type, "hp_drop")
        self.assertAlmostEqual(event.prev_ratio, 1.0)

    def test_invalid_frames_reset_baseline_after_timeout(self) -> None:
        state = self.make_state()
        state.update(1.0, 0.0)
        state.update(0.9, 1.0)
        self.assertEqual(state.update(None, 2.0), [])
        self.assertEqual(state.update(None, 2.5), [])
        self.assertEqual(state.update(None, 3.2), [])
        self.assertEqual(state.update(1.0, 4.0), [])
        event = state.update(0.8, 5.0)[0]
        self.assertAlmostEqual(event.delta, -0.2)

    def test_nan_is_invalid(self) -> None:
        state = self.make_state()
        state.update(1.0, 0.0)
        self.assertEqual(state.update(float("nan"), 1.0), [])
        event = state.update(0.9, 2.0)[0]
        self.assertAlmostEqual(event.delta, -0.1)


if __name__ == "__main__":
    unittest.main()
