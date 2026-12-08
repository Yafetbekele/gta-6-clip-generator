"""Read view counts for Instagram/TikTok posts from the phone's own profile screens.

Read-only: the reader opens each account's own profile, reads the play count the
app shows on each post tile, opens the tile and copies its link through Share >
Copy link (to know exactly which post it is), then backs out. Nothing is posted,
liked or edited. Each run adds a snapshot to ``post_stats`` in the main state
database, the same place the YouTube collectors write, so the view tracking page
and the views model pick the numbers up.

Counts the apps abbreviate (``12.3K``) are stored expanded (12300): the apps never
show the exact figure past that point, and an approximate number is more useful
to the tracker than none.
"""
import json
import logging
import re
import sqlite3
import time

from .android_device import NeedsUser, nodes
from .android_queue import atomic_json, handle
from .post_stats import parse_url
from .youtube_metrics import data_dir

# Screens these readers use, kept apart from ``apps`` in android-upload.json on
# purpose: the app block is part of the posting test signature, so changing it
# would pause posting until a new test. Override per platform under "views".
# A displayed count: 92, 1,234, 12.3K. Not a sentence's closing full stop.
NUM = r'(\d[\d,]*(?:\.\d+)?[KkMm]?)'
DEFAULTS = {
    'instagram': {
        # Reels tab: each tile says "Reel by <handle>. View Count 170. ..."
        'tab': [{'resource_id': 'com.instagram.android:id/profile_tab_icon_view', 'description': 'Reels'}],
        'tile': [{'resource_id': 'com.instagram.android:id/preview_clip_thumbnail'}],
        'views_pattern': r'View Count ' + NUM,
        'share': [{'resource_id': 'com.instagram.android:id/direct_share_button'}],
        'likes': [{'resource_id': 'com.instagram.android:id/like_count'}],
        'empty': [{'text': 'Create your first reel'}],
        'tab_other': [{'resource_id': 'com.instagram.android:id/profile_tab_icon_view', 'description': 'Grid view'}],
        'post_count': [{'resource_id': 'com.instagram.android:id/profile_header_familiar_post_count_value'}],
        'likes_pattern': r'Like number is ' + NUM,
        'comments': [],
        'comments_pattern': '',
    },
    'tiktok': {
        'tab': [],
        'tile': [{'resource_id': 'com.zhiliaoapp.musically:id/tv_play_count'}],
        'empty': [{'resource_id': 'com.zhiliaoapp.musically:id/upload_work'}],  # "Upload" prompt on a profile with no videos
        'tile_offset': 260,  # the count sits at the tile's foot; keep the whole tile on screen
        'views_pattern': NUM,
        # TikTok renames its obfuscated IDs every release; the spoken labels stay put.
        'share': [{'description_pattern': 'Share video.*'}],
        'likes': [{'description_pattern': r'Like video\..*'}],
        'likes_pattern': r'Like video\. ' + NUM + ' likes?',
        'comments': [{'description_pattern': r'Read or add comments\..*'}],
        'comments_pattern': r'Read or add comments\. ' + NUM + ' comments?',
    },
}
REFRESH_SECONDS = 6 * 3600     # each account's numbers are read again after this
RETRY_SECONDS = 12 * 3600      # after a failed read (signed out, layout changed)
MAX_POSTS = 9                  # newest posts read per account and run
TOP = 150                      # px; the app bar sits above this


def display_count(text):
    """170 -> 170, 1,234 -> 1234, 12.3K -> 12300, 1.2M -> 1200000; anything else None."""
    match = re.fullmatch(r'([\d.,]+)\s*([KkMm]?)', (text or '').strip())
    if not match:
        return None
    number, unit = match.groups()
    if unit:
        try:
            value = float(number.replace(',', '.'))
        except ValueError:
            return None
        return int(round(value * (1000 if unit in 'Kk' else 1000000)))
    if not re.fullmatch(r'\d{1,3}(?:,\d{3})+|\d+', number):
        return None
    return int(number.replace(',', ''))


def settings_for(queue, platform):
    return {**DEFAULTS[platform], **queue.config.get('views', {}).get(platform, {})}


def pattern_count(xml, specs, pattern):
    if not specs or not pattern:
        return None
    for spec in specs:
        for node in nodes(xml, spec):
            match = re.search(pattern, (node.get('text') or '') + ' ' + (node.get('content-desc') or ''))
            if match:
                return display_count(match.group(1))
    return None


def _bounds(node):
    return tuple(map(int, re.findall(r'\d+', node.get('bounds'))))


def tiles(phone, view, xml):
    """Whole post tiles on screen, in grid order, with the tab bar excluded."""
    found = {}
    for spec in view['tile']:
        for node in nodes(xml, spec):
            found[node.get('bounds')] = node
    tab = phone.select('profile_tab', xml=xml, optional=True)
    bottom = _bounds(tab)[1] if tab is not None else phone.d.window_size()[1]
    visible = [n for n in found.values() if _bounds(n)[1] >= TOP and _bounds(n)[3] <= bottom]
    # A tile cut off by the screen edge reports only its visible part.
    tallest = max((_bounds(n)[3] - _bounds(n)[1] for n in found.values()), default=0)
    visible = [n for n in visible if _bounds(n)[3] - _bounds(n)[1] >= tallest * .9]
    return sorted(visible, key=lambda n: (_bounds(n)[1], _bounds(n)[0]))


def is_empty(phone, view, xml):
    return (phone.select('empty_profile', xml=xml, optional=True) is not None
            or any(nodes(xml, spec) for spec in view.get('empty', [])))


def show_grid(phone, view):
    """Open the posts tab and scroll the profile header away, slowly enough not to fling.

    Returns [] only when the app says the profile has no posts; raises when the
    grid never shows up, so a layout change is reported instead of read as zero.
    """
    header = phone.xml()
    # Instagram leaves an empty Reels tab blank; its header says "0 posts".
    expected = pattern_count(header, view['post_count'], NUM) if view.get('post_count') else None
    if expected == 0:
        return []
    w, h = phone.d.window_size()

    def open_tab():
        if not view['tab']:
            return
        tab = phone.find(view['tab'], label='posts tab')
        y = _bounds(tab)[1]
        if y > TOP + 40:
            # Bring the tab bar to the top first; the grid then fills the screen below it.
            move = min(y - TOP, int(h * .7))
            phone.d.swipe_points([(w // 2, int(h * .85)), (w // 2, int(h * .85) - move),
                                  (w // 2, int(h * .85) - move)], 1.2)
            time.sleep(1.5)
            tab = phone.find(view['tab'], label='posts tab')
        phone.tap_node(tab)

    open_tab()
    started = time.monotonic()
    nudges = 0
    while True:
        # Instagram fills the Reels grid seconds after the tab opens; after an
        # account switch it can sit on grey placeholders until the tab is reopened.
        time.sleep(2)
        xml = phone.xml()
        if any(nodes(xml, spec) for spec in view['tile']):
            break
        if is_empty(phone, view, xml):
            return []
        waited = time.monotonic() - started
        if waited > 40:
            raise NeedsUser('No post tiles on the profile; check the views selectors for this app version')
        if view['tab'] and waited > 10 * (nudges + 1):
            nudges += 1
            other = phone.find(view.get('tab_other', []), xml=xml, optional=True, label='other tab') if view.get('tab_other') else None
            if nudges == 2 or other is None:
                # Back to the top, pull to refresh, then open the tab again.
                for _ in range(3):
                    phone.d.swipe_points([(w // 2, int(h * .3)), (w // 2, int(h * .85))], .25)
                time.sleep(4)
            else:
                phone.tap_node(other)
                time.sleep(2)
            open_tab()
    if expected:
        # The Reels tab can show only its newest tile for a while (a cached page).
        # Give it time to catch up with the header's post count, reopening the
        # tab once; then read whatever is there rather than fail.
        want, settle, reopened = min(expected, 3), time.monotonic(), False
        while len([n for spec in view['tile'] for n in nodes(xml, spec)]) < want and time.monotonic() - settle < 20:
            if not reopened and time.monotonic() - settle > 8 and view.get('tab_other'):
                other = phone.find(view['tab_other'], xml=xml, optional=True, label='other tab')
                if other is not None:
                    phone.tap_node(other);time.sleep(2);open_tab()
                reopened = True
            time.sleep(2)
            xml = phone.xml()
        shown = len([n for spec in view['tile'] for n in nodes(xml, spec)])
        if not shown:
            raise NeedsUser('The posts grid emptied after reopening; nothing read')
        if shown < want:
            logging.info('Profile says %d posts but the grid shows %d; reading those', expected, shown)
    for _ in range(3):
        anchors = [n for spec in view['tile'] for n in nodes(xml, spec)]
        top = min(_bounds(n)[1] for n in anchors)
        target = TOP + view.get('tile_offset', 0)
        if top - target < 40:
            break
        # Hold still before release so the grid stops where the finger does.
        move = min(top - target, int(h * .7))
        phone.d.swipe_points([(w // 2, int(h * .85)), (w // 2, int(h * .85) - move),
                              (w // 2, int(h * .85) - move)], 1.2)
        time.sleep(1.5)
        xml = phone.xml()
        if not any(nodes(xml, spec) for spec in view['tile']):
            break
    found = tiles(phone, view, xml)
    if not found:
        raise NeedsUser('Post tiles scrolled out of view; nothing read')
    return found


def shape(grid):
    """Tile arrangement independent of scroll: Instagram brings the grid back a
    little lower after a reel is closed, with the same tiles in the same order."""
    boxes = [_bounds(n) for n in grid]
    top = boxes[0][1] if boxes else 0
    return [(x0, y0 - top, x1, y1 - top) for x0, y0, x1, y1 in boxes]


def read_profile_posts(phone, view, limit=MAX_POSTS):
    """[{url, views, likes, comments}] for the newest own posts, newest first."""
    grid = show_grid(phone, view)
    layout = shape(grid)
    results = []
    for index in range(min(limit, len(grid))):
        xml = phone.xml()
        current = tiles(phone, view, xml)
        if shape(current) != layout:
            logging.info('Profile grid moved after %d posts; keeping those', index)
            break
        tile = current[index]
        match = re.search(view['views_pattern'], (tile.get('text') or '') + ' ' + (tile.get('content-desc') or ''))
        views = display_count(match.group(1)) if match else None
        for _ in range(3):
            # A tap right after the grid settles can be taken as "stop scrolling".
            phone.tap_node(tile)
            time.sleep(3)
            screen = phone.xml()
            if shape(tiles(phone, view, screen)) != layout:
                break
        else:
            raise NeedsUser('A post tile did not open')
        for _ in range(8):
            # The post page can take a few seconds to show its buttons.
            if phone.find(view['share'], xml=screen, optional=True, label='share') is not None:
                break
            time.sleep(1)
            screen = phone.xml()
        likes = pattern_count(screen, view.get('likes'), view.get('likes_pattern'))
        comments = pattern_count(screen, view.get('comments'), view.get('comments_pattern'))
        url = phone.copy_post_link(view['share'])
        results.append({'url': url, 'views': views, 'likes': likes, 'comments': comments})
        for _ in range(4):
            time.sleep(1)
            if shape(tiles(phone, view, phone.xml())) == layout:
                break
            phone.d.press('back')
    return results


def on_phone(queue):
    """(account, platform, handle) for every destination signed in on the phone."""
    try:
        found = json.loads((queue.state / 'phone-accounts.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        found = {}
    targets = []
    for account, platforms in queue.config['accounts'].items():
        for platform, target in platforms.items():
            if not target.get('handle'):
                continue
            listed = found.get(platform, {}).get(account)
            if listed and handle(listed) == handle(target['handle']):
                targets.append((account, platform, target['handle']))
    return targets


def stats_db(queue):
    folder = data_dir(queue.source_path)
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / 'state.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript('''CREATE TABLE IF NOT EXISTS posts (
        platform TEXT, video_id TEXT, clip_id TEXT, account TEXT, url TEXT, source TEXT,
        added INTEGER DEFAULT (unixepoch()), PRIMARY KEY(platform,video_id));
        CREATE TABLE IF NOT EXISTS post_stats (
        platform TEXT,video_id TEXT,fetched INTEGER,published REAL,views INTEGER,likes INTEGER,
        comments INTEGER,shares INTEGER,avg_view_seconds REAL,avg_view_percent REAL,subscribers_gained INTEGER,
        PRIMARY KEY(platform,video_id,fetched));''')
    return db


def save(queue, account, platform, posts, fetched):
    """Store one account's readings. Posts the ledger knows keep their clip; others are added unmatched."""
    with queue.db() as ledger:
        known = {}
        for row in ledger.execute("SELECT clip_id,url,finished FROM posts WHERE platform=? AND account=? AND url!=''",
                                  (platform, account)):
            parsed = parse_url(row['url'])
            if parsed:
                known[parsed[1]] = row
    db = stats_db(queue)
    saved = 0
    try:
        with db:
            try:
                clips = {r[0] for r in db.execute('SELECT id FROM clips')}
            except sqlite3.OperationalError:
                clips = set()
            for post in posts:
                parsed = parse_url(post['url'])
                if not parsed or parsed[0] != platform or post['views'] is None:
                    continue
                video = parsed[1]
                row = known.get(video)
                clip = row['clip_id'] if row and row['clip_id'] in clips else None
                db.execute('''INSERT INTO posts(platform,video_id,clip_id,account,url,source) VALUES(?,?,?,?,?,'android')
                    ON CONFLICT(platform,video_id) DO UPDATE SET clip_id=COALESCE(posts.clip_id,excluded.clip_id)''',
                           (platform, video, clip, account, post['url']))
                saved += db.execute('''INSERT OR IGNORE INTO post_stats(platform,video_id,fetched,published,views,likes,comments)
                    VALUES(?,?,?,?,?,?,?)''', (platform, video, int(fetched), row['finished'] if row else None,
                                               post['views'], post['likes'], post['comments'])).rowcount
    finally:
        db.close()
    return saved


def record_check(queue, account, platform, identity, ok, detail, now):
    with queue.db() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS metric_collection_checks (
            platform TEXT, account TEXT, checked REAL, successful INTEGER, detail TEXT, identity TEXT,
            PRIMARY KEY(platform,account))''')
        db.execute('INSERT OR REPLACE INTO metric_collection_checks VALUES(?,?,?,?,?,?)',
                   (platform, account, now, int(ok), detail, identity))


def collect_views(queue, phone_factory, *, now=None, force=False, limit=1, only=None):
    """Read views for up to ``limit`` accounts that are due, oldest reading first."""
    now = time.time() if now is None else now
    marks_path = queue.state / 'views.json'
    try:
        marks = json.loads(marks_path.read_text())
    except (OSError, ValueError):
        marks = {}
    due = []
    for account, platform, expected in on_phone(queue):
        if only and (account, platform) != only:
            continue
        mark = marks.get(f'{account}/{platform}', {})
        wait = REFRESH_SECONDS if mark.get('ok') else RETRY_SECONDS
        if force or 'checked' not in mark or now - mark['checked'] >= wait:
            due.append((mark.get('checked', 0), account, platform, expected))
    results = []
    for _, account, platform, expected in sorted(due)[:limit]:
        key = f'{account}/{platform}'
        marks[key] = {'checked': now, 'ok': False}
        atomic_json(marks_path, marks)
        phone = None
        try:
            _, phone = phone_factory(queue, platform)
            phone.fresh_start()
            phone.verify_account(expected)
            # Right after an account switch Instagram can leave the Reels grid
            # blank. A restart opens the now-current account's profile normally.
            phone.fresh_start()
            phone.verify_account(expected, switch=False)
            posts = read_profile_posts(phone, settings_for(queue, platform))
            saved = save(queue, account, platform, posts, now)
            detail = f'Read {len(posts)} posts on the phone, {saved} new snapshots'
            marks[key] = {'checked': now, 'ok': True, 'posts': len(posts)}
            record_check(queue, account, platform, handle(expected), True, detail, now)
            results.append({'account': account, 'platform': platform, 'posts': posts, 'saved': saved})
            logging.info('Views %s/%s: %s', account, platform, detail)
        except Exception as exc:
            detail = 'Phone view read failed: ' + str(exc)[:200]
            if phone is not None:
                try:
                    # What the phone showed, for working out a layout change.
                    (queue.state / 'captures').mkdir(parents=True, exist_ok=True)
                    phone.d.screenshot(str(queue.state / 'captures' / f'views-{account}-{platform}.png'))
                except Exception:
                    pass
            record_check(queue, account, platform, handle(expected), False, detail, now)
            results.append({'account': account, 'platform': platform, 'error': str(exc)[:200]})
            logging.warning('Views %s/%s: %s', account, platform, detail)
        finally:
            atomic_json(marks_path, marks)
            if phone is not None:
                phone.restore_keyboard()
    if results:
        # Rebuild the view tracking page so phone reads show up without waiting
        # for the YouTube scheduler's next export.
        try:
            from .view_tracking import export_tracking
            export_tracking(queue.source_path)
        except Exception as exc:
            logging.warning('View tracking report not refreshed (%s)', type(exc).__name__)
    return results
