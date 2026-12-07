import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from gta_clips.android_queue import AndroidQueue, caption, post_url
from gta_clips.android_device import Adb, NeedsUser, PhoneUI, nodes
from gta_clips.android_upload import initialize, publish_one, set_enabled, replay_receipts

NOTE='''Channel: Test

Title:
Funny moment | @streamer

Description:
Credit @streamer https://www.twitch.tv/streamer

Hashtags:
#Clips

Clip ID: clip-one
'''


class FakePhone:
    def __init__(self, fail=None, link='https://www.tiktok.com/@correct/video/12345/'):
        self.fail=fail;self.link=link;self.post_taps=0;self.reads=0
    def verify_account(self,expected):
        if self.fail=='identity':raise NeedsUser('Wrong account is signed in')
    def read_latest_link(self,*a,**kw):
        self.reads+=1
        return None if self.reads==1 else self.link
    def prepare(self,*a):
        if self.fail=='prepare':raise NeedsUser('Missing composer caption control')
    def assert_composer(self,*a):pass
    def submit(self):
        self.post_taps+=1
        if self.fail=='tap':raise ConnectionError('USB disconnected after tap')
    def wait_submission(self):
        if self.fail=='receipt':raise NeedsUser('No completion signal')


class FakeAdb:
    def push_video(self,clip):return '/sdcard/Movies/TwitchClips/tc_'+clip.digest[:24]+'.mp4','content://media/external/video/media/1'
    def remove_video(self,*a):pass


class AndroidTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        source={'ready_folder':'ready','state_dir':'data/browser-upload','accounts':{'set1':{'tiktok':{'handle':'correct'},'instagram':{'handle':'igcorrect'}}}}
        self.source=self.root/'browser-upload.json';self.source.write_text(json.dumps(source))
        self.settings=self.root/'android-upload.json';initialize(self.settings,self.source,'PHONE1')
        self.q=AndroidQueue(self.settings)
        folder=self.root/'ready/2026-12-07/set1';folder.mkdir(parents=True)
        self.file=folder/'0001 clip.mp4';self.file.write_bytes(b'video')
        self.file.with_suffix('.txt').write_text(NOTE)

    def count(self):
        with self.q.db() as db:return db.execute('SELECT COUNT(*) FROM posts').fetchone()[0]

    def test_initialization_never_enables_any_posting(self):
        self.assertFalse(self.q.config['enabled'])
        self.assertTrue(all(not t['enabled'] for t in self.q.config['accounts']['set1'].values()))
        with self.assertRaises(NeedsUser):set_enabled(self.q,'set1','tiktok',True)
        self.assertFalse(self.q.verified('set1','tiktok'))

    def test_preflight_failure_does_not_consume_quota(self):
        phone=FakePhone(fail='prepare')
        r=publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertIn('preflight',r['status']);self.assertEqual(self.count(),0);self.assertEqual(phone.post_taps,0)

    def test_wrong_identity_never_sends_video_or_posts(self):
        phone=FakePhone(fail='identity')
        adb=FakeAdb();adb.push_video=lambda _:self.fail('Wrong account must not receive video')
        publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(adb,phone))
        self.assertEqual(self.count(),0);self.assertEqual(phone.post_taps,0)

    def test_preview_does_not_claim_or_publish(self):
        phone=FakePhone()
        r=publish_one(self.q,'set1','tiktok',phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertIn('preview',r['status']);self.assertEqual(self.count(),0);self.assertEqual(phone.post_taps,0)

    def test_lost_post_result_is_held_and_never_tapped_twice(self):
        phone=FakePhone(fail='tap')
        r=publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertEqual(r['status'],'needs review');self.assertEqual(self.count(),1);self.assertEqual(phone.post_taps,1)
        with self.q.db() as db:self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'held')
        self.assertIn('needs review',self.q.readiness('set1','tiktok',scheduled=False))

    def test_success_is_recorded_in_shared_ledger_and_test_gate_is_per_destination(self):
        phone=FakePhone()
        with patch('gta_clips.ready_cleanup.cleanup_used'):
            r=publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertEqual(r['status'],'posted');self.assertEqual(self.count(),1)
        set_enabled(self.q,'set1','tiktok',True)
        with self.assertRaises(NeedsUser):set_enabled(self.q,'set1','instagram',True)
        self.assertEqual(self.q.readiness('set1','tiktok',scheduled=False),'waiting for interval/daily limit')

    def test_wrong_handle_publication_link_is_not_marked_success(self):
        phone=FakePhone(link='https://www.tiktok.com/@somebodyelse/video/12345/')
        r=publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertEqual(r['status'],'needs review')
        with self.q.db() as db:self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'held')

    def test_bad_sidecar_does_not_block_next_clip_or_other_account(self):
        bad=self.file.with_name('0000 broken.mp4');bad.write_bytes(b'broken')
        clips=list(self.q.candidates('set1','tiktok'));self.assertEqual(len(clips),1)
        with self.q.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM android_bad_clips').fetchone()[0],1)

    def test_cap_is_three_rolling_attempts_and_no_burst_after_restart(self):
        now=time.time()
        with self.q.db() as db:
            for i,hours in enumerate((23,15,9)):
                db.execute('INSERT INTO posts VALUES(?,?,?,?,?,?,NULL,?,?)',('tiktok','set1',f'old{i}',f'digest{i}','held',now-hours*3600,'','uncertain'))
        self.assertEqual(self.q.readiness('set1','tiktok',scheduled=False),'waiting for interval/daily limit')
        self.assertEqual(AndroidQueue(self.settings).readiness('set1','tiktok',scheduled=False),'waiting for interval/daily limit')

    def test_duplicate_digest_is_skipped_across_sets_and_platforms(self):
        clip=next(self.q.candidates('set1','tiktok'))
        with self.q.db() as db:db.execute('INSERT INTO posts VALUES(?,?,?,?,?,?,NULL,?,?)',('youtube','another-set','other-id',clip.digest,'posted',0,'',''))
        self.assertEqual(list(self.q.candidates('set1','tiktok')),[])

    def test_configuration_rejects_duplicate_handles_and_excess_limits(self):
        cfg=self.q.config;cfg['accounts']['set1']['tiktok']['daily_limit']=4
        self.settings.write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):AndroidQueue(self.settings)

    def test_crashed_submission_remains_held(self):
        clip=next(self.q.candidates('set1','tiktok'))
        self.q.mark_verified('set1','tiktok')
        attempt=self.q.claim_submission('set1','tiktok',clip)
        self.q.recover_crash()
        with self.q.db() as db:self.assertEqual(db.execute('SELECT state FROM android_attempts WHERE id=?',(attempt,)).fetchone()[0],'held')

    def test_corrupt_receipt_does_not_prevent_replaying_valid_receipt(self):
        clip=next(self.q.candidates('set1','tiktok'));self.q.mark_verified('set1','tiktok')
        attempt=self.q.claim_submission('set1','tiktok',clip)
        folder=self.q.state/'receipts';folder.mkdir(parents=True)
        (folder/'bad.json').write_text('broken')
        (folder/'good.json').write_text(json.dumps({'attempt':attempt,'url':'https://www.tiktok.com/@correct/video/12345/'}))
        replay_receipts(self.q)
        with self.q.db() as db:self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'posted')
        self.assertTrue((folder/'bad.json').exists());self.assertFalse((folder/'good.json').exists())


class SelectorTests(unittest.TestCase):
    def test_other_app_screens_are_never_captured(self):
        class Device:
            def app_current(self):return {'package':'com.google.android.gms'}
            def dump_hierarchy(self):raise AssertionError('Must not inspect another app/login screen')
        phone=PhoneUI.__new__(PhoneUI);phone.d=Device();phone.package='com.instagram.android'
        with self.assertRaises(NeedsUser):phone.xml()

    def test_keyboard_and_system_nodes_are_excluded(self):
        class Device:
            def app_current(self):return {'package':'app.target'}
            def dump_hierarchy(self):return '<hierarchy><node package="keyboard" text="private suggestion"/><node package="app.target" text="Public profile"/></hierarchy>'
        phone=PhoneUI.__new__(PhoneUI);phone.d=Device();phone.package='app.target'
        xml=phone.xml();self.assertNotIn('private suggestion',xml);self.assertIn('Public profile',xml)

    def test_selectors_are_exact_and_ambiguous_controls_remain_ambiguous(self):
        xml='<hierarchy><node text="Post" bounds="[0,0][10,20]"/><node text="Post" bounds="[20,0][40,20]"/><node text="Post now" bounds="[0,30][10,50]"/></hierarchy>'
        self.assertEqual(len(nodes(xml,{'text':'Post'})),2)
        self.assertEqual(len(nodes(xml,{'text':'Post','index':0})),1)
        with self.assertRaises(ValueError):nodes(xml,{})

    def test_urls_reject_profiles_and_foreign_hosts(self):
        for value in ('https://www.tiktok.com/@correct','https://evil.example/reel/abc/','http://instagram.com/reel/abc/'):
            with self.assertRaises(ValueError):post_url('instagram',value)
        self.assertEqual(post_url('instagram','https://www.instagram.com/reel/AbC/?utm_source=copy'),'https://www.instagram.com/reel/AbC/')


if __name__=='__main__':unittest.main()
