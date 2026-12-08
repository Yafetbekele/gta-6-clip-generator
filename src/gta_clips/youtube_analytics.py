"""Save numbers from each Short's YouTube Studio Analytics (Engagement) page.

The Shorts list in Studio only shows views and comments. A video's Engagement page also shows how
many people in the Shorts feed stayed to watch instead of swiping away, the average view
duration, likes, shares and engaged views. The normal-Chrome extension opens that page once per
post, about a day after posting, and sends its visible text; this module reads the numbers out
of it and keeps one row per reading in ``post_analytics``.

As with the list, counts YouTube shows rounded (1.2K) or as a dash stay unknown rather than being
guessed. Nothing here posts or changes anything on YouTube.
"""
import re
import sqlite3
import time

from .youtube_metrics import data_dir, exact_count

MAX_ROWS = 8
TEXT_LIMIT = 4000
READ_AFTER = 20 * 3600       # A post is read once it is this old...
READ_UNTIL = 7 * 86400       # ...and no longer than this, so new channels' backlogs stay small.
COUNTS = {"Engaged views": "engaged_views", "Likes": "likes", "Shares": "shares"}

SCHEMA = """CREATE TABLE IF NOT EXISTS post_analytics (
    platform TEXT, video_id TEXT, fetched REAL, published REAL, length_seconds REAL,
    engaged_views INTEGER, avg_view_seconds REAL, avg_view_percent REAL, likes INTEGER, shares INTEGER,
    stayed_percent REAL, PRIMARY KEY(platform, video_id, fetched))"""


def duration(text):
    """Seconds in a Studio duration such as 0:11 or 1:02:03; None otherwise."""
    if not re.fullmatch(r"\d{1,2}(?::\d{2}){1,2}", (text or "").strip()):
        return None
    seconds = 0
    for part in text.strip().split(":"):
        seconds = seconds * 60 + int(part)
    return float(seconds)


def parse(text, length=None):
    """The Engagement page's numbers from its visible text (from "Key metrics" on)."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    found = {}
    for label, key in COUNTS.items():
        if label in lines:
            at = lines.index(label)
            found[key] = exact_count(lines[at + 1]) if at + 1 < len(lines) else None
    if "Average view duration" in lines:
        at = lines.index("Average view duration")
        found["avg_view_seconds"] = duration(lines[at + 1]) if at + 1 < len(lines) else None
    if "Stayed to watch" in lines:
        at = lines.index("Stayed to watch")
        match = re.fullmatch(r"(\d{1,3}(?:\.\d+)?)%", lines[at - 1]) if at else None
        found["stayed_percent"] = float(match.group(1)) if match and float(match.group(1)) <= 100 else None
    seconds = duration(length)
    found["length_seconds"] = seconds
    average = found.get("avg_view_seconds")
    # Over 100% when people rewatch; Studio rounds the average to whole seconds.
    found["avg_view_percent"] = round(100 * average / seconds, 1) if average is not None and seconds else None
    return found


def connect(settings):
    folder = data_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "state.sqlite3", timeout=30)
    db.execute(SCHEMA)
    return db


def wanted(settings, posted, now=None, limit=MAX_ROWS):
    """Video ids from ``posted`` ({video_id: posted_at}) old enough to read and not read yet."""
    now = time.time() if now is None else now
    due = {video: at for video, at in posted.items() if READ_AFTER <= now - at <= READ_UNTIL}
    if not due:
        return []
    db = connect(settings)
    try:
        done = {row[0] for row in db.execute(
            "SELECT DISTINCT video_id FROM post_analytics WHERE platform='youtube'")}
    finally:
        db.close()
    return sorted((video for video in due if video not in done), key=lambda v: due[v])[:limit]


def save(settings, rows, posted, now=None):
    """Store readings for videos in ``posted`` ({video_id: posted_at}); returns how many were saved."""
    now = time.time() if now is None else now
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError(f"Send at most {MAX_ROWS} analytics readings")
    saved = 0
    db = connect(settings)
    try:
        with db:
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("text"), str):
                    raise ValueError("Each analytics reading needs the page text")
                video = row.get("video_id")
                if video not in posted:
                    raise ValueError("Analytics reading for a video this job did not ask for")
                length = row.get("length") if isinstance(row.get("length"), str) else None
                found = parse(row["text"][:TEXT_LIMIT], length)
                if all(found.get(key) is None for key in ("engaged_views", "avg_view_seconds", "stayed_percent")):
                    continue  # The page never showed its numbers; try again on a later read.
                db.execute("INSERT OR REPLACE INTO post_analytics VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           ("youtube", video, now, posted[video], found["length_seconds"],
                            found.get("engaged_views"), found.get("avg_view_seconds"), found["avg_view_percent"],
                            found.get("likes"), found.get("shares"), found.get("stayed_percent")))
                saved += 1
    finally:
        db.close()
    return saved
