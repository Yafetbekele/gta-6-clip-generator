import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gta_clips.android_device import NeedsUser, nodes
from gta_clips.android_queue import AndroidQueue
from gta_clips.android_upload import initialize
from gta_clips.android_views import DEFAULTS, collect_views, display_count, read_profile_posts

TT = 'com.zhiliaoapp.musically:id/'


def screen(*rows):
    body = ''.join(f'<node text="{t}" content-desc="{d}" resource-id="{r}" class="" package="p" bounds="{b}"/>'
                   for t, d, r, b in rows)
    return f'<hierarchy><node text="" content-desc="" resource-id="" class="" package="p" bounds="[0,0][720,1510]">{body}</node></hierarchy>'


class FakeDevice:
    def __init__(self, phone): self.phone = phone; self.swipes = 0
    def window_size(self): return 720, 1510
    def swipe_points(self, *a): self.swipes += 1
    def press(self, key): self.phone.open = None


class FakeProfile:
    """A TikTok profile with two videos already scrolled into view."""
    def __init__(self, links=('https://www.tiktok.com/@correct/video/111/', 'https://www.tiktok.com/@correct/video/222/')):
        self.links = links; self.open = None; self.d = FakeDevice(self); self.app = {'selectors': {}}
    def xml(self):
        if self.open is None:
            return screen(('', 'Profile', TT + 'ok0', '[576,1418][720,1510]'),
                          ('1.2K', '', TT + 'tv_play_count', '[8,450][238,480]'),
                          ('92', '', TT + 'tv_play_count', '[248,450][478,480]'))
        likes = ('5', '0')[self.open]
        return screen(('', f'Like video. {likes} likes', TT + 'g65', '[600,775][720,888]'),
                      ('', 'Share video.  shares', TT + 'g65', '[600,1114][720,1204]'),
                      ('', 'Read or add comments. Add 1st comments', TT + 'eoe', '[600,888][720,1001]'))
    def select(self, name, *, xml=None, optional=False):
        found = nodes(xml or self.xml(), {'resource_id': TT + 'ok0'}) if name == 'profile_tab' else []
        return found[0] if found else None
    def find(self, specs, *, xml=None, optional=False, label=''):
        found = [n for spec in specs for n in nodes(xml or self.xml(), spec)]
        return found[0] if found else None
    def tap_node(self, node):
        self.open = 0 if node.get('bounds').startswith('[8,') else 1
    def copy_post_link(self, share=None):
        return self.links[self.open]


class ReaderTests(unittest.TestCase):
    def test_counts_are_parsed_as_shown(self):
        self.assertEqual(display_count('170'), 170)
        self.assertEqual(display_count('1,234'), 1234)
        self.assertEqual(display_count('12.3K'), 12300)
        self.assertEqual(display_count('1.2M'), 1200000)
        self.assertIsNone(display_count(''))
        self.assertIsNone(display_count('Add 1st'))
        # Instagram writes the count inside a sentence; its full stop is not a decimal point.
        import re
        tile = 'Reel by someone. View Count 170. Double tap to play or pause.'
        self.assertEqual(display_count(re.search(DEFAULTS['instagram']['views_pattern'], tile).group(1)), 170)
        self.assertEqual(display_count(re.search(DEFAULTS['instagram']['likes_pattern'], 'Like number is 1. View likes').group(1)), 1)

    @patch('gta_clips.android_views.time.sleep', lambda _: None)
    def test_each_tile_is_matched_to_its_own_link(self):
        phone = FakeProfile()
        posts = read_profile_posts(phone, DEFAULTS['tiktok'])
        self.assertEqual(posts, [
            {'url': 'https://www.tiktok.com/@correct/video/111/', 'views': 1200, 'likes': 5, 'comments': None},
            {'url': 'https://www.tiktok.com/@correct/video/222/', 'views': 92, 'likes': 0, 'comments': None}])


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        source = {'ready_folder': 'ready', 'state_dir': 'data/browser-upload',
                  'accounts': {'set1': {'tiktok': {'handle': 'correct'}, 'instagram': {'handle': 'igcorrect'}}}}
        (root / 'browser-upload.json').write_text(json.dumps(source))
        settings = root / 'android-upload.json'; initialize(settings, root / 'browser-upload.json', 'PHONE1')
        cfg = json.loads(settings.read_text()); cfg['accounts']['set1']['tiktok']['handle'] = 'correct'
        settings.write_text(json.dumps(cfg))
        self.q = AndroidQueue(settings); self.q.state.mkdir(parents=True, exist_ok=True)
        # Only accounts found signed in on the phone are visited.
        (self.q.state / 'phone-accounts.json').write_text(json.dumps({'tiktok': {'set1': 'correct'}}))
        with self.q.db() as db:
            db.execute('INSERT INTO posts VALUES(?,?,?,?,?,?,?,?,?)', ('tiktok', 'set1', 'clip-one', 'd1', 'posted',
                                                                      1000, 1100, 'https://www.tiktok.com/@correct/video/111/', ''))
        self.state = root / 'data' / 'state.sqlite3'
        db = sqlite3.connect(self.state); db.execute('CREATE TABLE clips(id TEXT, title TEXT)')
        db.execute("INSERT INTO clips VALUES('clip-one','Funny moment')"); db.commit(); db.close()

    def factory(self, phone):
        phone.verify_account = lambda expected, switch=True: None
        phone.fresh_start = lambda: None
        phone.restore_keyboard = lambda: None
        return lambda *_: (None, phone)

    @patch('gta_clips.android_views.time.sleep', lambda _: None)
    def test_views_are_saved_for_known_and_unmatched_posts(self):
        result = collect_views(self.q, self.factory(FakeProfile()), now=5000)
        self.assertEqual(result[0]['saved'], 2)
        db = sqlite3.connect(self.state)
        rows = db.execute('SELECT p.video_id,p.clip_id,s.views,s.published FROM posts p JOIN post_stats s USING(platform,video_id) ORDER BY 1').fetchall()
        self.assertEqual(rows, [('111', 'clip-one', 1200, 1100.0), ('222', None, 92, None)])
        db.close()
        with self.q.db() as ledger:
            check = ledger.execute('SELECT successful FROM metric_collection_checks').fetchone()[0]
        self.assertEqual(check, 1)
        # Not due again for six hours; nothing touches the phone.
        self.assertEqual(collect_views(self.q, lambda *_: self.fail('too soon'), now=6000), [])

    @patch("gta_clips.android_views.time.sleep", lambda _: None)
    def test_failed_read_is_reported_and_retried_later(self):
        phone = FakeProfile()
        result = collect_views(self.q, lambda *_: (_ for _ in ()).throw(NeedsUser('Phone is locked')), now=5000)
        self.assertIn('locked', result[0]['error'])
        with self.q.db() as ledger:
            row = ledger.execute('SELECT successful,detail FROM metric_collection_checks').fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(collect_views(self.q, lambda *_: self.fail('backing off'), now=5000 + 7 * 3600), [])
        self.assertEqual(len(collect_views(self.q, self.factory(phone), now=5000 + 13 * 3600)), 1)


if __name__ == '__main__':
    unittest.main()
