"""Tests for the stuck/buffering stream recovery path.

Run with: python -m unittest tests.test_stream_health -v
(from the repo root)
"""
import http.client
import json
import os
import sys
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import autoRustDrops as app


class RecordStreamHealthEventTests(unittest.TestCase):
    def setUp(self):
        with app.state_lock:
            app.state["stream_reloads"] = 0
            app.state["log"].clear()
            app.state["log_seq"] = 0

    def _last_log_message(self):
        with app.state_lock:
            return app.state["log"][-1]["message"]

    def test_reload_action_increments_counter_and_logs(self):
        app.record_stream_health_event("shroud", "buffering - no playback progress", "reload")

        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 1)
        self.assertIn("shroud", self._last_log_message())
        self.assertIn("reloaded", self._last_log_message())

    def test_repeated_reloads_accumulate(self):
        for _ in range(3):
            app.record_stream_health_event("shroud", "buffering", "reload")

        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 3)

    def test_give_up_action_does_not_increment_counter(self):
        app.record_stream_health_event("shroud", "buffering", "give-up")

        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 0)
        self.assertIn("leaving it", self._last_log_message())

    def test_unknown_action_is_ignored_without_error(self):
        app.record_stream_health_event("shroud", "???", "something-else")

        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 0)
            self.assertEqual(app.state["log_seq"], 0)


class StreamHealthEndpointTests(unittest.TestCase):
    """Exercises the real HTTP handler end to end on an ephemeral port."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.DashboardHandler)
        cls.port = cls.server.server_address[1]
        import threading
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        with app.state_lock:
            app.state["stream_reloads"] = 0

    def _post(self, body_dict, origin="chrome-extension://abc123"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        body = json.dumps(body_dict).encode("utf-8") if body_dict is not None else b"not json"
        conn.request("POST", "/api/stream-health", body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status

    def test_rejects_requests_without_extension_origin(self):
        status = self._post({"channel": "shroud", "reason": "x", "action": "reload"}, origin=None)
        self.assertEqual(status, 403)
        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 0)

    def test_rejects_malformed_json(self):
        status = self._post(None)
        self.assertEqual(status, 400)

    def test_rejects_missing_fields(self):
        status = self._post({"channel": "shroud"})
        self.assertEqual(status, 400)

    def test_accepts_valid_reload_report(self):
        status = self._post({"channel": "shroud", "reason": "buffering", "action": "reload"})
        self.assertEqual(status, 204)
        with app.state_lock:
            self.assertEqual(app.state["stream_reloads"], 1)


if __name__ == "__main__":
    unittest.main()
