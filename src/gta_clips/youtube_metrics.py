"""Save YouTube Studio view counts read by the normal Chrome extension.

Only visible Studio list values are stored. Each snapshot adds history rows;
nothing already saved is overwritten. Counts YouTube shows rounded (1.1K) or
as a dash stay unknown rather than being guessed.
"""
import json
import re
import sqlite3
import time
import tomllib
from pathlib import Path

from .browser_upload import ledger

MAX_ROWS = 60
FIELD_LIMITS = {'href': 200, 'title': 200, 'description': 1000, 'views': 20, 'comments': 20, 'visibility': 40}


def exact_count(text):
    """Store exact displayed counts; rounded K/M values and dashes remain unknown."""
    text = (text or '').strip().replace(' ', '').replace(' ', '')
    if re.fullmatch(r'\d{1,3}(?:,\d{3})+|\d+', text):
        return int(text.replace(',', ''))
    return None


def video_id(url):
    match = re.search(r'(?:/video/|/shorts/|youtu\.be/|[?&]v=)([A-Za-z0-9_-]{11})(?:[/?&]|$)', url or '')
    return match.group(1) if match else None


def normalized(text):
    return ' '.join((text or '').split())


def match_clip(caption, candidates):
    """Require the complete title AND exact source-VOD timestamp, uniquely."""
    text = normalized(caption)
    matches = []
    for clip in candidates:
        source_urls = re.findall(r'https://(?:www\.)?twitch\.tv/videos/\d+\?t=\d+s', clip.get('description') or '')
        if source_urls and normalized(clip['title']) in text and all(url in text for url in source_urls):
            matches.append(clip)
    return matches[0] if len(matches) == 1 else None


def store_rows(db, account, known, rows, fetched, candidates=(), upload_db=None):
    db.execute('''CREATE TABLE IF NOT EXISTS post_observations (
        platform TEXT,video_id TEXT,fetched INTEGER,privacy TEXT,status TEXT,caption TEXT,
        PRIMARY KEY(platform,video_id,fetched))''')
    saved = 0
    for row in rows:
        remote = video_id(row.get('href'))
        post = known.get(remote) or {}
        views = exact_count(row.get('views'))
        if not remote or views is None:
            continue
        # Own-channel rows are useful even when a manual upload has no ledger URL.
        # Link a source only with a unique full title AND exact VOD timestamp.
        clip = match_clip(f"{row.get('title') or ''} {row.get('description') or ''}", candidates)
        if clip and post.get('clip_id') and post['clip_id'] != clip['id']:
            clip = None  # An established remote-ID association takes precedence.
        clip_id = post.get('clip_id') or (clip['id'] if clip else None)
        db.execute('''INSERT INTO posts(platform,video_id,clip_id,account,url,source)
            VALUES('youtube',?,?,?,?, 'browser-studio') ON CONFLICT(platform,video_id)
            DO UPDATE SET clip_id=COALESCE(posts.clip_id,excluded.clip_id)''',
                   (remote, clip_id, account, 'https://youtube.com/shorts/' + remote))
        inserted = db.execute('''INSERT OR IGNORE INTO post_stats(platform,video_id,fetched,published,views,comments)
            VALUES('youtube',?,?,?,?,?)''',
                   (remote, int(fetched), post.get('published'), views, exact_count(row.get('comments'))))
        saved += inserted.rowcount
        db.execute('INSERT OR IGNORE INTO post_observations VALUES(?,?,?,?,?,?)',
                   ('youtube', remote, int(fetched), row.get('visibility'), 'Listed in Studio', row.get('description')))
        if upload_db is not None and clip and row.get('visibility', '').strip().casefold() == 'public':
            # A public matching video proves submission; a draft or similar title does not.
            # First confirmed public observation is a conservative publication-time bound.
            with upload_db:
                upload_db.execute('''UPDATE posts SET state='posted',url=?,
                    finished=CASE WHEN state IN ('posted','under_review') THEN finished ELSE ? END,
                    detail=CASE WHEN state IN ('posted','under_review') THEN detail
                        ELSE 'Recovered from public Studio row; exact title and source timestamp matched' END
                    WHERE platform='youtube' AND account=? AND clip_id=? AND state IN ('held','posted','under_review')''',
                    ('https://youtube.com/shorts/' + remote, fetched, account, clip_id))
    return saved


def clean_rows(rows):
    """Accept only plain-string Studio list fields of bounded size."""
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError('Send at most 60 Studio rows')
    cleaned = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Each Studio row must be an object')
        item = {}
        for key, limit in FIELD_LIMITS.items():
            value = row.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError('Studio row fields must be text')
            item[key] = value[:limit]
        cleaned.append(item)
    return cleaned


def data_dir(settings):
    options = settings.parent / 'config.toml'
    if options.is_file():
        folder = tomllib.loads(options.read_text(encoding='utf-8-sig')).get('paths', {}).get('data_dir', 'data')
        return (settings.parent / folder).resolve()
    return settings.parent / 'data'


def save_snapshot(settings, account, rows, fetched=None):
    """Store one channel's Studio rows. Returns the number of new snapshots."""
    settings = Path(settings).resolve()
    fetched = time.time() if fetched is None else fetched
    config = json.loads(settings.read_text(encoding='utf-8-sig'))
    state = (settings.parent / config.get('state_dir', 'data/browser-upload')).resolve()
    rows = clean_rows(rows)
    folder = data_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / 'state.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    upload_db = ledger(state / 'posts.sqlite3')
    try:
        db.executescript('''CREATE TABLE IF NOT EXISTS posts (
            platform TEXT, video_id TEXT, clip_id TEXT, account TEXT, url TEXT, source TEXT,
            added INTEGER DEFAULT (unixepoch()), PRIMARY KEY(platform,video_id));
            CREATE TABLE IF NOT EXISTS post_stats (
            platform TEXT,video_id TEXT,fetched INTEGER,published REAL,views INTEGER,likes INTEGER,
            comments INTEGER,shares INTEGER,avg_view_seconds REAL,avg_view_percent REAL,subscribers_gained INTEGER,
            PRIMARY KEY(platform,video_id,fetched));''')
        try:
            clips = {r['id']: dict(r) for r in db.execute('SELECT id,title,description FROM clips')}
        except sqlite3.OperationalError:
            clips = {}
        known = {r['video_id']: {'clip_id': r['clip_id'], 'published': None}
                 for r in db.execute("SELECT * FROM posts WHERE platform='youtube' AND account=?", (account,))}
        candidates = []
        for row in upload_db.execute("SELECT * FROM posts WHERE platform='youtube' AND account=?", (account,)):
            if row['clip_id'] in clips:
                candidates.append({**clips[row['clip_id']], 'finished': row['finished']})
            if row['state'] == 'posted':
                remote = video_id(row['url'])
                if remote:
                    known[remote] = {'clip_id': row['clip_id'], 'published': row['finished']}
        with db:
            return store_rows(db, account, known, rows, fetched, candidates, upload_db)
    finally:
        upload_db.close()
        db.close()
