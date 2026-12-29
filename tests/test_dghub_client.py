import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dghub import DGHubClient


class MockDGHubHandler(BaseHTTPRequestHandler):
    def _json(self, payload) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self.server.requests.append(("GET", self.path, None))  # type: ignore[attr-defined]
        if self.path.endswith("/strength"):
            self._json({"status": 1, "strengthConfig": {"strength": 5, "randomStrength": 0}})
        elif self.path.endswith("/pulse_list"):
            self._json({"status": 1, "pulseList": [{"id": "p1", "name": "test"}]})
        elif self.path.endswith("/pulse"):
            self._json({"status": 1, "pulseId": "p1"})
        else:
            self._json(
                {
                    "status": 1,
                    "strengthConfig": {"strength": 5, "randomStrength": 0},
                    "currentPulseId": "p1",
                    "clientStrength": {"strength": 0, "limit": 20},
                }
            )

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
        self.server.requests.append(("POST", self.path, payload))  # type: ignore[attr-defined]
        self._json({"status": 1, "code": "OK", "message": "ok"})

    def log_message(self, format, *args) -> None:  # noqa: A002
        pass


class DGHubClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockDGHubHandler)
        self.server.requests = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.client = DGHubClient(f"http://{host}:{port}", "abc")

    def tearDown(self) -> None:
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_endpoints_and_payloads(self) -> None:
        game = self.client.get_game()
        self.assertEqual(game["currentPulseId"], "p1")
        self.assertEqual(self.client.get_strength_config()["strength"], 5)

        self.client.set_strength(add=3)
        self.client.set_strength(sub=2)
        self.client.fire(strength=10, time_ms=800, override=True, pulse_id="p1")
        self.client.set_pulse("p1")

        recorded = self.server.requests
        self.assertEqual(recorded[0][0], "GET")
        self.assertEqual(recorded[0][1], "/api/v2/game/abc")
        self.assertEqual(recorded[2][2], {"strength": {"add": 3.0}})
        self.assertEqual(recorded[3][2], {"strength": {"sub": 2.0}})
        self.assertEqual(
            recorded[4][2],
            {"strength": 10.0, "time": 800, "override": True, "pulseId": "p1"},
        )
        self.assertEqual(recorded[5][2], {"pulseId": "p1"})


if __name__ == "__main__":
    unittest.main()
