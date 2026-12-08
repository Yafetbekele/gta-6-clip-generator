import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from gta_clips import youtube_analytics as ya

# Text as the extension reads it from a live Engagement page (Dec 2026).
PAGE = ("Key metrics\n7 days\n28 days\nSince published\nMore\nEngaged views\n19\nDec 7, 2026, 7:14 AM\n"
        "Dec 7, 2026, 7:56 PM\n21\n14\n7\n0\nEngaged views\nAverage view duration\n0:11\n0:40\n0:20\n0:00\n"
        "Average view duration\nLikes\n1\n2\n1\n0\nLikes\nShares\n0\n2\n1\n0\nShares\n"
        "Key moments for audience retention\nSince published\nAudience retention isn't ready yet.\n"
        "Top remixed\nSince published\nNot enough data\nHow viewers engaged\n"
        "Shorts feed impressions • Since published\n15.0%\nStayed to watch\n85.0%\nSwiped away")


class ParseTest(unittest.TestCase):
    def test_reads_the_engagement_numbers(self):
        found = ya.parse(PAGE, "0:36")
        self.assertEqual(found["engaged_views"], 19)
        self.assertEqual(found["avg_view_seconds"], 11)
        self.assertEqual(found["likes"], 1)
        self.assertEqual(found["shares"], 0)
        self.assertEqual(found["stayed_percent"], 15.0)
        self.assertEqual(found["length_seconds"], 36)
        self.assertEqual(found["avg_view_percent"], 30.6)

    def test_rounded_or_missing_values_stay_unknown(self):
        found = ya.parse(PAGE.replace("Engaged views\n19", "Engaged views\n1.2K")
                         .replace("15.0%\nStayed to watch", "Not enough data"), "")
        self.assertIsNone(found["engaged_views"])
        self.assertNotIn("stayed_percent", found)
        self.assertIsNone(found["avg_view_percent"])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.settings = self.dir / "browser-upload.json"
        self.settings.write_text(json.dumps({}))
        (self.dir / "config.toml").write_text('[paths]\ndata_dir = "data"\n')

    def test_only_day_old_unread_posts_are_wanted(self):
        now = 1_000_000.0
        posted = {"aaaaaaaaaaa": now - 30 * 3600, "bbbbbbbbbbb": now - 3600, "ccccccccccc": now - 9 * 86400,
                  "ddddddddddd": now - 40 * 3600}
        self.assertEqual(ya.wanted(self.settings, posted, now), ["ddddddddddd", "aaaaaaaaaaa"])
        self.assertEqual(ya.save(self.settings, [{"video_id": "aaaaaaaaaaa", "text": PAGE, "length": "0:36"}],
                                 posted, now), 1)
        self.assertEqual(ya.wanted(self.settings, posted, now), ["ddddddddddd"])
        db = sqlite3.connect(self.dir / "data" / "state.sqlite3")
        self.assertEqual(db.execute("SELECT stayed_percent, avg_view_seconds FROM post_analytics").fetchone(), (15.0, 11.0))

    def test_rejects_videos_not_asked_for_and_skips_empty_pages(self):
        with self.assertRaises(ValueError):
            ya.save(self.settings, [{"video_id": "zzzzzzzzzzz", "text": PAGE}], {"aaaaaaaaaaa": 0})
        self.assertEqual(ya.save(self.settings, [{"video_id": "aaaaaaaaaaa", "text": "Key metrics"}], {"aaaaaaaaaaa": 0}), 0)


if __name__ == "__main__":
    unittest.main()
