"""Pure, offline simulation and loopback HTTP contracts."""
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from flightdeck import create_server, snapshot


class DecisionLabTest(unittest.TestCase):
    def setUp(self):
        self.data = snapshot()
        self.rows = {row["id"]: row for row in self.data["scenarios"]}

    def test_evidence_is_synthetic_and_aggregate_is_consistent(self):
        self.assertEqual("synthetic", self.data["source"])
        self.assertEqual({
            "scenarios": 5, "attempts": 5, "automatic_retries": 0,
            "key_changes": 0, "outcomes": {o: 1 for o in (
                "complete", "wait", "review", "stop", "partial")}
        }, self.data["aggregate"])
        for row in self.rows.values():
            self.assertEqual((1, 0, 0), (
                row["attempts"], row["automatic_retries"], row["key_changes"]))
            times = [event["at_ms"] for event in row["trace"]]
            self.assertEqual(times, sorted(times))
            self.assertEqual(row["latency_ms"], times[-1])

    def test_decisions_respect_rate_limit_auth_and_partial_stream(self):
        self.assertEqual(("429", "wait", 60, 0), tuple(
            self.rows["rate_limit"][k] for k in
            ("status", "outcome", "retry_after_s", "manual_retry_budget")))
        self.assertEqual(("401", "stop", 0),
                         tuple(self.rows["invalid_auth"][k] for k in
                               ("status", "outcome", "manual_retry_budget")))
        self.assertEqual(("partial", 0), tuple(
            self.rows["stream_partial"][k] for k in
            ("outcome", "manual_retry_budget")))
        self.assertEqual(("review", 1), tuple(
            self.rows["server_error"][k] for k in
            ("outcome", "manual_retry_budget")))

    def test_loopback_readonly_service(self):
        with create_server(0) as server:
            self.assertEqual("127.0.0.1", server.server_address[0])
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with urlopen(base + "/api/scenarios", timeout=3) as response:
                    self.assertEqual(self.data, json.load(response))
                    self.assertEqual("no-store", response.headers["Cache-Control"])
                    self.assertIn("default-src 'none'",
                                  response.headers["Content-Security-Policy"])
                with urlopen(base, timeout=3) as response:
                    self.assertIn(b"RX Flight Deck", response.read())
                for request, code in (
                    (Request(base + "/unknown"), 404),
                    (Request(base + "/api/scenarios?anything=1"), 400),
                    (Request(base + "/api/scenarios", data=b"demo"), 405),
                ):
                    with self.assertRaises(HTTPError) as exc:
                        urlopen(request, timeout=3)
                    self.assertEqual(code, exc.exception.code)
            finally:
                server.shutdown()
                t.join(3)


if __name__ == "__main__":
    unittest.main()
