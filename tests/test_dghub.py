import copy
import unittest

from config import DEFAULT_CONFIG
from dghub import (
    BridgeController,
    is_placeholder_client_id,
    prepare_dghub,
    validate_event_payload,
)


class FakeClient:
    def __init__(self, strength: float = 0.0) -> None:
        self.strength = float(strength)
        self.calls: list[tuple[str, dict]] = []

    def get_strength_config(self) -> dict:
        self.calls.append(("get_strength_config", {}))
        return {"strength": self.strength, "randomStrength": 0}

    def set_strength(self, **kwargs) -> dict:
        self.calls.append(("set_strength", kwargs))
        if "set_value" in kwargs:
            self.strength = float(kwargs["set_value"])
        if "add" in kwargs:
            self.strength += float(kwargs["add"])
        if "sub" in kwargs:
            self.strength = max(0.0, self.strength - float(kwargs["sub"]))
        return {"status": 1}

    def fire(self, **kwargs) -> dict:
        self.calls.append(("fire", kwargs))
        return {"status": 1}

    def reset_strength(self) -> dict:
        self.calls.append(("reset_strength", {}))
        self.strength = 0.0
        return {"status": 1}


class PrepareClient(FakeClient):
    def __init__(self) -> None:
        super().__init__(strength=5)
        self.random_strength = 3
        self.pulse_id = "current-pulse"

    def get_game(self) -> dict:
        self.calls.append(("get_game", {}))
        return {
            "status": 1,
            "strengthConfig": {"strength": 5, "randomStrength": self.random_strength},
            "currentPulseId": self.pulse_id,
            "clientStrength": {"strength": 0, "limit": 20},
        }

    def set_random_strength(self, value: float) -> dict:
        self.calls.append(("set_random_strength", {"value": value}))
        self.random_strength = value
        return {"status": 1}

    def set_pulse(self, pulse_id) -> dict:
        self.calls.append(("set_pulse", {"pulse_id": pulse_id}))
        self.pulse_id = pulse_id
        return {"status": 1}


class EventValidationTests(unittest.TestCase):
    def test_valid_drop(self) -> None:
        event = validate_event_payload(
            {
                "version": 1,
                "id": "abc",
                "type": "hp_drop",
                "delta": -0.05,
                "hp_ratio": 0.9,
                "prev_ratio": 0.95,
                "ts": 1.2,
            }
        )
        self.assertEqual(event["type"], "hp_drop")
        self.assertAlmostEqual(event["delta"], -0.05)

    def test_session_end_has_no_delta(self) -> None:
        event = validate_event_payload({"version": 1, "id": "end", "type": "session_end"})
        self.assertEqual(event["type"], "session_end")

    def test_rejects_wrong_sign(self) -> None:
        with self.assertRaises(ValueError):
            validate_event_payload({"type": "hp_drop", "delta": 0.1})
        with self.assertRaises(ValueError):
            validate_event_payload({"type": "hp_restore", "delta": -0.1})

    def test_rejects_bad_version_and_delta(self) -> None:
        with self.assertRaises(ValueError):
            validate_event_payload({"version": 2, "type": "hp_drop", "delta": -0.1})
        with self.assertRaises(ValueError):
            validate_event_payload({"type": "hp_drop", "delta": 0})
        with self.assertRaises(ValueError):
            validate_event_payload({"type": "hp_drop", "delta": -1.5})
        with self.assertRaises(ValueError):
            validate_event_payload({"type": "unknown", "delta": -0.1})


class ControllerTests(unittest.TestCase):
    def make_config(self, mode: str = "fire") -> dict:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["dghub"].update(
            {
                "dry_run": False,
                "client_id": "test-client",
                "mode": mode,
                "strength_per_percent": 2.0,
                "min_strength": 1,
                "max_strength": 20,
                "max_delta_percent": 20.0,
                "fire_duration_ms": 800,
                "fire_override": True,
                "pulse_id": None,
                "heal_reduces": True,
                "reset_on_session_end": True,
            }
        )
        return cfg

    def test_fire_mode_maps_damage_to_fire(self) -> None:
        client = FakeClient()
        controller = BridgeController(self.make_config("fire"), client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "e1"})
        self.assertTrue(result["applied"])
        self.assertEqual(
            client.calls[-1],
            ("fire", {"strength": 10, "time_ms": 800, "override": True, "pulse_id": None}),
        )

    def test_fire_mode_clamps_large_drop(self) -> None:
        client = FakeClient()
        controller = BridgeController(self.make_config("fire"), client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_drop", "delta": -1.0, "id": "e1"})
        self.assertEqual(result["strength"], 20)
        self.assertEqual(client.calls[-1][1]["strength"], 20)

    def test_fire_mode_ignores_heal(self) -> None:
        client = FakeClient()
        controller = BridgeController(self.make_config("fire"), client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_restore", "delta": 0.05, "id": "e2"})
        self.assertFalse(result["applied"])
        self.assertEqual(result["skipped"], "heal_ignored_in_fire_mode")
        self.assertEqual(client.calls, [])

    def test_duplicate_event_id_is_ignored(self) -> None:
        client = FakeClient()
        controller = BridgeController(self.make_config("fire"), client, clock=lambda: 0.0)
        controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "same"})
        before = len(client.calls)
        result = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "same"})
        self.assertTrue(result["duplicate"])
        self.assertEqual(len(client.calls), before)

    def test_strength_mode_adds_and_caps(self) -> None:
        client = FakeClient(strength=5)
        controller = BridgeController(self.make_config("strength"), client, clock=lambda: 0.0)
        first = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "a"})
        self.assertEqual(first["action"], "strength_add")
        self.assertEqual(first["strength"], 10)
        self.assertEqual(client.strength, 15)
        second = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "b"})
        self.assertEqual(second["strength"], 5)
        self.assertEqual(client.strength, 20)
        third = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "c"})
        self.assertFalse(third["applied"])
        self.assertEqual(third["skipped"], "max_strength_reached")
        self.assertEqual(client.strength, 20)

    def test_strength_mode_heal_reduces(self) -> None:
        client = FakeClient(strength=20)
        controller = BridgeController(self.make_config("strength"), client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_restore", "delta": 0.025, "id": "h"})
        self.assertTrue(result["applied"])
        self.assertEqual(result["strength"], 5)
        self.assertEqual(client.strength, 15)

    def test_strength_mode_can_disable_heal_reduction(self) -> None:
        cfg = self.make_config("strength")
        cfg["dghub"]["heal_reduces"] = False
        client = FakeClient(strength=20)
        controller = BridgeController(cfg, client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_restore", "delta": 0.05, "id": "h"})
        self.assertFalse(result["applied"])
        self.assertEqual(result["skipped"], "heal_reduces_disabled")

    def test_rate_limit(self) -> None:
        cfg = self.make_config("fire")
        cfg["safety"]["max_events_per_minute"] = 1
        client = FakeClient()
        controller = BridgeController(cfg, client, clock=lambda: 0.0)
        first = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "a"})
        second = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "b"})
        self.assertTrue(first["applied"])
        self.assertFalse(second["applied"])
        self.assertEqual(second["skipped"], "rate_limited")
        self.assertEqual(len(client.calls), 1)

    def test_panic_pauses_and_resets(self) -> None:
        client = FakeClient(strength=10)
        controller = BridgeController(self.make_config("strength"), client, clock=lambda: 0.0)
        result = controller.panic()
        self.assertTrue(result["paused"])
        self.assertTrue(result["reset_ok"])
        self.assertEqual(client.strength, 0)
        after = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "after"})
        self.assertEqual(after["skipped"], "paused")

    def test_session_end_resets_strength(self) -> None:
        client = FakeClient(strength=10)
        controller = BridgeController(self.make_config("strength"), client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "session_end", "id": "end"})
        self.assertTrue(result["applied"])
        self.assertEqual(client.strength, 0)
        self.assertEqual(client.calls[-1][0], "reset_strength")

    def test_dry_run_does_not_touch_client(self) -> None:
        cfg = self.make_config("fire")
        cfg["dghub"]["dry_run"] = True
        client = FakeClient()
        controller = BridgeController(cfg, client, clock=lambda: 0.0)
        result = controller.handle_event({"type": "hp_drop", "delta": -0.05, "id": "dry"})
        self.assertTrue(result["dry_run"])
        self.assertEqual(client.calls, [])


class PrepareTests(unittest.TestCase):
    def test_prepare_zeros_random_and_strength_and_sets_pulse(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["dghub"]["pulse_id"] = "my-pulse"
        cfg["dghub"]["zero_random_strength"] = True
        cfg["dghub"]["reset_strength_on_start"] = True
        client = PrepareClient()
        prepare_dghub(cfg, client)
        self.assertEqual(client.random_strength, 0)
        self.assertEqual(client.strength, 0)
        self.assertEqual(client.pulse_id, "my-pulse")
        names = [name for name, _ in client.calls]
        self.assertIn("set_random_strength", names)
        self.assertIn("reset_strength", names)
        self.assertIn("set_pulse", names)

    def test_placeholder_client_id(self) -> None:
        self.assertTrue(is_placeholder_client_id("REPLACE_ME"))
        self.assertTrue(is_placeholder_client_id("  "))
        self.assertFalse(is_placeholder_client_id("some-uuid"))


if __name__ == "__main__":
    unittest.main()
