"""Predict a clip's views from its recorded stats, using only posts that already have views.

A ridge regression is fitted from each post's clip stats (chat, stream, audio, video), its
platform, its account and when it went up to the log of its views 24 hours after posting, read from the stats
snapshots. Comparing every post at the same age keeps older posts from winning just for being
older. Each post is one row, so a clip posted twice counts twice. Only YouTube posts are used;
rows kept from retired platforms are ignored. A platform whose posts all show zero views tells
nothing about clips and is left out. Until MIN_POSTS posts
qualify there is no model and callers should pick clips at random, so early posts give a fair
sample. Ratings and hand-picked weights play no part.

Each clip's prediction is stored when it is offered, so `check` can later compare it with the
views the clip really got.
"""

from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import time

import numpy as np

from . import adaptive
from .config import Config
from .db import connect

MIN_POSTS = 30
# Every post is compared by its views at this age.
TARGET_AGE = 24 * 3600
# If no snapshot was taken before TARGET_AGE, one taken up to this age stands in for it.
LATEST_STAND_IN = 36 * 3600
PLATFORMS = ("youtube",)
PLATFORM = "platform="
# Posting-time features. A clip not yet posted has no time, so it gets the average, like platform.
TIME = "time:"
RIDGE = 10.0
MIN_CATEGORY_POSTS = 3
SUMMARY = "view-model.json"

FEATURE_SQL = """
SELECT c.id, c.duration, c.cut_before, c.cut_after, c.hook_style, c.filler, c.trim, c.caption_style, COALESCE(c.account, '') AS account, COALESCE(b.trigger_kind, 'vod') AS kind, COALESCE(b.game_name, '') AS game,
       b.messages, f.baseline_per_10s, f.unique_chatters, f.peak_messages, f.peak_unique_chatters,
       f.peak_offset_s, f.viewer_count, f.viewer_rank, f.stream_age_s, f.is_mature,
       cf.speech_seconds, cf.word_count, cf.language_probability, cf.first_word_s, cf.last_word_s,
       s.loudness_lufs, s.loudness_range_lu, s.true_peak_dbfs, s.max_momentary_lufs, s.loudest_at_s,
       s.first_sound_s, s.silence_fraction, s.scene_changes, s.chat_messages, s.chat_before, s.chat_after,
       s.chat_peak_second, s.chat_peak_at_s, s.chat_emotes, s.chat_cheers, s.chat_bits,
       s.broadcaster_type, s.broadcaster_age_days
FROM clips c
LEFT JOIN live_bursts b ON b.clip_id = c.id
LEFT JOIN burst_features f ON f.stream_id = b.stream_id AND f.anchor = b.anchor
LEFT JOIN clip_features cf ON cf.clip_id = c.id
LEFT JOIN clip_stats s ON s.clip_id = c.id
"""

NUMERIC = ("messages", "baseline_per_10s", "unique_chatters", "peak_messages", "peak_unique_chatters",
           "peak_offset_s", "viewer_rank", "is_mature", "speech_seconds", "word_count",
           "language_probability", "first_word_s", "last_word_s", "loudness_lufs", "loudness_range_lu",
           "true_peak_dbfs", "max_momentary_lufs", "loudest_at_s", "first_sound_s", "silence_fraction",
           "scene_changes", "chat_messages", "chat_before", "chat_after", "chat_peak_second",
           "chat_peak_at_s", "chat_emotes", "chat_cheers", "chat_bits", "broadcaster_age_days")


def features(row) -> dict[str, float | None]:
    """Numbers describing one clip; None where it was not recorded."""
    values = {name: row[name] for name in NUMERIC}
    messages, baseline = row["messages"], row["baseline_per_10s"]
    values["spike"] = messages / max(baseline or 0, 1) if messages is not None else None
    values["log_viewers"] = math.log1p(row["viewer_count"]) if row["viewer_count"] is not None else None
    values["stream_age_hours"] = row["stream_age_s"] / 3600 if row["stream_age_s"] is not None else None
    values["words_per_second"] = (row["word_count"] / row["duration"]
                                  if row["word_count"] is not None and row["duration"] else None)
    # Clip length and where the burst falls in it, part of the cut test (see cuts.py).
    values["clip_seconds"] = row["duration"]
    values["cut_before"], values["cut_after"] = row["cut_before"], row["cut_after"]
    values["partner"] = (1.0 if row["broadcaster_type"] == "partner" else 0.0) \
        if row["broadcaster_type"] is not None else None
    values[f"kind={row['kind']}"] = 1.0
    # The hook style the hook test gave the clip (see hook_styles.py); none when the test was off.
    if row["hook_style"]:
        values[f"hook={row['hook_style']}"] = 1.0
    # The background gameplay the filler test gave the clip (see filler.py), including "none".
    if row["filler"]:
        values[f"filler={row['filler']}"] = 1.0
    # Whether the dead-time test trimmed the clip (see trim.py).
    if row["trim"]:
        values[f"trim={row['trim']}"] = 1.0
    # The caption style the caption test gave the clip (see caption_styles.py).
    if row["caption_style"]:
        values[f"captions={row['caption_style']}"] = 1.0
    if row["game"]:
        values[f"category={row['game']}"] = 1.0
    # Some accounts reach far more people than others; this keeps that from counting as clip quality.
    if row["account"]:
        values[f"account={row['account']}"] = 1.0
    return values


@dataclass
class Model:
    names: list[str]
    medians: np.ndarray
    means: np.ndarray
    scales: np.ndarray
    weights: np.ndarray
    bias: float
    posts: int
    fit_r2: float
    trained: float = field(default_factory=time.time)

    def _matrix(self, rows: list[dict]) -> np.ndarray:
        data = np.array([[row.get(name, _default(name)) for name in self.names] for row in rows], dtype=float)
        # A clip not yet posted has no platform or time: it is scored as the average of the posts.
        fill = np.array([self.means[i] if name.startswith((PLATFORM, TIME)) else self.medians[i]
                         for i, name in enumerate(self.names)])
        missing = np.isnan(data)
        data[missing] = np.take(fill, np.nonzero(missing)[1])
        return (data - self.means) / self.scales

    def predict(self, rows: list[dict]) -> np.ndarray:
        """Predicted log(1 + views 24 hours after posting)."""
        return self._matrix(rows) @ self.weights + self.bias if rows else np.array([])

    def summary(self) -> dict:
        order = np.argsort(-np.abs(self.weights))
        return {
            "trained": self.trained, "posts": self.posts, "target": "log(1 + views 24 hours after posting)",
            "fit_r2": round(self.fit_r2, 3),
            "note": "Measured on the same posts it was fitted to, so it overstates how well it predicts.",
            "strongest": [{"stat": self.names[i], "weight": round(float(self.weights[i]), 3)} for i in order[:15]],
        }


def _default(name: str):
    if name.startswith((PLATFORM, TIME)):
        return None
    return 0.0 if "=" in name else None


def time_features(published: float) -> dict[str, float]:
    """When a post went up, in local time: hour of day as a circle, and weekend or not."""
    moment = datetime.fromtimestamp(published)
    angle = 2 * math.pi * (moment.hour + moment.minute / 60) / 24
    return {f"{TIME}hour_sin": math.sin(angle), f"{TIME}hour_cos": math.cos(angle),
            f"{TIME}weekend": 1.0 if moment.weekday() >= 5 else 0.0}


def views_at(snapshots: list[tuple[float, int]], age: float = TARGET_AGE) -> float | None:
    """Views at ``age`` seconds after posting, from (age, views) snapshots; None if not known yet."""
    before = max((item for item in snapshots if item[0] <= age), default=None)
    after = min((item for item in snapshots if item[0] >= age), default=None)
    if after is None:
        return None
    if before is None or after[0] == before[0]:
        return float(after[1]) if after[0] <= LATEST_STAND_IN else None
    share = (age - before[0]) / (after[0] - before[0])
    return before[1] + share * (after[1] - before[1])


def targets(db) -> tuple[dict, dict, dict]:
    """Views at TARGET_AGE per post, with each post's clip and publish time; silent platforms left out."""
    snapshots: dict[tuple[str, str], list[tuple[float, int]]] = {}
    clips: dict[tuple[str, str], str] = {}
    published: dict[tuple[str, str], float] = {}
    marks = ",".join("?" * len(PLATFORMS))
    for row in db.execute(
            f"""SELECT p.platform, p.video_id, p.clip_id, s.fetched - s.published AS age, s.views, s.published
                FROM posts p JOIN post_stats s USING (platform, video_id)
                WHERE p.platform IN ({marks}) AND p.clip_id IS NOT NULL AND s.views IS NOT NULL
                  AND s.published IS NOT NULL""", PLATFORMS):
        key = (row["platform"], row["video_id"])
        snapshots.setdefault(key, []).append((row["age"], row["views"]))
        clips[key] = row["clip_id"]
        published[key] = min(published.get(key, row["published"]), row["published"])
    found = {key: value for key, items in snapshots.items() if (value := views_at(items)) is not None}
    # A platform where every post has zero views says nothing about which clips are better.
    silent = {platform for platform in PLATFORMS
              if not any(value > 0 for (name, _), value in found.items() if name == platform)}
    return {key: value for key, value in found.items() if key[0] not in silent}, clips, published


def training_rows(db, now: float | None = None) -> tuple[list[dict], list[float]]:
    """One row per post: its clip's features, platform, posting time and log views at TARGET_AGE."""
    views, clips, published = targets(db)
    if not views:
        return [], []
    found = clip_features(db, sorted({clips[key] for key in views}))
    rows, values = [], []
    for key, value in sorted(views.items()):
        if clips[key] in found:
            rows.append({**found[clips[key]], f"{PLATFORM}{key[0]}": 1.0, **time_features(published[key])})
            values.append(math.log1p(value))
    return rows, values


def _ranks(values: list[float]) -> np.ndarray:
    """Rank of each value, ties sharing their average rank."""
    ordered = sorted(range(len(values)), key=lambda i: values[i])
    ranks = np.empty(len(values))
    start = 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and values[ordered[end + 1]] == values[ordered[start]]:
            end += 1
        for i in ordered[start:end + 1]:
            ranks[i] = (start + end) / 2
        start = end + 1
    return ranks


def check(db) -> dict:
    """How well the guesses made when clips were offered match the views they really got.

    Only posts whose clip had a stored guess count. A rank correlation near 0 means the order
    was no better than random; near 1 means the clips predicted best really did best.
    """
    views, clips, _ = targets(db)
    guesses = {row[0]: row[1] for row in db.execute(
        "SELECT clip_id, predicted FROM ready_exports WHERE predicted IS NOT NULL")}
    pairs = [(guesses[clips[key]], math.log1p(value)) for key, value in views.items() if clips[key] in guesses]
    result: dict = {"posts": len(pairs)}
    if len(pairs) >= 10:
        guessed, actual = [pair[0] for pair in pairs], [pair[1] for pair in pairs]
        if len(set(guessed)) > 1 and len(set(actual)) > 1:
            result["rank_correlation"] = round(float(np.corrcoef(_ranks(guessed), _ranks(actual))[0, 1]), 3)
        miss = float(np.median(np.abs(np.array(guessed) - np.array(actual))))
        result["typical_miss"] = f"off by about x{math.exp(miss):.1f} in views"
    return result


def fit(rows: list[dict], targets: list[float]) -> Model:
    counts: dict[str, int] = {}
    for row in rows:
        for name in row:
            counts[name] = counts.get(name, 0) + 1
    # Categories need a few posts before their own weight means anything.
    names = sorted(name for name, count in counts.items()
                   if "=" not in name or count >= MIN_CATEGORY_POSTS)
    data = np.array([[row.get(name, 0.0 if "=" in name else None) for name in names] for row in rows],
                    dtype=float)
    medians = np.array([np.nanmedian(column) if not np.all(np.isnan(column)) else 0.0 for column in data.T])
    missing = np.isnan(data)
    data[missing] = np.take(medians, np.nonzero(missing)[1])
    means, scales = data.mean(axis=0), data.std(axis=0)
    scales[scales == 0] = 1.0
    x = (data - means) / scales
    y = np.array(targets)
    bias = float(y.mean())
    weights = np.linalg.solve(x.T @ x + RIDGE * np.eye(len(names)), x.T @ (y - bias))
    residual = y - (x @ weights + bias)
    total = float(((y - bias) ** 2).sum())
    r2 = 1 - float((residual ** 2).sum()) / total if total else 0.0
    return Model(names, medians, means, scales, weights, bias, len(rows), r2)


def cut_results(db) -> dict:
    """Median views at TARGET_AGE and % watched per platform for each whole cut (lead-in + follow-through).

    Each post counts once, under its own cut. Only burst clips made since the cut test began count:
    before it every live clip was 30 s + 30 s, so those would swamp the 30 s + 30 s group with
    clips that were never part of the random draw. Each cut is chosen at random (see cuts.py), so
    differences here are not explained by which clips got which cut. A shorter cut raises % watched
    on its own, so compare views too. With fewer than about 30 posts in a group, it is mostly luck.
    """
    began = db.execute("SELECT MIN(created) FROM clips WHERE cut_before IS NOT NULL AND cut_after IS NOT NULL "
                       "AND NOT (cut_before = 30 AND cut_after = 30)").fetchone()[0]
    if began is None:
        return {}
    cuts = {row[0]: f"{row[1]}s before + {row[2]}s after" for row in db.execute(
        """SELECT c.id, c.cut_before, c.cut_after FROM clips c JOIN live_bursts b ON b.clip_id = c.id
           WHERE b.trigger_kind = 'burst' AND c.cut_before IS NOT NULL AND c.cut_after IS NOT NULL
             AND c.created >= ?""", (began,))}
    return _grouped(db, lambda clip: [cuts[clip]] if clip in cuts else [])


def _watched(db) -> dict[tuple[str, str], float]:
    """Latest average % of the video watched per post, where the platform reports it (YouTube)."""
    return {(row[0], row[1]): row[2] for row in db.execute(
        """SELECT s.platform, s.video_id, s.avg_view_percent FROM post_stats s
           WHERE s.avg_view_percent IS NOT NULL
             AND s.fetched = (SELECT MAX(fetched) FROM post_stats l WHERE l.platform = s.platform
                              AND l.video_id = s.video_id AND l.avg_view_percent IS NOT NULL)""")}


def _grouped(db, labels_of) -> dict:
    """Median views at TARGET_AGE and average % watched per platform and label.

    ``labels_of(clip_id)`` gives the groups a posted clip belongs to (none to leave it out).
    "posts" counts posts with views at TARGET_AGE; % watched comes from YouTube Analytics, which
    lags 2-3 days and leaves out loops, so it covers a different (older) set of posts.
    """
    views, _, _ = targets(db)
    watched = _watched(db)
    groups: dict[str, dict[str, dict[str, list[float]]]] = {}
    for platform, video, clip in db.execute(
            "SELECT platform, video_id, clip_id FROM posts WHERE clip_id IS NOT NULL"):
        key = (platform, video)
        if key not in views and key not in watched:
            continue
        for label in labels_of(clip):
            group = groups.setdefault(platform, {}).setdefault(label, {"views": [], "watched": []})
            if key in views:
                group["views"].append(views[key])
            if key in watched:
                group["watched"].append(watched[key])
    return {platform: {label: _summary(found) for label, found in sorted(labels.items())}
            for platform, labels in sorted(groups.items())}


def _summary(found: dict) -> dict:
    summary = {"posts": len(found["views"]),
               "median_views": round(float(np.median(found["views"]))) if found["views"] else None}
    if found["watched"]:
        summary.update(posts_with_watched=len(found["watched"]),
                       avg_percent_watched=round(float(np.mean(found["watched"])), 1))
    return summary


def retention_results(db) -> dict:
    """Average % watched and seconds watched per platform, and for posts above and below 1,000 views.

    Descriptive only: it shows how retention differs between Shorts that got past YouTube's first
    test audience and those that didn't, not that retention caused it.
    """
    latest_views = {(row[0], row[1]): row[2] for row in db.execute(
        """SELECT s.platform, s.video_id, s.views FROM post_stats s WHERE s.views IS NOT NULL
             AND s.fetched = (SELECT MAX(fetched) FROM post_stats l WHERE l.platform = s.platform
                              AND l.video_id = s.video_id AND l.views IS NOT NULL)""")}
    rows = db.execute(
        """SELECT s.platform, s.video_id, s.avg_view_percent, s.avg_view_seconds FROM post_stats s
           WHERE s.avg_view_percent IS NOT NULL
             AND s.fetched = (SELECT MAX(fetched) FROM post_stats l WHERE l.platform = s.platform
                              AND l.video_id = s.video_id AND l.avg_view_percent IS NOT NULL)""").fetchall()
    groups: dict[str, dict[str, dict[str, list[float]]]] = {}
    for platform, video, percent, seconds in rows:
        reach = "1,000+ views" if (latest_views.get((platform, video)) or 0) >= 1000 else "under 1,000 views"
        for label in ("all", reach):
            group = groups.setdefault(platform, {}).setdefault(label, {"percent": [], "seconds": []})
            group["percent"].append(percent)
            if seconds is not None:
                group["seconds"].append(seconds)
    return {platform: {label: {"posts": len(found["percent"]),
                               "avg_percent_watched": round(float(np.mean(found["percent"])), 1),
                               "avg_seconds_watched": round(float(np.mean(found["seconds"])), 1)
                               if found["seconds"] else None}
                       for label, found in sorted(labels.items())}
            for platform, labels in sorted(groups.items())}


def trim_results(db) -> dict:
    """Trimmed against untrimmed clips in the dead-time test (see trim.py), per platform.

    Median views at TARGET_AGE, and the average % of the video watched where the platform reports
    it. % watched answers more directly whether tighter editing holds viewers, and needs fewer
    posts to show a difference. A trimmed clip is shorter, which on its own raises % watched, so
    compare views too. Clips are trimmed or not at random, so the groups differ only by the trim.
    """
    views, clips, _ = targets(db)
    watched = _watched(db)
    arms = {row[0]: (row[1], row[2] or 0.0) for row in db.execute(
        "SELECT id, trim, trimmed_s FROM clips WHERE trim IS NOT NULL AND trim <> ''")}
    posted: dict[tuple[str, str], str] = {(row[0], row[1]): row[2] for row in db.execute(
        "SELECT platform, video_id, clip_id FROM posts WHERE clip_id IS NOT NULL")}
    groups: dict[str, dict[str, dict[str, list[float]]]] = {}
    for key, clip in posted.items():
        if clip not in arms:
            continue
        arm, trimmed = arms[clip]
        group = groups.setdefault(key[0], {}).setdefault(arm, {"views": [], "watched": [], "trimmed": []})
        group["trimmed"].append(trimmed)
        if key in views:
            group["views"].append(views[key])
        if key in watched:
            group["watched"].append(watched[key])
    return {platform: {arm: {"posts": len(found["trimmed"]),
                             "posts_with_24h_views": len(found["views"]),
                             "median_views": round(float(np.median(found["views"]))) if found["views"] else None,
                             "avg_percent_watched": round(float(np.mean(found["watched"])), 1)
                             if found["watched"] else None,
                             "avg_seconds_cut": round(float(np.mean(found["trimmed"])), 1)}
                       for arm, found in sorted(arms_found.items())}
            for platform, arms_found in sorted(groups.items())}


def caption_results(db) -> dict:
    """Each caption style in the caption test (see caption_styles.py), per platform.

    Median views at TARGET_AGE and the average % watched where the platform reports it. Styles
    are given at random, independently of the dead-time test, so each style gets trimmed and
    untrimmed clips alike and the two tests don't mix up each other's results.
    """
    views, _, _ = targets(db)
    watched = _watched(db)
    styles = dict(db.execute("SELECT id, caption_style FROM clips WHERE caption_style IS NOT NULL "
                             "AND caption_style <> ''"))
    groups: dict[str, dict[str, dict[str, list]]] = {}
    for platform, video, clip in db.execute(
            "SELECT platform, video_id, clip_id FROM posts WHERE clip_id IS NOT NULL"):
        if clip not in styles:
            continue
        group = groups.setdefault(platform, {}).setdefault(styles[clip], {"posts": [], "views": [], "watched": []})
        group["posts"].append(video)
        if (platform, video) in views:
            group["views"].append(views[(platform, video)])
        if (platform, video) in watched:
            group["watched"].append(watched[(platform, video)])
    return {platform: {style: {"posts": len(found["posts"]),
                               "posts_with_24h_views": len(found["views"]),
                               "median_views": round(float(np.median(found["views"]))) if found["views"] else None,
                               "avg_percent_watched": round(float(np.mean(found["watched"])), 1)
                               if found["watched"] else None}
                       for style, found in sorted(found_styles.items())}
            for platform, found_styles in sorted(groups.items())}


def source_results(db) -> dict:
    """Median views at TARGET_AGE and % watched per platform for viewer-clip vs chat-burst clips.

    Not random like the editing tests: viewer clips are moments Twitch viewers already liked, so a
    difference says which source finds better moments, not which edit works better.
    """
    kinds = dict(db.execute("""SELECT c.id, b.trigger_kind FROM clips c JOIN live_bursts b
                               ON b.clip_id = c.id WHERE b.trigger_kind IN ('burst', 'viewer_clip')"""))
    return _grouped(db, lambda clip: [kinds[clip]] if clip in kinds else [])


def hook_results(db) -> dict:
    """Median views at TARGET_AGE and % watched per platform for each hook style tried, and what was shown.

    Each style is chosen at random (see hook_styles.py), so differences between styles are not
    explained by which clips got which style. "shown" groups are not random: a clip given "quote"
    shows a question when it has no usable quote. With fewer than about 30 posts in a group, the
    median is mostly luck.
    """
    styles = {row[0]: (row[1], row[2] or "unknown") for row in db.execute(
        "SELECT id, hook_style, hook_method FROM clips WHERE hook_style IS NOT NULL")}
    return _grouped(db, lambda clip: [styles[clip][0], f"{styles[clip][0]}, shown {styles[clip][1]}"]
                    if clip in styles else [])


def filler_results(db) -> dict:
    """Median views at TARGET_AGE and % watched per platform for each filler kind tried, including "none".

    Kinds are chosen at random (see filler.py); with fewer than about 30 posts a group is mostly luck.
    """
    kinds = dict(db.execute("SELECT id, filler FROM clips WHERE filler IS NOT NULL"))
    return _grouped(db, lambda clip: [kinds[clip]] if clip in kinds else [])


def restriction_results(db) -> dict:
    """YouTube posts per streamer, and how many YouTube last reported as age-restricted or region-blocked.

    Counts only, from the latest read of each post; nothing here decides which clips get made.
    """
    rows = db.execute("""SELECT COALESCE(c.streamer, '?') AS streamer, s.age_restricted, s.blocked_countries
                         FROM post_stats s JOIN posts p USING (platform, video_id)
                         LEFT JOIN clips c ON c.id = p.clip_id
                         WHERE s.platform = 'youtube' AND s.age_restricted IS NOT NULL
                           AND s.fetched = (SELECT MAX(fetched) FROM post_stats l WHERE l.platform = s.platform
                                            AND l.video_id = s.video_id AND l.age_restricted IS NOT NULL)""")
    found: dict[str, dict[str, int]] = {}
    for row in rows:
        entry = found.setdefault(row["streamer"], {"posts": 0, "age_restricted": 0, "region_blocked": 0})
        entry["posts"] += 1
        entry["age_restricted"] += bool(row["age_restricted"])
        entry["region_blocked"] += bool(row["blocked_countries"])
    return dict(sorted(found.items(), key=lambda item: (-item[1]["age_restricted"] - item[1]["region_blocked"],
                                                        item[0])))


def train(config: Config, now: float | None = None) -> Model | None:
    """Fit on every qualifying post, save a readable summary, or return None if there are too few."""
    now = time.time() if now is None else now
    with connect(config.paths.database) as db:
        rows, values = training_rows(db, now)
        checked = check(db)
        report = {"predictions_checked": checked, "cut_test": cut_results(db), "hook_test": hook_results(db),
                  "filler_test": filler_results(db), "trim_test": trim_results(db),
                  "caption_test": caption_results(db), "source_test": source_results(db),
                  "retention": retention_results(db),
                  "youtube_restrictions": restriction_results(db),
                  "adaptive_shares": adaptive.save(db, config.paths.data_dir),
                  "test_note": "Each group needs about 30 posts before its median means much."}
    path = config.paths.data_dir / SUMMARY
    if len(rows) < MIN_POSTS:
        path.write_text(json.dumps({"posts": len(rows), "needed": MIN_POSTS,
                                    "note": "Clips are picked at random until enough posts have views.",
                                    **report}, indent=2), encoding="utf-8")
        return None
    model = fit(rows, values)
    path.write_text(json.dumps({**model.summary(), **report}, indent=2), encoding="utf-8")
    return model


def clip_features(db, clip_ids: list[str]) -> dict[str, dict]:
    if not clip_ids:
        return {}
    marks = ",".join("?" * len(clip_ids))
    return {row["id"]: features(row) for row in db.execute(f"{FEATURE_SQL} WHERE c.id IN ({marks})", clip_ids)}
