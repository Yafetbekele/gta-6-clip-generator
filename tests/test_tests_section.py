import unittest

from gta_clips import view_tracking as vt


class TestsSectionTest(unittest.TestCase):
    def test_shows_each_test_with_plain_names_modes_and_trial_badges(self):
        shares = {"updated": 0, "tests": {
            "filler": {"none": {"share": 0.2, "posts": 7, "views": 4},
                       "gta_mega_ramp": {"share": 0.5, "posts": 34, "views": 43, "stayed": 21.4, "stayed_posts": 6},
                       "subway_surfers": {"share": 0.3, "posts": 47, "views": 30}},
            "cut": {"15+5": {"share": 0.5, "posts": 2, "views": 9}, "30+30": {"share": 0.5, "posts": 175, "views": 26}}}}
        html = vt.render_tests(shares, {"filler": "test", "test_cuts": False})
        self.assertIn("Background gameplay", html)
        self.assertIn("No background<span class=\"badge\">Trial 7/20</span>", html)
        self.assertIn("GTA mega ramp<span class=\"badge good\">Leading</span>", html)
        self.assertIn("15s before + 5s after", html)
        self.assertIn('title="6 posts with Analytics">21%', html)
        self.assertIn('<span class="mode test">Testing</span>', html)
        self.assertIn('<span class="mode off">Off</span>', html)

    def test_nothing_shown_without_saved_shares(self):
        self.assertEqual(vt.render_tests({}, {}), "")


if __name__ == "__main__":
    unittest.main()
