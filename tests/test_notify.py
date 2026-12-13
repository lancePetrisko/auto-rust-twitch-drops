import unittest
from unittest import mock

import requests

import notify

STREAMERS = [
    ("alice", "https://twitch.tv/alice", "ONLINE", 1, "Team Box", ""),
    ("bob", "https://twitch.tv/bob", "OFFLINE", 1, "Team Box", ""),
]
HALF = ("50%", 60)


def ok(result):
    return mock.Mock(json=mock.Mock(return_value={"ok": True, "result": result}))


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.notifier = notify.Notifier(self.logs.append)
        self.settings = self._patch("notify.load_settings", return_value=("SECRET", "42"))
        self.post = self._patch("notify.requests.post", return_value=ok({"message_id": 7}))

    def _patch(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def sent(self):
        return [(c.args[0].rsplit("/", 1)[-1], c.kwargs["json"]) for c in self.post.call_args_list]

    def test_off_without_settings(self):
        self.settings.return_value = ("", "")
        self.notifier.handle({"alice": HALF}, set(), STREAMERS)
        self.post.assert_not_called()

    def test_teammates_share_one_line_and_live_message_is_edited(self):
        self.notifier.handle({"alice": HALF, "bob": HALF}, set(), STREAMERS)
        self.notifier.handle({"alice": HALF, "bob": HALF}, set(), STREAMERS)
        self.notifier.handle({"alice": ("75%", 30)}, set(), STREAMERS)

        (first, params), (second, edit) = self.sent()
        self.assertEqual(first, "sendMessage")
        self.assertTrue(params["disable_notification"])
        self.assertEqual(params["text"], "Drop progress\nTeam Box: 50% (60 min left)")
        self.assertEqual(second, "editMessageText")
        self.assertEqual(edit["message_id"], 7)

    def test_ready_alert_fires_once(self):
        for _ in range(2):
            self.notifier.handle({}, {"alice", "bob"}, STREAMERS)
        self.notifier.handle({}, set(), STREAMERS)
        self.notifier.handle({}, {"alice"}, STREAMERS)

        alerts = [p for _, p in self.sent() if p["text"].startswith("Ready")]
        self.assertEqual(len(alerts), 1)
        self.assertFalse(alerts[0]["disable_notification"])

    def test_deleted_live_message_is_replaced(self):
        self.notifier.handle({"alice": HALF}, set(), STREAMERS)
        self.post.side_effect = [
            mock.Mock(json=mock.Mock(return_value={"ok": False, "description": "message to edit not found"})),
            ok({"message_id": 8}),
        ]
        self.notifier.handle({"alice": ("75%", 30)}, set(), STREAMERS)
        self.assertEqual(self.notifier.message_id, 8)

    def test_errors_never_include_token(self):
        self.post.side_effect = requests.ConnectionError("https://api.telegram.org/botSECRET/sendMessage")
        self.notifier.handle({"alice": HALF}, {"bob"}, STREAMERS)
        self.assertEqual(self.logs, ["Telegram notification failed: ConnectionError"])


if __name__ == "__main__":
    unittest.main()
