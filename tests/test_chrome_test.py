import json
import tempfile
import unittest
from pathlib import Path
from gta_clips.chrome_bridge import Queue, MODE
from gta_clips.chrome_test import prepare, retry_before_file, watch


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings = self.root / 'settings.json'
        self.channel = 'UC' + 'a' * 22
        settings.write_text(json.dumps({'youtube_transport': MODE, 'state_dir': 'state', 'ready_folder': 'ready', 'accounts': {
            'first': {'youtube': {'channel_id': self.channel, 'auto_post': True, 'daily_limit': 3, 'spacing_minutes': 480}},
            'second': {'youtube': {'channel_id': 'UC' + 'b' * 22, 'auto_post': True}}
        }}))
        folder = self.root / 'ready/2026-12-01/first'
        folder.mkdir(parents=True)
        video = folder / '1200 clip.mp4'
        video.write_bytes(b'video')
        video.with_suffix('.txt').write_text('Title:\nExample | @streamer\n\nDescription:\nCredit: https://www.twitch.tv/streamer\n\nHashtags:\n#Shorts\n\nClip ID: clip-1\n')
        self.q = Queue(settings)

    def event(self, job, event, **extra):
        self.q.event(dict(job_id=job['id'], event=event, channel_id=self.channel, **extra))

    def test_only_requested_account_is_queued(self):
        prepare(self.q, ['first'])
        self.assertEqual([a['account'] for a in self.q.status()['test_accounts']], ['first'])

    def test_cannot_replace_pending_or_active_work(self):
        prepare(self.q, ['first'])
        with self.assertRaises(ValueError):
            prepare(self.q, ['second'])
        self.q.next()
        with self.assertRaises(ValueError):
            prepare(self.q, ['second'])

    def test_safe_retry_does_not_reset_any_upload_ledger(self):
        run = prepare(self.q, ['first'])
        job = self.q.next()['job']
        self.event(job, 'failed', detail='Account menu not ready')
        self.assertTrue(retry_before_file(self.q, run, 'first'))
        job = self.q.next()['job']
        self.event(job, 'start')
        self.event(job, 'failed', detail='Connection interrupted after file stage')
        self.assertFalse(retry_before_file(self.q, run, 'first'))
        with self.q.db() as db:
            self.assertEqual(db.execute('SELECT state FROM posts').fetchone()[0], 'held')
        with self.assertRaises(ValueError):
            prepare(self.q, ['first'], resume_preflight=True)

    def test_timeout_keeps_test_mode_active_and_cancels_pending(self):
        run = prepare(self.q, ['first'])
        now = [0]
        def sleep(seconds):
            now[0] += seconds
        report = self.root / 'report.json'
        data = watch(self.q, run, report, timeout=1, poll=1, retries=0, clock=lambda: now[0], sleep=sleep)
        self.assertTrue(data['timed_out'])
        self.assertEqual(data['accounts'][0]['state'], 'held')
        self.assertIsNone(self.q.next()['job'])
        self.assertTrue(json.loads(report.read_text())['timed_out'])
        with self.q.db() as db:
            self.assertEqual(db.execute('SELECT active FROM chrome_test_runs WHERE id=?', (run,)).fetchone()[0], 1)

    def test_completed_run_reports_success_without_enabling_regular_posting(self):
        run = prepare(self.q, ['first'])
        job = self.q.next()['job']
        self.event(job, 'start')
        self.event(job, 'posted', url='https://youtube.com/shorts/example123')
        data = watch(self.q, run, self.root / 'report.json')
        self.assertTrue(data['complete'])
        self.assertEqual(data['accounts'][0]['state'], 'posted')
        self.assertIsNone(self.q.next()['job'])

    def test_regular_posting_resumes_only_after_explicit_finish(self):
        run = prepare(self.q, ['first'])
        now = [0]
        def sleep(seconds):
            now[0] += seconds
        watch(self.q, run, self.root / 'report.json', timeout=1, poll=1, retries=0, clock=lambda: now[0], sleep=sleep)
        self.assertIsNone(self.q.next()['job'])
        self.q.finish_test()
        self.assertEqual(self.q.next()['job']['account'], 'first')

    def test_monitor_retries_preflight_only_once(self):
        run = prepare(self.q, ['first'])
        attempts = []
        now = [0]
        def sleep(seconds):
            now[0] += seconds
            job = self.q.next()['job']
            self.assertIsNotNone(job)
            attempts.append(job['id'])
            self.event(job, 'failed', detail='Menu unavailable before file stage')
        data = watch(self.q, run, self.root / 'report.json', timeout=10, poll=1,
                     retries=1, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(data['preflight_retries'], {'first': 1})
        self.assertEqual(data['accounts'][0]['state'], 'held')
        self.assertIsNone(self.q.next()['job'])


if __name__ == '__main__':
    unittest.main()
