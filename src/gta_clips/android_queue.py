"""Shared posting ledger and opt-in configuration for native Android uploads."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import math
import re
import secrets
import time
from urllib.parse import urlsplit

from .browser_upload import Clip, ledger, exists, allowed, account_block
from .browser_schedule import posting_spacing

PLATFORMS = ('instagram', 'tiktok')


def handle(value):
    value = str(value).strip().lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_.]{1,30}', value):
        raise ValueError('Configure an exact account @handle')
    return value.lower()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def post_url(platform, value):
    u = urlsplit(value)
    if u.scheme != 'https' or u.username or u.password or u.port:
        raise ValueError('Expected a public HTTPS post link')
    if platform == 'instagram':
        valid = u.hostname in ('instagram.com', 'www.instagram.com') and re.fullmatch(r'/(?:reel|reels|p)/[A-Za-z0-9_-]+/?', u.path)
    else:
        valid = u.hostname in ('tiktok.com', 'www.tiktok.com') and re.fullmatch(r'/@[A-Za-z0-9_.]+/video/\d+/?', u.path)
    if not valid:
        raise ValueError('Expected a full Instagram reel or TikTok video link, not a profile/short link')
    return f'https://{u.hostname}{u.path.rstrip("/")}/'


def caption(clip):
    value = clip.description if clip.description.startswith(clip.title) else clip.title + '\n\n' + clip.description
    if len(value) > 2200:
        raise ValueError('Caption exceeds the configured 2200-character safety limit; edit its .txt first')
    if not re.search(r'https://(?:www\.)?twitch\.tv/\w+', value):
        raise ValueError('Streamer credit is missing')
    return value


class AndroidQueue:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.config = json.loads(self.path.read_text(encoding='utf-8-sig'))
        self.source_path = (self.path.parent / self.config['source_settings']).resolve()
        self.source = json.loads(self.source_path.read_text(encoding='utf-8-sig'))
        self.root = (self.source_path.parent / self.source['ready_folder']).resolve()
        self.state = (self.path.parent / self.config.get('state_dir', 'data/android-upload')).resolve()
        self.ledger_path = (self.source_path.parent / self.source.get('state_dir', 'data/browser-upload') / 'posts.sqlite3').resolve()
        serial = self.config.get('device', {}).get('serial', '')
        if serial and not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
            raise ValueError('Invalid device serial')
        seen = set()
        for account, targets in self.config['accounts'].items():
            if account not in self.source['accounts']:
                raise ValueError('Android account set is absent from the clip queue: ' + account)
            for platform, target in targets.items():
                if platform not in PLATFORMS:
                    raise ValueError('Android supports Instagram and TikTok only')
                if not target.get('handle'):
                    if target.get('enabled'):
                        raise ValueError('Enabled destination lacks a handle')
                    continue
                identity = handle(target['handle'])
                if (platform, identity) in seen:
                    raise ValueError('One platform handle cannot belong to multiple account sets')
                seen.add((platform, identity))
                limit = target.get('daily_limit', 3)
                if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 3:
                    raise ValueError('Android daily_limit must be 1, 2 or 3')
                minutes = target.get('spacing_minutes', 480)
                if not isinstance(minutes, (float, int)) or not math.isfinite(minutes) or minutes < 480:
                    raise ValueError('Android spacing must be at least 480 minutes')
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS android_attempts (
                    id TEXT PRIMARY KEY, account TEXT, platform TEXT, handle TEXT,
                    clip_id TEXT, digest TEXT, device TEXT, signature TEXT,
                    state TEXT, started REAL, finished REAL, url TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS android_target_state (
                    account TEXT, platform TEXT, handle TEXT, verified REAL DEFAULT 0,
                    hold INTEGER DEFAULT 0, retry_after REAL DEFAULT 0, detail TEXT DEFAULT '',
                    PRIMARY KEY(account,platform));
                CREATE TABLE IF NOT EXISTS android_bad_clips (
                    path TEXT PRIMARY KEY, modified INTEGER, detail TEXT);
            ''')

    @contextmanager
    def db(self):
        db = ledger(self.ledger_path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def target(self, account, platform):
        target = self.config['accounts'][account][platform]
        handle(target['handle'])
        return target

    def signature(self, account, platform):
        target = self.target(account, platform)
        app = self.config['apps'][platform]
        value = {'handle': handle(target['handle']), 'serial': self.config['device'].get('serial'), 'app': app}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def verified(self, account, platform):
        target = self.target(account, platform)
        with self.db() as db:
            row = db.execute('SELECT * FROM android_target_state WHERE account=? AND platform=?', (account, platform)).fetchone()
            return bool(row and row['verified'] and row['handle'] == handle(target['handle']))

    def mark_verified(self, account, platform):
        identity = handle(self.target(account, platform)['handle'])
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO android_target_state(account,platform,handle) VALUES(?,?,?)', (account, platform, identity))
            # Verification alone never clears a hold from an uncertain submission.
            db.execute('UPDATE android_target_state SET handle=?,verified=? WHERE account=? AND platform=?', (identity, time.time(), account, platform))

    def readiness(self, account, platform, *, scheduled=True, now=None):
        now = time.time() if now is None else now
        target = self.target(account, platform)
        if scheduled and (not self.config.get('enabled') or not target.get('enabled')):
            return 'disabled'
        with self.db() as db:
            state = db.execute('SELECT * FROM android_target_state WHERE account=? AND platform=?', (account, platform)).fetchone()
            if state and state['handle'] == handle(target['handle']):
                if state['hold']:
                    return 'needs review: ' + state['detail']
                if state['retry_after'] > now:
                    return 'retry cooldown'
            if account_block(db, platform, account, target):
                return 'account verification/appeal required'
            if scheduled and not db.execute("SELECT 1 FROM android_attempts WHERE account=? AND platform=? AND signature=? AND state='posted'", (account, platform, self.signature(account, platform))).fetchone():
                return 'successful phone test required'
            last = db.execute('SELECT MAX(started) FROM posts WHERE account=? AND platform=?', (account, platform)).fetchone()[0] or 0
            spacing = posting_spacing(account, platform, {**target, 'spacing_minutes':max(480, target.get('spacing_minutes',480))}, last)
            return 'ready' if allowed(db, platform, account, target.get('daily_limit', 3), spacing, now) else 'waiting for interval/daily limit'

    def candidates(self, account, platform):
        """Malformed sidecars are isolated per file; no generator can poison all accounts."""
        with self.db() as db:
            tracked = {r[0] for r in db.execute('SELECT clip_id FROM posts WHERE account=? AND platform=?', (account, platform))}
        files = sorted(self.root.rglob('*.mp4'))
        files.sort(key=lambda p:p.parent.parent.name, reverse=True)
        for file in files:
            if file.parent.name != account or not file.resolve().is_relative_to(self.root):
                continue
            try:
                note_path = file.with_suffix('.txt')
                if not note_path.resolve().is_relative_to(self.root):
                    raise ValueError('Sidecar escapes ready folder')
                note = note_path.read_text(encoding='utf-8-sig').replace('\r\n','\n')
                m = re.search(r'^Title:\n(.+?)\n\nDescription:\n(.*?)\n\nHashtags:\n(.*?)\n\nClip ID: ([^\n]+)\s*$',note,re.M|re.S)
                if not m: raise ValueError('Missing or malformed metadata')
                title, description, tags, clip_id = [s.strip() for s in m.groups()]
                if clip_id in tracked: continue
                if not title or len(title)>100 or any(c in title for c in '<>\n'): raise ValueError('Invalid title')
                with file.open('rb') as f: digest = hashlib.file_digest(f,'sha256').hexdigest()
                clip = Clip(file.resolve(),clip_id,digest,title,(description+'\n\n'+tags).strip())
                caption(clip)
                with self.db() as db:
                    if exists(db,platform,account,clip): continue
                    if db.execute('SELECT 1 FROM posts WHERE account!=? AND (clip_id=? OR digest=?)',(account,clip.clip_id,clip.digest)).fetchone(): continue
                yield clip
            except (OSError, ValueError, UnicodeError) as exc:
                with self.db() as db:
                    db.execute('INSERT OR REPLACE INTO android_bad_clips VALUES(?,?,?)',(str(file),file.stat().st_mtime_ns if file.exists() else 0,str(exc)[:300]))

    def find_clip(self, account, clip_id):
        """The ready clip for an earlier attempt (ready files stay until posted)."""
        for note_path in sorted(self.root.rglob('*.txt')):
            if note_path.parent.name != account: continue
            try: note = note_path.read_text(encoding='utf-8-sig').replace('\r\n','\n')
            except (OSError, UnicodeError): continue
            m = re.search(r'^Title:\n(.+?)\n\nDescription:\n(.*?)\n\nHashtags:\n(.*?)\n\nClip ID: ([^\n]+)\s*$',note,re.M|re.S)
            if not m or m.group(4).strip() != clip_id: continue
            title, description, tags, _ = [x.strip() for x in m.groups()]
            file = note_path.with_suffix('.mp4')
            digest = ''
            if file.exists():
                with file.open('rb') as f: digest = hashlib.file_digest(f,'sha256').hexdigest()
            return Clip(file.resolve(),clip_id,digest,title,(description+'\n\n'+tags).strip())
        return None

    def claim_submission(self, account, platform, clip):
        """Commit uncertainty immediately before the one irreversible Post tap."""
        target = self.target(account,platform)
        attempt = secrets.token_urlsafe(18)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.readiness(account,platform,scheduled=False)!='ready': raise ValueError('Destination no longer ready')
            if exists(db,platform,account,clip): raise ValueError('Clip already tracked; inspect existing post')
            if db.execute('SELECT 1 FROM posts WHERE account!=? AND (clip_id=? OR digest=?)',(account,clip.clip_id,clip.digest)).fetchone(): raise ValueError('Clip belongs to another account set in posting history')
            db.execute("INSERT INTO posts VALUES(?,?,?,?,?,?,NULL,'','Android submission pending')",(platform,account,clip.clip_id,clip.digest,'held',time.time()))
            db.execute('INSERT INTO android_attempts VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?)',(attempt,account,platform,handle(target['handle']),clip.clip_id,clip.digest,self.config['device']['serial'],self.signature(account,platform),'submitting',time.time(),'','Committed before Post tap'))
        return attempt

    def finish(self, attempt, url):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM android_attempts WHERE id=?',(attempt,)).fetchone()
            if not row: raise ValueError('Unknown phone attempt')
            url = post_url(row['platform'],url)
            if row['platform']=='tiktok' and handle(urlsplit(url).path.split('/')[1])!=row['handle']:
                raise ValueError('Published link belongs to a different TikTok account')
            if row['state']=='posted':
                if row['url']!=url: raise ValueError('Conflicting publication evidence')
                return
            if db.execute("SELECT 1 FROM posts WHERE platform=? AND url=? AND (account!=? OR clip_id!=?)",(row['platform'],url,row['account'],row['clip_id'])).fetchone():
                raise ValueError('Post link is already assigned to another clip')
            db.execute("UPDATE posts SET state='posted',finished=?,url=?,detail='Verified from native Android app post link' WHERE platform=? AND account=? AND clip_id=?",(time.time(),url,row['platform'],row['account'],row['clip_id']))
            db.execute("UPDATE android_attempts SET state='posted',finished=?,url=?,detail='New exact-caption post verified' WHERE id=?",(time.time(),url,attempt))
            db.execute('UPDATE android_target_state SET hold=0,retry_after=0,detail=? WHERE account=? AND platform=?',('',row['account'],row['platform']))

    def fail(self, account, platform, detail, attempt=None, manual=False):
        with self.db() as db:
            identity = handle(self.target(account,platform)['handle'])
            db.execute('INSERT OR IGNORE INTO android_target_state(account,platform,handle) VALUES(?,?,?)',(account,platform,identity))
            db.execute('UPDATE android_target_state SET handle=?,hold=?,retry_after=?,detail=? WHERE account=? AND platform=?',(identity,int(bool(attempt) or manual),time.time()+900,str(detail)[:350],account,platform))
            if attempt:
                db.execute("UPDATE android_attempts SET state='held',finished=?,detail=? WHERE id=? AND state!='posted'",(time.time(),str(detail)[:350],attempt))
                db.execute("UPDATE posts SET finished=?,detail=? WHERE (platform,account,clip_id) IN (SELECT platform,account,clip_id FROM android_attempts WHERE id=?) AND state='held'",(time.time(),str(detail)[:350],attempt))

    def recover_crash(self):
        with self.db() as db:
            rows = db.execute("SELECT * FROM android_attempts WHERE state='submitting' AND device=?",(self.config['device'].get('serial',''),)).fetchall()
        for row in rows:
            self.fail(row['account'],row['platform'],'Interrupted after submission was reserved; inspect the app and reconcile its link before retrying',row['id'])

    def statuses(self):
        result=[]
        with self.db() as db:
            for account,targets in self.config['accounts'].items():
                for platform,target in targets.items():
                    if not target.get('handle'): continue
                    posted = db.execute("SELECT COUNT(*) FROM posts WHERE platform=? AND account=? AND state='posted'",(platform,account)).fetchone()[0]
                    native = db.execute("SELECT COUNT(*) FROM android_attempts WHERE platform=? AND account=? AND signature=? AND state='posted'",(platform,account,self.signature(account,platform))).fetchone()[0]
                    result.append({'account':account,'platform':platform,'handle':target['handle'],'on':bool(self.config.get('enabled') and target.get('enabled')),'verified':self.verified(account,platform),'successful_posts':posted,'successful_phone_posts':native,'status':self.readiness(account,platform)})
        return result
