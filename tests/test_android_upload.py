import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from gta_clips.android_queue import AndroidQueue, caption, post_url
from gta_clips.android_device import Adb, NeedsUser, PhoneUI, nodes
from gta_clips.android_upload import initialize, publish_one, set_enabled, replay_receipts, recheck_held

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

    def test_held_submission_is_confirmed_later_without_reuploading(self):
        phone=FakePhone(fail='receipt')
        r=publish_one(self.q,'set1','tiktok',publish=True,phone_factory=lambda *_:(FakeAdb(),phone))
        self.assertEqual(r['status'],'needs review')
        adb=FakeAdb();adb.push_video=lambda _:self.fail('Recheck must never upload')
        later=FakePhone();later.reads=1  # next read returns the public link
        found=recheck_held(self.q,phone_factory=lambda *_:(adb,later))
        self.assertEqual(found[0]['url'],'https://www.tiktok.com/@correct/video/12345/')
        self.assertEqual(later.post_taps,0)
        with self.q.db() as db:self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'posted')
        # Rate limited: a second pass right away does nothing.
        self.assertEqual(recheck_held(self.q,phone_factory=lambda *_:self.fail('too soon')),[])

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
    def test_share_uses_only_the_observed_exported_app_component(self):
        adb=Adb.__new__(Adb);calls=[]
        component='com.instagram.android/com.instagram.share.handleractivity.ReelShareHandlerActivity'
        def shell(*args,**kw):
            calls.append(args)
            return component if args[0]=='cmd' else 'Starting: Intent'
        adb.shell=shell;adb.can_read_videos=lambda package:True
        adb.share('content://media/external/video/media/123','com.instagram.android',component)
        self.assertEqual(calls[-1][-2:],('-n',component))
        self.assertIn('--grant-read-uri-permission',calls[-1])
        with self.assertRaises(ValueError):adb.share('content://media/external/video/media/123','com.instagram.android','other.app/Share')

    def test_missing_share_component_never_launches_an_alternative_destination(self):
        adb=Adb.__new__(Adb);calls=[]
        adb.shell=lambda *args,**kw:calls.append(args) or 'other/activity'
        adb.can_read_videos=lambda package:True
        with self.assertRaises(NeedsUser):
            adb.share('content://media/external/video/media/123','com.instagram.android','com.instagram.android/RemovedActivity')
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][0],'cmd')

    def test_share_stops_when_app_cannot_read_videos(self):
        adb=Adb.__new__(Adb);calls=[]
        adb.shell=lambda *args,**kw:calls.append(args) or 'android.permission.READ_MEDIA_VIDEO: granted=false'
        with self.assertRaises(NeedsUser):adb.share('content://media/external/video/media/123','com.zhiliaoapp.musically')
        self.assertFalse([c for c in calls if c[0]=='am'])

    def test_temporary_account_switch_handoff_waits_without_capturing_other_apps(self):
        class Device:
            def __init__(self):self.calls=0
            def app_current(self):
                self.calls+=1
                return {'package':None if self.calls<3 else 'app.target'}
            def dump_hierarchy(self):
                if self.calls<3:raise AssertionError('Must wait before reading the app')
                return '<hierarchy><node package="app.target" text="Own profile"/></hierarchy>'
        phone=PhoneUI.__new__(PhoneUI);phone.d=Device();phone.package='app.target'
        with patch('gta_clips.android_device.time.sleep'):
            self.assertIn('Own profile',phone.xml())

    def test_account_row_must_settle_before_it_is_selected(self):
        phone=PhoneUI.__new__(PhoneUI)
        samples=iter(['<hierarchy><node text="target" bounds="[0,0][100,30]"/></hierarchy>',
                      '<hierarchy><node text="target" bounds="[0,100][100,130]"/></hierarchy>',
                      '<hierarchy><node text="target" bounds="[0,100][100,130]"/></hierarchy>'])
        phone.xml=lambda:next(samples)
        with patch('gta_clips.android_device.time.sleep'):
            node=phone.stable_find([{'text':'target'}],'target account')
        self.assertEqual(node.get('bounds'),'[0,100][100,130]')

    def test_account_switch_can_return_to_profile_from_feed(self):
        phone=PhoneUI.__new__(PhoneUI)
        phone.own_profile=lambda:None
        calls=[]
        current=iter(['previous',NeedsUser('Handle absent on feed'),'expected','expected'])
        def identity():
            value=next(current)
            if isinstance(value,Exception):raise value
            return value
        phone.current_handle=identity
        phone.tap=lambda name:calls.append(name)
        phone.stable_find=lambda *a:'account-choice'
        phone.tap_node=lambda node:calls.append(node)
        phone.select=lambda name,optional=False:'profile-tab' if name=='profile_tab' else None
        phone.wait=lambda *a:None
        with patch('gta_clips.android_device.time.sleep'):phone.verify_account('expected')
        self.assertEqual(calls,['switch_account','account-choice','profile-tab'])

    def test_composer_navigation_never_taps_a_share_control(self):
        # An Instagram layout reused the "next" control as Share; navigation must not publish.
        phone=PhoneUI.__new__(PhoneUI);phone.package='app.target';phone.app={'selectors':{}}
        phone.adb=type('A',(),{'share':lambda *a:None})()
        phone.verify_account=lambda expected:None
        phone.current_package=lambda:'app.target'
        phone.xml=lambda:'<hierarchy/>'
        share='<node content-desc="Share" resource-id="clips_right_action_button" bounds="[0,0][10,10]"/>'
        import xml.etree.ElementTree as ET
        phone.select=lambda name,xml=None,optional=False:ET.fromstring(share) if name=='next' else None
        taps=[];phone.tap_node=taps.append
        with patch('gta_clips.android_device.time.sleep'),self.assertRaises(NeedsUser):
            phone.prepare('expected','content://x','caption')
        self.assertEqual(taps,[])

    def test_scrolled_profile_returns_to_top_for_the_handle(self):
        # A profile left scrolled down shows only a name bar, not the @handle.
        import xml.etree.ElementTree as ET
        phone=PhoneUI.__new__(PhoneUI);swipes=[]
        class Device:
            def window_size(self):return (720,1520)
            def swipe(self,*a):swipes.append(a)
        phone.d=Device()
        def select(name,xml=None,optional=False):
            if name=='own_profile':return ET.fromstring('<node text="Edit"/>')
            if name=='identity' and swipes:return ET.fromstring('<node text="@right_handle"/>')
            return None
        phone.select=select
        with patch('gta_clips.android_device.time.sleep'),patch('gta_clips.android_device.time.monotonic',side_effect=range(0,10000,5)):
            self.assertEqual(phone.current_handle(),'right_handle')
        self.assertTrue(swipes)

    def test_other_app_screens_are_never_captured(self):
        class Device:
            def app_current(self):return {'package':'com.google.android.gms'}
            def dump_hierarchy(self):raise AssertionError('Must not inspect another app/login screen')
        phone=PhoneUI.__new__(PhoneUI);phone.d=Device();phone.package='com.instagram.android'
        with self.assertRaises(NeedsUser):phone.xml()

    def test_description_pattern_separates_share_from_like(self):
        xml=('<hierarchy><node resource-id="a:id/g65" content-desc="Like video. 0 likes" bounds="[0,0][10,10]"/>'
             '<node resource-id="a:id/g65" content-desc="Share video.  shares" bounds="[0,20][10,30]"/></hierarchy>')
        found=nodes(xml,{'resource_id':'a:id/g65','description_pattern':'Share video.*'})
        self.assertEqual([n.get('bounds') for n in found],['[0,20][10,30]'])

    def test_caption_is_typed_only_after_the_box_takes_focus(self):
        phone=PhoneUI.__new__(PhoneUI);taps=[]
        phone.app={'selectors':{'caption':[{'text':'c'}]}}
        phone.stable_find=lambda specs,label:'box'
        phone.tap_node=lambda node:taps.append(node)
        phone.select=lambda name,optional=False,xml=None:{'focused':'false'}
        phone.d=type('D',(),{'press':lambda self,k:None})()
        with patch('gta_clips.android_device.time.sleep'):
            with self.assertRaises(NeedsUser):phone.focus_caption()
        self.assertEqual(len(taps),3)

    def test_truncated_post_caption_is_expanded_before_matching(self):
        phone=PhoneUI.__new__(PhoneUI);taps=[]
        full={'text':'me Title Body less'}
        state={'expanded':False}
        phone.xml=lambda:'x'
        def select(name,xml=None,optional=False):
            if name=='caption_more':return None if state['expanded'] else {'text':'me Title…more'}
            return full if state['expanded'] else {'text':'me Title…more'}
        phone.select=select
        phone.tap_node=lambda node:(taps.append(node),state.update(expanded=True))
        with patch('gta_clips.android_device.time.sleep'):
            self.assertIs(phone.find_post_caption(),full)
        self.assertEqual(len(taps),1)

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
