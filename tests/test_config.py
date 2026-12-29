import copy
import unittest

from config import ConfigError, DEFAULT_CONFIG, deep_merge, validate_config


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)

    def test_default_config_is_valid(self) -> None:
        validate_config(self.cfg)

    def test_deep_merge_keeps_unspecified_fields(self) -> None:
        merged = deep_merge(self.cfg, {"vision": {"region": {"left": 1}}})
        self.assertEqual(merged["vision"]["region"]["left"], 1)
        self.assertEqual(merged["vision"]["region"]["top"], self.cfg["vision"]["region"]["top"])
        self.assertEqual(merged["dghub"]["client_id"], self.cfg["dghub"]["client_id"])

    def test_rejects_unknown_mode(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["dghub"]["mode"] = "wave"
        with self.assertRaises(ConfigError):
            validate_config(cfg)

    def test_rejects_non_loopback_bind(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["bridge"]["host"] = "0.0.0.0"
        with self.assertRaises(ConfigError):
            validate_config(cfg)

    def test_rejects_too_high_strength(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["dghub"]["max_strength"] = cfg["safety"]["hard_max_strength"] + 1
        with self.assertRaises(ConfigError):
            validate_config(cfg)

    def test_rejects_invalid_color_component(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["vision"]["hsv_lower"] = [200, 0, 0]
        with self.assertRaises(ConfigError):
            validate_config(cfg)

    def test_native_backend_defaults(self) -> None:
        self.assertEqual(self.cfg["dghub"]["backend"], "native")
        self.assertEqual(self.cfg["dghub"]["native"]["plugin_id"], "strinova_dghub")

    def test_rejects_invalid_native_plugin_id(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["dghub"]["native"]["plugin_id"] = "Bad Plugin!"
        with self.assertRaises(ConfigError):
            validate_config(cfg)

    def test_rejects_invalid_native_channel(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["dghub"]["native"]["channel"] = "c"
        with self.assertRaises(ConfigError):
            validate_config(cfg)


if __name__ == "__main__":
    unittest.main()
