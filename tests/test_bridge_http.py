import copy
import threading
import unittest

import requests

from config import DEFAULT_CONFIG
from dghub import BridgeController, BridgeHTTPServer


class BridgeHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["dghub"]["dry_run"] = True
        cfg["bridge"]["token"] = "secret-token"
        self.cfg = cfg
        self.controller = BridgeController(cfg, None, dry_run=True, clock=lambda: 0.0)
        self.server = BridgeHTTPServer(("127.0.0.1", 0), self.controller)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_health(self) -> None:
        response = requests.get(f"{self.base_url}/health", timeout=2)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dry_run"])

    def test_missing_token_rejected(self) -> None:
        response = requests.post(
            f"{self.base_url}/events",
            json={"type": "hp_drop", "delta": -0.1, "id": "no-token"},
            timeout=2,
        )
        self.assertEqual(response.status_code, 401)

    def test_valid_event(self) -> None:
        response = requests.post(
            f"{self.base_url}/events",
            headers={"X-Bridge-Token": "secret-token"},
            json={
                "version": 1,
                "id": "e1",
                "type": "hp_drop",
                "hp_ratio": 0.9,
                "prev_ratio": 1.0,
                "delta": -0.1,
                "ts": 1.0,
            },
            timeout=2,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["applied"])

    def test_invalid_event_rejected(self) -> None:
        response = requests.post(
            f"{self.base_url}/events",
            headers={"X-Bridge-Token": "secret-token"},
            json={"version": 1, "id": "bad", "type": "hp_drop", "delta": 0.1},
            timeout=2,
        )
        self.assertEqual(response.status_code, 400)

    def test_panic(self) -> None:
        response = requests.post(
            f"{self.base_url}/panic",
            headers={"X-Bridge-Token": "secret-token"},
            timeout=2,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["paused"])
        health = requests.get(f"{self.base_url}/health", timeout=2).json()
        self.assertTrue(health["paused"])


if __name__ == "__main__":
    unittest.main()
