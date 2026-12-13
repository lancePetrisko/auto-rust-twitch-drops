import unittest
from unittest import mock

import autoRustDrops as app

STREAMERS = [("alice", "https://twitch.tv/alice", "ONLINE", 0, "Box", "")]
DROP_TYPES = {"Box": {"match": "Box", "minutes": 120}}


class FetchFailureTests(unittest.TestCase):
    def test_failed_fetch_keeps_last_list_and_retries_soon(self):
        config = dict(app.DEFAULT_CONFIG)
        with mock.patch.dict(app.state, {"streamers": [], "drop_types": {}, "twitch_payload": None}), \
             mock.patch.object(app, "load_config", return_value=config), \
             mock.patch.object(app, "render_dashboard") as render, \
             mock.patch.object(app, "log_event"), \
             mock.patch.object(app, "get_streamer_links") as fetch:
            fetch.return_value = (STREAMERS, DROP_TYPES)
            app.run_poll_cycle()
            fetch.side_effect = TimeoutError("read timed out")
            delay = app.run_poll_cycle()

            self.assertEqual(delay, app.FETCH_RETRY_SECONDS)
            self.assertEqual(app.state["streamers"], STREAMERS)
            self.assertEqual(app.state["drop_types"], DROP_TYPES)
            self.assertEqual(render.call_args.args[0], STREAMERS)


if __name__ == "__main__":
    unittest.main()
