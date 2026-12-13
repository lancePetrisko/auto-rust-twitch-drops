import unittest

import autoRustDrops as app


class VanishedDropTests(unittest.TestCase):
    def setUp(self):
        app.state["last_progress"] = {}
        app.state["twitch_synced_at"] = 1000

    def find(self, in_progress, now, claimed=()):
        return app.find_vanished_drops(set(), in_progress, set(claimed), now)

    def test_nearly_done_drop_that_vanishes_is_ready_after_its_time(self):
        self.find({"alice": ("94%", 7)}, 1000)
        self.assertEqual(self.find({}, 1060), set())
        self.assertEqual(self.find({}, 1000 + 7 * 60), {"alice"})
        self.assertEqual(self.find({}, 2000), {"alice"})   # stays ready until claimed

    def test_claimed_drop_is_forgotten(self):
        self.find({"alice": ("99%", 1)}, 1000)
        self.assertEqual(self.find({}, 2000, claimed={"alice"}), set())
        self.assertEqual(self.find({}, 3000), set())

    def test_early_drop_that_vanishes_is_not_ready(self):
        self.find({"alice": ("40%", 72)}, 1000)
        self.assertEqual(self.find({}, 10**6), set())

    def test_drop_that_comes_back_is_not_ready(self):
        self.find({"alice": ("94%", 7)}, 1000)
        self.assertEqual(self.find({"alice": ("95%", 6)}, 2000), set())


if __name__ == "__main__":
    unittest.main()
