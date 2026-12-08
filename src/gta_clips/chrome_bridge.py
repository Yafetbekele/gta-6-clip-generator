"""Authenticated loopback queue for the normal-Chrome YouTube extension.

Nothing posts until the extension is installed and explicitly started. Existing
posting history, ready-folder ownership and pacing remain authoritative.
"""
import argparse
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from pathlib import Path
from urllib.parse import urlsplit

from .browser_upload import ledger, scan, iter_scan, exists, allowed, account_block
from .browser_schedule import posting_spacing
from .db import worker_lock, WorkerBusy

MODE = "normal_chrome_extension"
PORT = 18761
LEASE_SECONDS = 1800
METRICS_STALE_SECONDS = 12 * 3600   # Refresh a quiet channel's views after this long.
METRICS_RETRY_SECONDS = 2 * 3600    # After a failed read, wait before trying that channel again.
METRICS_LEASE_SECONDS = 600


class LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # No hostname lookup is needed for an explicitly loopback-only service.
        # Windows reverse-DNS delays otherwise leave the socket bound but not listening.
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]


class Queue:
    def __init__(self, settings):
        self.settings = Path(settings).resolve()
        config = self.config()
        self.state = (self.settings.parent / config.get("state_dir", "data/browser-upload")).resolve()
        self.state.mkdir(parents=True, exist_ok=True)
        self.path = self.state / "posts.sqlite3"
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS chrome_jobs (
                    id TEXT PRIMARY KEY, account TEXT, clip_id TEXT, digest TEXT,
                    payload TEXT, state TEXT, created REAL, expires REAL, detail TEXT);
                CREATE TABLE IF NOT EXISTS chrome_attention (
                    account TEXT PRIMARY KEY, detail TEXT, checked REAL);
                CREATE TABLE IF NOT EXISTS chrome_channel_bindings (
                    channel_id TEXT PRIMARY KEY, handle TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS chrome_test_runs (
                    id TEXT PRIMARY KEY, started REAL, active INTEGER);
                CREATE TABLE IF NOT EXISTS chrome_test_accounts (
                    run_id TEXT, account TEXT, state TEXT, detail TEXT,
                    PRIMARY KEY(run_id,account));
                CREATE TABLE IF NOT EXISTS chrome_test_jobs (
                    job_id TEXT PRIMARY KEY, run_id TEXT, account TEXT);
                CREATE TABLE IF NOT EXISTS chrome_metric_jobs (
                    id TEXT PRIMARY KEY, account TEXT, channel_id TEXT, state TEXT,
                    created REAL, expires REAL, detail TEXT);
                CREATE TABLE IF NOT EXISTS chrome_metric_reads (
                    account TEXT PRIMARY KEY, checked REAL, ok INTEGER, detail TEXT);
            ''')
            if 'label' not in {r[1] for r in db.execute('PRAGMA table_info(chrome_channel_bindings)')}:
                db.execute('ALTER TABLE chrome_channel_bindings ADD COLUMN label TEXT')

    def config(self):
        return json.loads(self.settings.read_text(encoding="utf-8-sig"))

    @contextmanager
    def db(self):
        db = ledger(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def status(self):
        with self.db() as db:
            active = db.execute("SELECT account,state,expires FROM chrome_jobs WHERE state IN ('reserved','uploading') AND expires>?", (time.time(),)).fetchone()
            pauses = [dict(r) for r in db.execute("SELECT * FROM chrome_attention ORDER BY account")]
            test = db.execute("SELECT id FROM chrome_test_runs WHERE active=1 ORDER BY started DESC LIMIT 1").fetchone()
            tests = [dict(r) for r in db.execute("SELECT account,state,detail FROM chrome_test_accounts WHERE run_id=? ORDER BY account", (test[0],))] if test else None
        config = self.config()
        return {"mode": config.get("youtube_transport", "legacy"),
                "active": dict(active) if active else None, "attention": pauses,
                "test_accounts": tests,
                "accounts": [{"account": a, "channel_id": t["youtube"].get("channel_id", ""),
                              "enabled": t["youtube"].get("auto_post") is True}
                             for a, t in config["accounts"].items() if "youtube" in t]}

    @staticmethod
    def _channel_payload(db, account, target):
        binding = db.execute("SELECT handle,label FROM chrome_channel_bindings WHERE channel_id=?", (target["channel_id"],)).fetchone()
        return {"account": account, "channel_id": target["channel_id"],
                "channel_handle": binding[0] if binding else None,
                "channel_label": binding[1] if binding else None}

    def _metrics_job(self, db, config, now):
        """A read-only views refresh for the channel whose numbers are oldest."""
        stale = []
        for account, targets in config["accounts"].items():
            target = targets.get("youtube", {})
            if not re.fullmatch(r"UC[\w-]{22}", target.get("channel_id", "")):
                continue
            if not db.execute("SELECT 1 FROM posts WHERE platform='youtube' AND account=? AND state='posted'", (account,)).fetchone():
                continue
            read = db.execute("SELECT checked,ok FROM chrome_metric_reads WHERE account=?", (account,)).fetchone()
            wait = METRICS_STALE_SECONDS if not read or read[1] else METRICS_RETRY_SECONDS
            if read and now - read[0] < wait:
                continue
            stale.append((read[0] if read else 0, account, target))
        if not stale:
            return None
        _, account, target = min(stale, key=lambda r: (r[0], r[1]))
        payload = {"id": secrets.token_urlsafe(24), "kind": "metrics", **self._channel_payload(db, account, target)}
        try:  # Posts a day or more old whose Analytics page hasn't been read yet (youtube_analytics.py).
            from .youtube_analytics import wanted
            payload["analytics"] = wanted(self.settings, self._posted_videos(db, account), now)
        except Exception as exc:  # Views still get read without them.
            logging.warning("Analytics list not built (%s)", type(exc).__name__)
            payload["analytics"] = []
        db.execute("INSERT INTO chrome_metric_jobs VALUES(?,?,?,?,?,?,?)",
                   (payload["id"], account, target["channel_id"], "reserved", now, now + METRICS_LEASE_SECONDS, ""))
        return payload

    @staticmethod
    def _posted_videos(db, account):
        """{video_id: posted_at} for this account's public YouTube posts in the ledger."""
        from .youtube_metrics import video_id
        found = {}
        for url, finished in db.execute(
                "SELECT url, finished FROM posts WHERE platform='youtube' AND account=? AND state='posted'", (account,)):
            video = video_id(url)
            if video and finished:
                found[video] = float(finished)
        return found

    def analytics(self, data, now=None):
        """Save Analytics page readings for posts of the exact channel of a current views job."""
        from .youtube_analytics import save
        now = time.time() if now is None else now
        with self.db() as db:
            job = db.execute("SELECT account,channel_id,state,expires FROM chrome_metric_jobs WHERE id=?",
                             (data.get("job_id"),)).fetchone()
            # The list is read after the views, which already marked the job done; allow one more lease.
            if not job or job["state"] not in ("reserved", "done") or now > job["expires"] + METRICS_LEASE_SECONDS:
                raise ValueError("Unknown or finished views job")
            if data.get("channel_id") != job["channel_id"]:
                raise ValueError("Channel identity does not match the views job")
            posted = self._posted_videos(db, job["account"])
        saved = save(self.settings, data.get("rows"), posted, now)
        return {"ok": True, "saved": saved}

    def metrics(self, data, now=None):
        """Save Studio view counts read by the extension for one exact channel."""
        from .youtube_metrics import save_snapshot
        now = time.time() if now is None else now
        job_id = data.get("job_id")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            upload = db.execute("SELECT account,payload FROM chrome_jobs WHERE id=?", (job_id,)).fetchone()
            refresh = db.execute("SELECT account,channel_id,state,expires FROM chrome_metric_jobs WHERE id=?", (job_id,)).fetchone()
            if upload:
                account, channel = upload["account"], json.loads(upload["payload"])["channel_id"]
            elif refresh and refresh["state"] == "reserved" and refresh["expires"] > now:
                account, channel = refresh["account"], refresh["channel_id"]
            else:
                raise ValueError("Unknown or finished views job")
            if data.get("channel_id") != channel:
                raise ValueError("Channel identity does not match the views job")
            if data.get("failed"):
                detail = str(data.get("detail", "Views read failed"))[:300]
                db.execute("INSERT OR REPLACE INTO chrome_metric_reads VALUES(?,?,?,?)", (account, now, 0, detail))
                db.execute("UPDATE chrome_metric_jobs SET state='failed',detail=? WHERE id=?", (detail, job_id))
                return {"ok": True}
        # Studio rows go to the stats database outside the queue's write lock.
        saved = save_snapshot(self.settings, account, data.get("rows"), now)
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO chrome_metric_reads VALUES(?,?,?,?)", (account, now, 1, f"Saved {saved} view snapshots"))
            db.execute("UPDATE chrome_metric_jobs SET state='done',detail=? WHERE id=?", (f"Saved {saved}", job_id))
        try:
            from .view_tracking import export_tracking
            export_tracking(self.settings)
        except Exception as exc:  # The report is optional; the numbers are already saved.
            logging.warning("View tracking report not refreshed (%s)", type(exc).__name__)
        return {"ok": True, "saved": saved}

    def next(self, now=None):
        now = time.time() if now is None else now
        config = self.config()
        if config.get("youtube_transport") != MODE:
            return {"job": None, "reason": "Replacement is not activated; legacy scheduler remains in charge"}
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # Expired uploads stay held in the old ledger: never retry an uncertain post.
            db.execute("UPDATE chrome_jobs SET state='delivery_expired',detail='Job delivery expired before upload' WHERE state='reserved' AND expires<=?", (now,))
            db.execute("UPDATE chrome_test_accounts SET state='pending',detail='Retrying delivery before any upload' WHERE state='reserved' AND (run_id,account) IN (SELECT t.run_id,t.account FROM chrome_test_jobs t JOIN chrome_jobs j ON j.id=t.job_id WHERE j.state='delivery_expired' AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.platform='youtube' AND p.account=j.account AND p.clip_id=j.clip_id))")
            db.execute("UPDATE chrome_jobs SET state='expired',detail='Inspect Studio before retrying' WHERE state='uploading' AND expires<=?", (now,))
            db.execute("UPDATE chrome_test_accounts SET state='held',detail='Test lease expired; inspect Studio' WHERE (run_id,account) IN (SELECT t.run_id,t.account FROM chrome_test_jobs t JOIN chrome_jobs j ON j.id=t.job_id WHERE j.state='expired') AND state IN ('reserved','uploading')")
            if db.execute("SELECT 1 FROM chrome_jobs WHERE state IN ('reserved','uploading')").fetchone():
                return {"job": None, "reason": "An upload is already in progress"}
            db.execute("UPDATE chrome_metric_jobs SET state='expired' WHERE state='reserved' AND expires<=?", (now,))
            if db.execute("SELECT 1 FROM chrome_metric_jobs WHERE state='reserved'").fetchone():
                return {"job": None, "reason": "Reading views; uploads continue afterwards"}
            test = db.execute("SELECT id FROM chrome_test_runs WHERE active=1 ORDER BY started DESC LIMIT 1").fetchone()
            # Least recently attempted first, rather than always starting with GTA1.
            candidates = []
            for account, targets in config["accounts"].items():
                if test and not db.execute("SELECT 1 FROM chrome_test_accounts WHERE run_id=? AND account=? AND state='pending'", (test[0],account)).fetchone():
                    continue
                target = targets.get("youtube", {})
                if target.get("auto_post") is not True or not re.fullmatch(r"UC[\w-]{22}", target.get("channel_id", "")):
                    if test:self._test_skip(db,test[0],account,"Posting disabled or channel missing")
                    continue
                if account_block(db, "youtube", account, target) or db.execute("SELECT 1 FROM chrome_attention WHERE account=?", (account,)).fetchone():
                    if test:self._test_skip(db,test[0],account,"Account needs manual attention")
                    continue
                latest = db.execute("SELECT MAX(started) FROM posts WHERE platform='youtube' AND account=? AND state!='skipped'", (account,)).fetchone()[0]
                limit = target.get("daily_limit", 3)
                limit = min(3, int(limit)) if limit is not None else 3
                spacing = posting_spacing(account, "youtube", target, latest or 0)
                if allowed(db, "youtube", account, limit, spacing, now):
                    candidates.append((latest or 0, account, target))
                elif test:
                    self._test_skip(db,test[0],account,"Daily limit or posting interval; limit preserved")
            root = (self.settings.parent / config["ready_folder"]).resolve()
            for _, account, target in sorted(candidates, key=lambda r: (r[0], r[1])):
                tracked = {r[0] for r in db.execute("SELECT clip_id FROM posts WHERE platform='youtube' AND account=?",(account,))}
                try:
                    # Freshest clip first: today's moments before older leftovers.
                    clip = next((c for c in iter_scan(root, account, skip_ids=tracked, newest_first=True)
                                 if c.file.is_relative_to(root) and not exists(db, "youtube", account, c)), None)
                except (ValueError, OSError) as exc:
                    # One bad ready file pauses only its own account, visibly, until fixed.
                    detail = f"Ready folder needs fixing before this account can post: {exc}"[:300]
                    logging.warning("Skipped %s: %s", account, detail)
                    db.execute("INSERT OR IGNORE INTO chrome_attention VALUES(?,?,?)", (account, detail, now))
                    if test:self._test_skip(db,test[0],account,detail)
                    continue
                if clip is not None:
                    payload = {"id": secrets.token_urlsafe(24), "account": account,
                               "channel_id": target["channel_id"], "clip_id": clip.clip_id,
                               "file": str(clip.file), "title": clip.title, "description": clip.description}
                    payload.update(self._channel_payload(db, account, target))
                    db.execute("INSERT INTO chrome_jobs VALUES(?,?,?,?,?,?,?,?,?)",
                               (payload["id"], account, clip.clip_id, clip.digest,
                                json.dumps(payload), "reserved", now, now + 90, ""))
                    if test:
                        db.execute("INSERT INTO chrome_test_jobs VALUES(?,?,?)",(payload["id"],test[0],account))
                        db.execute("UPDATE chrome_test_accounts SET state='reserved' WHERE run_id=? AND account=?",(test[0],account))
                    return {"job": payload}
                if test:self._test_skip(db,test[0],account,"No unposted ready clips")
            if test:
                return {"job":None,"reason":"Test run is paused for review. Use “Finish test and resume regular posting” when the results look right."}
            refresh = self._metrics_job(db, config, now)
            if refresh:
                return {"job": refresh}
        return {"job": None, "reason": "Waiting for clips, posting interval, login attention or daily quota"}

    def job_status(self, data, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM chrome_jobs WHERE id=?', (data.get('job_id'),)).fetchone()
            if not row:
                raise ValueError('Unknown job; inspect Studio')
            state = row['state']
            if state in ('reserved', 'uploading') and row['expires'] <= now:
                state = 'expired' if state == 'uploading' else 'delivery_expired'
                db.execute('UPDATE chrome_jobs SET state=? WHERE id=?', (state, row['id']))
            if state == 'expired':
                db.execute('INSERT OR IGNORE INTO chrome_attention VALUES(?,?,?)',
                           (row['account'], 'Interrupted upload expired; inspect Studio before resuming this account', now))
            return {'state': state, 'terminal': state not in ('reserved', 'uploading')}

    def event(self, data, now=None):
        now = time.time() if now is None else now
        action = data.get("event")
        receipt = action == 'receipt'
        if receipt:
            action = 'posted'
        if action not in ("start", "heartbeat", "posted", "failed", "claimed"):
            raise ValueError("Unknown event")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM chrome_jobs WHERE id=?", (data.get("job_id"),)).fetchone()
            if not row:
                raise ValueError("Unknown job")
            job = json.loads(row["payload"])
            if action in ("start", "posted", "claimed") and data.get("channel_id") != job["channel_id"]:
                raise ValueError("Channel identity does not match the reserved job")
            if action == 'posted' and not re.fullmatch(r"https://(?:www\.)?(?:youtube\.com/(?:shorts/|watch\?v=)|youtu\.be/)[\w-]+", data.get('url', '')):
                raise ValueError('Missing confirmed publication URL')
            if row['state'] == 'posted' and action == 'posted':
                saved = db.execute("SELECT url FROM posts WHERE platform='youtube' AND account=? AND clip_id=?", (row['account'], row['clip_id'])).fetchone()
                if not saved or saved['url'] != data['url']:
                    raise ValueError('Publication URL differs from the saved result')
                return {'ok': True}
            if row['state'] == 'skipped' and action == 'claimed':
                return {'ok': True}  # Same result delivered twice.
            if action == 'claimed' and row['state'] != 'uploading':
                raise ValueError('Only a started upload can be skipped for a claim')
            if row['state'] in ('held', 'posted') and action == 'failed':
                return {'ok': True}  # Lost failure response must not stop other accounts.
            late_failure = action == 'failed' and row['state'] in ('expired', 'delivery_expired', 'uploading', 'reserved')
            late_receipt = receipt and row['state'] in ('uploading', 'expired')
            if late_receipt:
                saved = db.execute("SELECT state,digest FROM posts WHERE platform='youtube' AND account=? AND clip_id=?", (row['account'], row['clip_id'])).fetchone()
                if not saved or saved['state'] != 'held' or saved['digest'] != row['digest']:
                    raise ValueError('No matching started upload for publication receipt')
            if not (late_receipt or late_failure) and (row['state'] not in ('reserved', 'uploading') or row['expires'] <= now):
                raise ValueError('Job expired or finished; inspect Studio')
            if action == "start":
                if row["state"] == "uploading":
                    # Retried start whose first reply was lost. The extension retries
                    # only before it sends a file, so this simply confirms the same hold.
                    saved = db.execute("SELECT state,digest FROM posts WHERE platform='youtube' AND account=? AND clip_id=?", (row["account"], row["clip_id"])).fetchone()
                    if not saved or saved["state"] != "held" or saved["digest"] != row["digest"]:
                        raise ValueError("Upload was already started")
                    db.execute("UPDATE chrome_jobs SET expires=? WHERE id=?", (now + LEASE_SECONDS, row["id"]))
                    return {"ok": True, "already_started": True}
                if row["state"] != "reserved":
                    raise ValueError("Upload was already started")
                # Revalidate identity, ownership, file digest, quota and mode before sending a file.
                config = self.config()
                target = config["accounts"][row["account"]]["youtube"]
                if config.get("youtube_transport") != MODE or not target.get("auto_post") or target["channel_id"] != job["channel_id"]:
                    raise ValueError("Account configuration changed")
                root = (self.settings.parent / config["ready_folder"]).resolve()
                clip = next((c for c in iter_scan(root, row["account"], only_id=row["clip_id"]) if c.digest == row["digest"]), None)
                if clip is None or not clip.file.is_relative_to(root) or exists(db, "youtube", row["account"], clip):
                    raise ValueError("Clip changed, disappeared or is already tracked")
                latest = db.execute("SELECT MAX(started) FROM posts WHERE platform='youtube' AND account=? AND state!='skipped'", (row["account"],)).fetchone()[0]
                limit = target.get("daily_limit", 3)
                if not allowed(db, "youtube", row["account"], min(3, int(limit if limit is not None else 3)), posting_spacing(row["account"], "youtube", target, latest or 0), now):
                    raise ValueError("Posting interval or quota changed")
                db.execute("INSERT INTO posts VALUES(?,?,?,?,?,?,NULL,'','')", ("youtube", row["account"], row["clip_id"], row["digest"], "held", now))
                db.execute("UPDATE chrome_jobs SET state='uploading' WHERE id=?", (row["id"],))
                db.execute("INSERT OR REPLACE INTO login_checks VALUES(?,?,?,?,?)", ("youtube", row["account"], job["channel_id"].lower(), 1, now))
            elif action == "posted":
                if row["state"] != "uploading" and not late_receipt:
                    raise ValueError("Missing confirmed publication URL")
                db.execute("UPDATE posts SET state='posted',finished=?,url=?,detail='Confirmed by normal Chrome extension' WHERE platform='youtube' AND account=? AND clip_id=?", (now, data["url"], row["account"], row["clip_id"]))
                db.execute("UPDATE chrome_jobs SET state='posted' WHERE id=?", (row["id"],))
            elif action == "claimed":
                # Never published: the private draft stays in Studio, this clip is
                # never retried, and the channel keeps posting its other clips.
                draft = data.get("url", "")
                if not re.fullmatch(r"https://(?:www\.)?(?:youtube\.com/(?:shorts/|watch\?v=)|youtu\.be/)[\w-]+", draft):
                    draft = ""
                detail = ("Skipped: YouTube found claimed content; left as private draft " + draft).strip()[:300]
                db.execute("UPDATE posts SET state='skipped',finished=?,url='',detail=? WHERE platform='youtube' AND account=? AND clip_id=?", (now, detail, row["account"], row["clip_id"]))
                db.execute("UPDATE chrome_jobs SET state='skipped',detail=? WHERE id=?", (detail, row["id"]))
            elif action == "failed":
                detail = str(data.get("detail", "Inspect upload tab"))[:300]
                db.execute("UPDATE chrome_jobs SET state='held',detail=? WHERE id=?", (detail, row["id"]))
                db.execute("INSERT OR REPLACE INTO chrome_attention VALUES(?,?,?)", (row["account"], detail, now))
                if row["state"] in ('uploading', 'expired'):
                    db.execute("UPDATE posts SET finished=?,detail=? WHERE platform='youtube' AND account=? AND clip_id=?", (now, detail, row["account"], row["clip_id"]))
            db.execute("UPDATE chrome_jobs SET expires=? WHERE id=?", (now + LEASE_SECONDS, row["id"]))
            if action != 'heartbeat':
                state = {'start':'uploading','posted':'posted','failed':'held','claimed':'skipped'}[action]
                db.execute("UPDATE chrome_test_accounts SET state=?,detail=? WHERE (run_id,account) IN (SELECT run_id,account FROM chrome_test_jobs WHERE job_id=?)",(state,str(data.get('detail',data.get('url','')))[:300],row['id']))
        return {"ok": True}

    @staticmethod
    def _test_skip(db,run,account,reason):
        db.execute("UPDATE chrome_test_accounts SET state='skipped',detail=? WHERE run_id=? AND account=? AND state='pending'",(reason,run,account))

    def begin_test(self):
        config=self.config()
        run=secrets.token_urlsafe(16)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM chrome_jobs WHERE state IN ('reserved','uploading') AND expires>?",(time.time(),)).fetchone():
                raise ValueError('Wait for the current upload before starting a new test')
            db.execute('UPDATE chrome_test_runs SET active=0')
            db.execute('INSERT INTO chrome_test_runs VALUES(?,?,1)',(run,time.time()))
            for account,targets in config['accounts'].items():
                if re.fullmatch(r'UC[\w-]{22}',targets.get('youtube',{}).get('channel_id','')):
                    db.execute("INSERT INTO chrome_test_accounts VALUES(?,?,'pending','')",(run,account))
        return run

    def finish_test(self, now=None):
        """End the active test run on the user's explicit request. Holds stay held."""
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            test = db.execute("SELECT id FROM chrome_test_runs WHERE active=1 ORDER BY started DESC LIMIT 1").fetchone()
            if not test:
                raise ValueError('No test run is active')
            if db.execute("SELECT 1 FROM chrome_jobs WHERE state IN ('reserved','uploading') AND expires>?", (now,)).fetchone():
                raise ValueError('Wait for the current upload to finish before ending the test')
            db.execute("UPDATE chrome_test_accounts SET state='skipped',detail='Test finished manually before this account ran' WHERE run_id=? AND state='pending'", (test[0],))
            db.execute('UPDATE chrome_test_runs SET active=0 WHERE active=1')
        return {'ok': True, 'run': test[0]}

    def bind(self, data):
        channel = data.get("channel_id", "")
        handle = data.get("handle", "").lstrip("@").strip()
        label = str(data.get('label','')).strip()
        configured = [t.get("youtube", {}).get("channel_id") for t in self.config()["accounts"].values()]
        if channel not in configured or not (re.fullmatch(r"[A-Za-z0-9_.-]{3,100}", handle) or (0<len(label)<=100 and not any(ord(c)<32 for c in label))):
            raise ValueError("Use a configured Studio channel and its exact public @handle")
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO chrome_channel_bindings(channel_id,handle,label) VALUES(?,?,?)", (channel, "@" + handle if handle else '',label or None))
        return {"ok": True}


def token_for(state):
    path = state / "chrome-bridge-token.txt"
    if not path.exists():
        with path.open("x", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(32))
    return path.read_text(encoding="utf-8").strip()


def handler_for(queue, token, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Never write authorization headers or clip captions into server logs.

        def origin(self):
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            return origin if re.fullmatch(r"chrome-extension://[a-p]{32}", origin) and host == f"127.0.0.1:{port}" else None

        def send(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            origin = self.origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            if not self.origin():
                return self.send(403, {"error": "Extension origin required"})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.origin())
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def authorized(self):
            # Chrome may omit Origin on an extension GET. A website Origin is
            # always rejected; bearer authentication is mandatory in all cases.
            origin = self.headers.get("Origin")
            valid_origin = origin is None or bool(re.fullmatch(r"chrome-extension://[a-p]{32}", origin))
            return (self.headers.get("Host") == f"127.0.0.1:{port}" and valid_origin
                    and hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token))

        def do_GET(self):
            if not self.authorized():
                return self.send(403, {"error": "Pair this extension first"})
            if self.path == "/status":
                return self.send(200, queue.status())
            self.send(404, {"error": "Not found"})

        def do_POST(self):
            if not self.authorized():
                return self.send(403, {"error": "Pair this extension first"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= (131072 if self.path in ("/metrics", "/analytics") else 4096):
                    raise ValueError("Request too large")
                data = json.loads(self.rfile.read(size) or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("Object required")
                if self.path == "/next":
                    result = queue.next()
                elif self.path == "/event":
                    result = queue.event(data)
                elif self.path == "/metrics":
                    result = queue.metrics(data)
                elif self.path == "/analytics":
                    result = queue.analytics(data)
                elif self.path == '/job-status':
                    result = queue.job_status(data)
                elif self.path == "/finish-test" and data.get("confirm") is True:
                    result = queue.finish_test()
                elif self.path == "/bind":
                    result = queue.bind(data)
                elif self.path == "/resume" and isinstance(data.get("account"), str):
                    with queue.db() as db:
                        db.execute("DELETE FROM chrome_attention WHERE account=?", (data["account"],))
                    result = {"ok": True}
                else:
                    return self.send(404, {"error": "Not found"})
                self.send(200, result)
            except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                self.send(409, {"error": str(exc)[:200]})
            except (ConnectionError, TimeoutError):
                logging.warning("Chrome disconnected before receiving the queue response")
            except Exception:
                logging.exception("Chrome queue request failed")
                self.send(500, {"error": "Queue unavailable; check local logs"})
    return Handler


def activate(settings):
    queue = Queue(settings)
    # Existing scheduled upload batches must finish before changing transports.
    with worker_lock(queue.state, "browser-schedule"):
        config = queue.config()
        backup = queue.state / f"before-chrome-extension-{int(time.time())}.json"
        backup.write_text(json.dumps(config, indent=2), encoding="utf-8")
        config["youtube_transport"] = MODE
        pending = queue.settings.with_suffix(".chrome.tmp")
        pending.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        pending.replace(queue.settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("browser-upload.json"))
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    queue = Queue(args.settings)
    logging.basicConfig(filename=queue.state / "chrome-bridge.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.activate:
        activate(args.settings)
    with worker_lock(queue.state, "chrome-bridge"):
        token = token_for(queue.state)
        server = LoopbackHTTPServer(("127.0.0.1", args.port), handler_for(queue, token, args.port))
        logging.info("Chrome bridge listening on loopback port %s", args.port)
        try:
            server.serve_forever()
        finally:
            server.server_close()


if __name__ == "__main__":
    try:
        main()
    except WorkerBusy:
        pass  # The already-running queue owns this profile transport.
