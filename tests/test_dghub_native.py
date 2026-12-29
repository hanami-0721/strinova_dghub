import unittest

from dghub_native import (
    NativeDGHubError,
    candidate_base_urls,
    clamp_pct,
    make_trigger_payload,
    raw_strength_to_pct,
)


class NativeMappingTests(unittest.TestCase):
    def test_raw_strength_to_percent_of_device_max(self) -> None:
        # 项目默认 max_strength=20，DGHub 设备最大强度=200 -> 10%
        self.assertAlmostEqual(raw_strength_to_pct(20, 200), 10.0)
        self.assertAlmostEqual(raw_strength_to_pct(1, 200), 0.5)

    def test_raw_strength_to_percent_clamps(self) -> None:
        self.assertEqual(raw_strength_to_pct(500, 200), 100.0)
        self.assertEqual(raw_strength_to_pct(-5, 200), 0.0)

    def test_zero_max_strength_rejected(self) -> None:
        with self.assertRaises(NativeDGHubError):
            raw_strength_to_pct(5, 0)

    def test_clamp_pct(self) -> None:
        self.assertEqual(clamp_pct(-1), 0.0)
        self.assertEqual(clamp_pct(101), 100.0)
        self.assertEqual(clamp_pct(42.5), 42.5)

    def test_candidate_base_urls_include_common_native_ports(self) -> None:
        candidates = candidate_base_urls("http://127.0.0.1:8001")
        self.assertEqual(candidates[0], "http://127.0.0.1:8001")
        self.assertIn("http://127.0.0.1:8000", candidates)

        candidates = candidate_base_urls("http://127.0.0.1:8000")
        self.assertEqual(candidates[0], "http://127.0.0.1:8000")
        self.assertIn("http://127.0.0.1:8001", candidates)

    def test_trigger_delta_is_relative_to_baseline(self) -> None:
        payload = make_trigger_payload(
            strength_pct=10.0,
            baseline_pct=0.0,
            duration_s=0.8,
            preset="CS2-受伤",
            channel="a",
            label="Strinova HP",
        )
        self.assertEqual(payload["delta_pct"], 10.0)
        self.assertEqual(payload["strength_mode"], "rollback")
        self.assertEqual(payload["duration_s"], 0.8)
        self.assertEqual(payload["preset"], "CS2-受伤")
        self.assertEqual(payload["channel"], "a")

        # baseline 已经在 5% 时，10% 的目标只需要再 +5%，而不是 +10%。
        payload = make_trigger_payload(
            strength_pct=10.0,
            baseline_pct=5.0,
            duration_s=10.0,
            preset="x",
            channel="both",
            label="x",
        )
        self.assertEqual(payload["delta_pct"], 5.0)
        # 原生 DGHub 单次 trigger 时长限制在 0.05~300 秒。
        self.assertEqual(payload["duration_s"], 10.0)

    def test_trigger_duration_is_clamped(self) -> None:
        payload = make_trigger_payload(
            strength_pct=10.0,
            baseline_pct=0.0,
            duration_s=0.001,
            preset="x",
            channel="a",
            label="x",
        )
        self.assertGreaterEqual(payload["duration_s"], 0.05)


if __name__ == "__main__":
    unittest.main()
