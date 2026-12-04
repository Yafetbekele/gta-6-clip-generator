import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from gta_clips.view_tracking import export_tracking


class TrackingExportTests(unittest.TestCase):
    def test_exports_latest_and_history_without_changing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            data.mkdir()
            settings = root / 'browser-upload.json'
            settings.write_text('{}')
            db = sqlite3.connect(data / 'state.sqlite3')
            db.executescript('''CREATE TABLE posts(platform,video_id,clip_id,account,url);
                CREATE TABLE post_stats(platform,video_id,fetched,views,likes,comments);
                INSERT INTO posts VALUES('youtube','abcdefg','<clip>','gta6-1','https://youtube.com/shorts/abcdefg');
                INSERT INTO post_stats VALUES('youtube','abcdefg',1,10,1,0);
                INSERT INTO post_stats VALUES('youtube','abcdefg',2,25,2,1);''')
            db.close()
            before = (data / 'state.sqlite3').read_bytes()
            folder = export_tracking(settings)
            self.assertEqual(json.loads((folder / 'posts.json').read_text())[0]['views'], 25)
            self.assertEqual(len(json.loads((folder / 'view-history.json').read_text())), 2)
            self.assertIn('&lt;clip&gt;', (folder / 'index.html').read_text())
            self.assertEqual((data / 'state.sqlite3').read_bytes(), before)
            export_tracking(settings)

    def test_banned_accounts_and_retired_platform_rows_are_left_off_the_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            settings = root / 'browser-upload.json'
            settings.write_text('{}')
            # Old configs still name retired platforms; those entries must not break the export.
            (root / 'config.toml').write_text(
                '[[accounts]]\nname = "gta6-1"\nbanned = ["youtube"]\n'
                '[[accounts]]\nname = "gta6-2"\nbanned = ["instagram"]\n')
            db = sqlite3.connect(root / 'data' / 'state.sqlite3')
            db.executescript('''CREATE TABLE posts(platform,video_id,clip_id,account,url);
                CREATE TABLE post_stats(platform,video_id,fetched,views,likes,comments);
                CREATE TABLE clips(id,title);
                INSERT INTO clips VALUES('c1','Banned moment');
                INSERT INTO clips VALUES('c2','Old platform moment');
                INSERT INTO clips VALUES('c3','Live moment');
                INSERT INTO posts VALUES('youtube','abcdefghijk','c1','gta6-1','');
                INSERT INTO posts VALUES('instagram','Old1','c2','gta6-2','https://www.instagram.com/old/reel/Old1/');
                INSERT INTO posts VALUES('youtube','defghijklmn','c3','gta6-2','https://youtube.com/shorts/defghijklmn');
                INSERT INTO post_stats VALUES('youtube','abcdefghijk',1,5000,NULL,NULL);
                INSERT INTO post_stats VALUES('instagram','Old1',1,4000,NULL,NULL);
                INSERT INTO post_stats VALUES('youtube','defghijklmn',1,120,3,0);''')
            db.close()
            folder = export_tracking(settings)
            page = (folder / 'index.html').read_text(encoding='utf-8')
            self.assertNotIn('5,000', page)
            self.assertNotIn('Banned moment', page)
            self.assertNotIn('Old platform moment', page)
            self.assertIn('Live moment', page)
            self.assertIn('<b>120</b>', page)
            self.assertIn('1 posts on banned accounts are hidden', page)
            # The downloads keep every stored row, including old ones.
            self.assertEqual(len(json.loads((folder / 'posts.json').read_text())), 3)

    def test_empty_install_report_does_not_invent_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'browser-upload.json'
            settings.write_text('{}')
            folder = export_tracking(settings)
            self.assertEqual(json.loads((folder / 'posts.json').read_text()), [])
            self.assertIn('No linked posts', (folder / 'index.html').read_text())
