import json
import math
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from gta_clips import adaptive, filler, hook_styles, trim


def logs(views, n):
    return [math.log1p(views)] * n


class SharesTest(unittest.TestCase):
    def test_winner_gets_most_but_loser_keeps_a_floor(self):
        found = adaptive.shares({"a": logs(500, 40), "b": logs(20, 40)}, ["a", "b"])
        self.assertAlmostEqual(sum(found.values()), 1)
        self.assertGreater(found["a"], 0.8)
        self.assertGreaterEqual(found["b"], adaptive.EXPLORE / 2 - 1e-9)

    def test_new_or_thin_arms_get_an_equal_trial_share(self):
        found = adaptive.shares({"a": logs(500, 40), "b": logs(20, 40), "new": logs(5000, 3)}, ["a", "b", "new"])
        self.assertAlmostEqual(found["new"], 1 / 3)
        self.assertAlmostEqual(sum(found.values()), 1)

    def test_no_data_means_equal_shares(self):
        self.assertEqual(adaptive.shares({}, ["x", "y"]), {"x": 0.5, "y": 0.5})

    def test_a_few_lucky_posts_cannot_take_over(self):
        # Just past the trial size, a big lead is softened by the prior toward the overall mean.
        found = adaptive.shares({"a": logs(100, 20) , "b": logs(100, 19) + logs(100000, 1)}, ["a", "b"])
        self.assertLess(found["b"], 0.75)

    def test_pick_is_stable_and_follows_shares(self):
        weights = {"a": 0.8, "b": 0.2}
        self.assertEqual(adaptive.pick(weights, "clip-1"), adaptive.pick(weights, "clip-1"))
        counts = Counter(adaptive.pick(weights, f"clip-{i}") for i in range(4000))
        self.assertAlmostEqual(counts["a"] / 4000, 0.8, delta=0.03)


class SavedSharesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def write(self, tests):
        (self.dir / adaptive.SHARES_FILE).write_text(json.dumps({"tests": tests}))

    def test_without_a_saved_file_versions_are_equal(self):
        self.assertEqual(adaptive.current(self.dir, "trim", ["trim", "none"]), {"trim": 0.5, "none": 0.5})

    def test_tests_follow_the_saved_shares(self):
        self.write({"trim": {"trim": {"share": 0.9}, "none": {"share": 0.1}},
                    "hook": {"quote": {"share": 0.7}, "plain": {"share": 0.1}, "tease": {"share": 0.1}, "none": {"share": 0.1}}})
        trims = Counter(trim.choose(f"c{i}", "test", self.dir) for i in range(2000))
        self.assertAlmostEqual(trims[trim.TRIM] / 2000, 0.9, delta=0.03)
        hooks = Counter(hook_styles.choose(f"c{i}", True, self.dir) for i in range(2000))
        self.assertAlmostEqual(hooks["quote"] / 2000, 0.7, delta=0.04)
        # Turning a test off or on still wins over the shares.
        self.assertIsNone(trim.choose("c1", "off", self.dir))
        self.assertEqual(trim.choose("c1", "on", self.dir), trim.TRIM)
        self.assertIsNone(hook_styles.choose("c1", False, self.dir))

    def test_a_just_added_filler_gets_a_trial_share(self):
        for kind in ("old_a", "old_b", "brand_new"):
            (self.dir / filler.FOLDER / kind).mkdir(parents=True)
            (self.dir / filler.FOLDER / kind / "x.mp4").write_bytes(b"")
        self.write({"filler": {"old_a": {"share": 0.7}, "old_b": {"share": 0.3}}})
        kinds = Counter(filler.choose(f"c{i}", "on", self.dir) for i in range(3000))
        self.assertAlmostEqual(kinds["brand_new"] / 3000, 1 / 3, delta=0.04)
        self.assertNotIn(filler.NONE, kinds)  # "on" never leaves a clip without filler.


if __name__ == "__main__":
    unittest.main()
