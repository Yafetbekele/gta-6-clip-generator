# Normal Chrome YouTube uploader

This replacement runs in the Chrome profile where you install the extension.
It opens its own Studio tab, verifies the target channel ID, posts one clip and
closes only that tab after the attempt ends. Existing tabs remain untouched.
The computer must remain awake with Chrome running. There are no AI calls.

## Install and review

1. In the intended Chrome profile, open `chrome://extensions`.
2. Enable Developer mode, choose **Load unpacked**, and select
   `chrome-extension-uploader` inside this project.
3. Review Chrome's permissions. `debugger` lets the extension choose the local
   video file and keep its upload worker alive; `scripting` operates the Studio
   form; alarms check the queue; storage retains its pairing key. Website access
   is limited to YouTube/Studio and the local queue. Chrome may show a debugging banner.
   This uploader does not hide automation, read cookies, export sessions or
   disable Chrome's sandbox.
4. From this project, run:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-normal-chrome-uploader.ps1
   ```

   This starts a local queue without enabling posting or changing transports.
5. Open `data\browser-upload\chrome-bridge-token.txt`, copy the pairing key,
   and paste it into the extension popup. Do not post the key in chat or Git.
6. Click **Pair and check connection**. The popup must say Connected.
7. After reviewing the extension and confirming the intended Chrome profile,
   run the installer again with `-Activate`. Activation waits for the current
   scheduled upload batch to finish by refusing if it still owns its lock.
8. Click **Start automatic posting** in the extension popup. This is the action
   that allows public posting. Installing or pairing alone never posts.
   You can arm the extension before activation: it will wait without uploading
   until the local queue takes over from the old scheduler.

For an explicitly requested one-per-account test, prepare the queue with
`Queue(Path('browser-upload.json')).begin_test()` from `gta_clips.chrome_bridge`
before activation. Each configured account receives at most one test attempt.
Missing clips, quota limits and login problems are reported; they are not
bypassed. Once the batch ends, the queue stays in test mode and does not start
regular posting. Results appear in the popup and `chrome_test_accounts` in the
existing browser ledger.

## Background tabs

**Use an unfocused upload window** is enabled by default in version 0.1.13.
The uploader creates a normal window with `focused:false` and a selected tab.
Keep it unminimized behind your work windows. The no-file comparison reached
the upload dialog without taking focus on November 30, 2026; a full upload still
needs verification. Inactive tabs and minimized windows failed that comparison.
Chrome and the computer must remain running; this is not a browserless service.
Chrome's debugging banner remains visible. Turn the option off to use visible
tabs on a later attempt if needed. Changing it applies to the next upload.

The last 30 attempt results are kept locally before tab cleanup, including the
public confirmation status, queue receipt status, errors and available links.
Closing a failed tab never clears its held ledger record or retries the clip.
Results also record whether the unfocused upload window received focus during
the attempt, so a confirmed post alone is not treated as proof of quiet operation.

The unfocused-window live test published successfully without receiving focus
on November 30, 2026, and its owned tab closed. The old success-dialog reader
missed that publication. Version 0.1.15 adds a fallback that checks the exact
video ID, title, channel ID and explicit Public status in the owner's content
list. The fallback has code-level coverage and still needs a live run. It does
not press Publish again or accept private, unlisted or draft rows as success.

## Multiple accounts

### Quiet-window comparison

Version 0.1.10 adds **Test quiet windows (no upload)**. It pauses posting and
compares an inactive tab, a selected tab in an unfocused normal window, and a
minimized window. It checks the account menu, channel list and empty upload
dialog, records window focus changes, and closes its own test tabs. It never
reserves a queue job, chooses a video file or publishes. It leaves the current
channel selected and refuses to work in an active upload. Results persist in
the popup and local `windowProbeResults` storage. Posting stays off afterward.

A passing result only establishes menu/upload-screen readiness without a focus
change. A complete live upload still needs separate verification before using
that window mode for scheduled posting. Window creation uses Chrome's official
[windows API](https://developer.chrome.com/docs/extensions/reference/api/windows)
with `focused:false`; no security settings or browser warning flags are changed.

Only channels accessible from the signed-in Chrome profile can work. Accounts
that were signed into separate uploader profiles are not copied into this one.
Sign into the required accounts yourself, using Google's normal account flow.
In each channel's Studio tab, open the popup, enter the exact public @handle,
and click **Save handle for this Studio channel**. The popup reads Studio's
channel ID and binds that ID to the supplied handle. The uploader can then
select that exact handle in YouTube's ordinary channel picker. A mistaken handle
still cannot pass the subsequent channel ID check.
The extension opens the configured Studio channel URL and checks Studio's own
home link before sending a file and again before Publish. If Studio opens a
different channel or asks for login, that account pauses for manual attention.
It does not guess account names, enter credentials or publish to a substitute.
Inaccessible channels may require selecting the proper channel yourself and
then using the popup's account-specific Resume button.

## Limits, recovery and history

- Same ready folders, titles, captions, credits and duplicate ledger.
- Maximum three attempts per rolling 24 hours per account. Any stricter saved
  limit and the existing spacing/jitter still apply.
- One active upload across every extension instance connected to this queue.
- Confirmed posts enter the old ledger, so switching transports does not reset
  history. Expired/uncertain uploads remain held, never automatically retried.
- Finished attempt tabs close after their result is saved, including failures.
  The popup's **Recent upload results** keeps the latest 30 results with any
  available video/draft link. Only the affected account pauses. Inspect Studio
  before resuming. Resume does not erase held duplicate records.
- Closing Chrome, cancelling its debugger banner, or shutting down the computer
  can interrupt an upload. Inspect any draft/public post before taking action.
- Logs: `data/browser-upload/chrome-bridge.log`. Pairing key and state are local.
- The existing hourly task is preserved. It skips YouTube posting when the new
  transport is active. Its existing metrics/cleanup behavior is unchanged.

## Automated live-test runner

Once the intended extension version is loaded, paired and started, tests can
be queued and monitored locally without clicking through each attempt:

```powershell
.venv\Scripts\python.exe -m gta_clips.chrome_test --accounts gta6-2 --resume-preflight
```

The runner selects only the named accounts, waits up to 15 minutes by default,
and saves `data/browser-upload/chrome-test-report.json`. It can retry a failure
once only when no upload-ledger entry exists, proving that the file stage did
not begin. Any held/uploaded clip stays tracked and is never automatically
retried. Existing spacing and rolling daily limits remain in force. Timeout
cancels unstarted test rows, leaves in-flight work alone and keeps test mode
active; it never enables regular posting. Stopping the runner does not stop an
upload already running inside Chrome.

This runner does not reload the extension, enable it, change sign-ins or alter
browser protections. After a code update the person still reloads the extension
and clicks Start once. The report establishes upload states; window-focus and
tab-cleanup evidence remain in the extension's Recent upload results.

## Rollback

Stop posting in the extension and wait for any active upload to finish. Then run
the installer with `-Rollback`. The original uploader, profiles, quotas and
posting history remain available. Do not delete a held record without checking
Studio for an existing post first.

## Validation status

Version 0.1.17 addresses the stalled IRL-English attempt observed on December 1:

- Verify the audience radio is checked and both metadata fields still match
  before navigating to Checks. A dispatched click alone is insufficient.
- Save terminal results and clear local busy state before closing the last
  debugger tab, which releases the service-worker keepalive.
- Retry durably saved publication receipts rather than submitting a video again.
  The queue accepts delayed receipts only for the same started upload and exact
  channel; held jobs cannot be silently changed into successful posts.
- On restart, consult authenticated `/job-status` before clearing stale local
  busy flags. Terminal jobs release the worker while account/clip holds remain.
  Unfinished jobs still require inspection. Unknown jobs never trigger a repost.

Reload the installed extension manually and click Start once to load new worker
code. No additional browser permissions are requested. The local queue must also
be restarted after updating the Python handler. Regression tests cover durable
receipts, cleanup ordering, restart recovery, and checked audience state; a fresh
live background run is still required after loading this version.

The 0.1.17 Fortnite live check stopped at title entry but correctly cleared its
busy flag, saved the draft link, and held the account. Version 0.1.18 explicitly
focuses the uniquely labelled editor with `DOM.focus` and verifies the active
element before keyboard input. If focus is not verified, no selection/typing
commands are sent. The existing Fortnite draft remains held to avoid duplicates;
this title-entry change still needs a fresh live test after manual reload.

Queue tests cover authentication, website-origin rejection, channel mismatches,
changed files, pacing, duplicate history, uncertain outcomes and restart leases.
Full Studio compatibility still requires a live test in the chosen Chrome
profile. A successfully paired extension is not proof that every channel is
signed in or that an upload has completed.

Chrome APIs: [debugger permission and tab attachment](https://developer.chrome.com/docs/extensions/reference/api/debugger),
[service worker lifetime](https://developer.chrome.com/docs/extensions/develop/concepts/service-workers/lifecycle/).
