"""Shift each editing test toward the versions that get more views, while still trying the others.

The hook, trim, filler and cut tests used to give every version a fixed share of clips. Here each
version's share follows how its YouTube posts did 24 hours after posting (the view model's target):

* A version with fewer than MIN_POSTS such posts is still on trial and gets an equal share, so new
  versions (a new filler, say) get a fair hearing before they are judged.
* Versions past that split the rest. Each keeps a floor (EXPLORE spread over all versions), so a
  version that starts to work later can still be seen, and the remainder goes mostly to the
  versions whose posts got more views. Scores are the mean of log(1 + views), pulled toward the
  overall mean by PRIOR posts, so a few lucky posts can't take over.

Shares are recomputed whenever the view model retrains (hourly) and saved to SHARES_FILE, which is
also readable as a record of what the tests currently favour. A clip's version still comes from a
hash of its ID, so a render retried within the hour gets the same version. Views decide only how
often each version is used; nothing here touches approvals, posting limits or which clips post.
"""

from hashlib import sha256
import json
import math
from pathlib import Path
import time

import numpy as np

MIN_POSTS = 20
EXPLORE = 0.2
PRIOR = 10
TEMPERATURE = 0.5
SHARES_FILE = "adaptive-shares.json"


def shares(results: dict[str, list[float]], arms: list[str]) -> dict[str, float]:
    """Share of new clips for each arm, from each arm's log(1 + views) values; sums to 1."""
    arms = list(dict.fromkeys(arms))
    if not arms:
        return {}
    count = len(arms)
    trial = [arm for arm in arms if len(results.get(arm, [])) < MIN_POSTS]
    mature = [arm for arm in arms if arm not in trial]
    found = {arm: 1 / count for arm in trial}
    if not mature:
        return found
    rest = 1 - len(trial) / count
    floor = min(EXPLORE / count, rest / len(mature))
    pool = rest - floor * len(mature)
    every = [value for arm in mature for value in results[arm]]
    overall = float(np.mean(every))
    scores = {arm: (sum(results[arm]) + PRIOR * overall) / (len(results[arm]) + PRIOR) for arm in mature}
    best = max(scores.values())
    weights = {arm: math.exp((score - best) / TEMPERATURE) for arm, score in scores.items()}
    total = sum(weights.values())
    for arm in mature:
        found[arm] = floor + pool * weights[arm] / total
    return found


def pick(arms_and_shares: dict[str, float], key: str) -> str:
    """The arm for ``key``: a stable point in [0, 1) from its hash, placed on the cumulative shares."""
    point = int.from_bytes(sha256(f"adaptive/{key}".encode()).digest()[:8], "big") / 2 ** 64
    running = 0.0
    arms = list(arms_and_shares.items())
    for arm, share in arms:
        running += share
        if point < running:
            return arm
    return arms[-1][0]


def _log_views(db) -> dict[str, list[float]]:
    """log(1 + views at 24 h) per clip, one value per YouTube post of it."""
    from .view_model import targets  # Imported here: view_model imports this module.
    views, clips, _ = targets(db)
    found: dict[str, list[float]] = {}
    for key, value in views.items():
        found.setdefault(clips[key], []).append(math.log1p(value))
    return found


def _results(by_clip: dict[str, list[float]], labels: dict[str, str]) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for clip, label in labels.items():
        if label is not None and clip in by_clip:
            grouped.setdefault(label, []).extend(by_clip[clip])
    return grouped


def _stayed(db) -> dict[str, list[float]]:
    """Stayed-to-watch % per clip from Studio Analytics readings (youtube_analytics.py), if any."""
    found: dict[str, list[float]] = {}
    try:
        rows = db.execute("""SELECT p.clip_id, a.stayed_percent FROM post_analytics a
                             JOIN posts p ON p.platform = a.platform AND p.video_id = a.video_id
                             WHERE a.stayed_percent IS NOT NULL AND p.clip_id IS NOT NULL""").fetchall()
    except Exception:  # No readings saved yet.
        return found
    for clip, stayed in rows:
        found.setdefault(clip, []).append(float(stayed))
    return found


def cut_label(before: int, after: int) -> str:
    return f"{before}+{after}"


def compute(db, data_dir: Path) -> dict:
    """Current shares for every adaptive test, with the posts behind each arm."""
    from . import cuts, filler
    from .context_text import TEST_STYLES
    by_clip = _log_views(db)
    stayed_by_clip = _stayed(db)
    labelled = {
        "hook": ({row[0]: row[1] for row in db.execute(
            "SELECT id, hook_style FROM clips WHERE hook_style IS NOT NULL")}, list(TEST_STYLES)),
        "trim": ({row[0]: row[1] for row in db.execute(
            "SELECT id, trim FROM clips WHERE trim IS NOT NULL")}, ["trim", "none"]),
        "filler": ({row[0]: row[1] for row in db.execute(
            "SELECT id, filler FROM clips WHERE filler IS NOT NULL")}, filler.kinds(data_dir) + [filler.NONE]),
        "cut": ({row[0]: cut_label(row[1], row[2]) for row in db.execute(
            """SELECT c.id, c.cut_before, c.cut_after FROM clips c JOIN live_bursts b ON b.clip_id = c.id
               WHERE b.trigger_kind = 'burst' AND c.cut_before IS NOT NULL AND c.cut_after IS NOT NULL""")},
                [cut_label(*cuts.STANDARD)] + [cut_label(b, a) for b in cuts.BEFORE for a in cuts.AFTER]),
    }
    report = {}
    for name, (labels, arms) in labelled.items():
        results = _results(by_clip, labels)
        stayed = _results(stayed_by_clip, labels)
        found = shares(results, arms)
        # For people reading the file: "views" is the typical 24 h count (geometric mean) and
        # "stayed" the mean stayed-to-watch % over posts with an Analytics reading. Only views
        # set the shares.
        report[name] = {arm: {"share": round(share, 3), "posts": len(results.get(arm, [])),
                              **({"views": round(math.expm1(float(np.mean(results[arm]))))} if results.get(arm) else {}),
                              **({"stayed": round(float(np.mean(stayed[arm])), 1), "stayed_posts": len(stayed[arm])}
                                 if stayed.get(arm) else {})}
                        for arm, share in found.items()}
    return report


def save(db, data_dir: Path) -> dict:
    report = compute(db, data_dir)
    (data_dir / SHARES_FILE).write_text(json.dumps({"updated": time.time(), "tests": report}, indent=2),
                                        encoding="utf-8")
    return report


_cache: dict[Path, tuple[float, dict]] = {}


def current(data_dir: Path, test: str, arms: list[str]) -> dict[str, float]:
    """Saved shares for ``test`` limited to ``arms`` (renormalized); equal shares if none are saved."""
    path = Path(data_dir) / SHARES_FILE
    saved: dict = {}
    try:
        stamp = path.stat().st_mtime
        if path not in _cache or _cache[path][0] != stamp:
            _cache[path] = (stamp, json.loads(path.read_text(encoding="utf-8")))
        saved = _cache[path][1].get("tests", {}).get(test, {})
    except (OSError, ValueError):
        pass
    # An arm the saved file doesn't know yet (just added) gets an equal trial share; the known
    # arms keep their proportions in what is left.
    new = [arm for arm in arms if arm not in saved]
    known = {arm: max(float(saved[arm].get("share", 0)), 0.0) for arm in arms if arm in saved}
    total = sum(known.values())
    if total <= 0:
        return {arm: 1 / len(arms) for arm in arms}
    left = 1 - len(new) / len(arms)
    found = {arm: 1 / len(arms) for arm in new}
    found.update({arm: left * share / total for arm, share in known.items()})
    return found


def choose(data_dir: Path, test: str, arms: list[str], key: str) -> str:
    return pick(current(data_dir, test, arms), key)
