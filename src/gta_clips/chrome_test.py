"""Bounded live tests through the installed normal-Chrome extension.

Does not launch/reload Chrome, change sign-ins, bypass pacing or enable regular
posting. Chrome must already have the intended extension version loaded and on.
"""
import argparse
import json
import re
import secrets
import time
from pathlib import Path

from .chrome_bridge import Queue, MODE


def _resume_before_file(db, account, job):
    if not job or job['state'] != 'held':
        return False
    if db.execute("SELECT 1 FROM posts WHERE platform='youtube' AND account=? AND clip_id=?", (account, job['clip_id'])).fetchone():
        return False  # Even a held ledger row means the file may have been sent.
    db.execute('DELETE FROM chrome_attention WHERE account=?', (account,))
    return True


def prepare(queue, accounts, resume_preflight=False):
    accounts = list(dict.fromkeys(accounts))
    config = queue.config()
    if config.get('youtube_transport') != MODE or not accounts:
        raise ValueError('Normal Chrome transport and at least one account are required')
    for account in accounts:
        target = config.get('accounts', {}).get(account, {}).get('youtube', {})
        if not target.get('auto_post') or not re.fullmatch(r'UC[\w-]{22}', target.get('channel_id', '')):
            raise ValueError(f'Account is disabled or lacks a valid channel: {account}')
    with queue.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM chrome_jobs WHERE state IN ('reserved','uploading')").fetchone():
            raise ValueError('An upload or reservation still needs to finish')
        if db.execute("SELECT 1 FROM chrome_test_accounts a JOIN chrome_test_runs r ON r.id=a.run_id WHERE r.active=1 AND a.state='pending'").fetchone():
            raise ValueError('An existing test still has pending accounts')
        if resume_preflight:
            for account in accounts:
                if db.execute('SELECT 1 FROM chrome_attention WHERE account=?', (account,)).fetchone():
                    job = db.execute('SELECT * FROM chrome_jobs WHERE account=? ORDER BY created DESC LIMIT 1', (account,)).fetchone()
                    if not _resume_before_file(db, account, job):
                        raise ValueError(f'Inspect the existing uploaded clip before resuming {account}')
        run = secrets.token_urlsafe(16)
        db.execute('UPDATE chrome_test_runs SET active=0')
        db.execute('INSERT INTO chrome_test_runs VALUES(?,?,1)', (run, time.time()))
        db.executemany("INSERT INTO chrome_test_accounts VALUES(?,?,'pending','Automated bounded test')", [(run, a) for a in accounts])
    return run


def snapshot(queue, run):
    with queue.db() as db:
        accounts = [dict(r) for r in db.execute('SELECT account,state,detail FROM chrome_test_accounts WHERE run_id=? ORDER BY account', (run,))]
        attempts = [dict(r) for r in db.execute('SELECT j.id,j.account,j.state,j.detail,j.clip_id FROM chrome_jobs j JOIN chrome_test_jobs t ON t.job_id=j.id WHERE t.run_id=? ORDER BY j.created', (run,))]
    if not accounts:
        raise ValueError('Unknown or empty test run')
    return {'run_id': run, 'updated': time.time(), 'accounts': accounts, 'attempts': attempts}


def retry_before_file(queue, run, account):
    with queue.db() as db:
        db.execute('BEGIN IMMEDIATE')
        state = db.execute('SELECT state FROM chrome_test_accounts WHERE run_id=? AND account=?', (run, account)).fetchone()
        job = db.execute('SELECT j.* FROM chrome_jobs j JOIN chrome_test_jobs t ON t.job_id=j.id WHERE t.run_id=? AND t.account=? ORDER BY j.created DESC LIMIT 1', (run, account)).fetchone()
        if not state or state[0] != 'held' or not _resume_before_file(db, account, job):
            return False
        db.execute("UPDATE chrome_test_accounts SET state='pending',detail='Bounded retry; no file was sent' WHERE run_id=? AND account=?", (run, account))
        return True


def save_report(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def watch(queue, run, report, timeout=900, poll=5, retries=1, clock=time.monotonic, sleep=time.sleep):
    if timeout <= 0 or poll <= 0 or retries not in (0, 1):
        raise ValueError('Use a positive timeout/poll interval and at most one preflight retry')
    deadline = clock() + timeout
    retried = {}
    previous = None
    while True:
        data = snapshot(queue, run)
        changed = False
        for item in data['accounts']:
            account = item['account']
            if item['state'] == 'held' and retried.get(account, 0) < retries:
                if retry_before_file(queue, run, account):
                    retried[account] = retried.get(account, 0) + 1
                    changed = True
        if changed:
            data = snapshot(queue, run)
        states = [(a['account'], a['state']) for a in data['accounts']]
        if states != previous:
            print(', '.join(f'{a}: {s}' for a, s in states), flush=True)
            previous = states
        complete = all(s in ('posted', 'held', 'skipped') for _, s in states)
        expired = clock() >= deadline
        data.update(complete=complete, timed_out=expired and not complete, preflight_retries=retried)
        if expired and not complete:
            # Keep test mode active. Never fall through into regular posting.
            # In-flight uploads are left alone and remain tracked for review.
            with queue.db() as db:
                db.execute("UPDATE chrome_test_accounts SET state='held',detail='Runner timed out before upload started' WHERE run_id=? AND state='pending'", (run,))
            data.update(snapshot(queue, run))
        save_report(report, data)
        if complete or expired:
            return data
        sleep(poll)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--settings', type=Path, default=Path('browser-upload.json'))
    parser.add_argument('--accounts', nargs='+')
    parser.add_argument('--finish', action='store_true', help='End the active test run after reviewing it; holds stay held')
    parser.add_argument('--resume-preflight', action='store_true')
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--preflight-retries', type=int, choices=(0, 1), default=1)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if not 30 <= args.timeout <= 3600:
        parser.error('timeout must be 30–3600 seconds')
    queue = Queue(args.settings)
    if args.finish:
        result = queue.finish_test()
        print(f"Test run {result['run']} finished. Regular posting resumes only while the extension's posting is on.", flush=True)
        return 0
    if not args.accounts:
        parser.error('--accounts is required unless --finish is used')
    run = prepare(queue, args.accounts, args.resume_preflight)
    report = args.report or queue.state / 'chrome-test-report.json'
    data = watch(queue, run, report, timeout=args.timeout, retries=args.preflight_retries)
    print(f'Report saved to {report}. Test mode stays on until you finish it (popup button or --finish).', flush=True)
    return 0 if data['complete'] and all(a['state'] == 'posted' for a in data['accounts']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
