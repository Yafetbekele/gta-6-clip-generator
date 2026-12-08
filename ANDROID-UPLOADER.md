# Android Instagram and TikTok posting

This uploader uses the official native apps on your real USB-connected Android
phone. The Windows PC picks clips and schedules work; `uiautomator2` reads native
accessibility controls and operates the phone. No AI calls or platform API keys
are required. YouTube continues using its existing Chrome uploader.

## Current validation

2026-12-07: both apps calibrated on the Samsung SM-A426U (Android 13) and one
real test post published per app through the full native flow:

- Instagram 457.0.0.55.73, gta6clipsdaily5hq: https://www.instagram.com/reel/DgrGM3XOxoy/
- TikTok 46.8.3, gta_clips2qw: https://www.tiktok.com/@gta_clips2qw/video/7716780490333621527/

Both needed a one-time step mid-run (Instagram's "About Reels" Share sheet;
TikTok's after-post contacts prompt). The uploader handles both now, but the
two tests were reconciled from their verified links rather than recorded
automatically. Selectors changed during calibration, so those two still need
one more test under the final settings before `enable`.

2026-12-08: automatic tests passed and posting was switched ON for:

- Instagram gta6-6 (gta6clipsdaily6hq): https://www.instagram.com/reel/DgrIgClR9sr/
- TikTok gta6-4 (gta_clips_45): https://www.tiktok.com/@gta_clips_45/video/7716785588841532685/

TikTok held that video for review for about an hour; it has no share link
until it is public. The scheduler now rechecks held submissions every 30
minutes for 48 hours (`recheck` runs it on demand) and records them once the
exact-caption post is public. It never re-uploads. 27 regression tests pass.

TikTok's account switcher can show an internal placeholder ("user123...")
instead of the handle. `accounts.SET.tiktok.switcher_label` maps it; the
profile handle is still checked exactly after switching.

2026-12-08: TikTok auto-updated to 48.0.4, which renamed every obfuscated
control ID and stopped all TikTok posting at the version check. `verify` now
opens an updated app so it can record the new version (it used to be blocked by
the same check). Recalibrated and re-tested; gta6-4 and jynxzi passed. The draft
banner now has a "Save draft" button, which simply closes it. Turn off Play
Store auto-update for TikTok and Instagram to avoid surprise recalibrations.

Things learned on this phone:

- TikTok needs Android's "Photos and videos" permission (`READ_MEDIA_VIDEO`);
  without it TikTok silently closes the share. The uploader now checks first.
- "Stay awake while charging" is on (`svc power stayon usb`) so the screen does
  not lock mid-run. A locked phone gives a clear "unlock it yourself" stop.
- Killing a TikTok composer leaves a private draft and a "Continue editing this
  post?" banner; `resume_draft` clears the banner. Drafts can be deleted in TikTok.
- TikTok rotates between two profile layouts; selectors cover both.

Native app selectors must be calibrated and one actual post verified on each
app before enabling its destinations. The default controls are starting points,
not a claim of live compatibility with every version. No accounts are enabled
by installation or initialization. App updates require renewed calibration.

## Setup

1. Run `setup-android.ps1` from this project. It downloads Google's Platform Tools
   and installs the project's `[android]` Python extra.
2. On the phone, install the official TikTok and Instagram apps and sign in
   yourself. Do not put passwords, two-factor codes or login cookies in settings.
3. Samsung: Settings > About phone > Software information > tap Build number
   seven times. Return to Settings > Developer options > USB debugging. Connect
   a USB **data** cable and approve the phone's debugging prompt for this PC.
4. Run `Android Uploader.cmd` > Connection / phone check. Save the exact USB
   serial with `device SERIAL` if the settings do not already contain it.
5. Keep the phone connected, charged and unlocked during posting. These are
   foreground phone interactions; don't use the phone while an upload runs.
   The software never enters a device PIN or bypasses a locked screen.

The first UI connection may initialize `uiautomator2`'s Android test helper and
its text-input support. If the phone asks for permissions or login/verification,
finish that step yourself. The uploader stops at such screens.

The optional `inspect-composer SET PLATFORM` command transfers one exact ready
clip and opens its composer without typing metadata or tapping Post. It saves
`composer-inspection.json` for setup/reconciliation. Caption selectors default to
empty; a generic text box must never be assumed to be the caption editor.

Where an app offers multiple share targets, `apps.PLATFORM.share_component` can
bind the exact exported component observed during setup. For the installed
Instagram version, the verified Reels target is
`com.instagram.android/com.instagram.share.handleractivity.ReelShareHandlerActivity`.
Before each share the uploader checks that this exact component is still
advertised by Android for video sharing. It never substitutes Messages or Stories.
This does not grant camera/media permissions or change Android's default app.

## Account setup and first test

`android-upload.json` is created from the existing `browser-upload.json` account
sets. It imports handles but leaves **every native destination OFF**. Imported
names are a starting point: confirm the exact current handles in the launcher.
Only accounts you signed in to on the phone can be switched to automatically.
If the app doesn't expose an account-switch control, select the account manually
for setup; configure its switch control before unattended use with many accounts.

Use the launcher to select an account set, choose Instagram or TikTok, and:

1. Set the account handle if it changed.
2. Verify signed-in account. The uploader opens your own profile, checks its
   exact handle, and records the installed app version.
3. Calibrate the app controls from a local capture (below).
4. Preview the next clip. This transfers the video, opens the composer, fills the
   caption and verifies Everyone/Public; it does **not** tap Post. Review it on
   the phone, then discard that preview in the app before running a fresh test.
5. Publish one test clip. Type `POST` when asked.
6. Once the exact new post link has been verified, enable automatic posting for
   that destination. Other accounts remain independently disabled or paused.
7. Select Start scheduled posting and keep the scheduler running, or install
   the silent Windows task with `install-android-posting.ps1`.

There is no global one-per-account test mode to strand regular posting. Each
destination earns its own successful-test record; Start/Stop is a separate switch.

## Calibration

The app's native control names/IDs vary by release and language. Start with
English app UI. `capture SET PLATFORM` saves a local accessibility XML file in
`data/android-upload/captures/`. Open the relevant app screen on the phone first.
It does not take a screenshot, and password-marked text is redacted. Capture only
the posting/profile screens relevant to this tool.

`android-upload.json` > `apps` > platform > `selectors` contains alternative exact
selectors. Supported keys are `text`, `description`, `resource_id`, `class`,
`package`, `text_pattern` / `description_pattern` (full regex), and an optional zero-based `index` for
known ordered collections such as a profile's post grid. Without `index`, two
matches are an error; the uploader never chooses a guessed publishing button.

Example CLI for a control observed in a capture:

```powershell
.venv\Scripts\python.exe -m gta_clips.android_upload selector tiktok copy_link '[{"text":"Copy link"}]'
```

Calibrate `profile_tab`, `own_profile`, `identity` (actual handle, not display
name), `switch_account`, `empty_profile`, `first_post`, `post_caption`,
`share_post`, `copy_link`, `caption`, `reels_choice` (Instagram), `next`,
`audience`, `everyone_option`, `audience_done`, `public_selected`, `publish`,
and `submission_complete`. Optional helpers: `dismiss` (one-time notices over
the composer), `publish_confirm` (a follow-up Share sheet, tapped at most once
as part of the same submission), `resume_draft` and `caption_more` (expands a
truncated caption before it is matched). The initial `first_post`, `post_caption` and
`share_post` controls intentionally have no guessed obfuscated IDs. On a new
profile the empty-state marker must be positively detected.

If the composer exposes an account label, bind `composer_identity` as well.
Otherwise identity is checked on the authenticated own-profile screen immediately
before the share intent. Only the configured app package is operated throughout
the composer flow. A person must not switch accounts mid-run.

Every selector/configuration change invalidates that destination's previous
test signature for scheduling. Verify and test again after calibration or an
app-version update. A version mismatch stops before posting.

## Schedule, history and failures

- At most **3 attempts per destination per rolling 24 hours**, spaced at least
  8 hours apart plus a stable random delay of up to 30 minutes. This is a maximum,
  not a promise of exactly three every calendar day. Restarts never redraw it.
- One native upload at a time per phone. A project-wide device lock prevents
  the menu and scheduled task from controlling the same phone together.
- A check runs every five minutes with the Windows task; the posting interval
  still applies. The task uses `pythonw.exe` so no terminal window flashes.
- Each set uses its own ready-folder clips, newest day first, filename order
  within that day. It will not reuse a clip tracked for another account set.
- Metadata comes from the existing sidecar `.txt`, including streamer credit.
- Preflight failures do not consume posting quota: they wait 15 minutes before
  another attempt. Account/permission/calibration issues can require review.
- Immediately before the single Post tap, the shared SQLite ledger records a
  held submission. A disconnect afterward stays uncertain: **never retry Post
  blindly**. It counts toward the limit until reconciled.
- Success requires a completion signal and a new full public post URL from the
  latest own-profile post with the matching caption. Its link must differ from
  the previous top post. A toast by itself is insufficient. TikTok short links
  are resolved only through public HTTPS TikTok redirects.
- A durable local receipt is replayed after a database failure. Rejected or
  corrupt receipts are logged individually and cannot block unrelated accounts.
- The public URL is stored in `data/browser-upload/posts.sqlite3`, shared with
  the existing uploader. Native history/status are also exported to
  `data/android-upload/posting-history.json` and `status.json`. Errors go to
  `data/android-upload/android.log`; malformed clip sidecars have their own table.
- On confirmed success, remove only this uploader's exact generated phone copy.
  Existing project cleanup deletes PC ready/original clips only after all their
  configured destinations have submitted them; failed/uncertain clips remain.

To record a manually verified existing post (no re-upload):

```powershell
.venv\Scripts\python.exe -m gta_clips.android_upload reconcile SET PLATFORM ATTEMPT_ID 'https://www.instagram.com/reel/POST_ID/'
```

Use `resume SET PLATFORM` only for a preflight pause. An uncertain submission must
be reconciled first. This prevents a failed confirmation from creating duplicates.

## View tracking

Instagram and TikTok have no API access here, so their views are read from the
phone itself (`src/gta_clips/android_views.py`). This is read-only: nothing is
posted, liked or edited.

- After each scheduled check's posting, one due account is read. Each account
  signed in on the phone (listed in `data/android-upload/phone-accounts.json`)
  is read every 6 hours, or 12 hours after a failed read. `"read_views": false`
  in `android-upload.json` turns this off. **Stop** (posting OFF) also stops it.
- For each account the reader opens the own profile (Instagram: the Reels tab).
  It reads the play count shown on each of the newest 9 tiles, opens each tile
  for its like count and copies its link through Share > Copy link, so every
  count is tied to an exact post.
- Snapshots go to `post_stats` in `data/state.sqlite3`, next to the YouTube
  numbers. Posts the uploader made keep their clip; other posts on the profile are
  added as "Clip not matched". The view tracking page shows Instagram and TikTok
  again, and each account's last read is in its Collector status.
- Abbreviated counts (`12.3K`) are stored expanded (12300); the apps show nothing
  more exact. A profile whose grid can't be found is reported as a failure, never
  stored as zero.
- The screens it reads live under a separate `views` key (defaults in the code),
  not under `apps`. Changing them does not invalidate the posting tests.

```powershell
.venv\Scripts\python.exe -m gta_clips.android_upload views
.venv\Scripts\python.exe -m gta_clips.android_upload views gta6-6 instagram
```

## Commands

```powershell
.venv\Scripts\python.exe -m gta_clips.android_upload doctor
.venv\Scripts\python.exe -m gta_clips.android_upload status
.venv\Scripts\python.exe -m gta_clips.android_upload verify gta6-1 tiktok
.venv\Scripts\python.exe -m gta_clips.android_upload preview gta6-1 tiktok
.venv\Scripts\python.exe -m gta_clips.android_upload publish gta6-1 tiktok --confirm-post
.venv\Scripts\python.exe -m gta_clips.android_upload enable gta6-1 tiktok
.venv\Scripts\python.exe -m gta_clips.android_upload start
.venv\Scripts\python.exe -m gta_clips.android_upload watch
.venv\Scripts\python.exe -m gta_clips.android_upload stop
```

`install-android-posting.ps1 -Remove` removes only the Android scheduled task.
The existing YouTube tasks and Chrome extension are not changed.

References: [Google USB device setup](https://developer.android.com/studio/run/device.html),
[Platform Tools](https://developer.android.com/tools/releases/platform-tools),
[Android media sharing](https://developer.android.com/training/data-storage/shared/media),
[uiautomator2](https://github.com/openatx/uiautomator2).

The shell media-scan broadcast is deprecated on newer Android versions; this
implementation verifies the exact MediaStore row instead of assuming the scan
worked. If a phone refuses it, stop and implement its MediaStore/file-provider
integration before posting; do not substitute an unverified gallery thumbnail.
