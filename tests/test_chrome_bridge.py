import json
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
import hashlib
from pathlib import Path
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from gta_clips.chrome_bridge import Queue, MODE, handler_for, token_for
from gta_clips.browser_upload import scan

CHANNEL = 'UC' + 'a' * 22
NOTE = '''Channel: Test

Title:
A good moment | @streamer

Description:
Credit: https://www.twitch.tv/streamer

Hashtags:
#Shorts

Clip ID: clip-1
'''


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = self.root / 'settings.json'
        self.cfg = {'youtube_transport': MODE, 'state_dir': 'state', 'ready_folder': 'ready',
                    'accounts': {'first': {'youtube': {'channel_id': CHANNEL, 'auto_post': True,
                                                       'daily_limit': 3, 'spacing_minutes': 480}}}}
        self.write_config()
        folder = self.root / 'ready/2026-11-27/first'
        folder.mkdir(parents=True)
        self.video = folder / '1200 clip.mp4'
        self.video.write_bytes(b'video bytes')
        self.video.with_suffix('.txt').write_text(NOTE)
        self.queue = Queue(self.settings)

    def write_config(self):
        self.settings.write_text(json.dumps(self.cfg))

    def job(self, now=100000):
        job = self.queue.next(now)['job']
        return None if job and job.get('kind') == 'metrics' else job  # Upload jobs only.

    def event(self, job, event, now=100001, **extra):
        return self.queue.event({'job_id':job['id'], 'event':event, 'channel_id':CHANNEL, **extra}, now)

    def test_default_transport_cannot_issue_jobs(self):
        self.cfg.pop('youtube_transport'); self.write_config()
        self.assertIsNone(self.job())

    def test_test_run_stops_after_one_post_even_after_spacing_elapses(self):
        self.queue.begin_test()
        job=self.job();self.event(job,'start');self.event(job,'posted',url='https://youtube.com/shorts/abc123')
        other=self.video.with_name('1300 second.mp4');other.write_bytes(b'other video')
        other.with_suffix('.txt').write_text(NOTE.replace('clip-1','clip-2'))
        self.assertIsNone(self.job(now=200000))
        self.assertEqual(self.queue.status()['test_accounts'][0]['state'],'posted')

    def test_test_run_reports_missing_clips_without_later_surprise_posts(self):
        self.queue.begin_test();self.video.unlink()
        self.assertIsNone(self.job())
        self.assertEqual(self.queue.status()['test_accounts'][0]['state'],'skipped')

    def test_channel_handle_binding_only_accepts_configured_channel(self):
        self.queue.bind({'channel_id':CHANNEL,'handle':'@mychannel'})
        self.assertEqual(self.job()['channel_handle'],'@mychannel')
        with self.assertRaises(ValueError):self.queue.bind({'channel_id':'UC'+'b'*22,'handle':'@wrong'})

    def test_cross_google_account_label_is_bound_to_exact_channel_id(self):
        self.queue.bind({'channel_id':CHANNEL,'label':'Best_Jynxzi_clips'})
        job=self.job()
        self.assertEqual(job['channel_label'],'Best_Jynxzi_clips')
        self.assertEqual(job['channel_id'],CHANNEL)

    def test_only_one_job_and_ready_folder_ownership(self):
        job = self.job()
        self.assertEqual(job['account'], 'first')
        self.assertEqual(Path(job['file']), self.video)
        self.assertIsNone(self.job())
        self.assertNotIn('Sign-in', job['description'])

    def test_wrong_channel_never_claims_or_uploads(self):
        job = self.job()
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.event(job,'start',channel_id='UC'+'b'*22)
        with self.queue.db() as db:
            self.assertEqual(db.execute('select count(*) from posts').fetchone()[0],0)

    def test_file_changed_after_reservation_stops_before_upload(self):
        job = self.job(); self.video.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed'):
            self.event(job,'start')

    def test_success_is_idempotent_and_prevents_duplicate(self):
        job = self.job(); self.event(job,'start')
        self.event(job,'posted',url='https://youtube.com/shorts/abc123')
        self.event(job,'posted',url='https://youtube.com/shorts/abc123')
        self.assertIsNone(self.job(now=200000))
        with self.queue.db() as db:
            row=db.execute('select state,url from posts').fetchone()
            self.assertEqual(tuple(row),('posted','https://youtube.com/shorts/abc123'))

    def test_failure_keeps_uncertain_post_held_and_pauses_only_account(self):
        job=self.job();self.event(job,'start');self.event(job,'failed',detail='Inspect Studio')
        with self.queue.db() as db:
            self.assertEqual(db.execute('select state from posts').fetchone()[0],'held')
            self.assertEqual(db.execute('select account from chrome_attention').fetchone()[0],'first')
        self.assertIsNone(self.job(now=200000))

    def test_expired_upload_not_retried(self):
        job=self.job();self.event(job,'start')
        self.assertIsNone(self.job(now=200000))
        with self.assertRaisesRegex(ValueError,'expired'):
            self.event(job,'posted',now=200000,url='https://youtube.com/shorts/abc123')

    def test_durable_receipt_can_record_expired_upload_without_resending_file(self):
        job=self.job(); self.event(job,'start')
        self.assertIsNone(self.job(now=200000))
        self.event(job,'receipt',now=200001,url='https://youtube.com/shorts/abc123')
        self.event(job,'receipt',now=200002,url='https://youtube.com/shorts/abc123')
        with self.queue.db() as db:
            self.assertEqual(db.execute('SELECT state FROM chrome_jobs').fetchone()[0],'posted')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM posts').fetchone()[0],1)
        with self.assertRaises(ValueError):
            self.event(job,'receipt',url='https://youtube.com/shorts/different')
        with self.assertRaises(ValueError):
            self.event(job,'receipt',channel_id='UC'+'b'*22,url='https://youtube.com/shorts/abc123')

    def test_receipt_cannot_override_manual_hold_or_unstarted_upload(self):
        job=self.job()
        with self.assertRaises(ValueError): self.event(job,'receipt',url='https://youtube.com/shorts/abc123')
        self.event(job,'start');self.event(job,'failed',detail='Copyright warning')
        with self.assertRaises(ValueError): self.event(job,'receipt',url='https://youtube.com/shorts/abc123')

    def test_finished_job_recovery_preserves_holds_and_live_uploads(self):
        job=self.job();self.event(job,'start')
        self.assertFalse(self.queue.job_status({'job_id':job['id']},100002)['terminal'])
        result=self.queue.job_status({'job_id':job['id']},200000)
        self.assertTrue(result['terminal']);self.assertEqual(result['state'],'expired')
        self.assertEqual(self.queue.status()['attention'][0]['account'],'first')
        with self.queue.db() as db:
            self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'held')

    def test_failure_response_is_idempotent(self):
        job=self.job();self.event(job,'start')
        self.event(job,'failed',detail='Audience not saved')
        self.event(job,'failed',detail='Audience not saved')
        self.assertTrue(self.queue.job_status({'job_id':job['id']})['terminal'])

    def test_delayed_failure_preserves_account_hold_after_lease_expires(self):
        job=self.job();self.event(job,'start')
        self.job(now=200000)
        self.event(job,'failed',now=200001,detail='Saved failure after connection returned')
        self.event(job,'failed',now=200002,detail='Saved failure after connection returned')
        self.assertEqual(self.queue.status()['attention'][0]['account'],'first')
        with self.queue.db() as db:
            self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'held')

    def test_lost_reservation_response_can_be_reissued_before_any_upload(self):
        self.queue.begin_test()
        first=self.job()
        second=self.job(now=100100)
        self.assertIsNotNone(second)
        self.assertNotEqual(first['id'],second['id'])
        with self.queue.db() as db:
            self.assertEqual(db.execute('select count(*) from posts').fetchone()[0],0)
        with self.assertRaises(ValueError):self.event(first,'start',now=100101)

    def test_queue_hashes_only_the_selected_new_file(self):
        for i in range(3):
            old=self.video.with_name(f'000{i} old.mp4');old.write_bytes(b'old video')
            old.with_suffix('.txt').write_text(NOTE.replace('clip-1',f'old-{i}'))
            with self.queue.db() as db:
                db.execute("insert into posts values('youtube','first',?,?, 'posted',0,NULL,'','')",(f'old-{i}',f'digest-{i}'))
        with patch('gta_clips.browser_upload.hashlib.file_digest',wraps=hashlib.file_digest) as digest:
            job=self.job()
            self.assertEqual(job['clip_id'],'clip-1')
            self.assertEqual(digest.call_count,1)
        with patch('gta_clips.browser_upload.hashlib.file_digest',wraps=hashlib.file_digest) as digest:
            self.event(job,'start')
            self.assertEqual(digest.call_count,1)

    def test_newest_ready_clip_is_offered_first(self):
        older=self.root/'ready/2026-11-26/first'; older.mkdir(parents=True)
        (older/'2300 old.mp4').write_bytes(b'older day')
        (older/'2300 old.txt').write_text(NOTE.replace('clip-1','yesterday'))
        today=self.root/'ready/2026-11-28/first'; today.mkdir(parents=True)
        for name,clip in (('2300-03 later pick.mp4','third'),('1400-02 second pick.mp4','second'),('1400-01 best pick.mp4','best')):
            (today/name).write_bytes(clip.encode()); (today/name).with_suffix('.txt').write_text(NOTE.replace('clip-1',clip))
        # Newest day first; within it, the export's ranking (01 before 02), not the latest file.
        self.assertEqual(self.job()['clip_id'],'best')

    def test_disabled_account_and_daily_limits_and_spacing(self):
        self.cfg['accounts']['first']['youtube']['auto_post']=False;self.write_config()
        self.assertIsNone(self.job())
        self.cfg['accounts']['first']['youtube']['auto_post']=True;self.write_config()
        with self.queue.db() as db:
            for i in range(3):
                db.execute("insert into posts values('youtube','first',?,?, 'posted',?,NULL,'','')",(f'old-{i}',f'digest-{i}',99000-i))
        self.assertIsNone(self.job())
        with self.queue.db() as db:
            db.execute("delete from posts where clip_id!='old-0'")
        self.assertIsNone(self.job())  # Eight-hour interval still applies.

    def test_restart_keeps_inflight_lease(self):
        self.job()
        self.assertIsNone(Queue(self.settings).next(100005)['job'])

    def test_claimed_clip_is_skipped_and_channel_keeps_posting(self):
        job=self.job()
        with self.assertRaises(ValueError):self.event(job,'claimed')  # Nothing was sent yet.
        self.event(job,'start')
        self.event(job,'claimed',url='https://youtube.com/shorts/draft123ab')
        self.event(job,'claimed',url='https://youtube.com/shorts/draft123ab')  # Repeated delivery is harmless.
        with self.queue.db() as db:
            post=db.execute("select state,url,detail from posts where clip_id='clip-1'").fetchone()
            self.assertEqual(post['state'],'skipped');self.assertEqual(post['url'],'')
            self.assertIn('private draft https://youtube.com/shorts/draft123ab',post['detail'])
            self.assertIsNone(db.execute('select 1 from chrome_attention').fetchone())
        other=self.video.with_name('1300 second.mp4');other.write_bytes(b'other video')
        other.with_suffix('.txt').write_text(NOTE.replace('clip-1','clip-2'))
        # Next clip right away (no 8-hour wait), never the claimed one again.
        self.assertEqual(self.job(100010)['clip_id'],'clip-2')
        with self.queue.db() as db:  # The skipped attempt still uses one of the day's 3.
            for i in range(2):
                db.execute("insert into posts values('youtube','first',?,?,'skipped',?,NULL,'','')",(f'claim-{i}',f'd-{i}',99990+i))
        self.queue=Queue(self.settings)
        with self.queue.db() as db:db.execute("update chrome_jobs set expires=0")
        self.assertIsNone(self.job(100020))

    def test_publication_requires_start_and_recognizable_url(self):
        job=self.job()
        with self.assertRaises(ValueError):self.event(job,'posted',url='https://youtube.com/shorts/abc123')
        self.event(job,'start')
        with self.assertRaises(ValueError):self.event(job,'posted',url='https://evil.example/abc123')

    def test_authentication_origin_and_host(self):
        token=token_for(self.queue.state)
        self.assertEqual(token_for(self.queue.state),token)
        server=ThreadingHTTPServer(('127.0.0.1',0),handler_for(self.queue,token,0))
        # Bind the actual assigned port into the handler's host validation.
        server.RequestHandlerClass=handler_for(self.queue,token,server.server_port)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_port}/status'
            for headers in ({}, {'Authorization':'Bearer '+token,'Origin':'https://evil.example'},
                            {'Authorization':'Bearer '+token,'Host':'evil.example'}):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(urllib.request.Request(url,headers=headers))
                self.assertEqual(e.exception.code,403)
            req=urllib.request.Request(url,headers={'Authorization':'Bearer '+token,'Origin':'chrome-extension://'+'a'*32})
            with urllib.request.urlopen(req) as response:
                self.assertEqual(json.load(response)['mode'],MODE)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_three_per_day_cap_applies_even_if_old_setting_is_higher(self):
        self.cfg['accounts']['first']['youtube']['daily_limit']=99;self.write_config()
        with self.queue.db() as db:
            for i,started in enumerate([200000-23*3600,200000-18*3600,200000-9*3600]):
                db.execute("insert into posts values('youtube','first',?,?, 'posted',?,NULL,'','')",(f'old-{i}',f'digest-{i}',started))
        self.assertIsNone(self.job(now=200000))

    def test_second_start_does_not_send_file_twice(self):
        job=self.job();self.event(job,'start')
        # A retried start (lost reply) confirms the same hold; it never adds a second one.
        self.assertTrue(self.event(job,'start')['already_started'])
        with self.queue.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM posts').fetchone()[0], 1)
        self.event(job,'failed',detail='Stopped')
        with self.assertRaises(ValueError):self.event(job,'start')

    def stats_db(self):
        import sqlite3
        db = sqlite3.connect(self.root / 'data' / 'state.sqlite3')
        self.addCleanup(db.close)
        return db

    def post_one(self):
        job=self.job();self.event(job,'start');self.event(job,'posted',url='https://youtube.com/shorts/abcdefghijk')
        return job

    def test_views_after_upload_are_saved_for_the_exact_channel(self):
        job=self.post_one()
        rows=[{'href':'/video/abcdefghijk/edit','views':'1,234','comments':'5','visibility':'Public','title':'A good moment | @streamer'},
              {'href':'/video/zzzzzzzzzzz/edit','views':'1.2K','visibility':'Public'}]
        with self.assertRaisesRegex(ValueError,'Channel identity'):
            self.queue.metrics({'job_id':job['id'],'channel_id':'UC'+'b'*22,'rows':rows},now=100002)
        self.assertEqual(self.queue.metrics({'job_id':job['id'],'channel_id':CHANNEL,'rows':rows},now=100002)['saved'],1)
        with self.stats_db() as db:
            self.assertEqual(db.execute("SELECT video_id,views,comments FROM post_stats").fetchall(),[('abcdefghijk',1234,5)])
        # A fresh per-upload read means no idle refresh is handed out for this channel.
        self.assertIsNone(self.queue.next(100003)['job'])

    def test_quiet_channel_gets_one_read_only_refresh_then_waits(self):
        self.post_one()
        later=100001+13*3600
        refresh=self.queue.next(later)['job']
        self.assertEqual((refresh['kind'],refresh['channel_id']),('metrics',CHANNEL))
        self.assertIn('Reading views',self.queue.next(later+1)['reason'])  # One thing at a time.
        self.queue.metrics({'job_id':refresh['id'],'channel_id':CHANNEL,'rows':[]},now=later+2)
        with self.assertRaisesRegex(ValueError,'finished'):
            self.queue.metrics({'job_id':refresh['id'],'channel_id':CHANNEL,'rows':[]},now=later+3)
        nxt=self.queue.next(later+4)['job']
        self.assertTrue(nxt is None or nxt.get('kind')!='metrics')

    def test_views_refresh_also_reads_analytics_of_day_old_posts_once(self):
        from test_youtube_analytics import PAGE
        self.post_one()
        later=100001+25*3600
        refresh=self.queue.next(later)['job']
        self.assertEqual(refresh['analytics'],['abcdefghijk'])
        self.queue.metrics({'job_id':refresh['id'],'channel_id':CHANNEL,'rows':[]},now=later+2)
        reading=[{'video_id':'abcdefghijk','text':PAGE,'length':'0:36'}]
        with self.assertRaisesRegex(ValueError,'Channel identity'):
            self.queue.analytics({'job_id':refresh['id'],'channel_id':'UC'+'b'*22,'rows':reading},now=later+3)
        with self.assertRaisesRegex(ValueError,'did not ask'):
            self.queue.analytics({'job_id':refresh['id'],'channel_id':CHANNEL,
                                  'rows':[{**reading[0],'video_id':'zzzzzzzzzzz'}]},now=later+3)
        self.assertEqual(self.queue.analytics({'job_id':refresh['id'],'channel_id':CHANNEL,'rows':reading},now=later+3)['saved'],1)
        with self.stats_db() as db:
            self.assertEqual(db.execute("SELECT video_id,stayed_percent FROM post_analytics").fetchall(),[('abcdefghijk',15.0)])
        self.assertEqual(self.queue.next(later+13*3600)['job']['analytics'],[])  # Read once.
        with self.assertRaisesRegex(ValueError,'finished'):
            self.queue.analytics({'job_id':refresh['id'],'channel_id':CHANNEL,'rows':reading},now=later+3*3600)

    def test_failed_refresh_retries_after_two_hours_and_never_touches_uploads(self):
        self.post_one()
        later=100001+13*3600
        refresh=self.queue.next(later)['job']
        self.queue.metrics({'job_id':refresh['id'],'channel_id':CHANNEL,'failed':True,'detail':'Stopped at YouTube account menu'},now=later+1)
        nxt=self.queue.next(later+60)['job']
        self.assertTrue(nxt is None or nxt.get('kind')!='metrics')
        self.assertEqual(self.queue.next(later+2*3600+2)['job']['kind'],'metrics')
        self.assertEqual(self.queue.status()['attention'],[])
        with self.queue.db() as db:
            self.assertEqual(db.execute("SELECT state FROM posts").fetchone()[0],'posted')

    def test_views_rows_are_bounded_plain_text(self):
        job=self.post_one()
        for rows in ([{'href':1}], [{}]*61, 'x'):
            with self.assertRaises(ValueError):
                self.queue.metrics({'job_id':job['id'],'channel_id':CHANNEL,'rows':rows},now=100002)

    def test_bad_ready_file_pauses_only_its_own_account(self):
        self.cfg['accounts']['alpha']={'youtube':{'channel_id':'UC'+'b'*22,'auto_post':True}}
        self.write_config()
        bad=self.root/'ready/2026-11-27/alpha'; bad.mkdir()
        (bad/'0100 broken.mp4').write_bytes(b'x'); (bad/'0100 broken.txt').write_text('no metadata')
        job=self.queue.next(100000)['job']
        self.assertEqual(job['account'],'first')
        attention={a['account']:a['detail'] for a in self.queue.status()['attention']}
        self.assertIn('broken', attention['alpha'])
        self.assertNotIn('first', attention)

    def test_finish_test_is_explicit_and_keeps_holds(self):
        self.queue.begin_test()
        job=self.job();self.event(job,'start')
        with self.assertRaisesRegex(ValueError,'current upload'):self.queue.finish_test(now=100002)
        self.event(job,'failed',detail='Draft left in Studio')
        self.assertIsNone(self.job(now=100003))
        self.assertIn('paused for review', self.queue.next(100003)['reason'])
        self.queue.finish_test(now=100004)
        self.assertIsNone(self.queue.status()['test_accounts'])
        with self.queue.db() as db:
            self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0],'held')
            self.assertTrue(db.execute("SELECT 1 FROM chrome_attention WHERE account='first'").fetchone())
        with self.assertRaisesRegex(ValueError,'No test run'):self.queue.finish_test()

    def test_configuration_change_after_reservation_stops_upload(self):
        job=self.job()
        self.cfg['accounts']['first']['youtube']['channel_id']='UC'+'b'*22;self.write_config()
        with self.assertRaisesRegex(ValueError,'configuration changed'):self.event(job,'start')

    def test_legacy_scheduler_skips_extension_owned_accounts(self):
        from gta_clips.browser_schedule import tick
        with patch('gta_clips.browser_schedule.scan',side_effect=AssertionError('Legacy scanned extension queue')):
            results=tick(self.settings,dry_run=True)
        self.assertEqual(results[0]['status'],'handled by normal Chrome extension')

    def test_legacy_publish_command_cannot_bypass_transport(self):
        from gta_clips.browser_upload import main
        with self.assertRaises(SystemExit) as e:
            main(['run','--settings',str(self.settings),'--account','first','--platform','youtube','--publish'])
        self.assertEqual(e.exception.code,1)


if __name__=='__main__':unittest.main()
