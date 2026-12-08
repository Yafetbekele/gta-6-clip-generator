"""Native Android Instagram/TikTok posting through the user's USB phone."""
import argparse
import csv
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import time

from .android_queue import AndroidQueue, PLATFORMS, atomic_json, caption, handle
from .android_device import Adb, PhoneUI, NeedsUser
from .android_views import collect_views
from .db import worker_lock, WorkerBusy


def default_apps():
    def text(value): return {'text':value}
    def desc(value): return {'description':value}
    def rid(value): return {'resource_id':value}
    common={'caption':[],
            'next':[text('Next'),desc('Next')],
            'public_selected':[text('Everyone'),text('Public')],
            'audience':[text('Who can watch this video'),text('Who can view this post'),text('Audience')],
            'everyone_option':[text('Everyone'),text('Public')],
            'audience_done':[text('Done'),desc('Done')],
            'copy_link':[text('Copy link'),desc('Copy link')],
            'submission_complete':[text('Your video has been uploaded'),text('Your reel has been shared'),text('Reel shared')],
            # Bind these to the actual installed app's accessible controls before
            # a live test. Obfuscated TikTok IDs are not guessed across versions.
            'first_post':[], 'post_caption':[], 'share_post':[], 'composer_identity':[]}
    return {
        'instagram':{'platform':'instagram','package':'com.instagram.android','calibrated_version':'','selectors':{
            **common,'profile_tab':[rid('com.instagram.android:id/profile_tab'),desc('Profile')],
            'own_profile':[text('Edit profile'),text('Edit Profile')],
            'identity':[rid('com.instagram.android:id/action_bar_title'),rid('com.instagram.android:id/row_profile_header_textview_username')],
            'switch_account':[desc('Switch accounts'),rid('com.instagram.android:id/action_bar_title')],
            'empty_profile':[text('No posts yet'),text('Share your first photo')],
            'reels_choice':[text('Reel'),text('Reels')],
            'publish':[text('Share'),desc('Share')]}},
        'tiktok':{'platform':'tiktok','package':'com.zhiliaoapp.musically','calibrated_version':'','selectors':{
            **common,'profile_tab':[desc('Profile'),text('Profile')],
            'own_profile':[text('Edit profile'),desc('Edit profile')],
            'identity':[{'text_pattern':r'@[A-Za-z0-9_.]{1,30}'}],
            'switch_account':[desc('Switch account'),desc('Switch accounts')],
            'empty_profile':[text('Your videos will appear here'),text('No videos yet')],
            'reels_choice':[], 'publish':[text('Post'),desc('Post')]}}
    }


def initialize(path,source,serial=''):
    path,source=Path(path).resolve(),Path(source).resolve()
    if path.exists(): raise ValueError('Android settings already exist; refusing to overwrite')
    original=json.loads(source.read_text(encoding='utf-8-sig'))
    accounts={a:{p:{'handle':t.get('handle',''),'enabled':False,'daily_limit':3,'spacing_minutes':480,'schedule_jitter_minutes':30}
                 for p,t in targets.items() if p in PLATFORMS} for a,targets in original['accounts'].items()}
    atomic_json(path,{'version':1,'source_settings':os.path.relpath(source,path.parent),'state_dir':'data/android-upload',
                     'enabled':False,'device':{'serial':serial,'adb_path':'tools/android/platform-tools/adb.exe'},
                     'apps':default_apps(),'accounts':accounts})
    return path


def connect(queue,platform,*,recalibrating=False):
    adb=Adb(queue.config['device'],queue.path.parent)
    serial=adb.require_device()
    if serial!=queue.config['device'].get('serial'):
        raise NeedsUser('Save the exact phone serial in Android settings before verification/posting')
    # Do not manipulate the phone while another account's uploader holds it.
    # Only verify/capture may open an updated app: that is how it gets recalibrated.
    phone=PhoneUI(adb,queue.config['apps'][platform],recalibrating=recalibrating)
    phone.switcher_labels={handle(t['handle']):t['switcher_label'] for p in queue.config['accounts'].values()
                           for name,t in p.items() if name==platform and t.get('handle') and t.get('switcher_label')}
    return adb,phone


def device_lock(queue):
    serial=queue.config['device'].get('serial','')
    key=hashlib.sha256(serial.encode()).hexdigest()[:16]
    # Fixed project-wide lock independent of config/state_dir; separate launchers
    # cannot race the same device by selecting a different Android settings file.
    return worker_lock(queue.source_path.parent/'data/android-device-locks','phone-'+key)


def doctor(queue):
    adb=Adb(queue.config['device'],queue.path.parent)
    result={'devices':adb.devices(),'apps':{}}
    try:
        adb.require_device()
        result['model']=adb.shell('getprop','ro.product.model')
        for platform,app in queue.config['apps'].items():
            try: result['apps'][platform]=adb.app_version(app['package'])
            except NeedsUser as exc: result['apps'][platform]=str(exc)
    except NeedsUser as exc: result['attention']=str(exc)
    return result


def publish_one(queue,account,platform,*,publish=False,scheduled=False,phone_factory=connect):
    ready=queue.readiness(account,platform,scheduled=scheduled)
    if ready!='ready': return {'account':account,'platform':platform,'status':ready}
    target=queue.target(account,platform)
    with device_lock(queue):
        queue.recover_crash()
        if queue.readiness(account,platform,scheduled=scheduled)!='ready':
            return {'account':account,'platform':platform,'status':'needs review after an interrupted attempt'}
        clip=next(queue.candidates(account,platform),None)
        if clip is None: return {'account':account,'platform':platform,'status':'waiting for clips'}
        attempt=None
        phone=None
        remote=uri=None
        try:
            adb,phone=phone_factory(queue,platform)
            expected=target['handle']
            # Never inherit a half-finished composer from an earlier stopped run.
            if hasattr(phone,'fresh_start'): phone.fresh_start()
            phone.verify_account(expected)
            queue.mark_verified(account,platform)
            # Capture the previous top post's link. New publication must have a
            # different link, matching caption, and never have been tracked.
            baseline=phone.read_latest_link(expected,allow_empty=True)
            remote,uri=adb.push_video(clip)
            value=caption(clip)
            phone.prepare(expected,uri,value)
            phone.assert_composer(expected,value)
            if not publish:
                return {'account':account,'platform':platform,'clip_id':clip.clip_id,'status':'preview ready on phone; no Post tap sent'}
            fresh=AndroidQueue(queue.path)
            if fresh.signature(account,platform)!=queue.signature(account,platform): raise NeedsUser('Account/device configuration changed before Post')
            if scheduled and (not fresh.config.get('enabled') or not fresh.target(account,platform).get('enabled')):
                raise NeedsUser('Posting stopped before Post')
            attempt=queue.claim_submission(account,platform,clip)
            # Recheck visible state after the durable ledger claim. Any failure
            # here remains held; a tap may not be assumed safe to repeat.
            phone.assert_composer(expected,value)
            if scheduled:
                stopped=AndroidQueue(queue.path)
                if not stopped.config.get('enabled') or not stopped.target(account,platform).get('enabled'):
                    raise NeedsUser('Posting stopped before Post')
            phone.submit()
            phone.wait_submission()
            link=phone.read_latest_link(expected,expected_caption=value)
            if link==baseline: raise NeedsUser('Latest link is unchanged; inspect the app, do not repost')
            # Durable publication receipt survives a database/process failure.
            receipt=queue.state/'receipts'/f'{attempt}.json'
            atomic_json(receipt,{'attempt':attempt,'url':link})
            queue.finish(attempt,link)
            receipt.unlink(missing_ok=True)
            try: adb.remove_video(remote,uri)
            except Exception: logging.warning('Posted; phone media cleanup deferred for attempt %s',attempt)
            try:
                from .ready_cleanup import cleanup_used
                cleanup_used(queue.source,queue.root,queue.ledger_path.parent)
            except Exception: logging.warning('Posted; shared ready cleanup deferred')
            return {'account':account,'platform':platform,'clip_id':clip.clip_id,'status':'posted','url':link}
        except Exception as exc:
            detail=f'{type(exc).__name__}: {str(exc)[:300]}'
            logging.warning('%s/%s stopped: %s',account,platform,detail)
            if attempt is None and phone is not None:
                # Preflight only (no Post tap was sent): drop the draft and the
                # phone copy so the next run starts clean.
                try:
                    if publish and hasattr(phone,'fresh_start'): phone.fresh_start()
                    if remote and publish: adb.remove_video(remote,uri)
                except Exception: pass
            queue.fail(account,platform,detail,attempt,manual=isinstance(exc,NeedsUser) and any(w in str(exc).lower() for w in ('verification','appeal','wrong account','different','calibrate','login','permission')))
            return {'account':account,'platform':platform,'status':'needs review' if attempt else 'preflight stopped; no post attempt charged','detail':detail,'attempt':attempt}
        finally:
            if phone is not None and hasattr(phone,'restore_keyboard'): phone.restore_keyboard()


RECHECK_EVERY=30*60
RECHECK_WINDOW=48*3600


def recheck_held(queue,*,phone_factory=connect,now=None,force=False):
    """Retry the link read for held submissions (e.g. TikTok videos still under
    review). Recorded only when the newest own post has this clip's exact unique
    caption and an unused link; never re-uploads anything."""
    now=time.time() if now is None else now
    marks_path=queue.state/'recheck.json'
    try: marks=json.loads(marks_path.read_text())
    except (OSError,ValueError): marks={}
    with queue.db() as db:
        rows=[dict(r) for r in db.execute("SELECT * FROM android_attempts WHERE state='held' AND started>? ORDER BY started",(now-RECHECK_WINDOW,))]
    results=[]
    for row in rows:
        if not force and now-marks.get(row['id'],0)<RECHECK_EVERY: continue
        marks[row['id']]=now;atomic_json(marks_path,marks)
        clip=queue.find_clip(row['account'],row['clip_id'])
        if clip is None: continue
        phone=None
        try:
            expected=queue.target(row['account'],row['platform'])['handle']
            if handle(expected)!=row['handle']: continue
            adb,phone=phone_factory(queue,row['platform'])
            phone.verify_account(expected)
            link=phone.read_latest_link(expected,expected_caption=caption(clip))
            queue.finish(row['id'],link)
            logging.info('Held %s/%s attempt %s confirmed later: %s',row['account'],row['platform'],row['id'],link)
            results.append({'attempt':row['id'],'url':link})
        except Exception as exc:
            logging.info('Held attempt %s still unconfirmed: %s',row['id'],str(exc)[:200])
        finally:
            if phone is not None and hasattr(phone,'restore_keyboard'): phone.restore_keyboard()
    return results


def replay_receipts(queue):
    for path in sorted((queue.state/'receipts').glob('*.json')):
        try:
            value=json.loads(path.read_text());queue.finish(value['attempt'],value['url']);path.unlink()
        except Exception as exc:
            # Isolate rejected receipts; never let one bad receipt stop every
            # unrelated account. It remains available for manual reconciliation.
            logging.error('Publication receipt needs review: %s (%s)',path.name,type(exc).__name__)


def report(queue):
    result={'updated':time.time(),'enabled':queue.config.get('enabled',False),'accounts':queue.statuses()}
    atomic_json(queue.state/'status.json',result)
    with queue.db() as db:
        result['attempts']=[dict(r) for r in db.execute('SELECT * FROM android_attempts ORDER BY started DESC LIMIT 200')]
    atomic_json(queue.state/'posting-history.json',result)
    return result


def tick(path,publish=True):
    queue=AndroidQueue(path)
    if not queue.config.get('enabled'): return []
    results=[]
    with worker_lock(queue.state,'android-scheduler'):
        with device_lock(queue):
            replay_receipts(queue)
            queue.recover_crash()
            recheck_held(queue)
        targets=[]
        with queue.db() as db:
            for account,platforms in queue.config['accounts'].items():
                for platform,target in platforms.items():
                    if target.get('handle') and queue.readiness(account,platform)=='ready':
                        last=db.execute('SELECT MAX(started) FROM posts WHERE account=? AND platform=?',(account,platform)).fetchone()[0] or 0
                        targets.append((last,account,platform))
        for _,account,platform in sorted(targets):
            # Reload Stop/config changes between destinations, no catch-up bursts.
            current=AndroidQueue(path)
            if not current.config.get('enabled'): break
            results.append(publish_one(current,account,platform,publish=publish,scheduled=True))
        # Posting comes first; then read one account's view counts if any are due.
        current=AndroidQueue(path)
        if current.config.get('enabled') and current.config.get('read_views',True):
            with device_lock(current):
                collect_views(current,connect)
    report(AndroidQueue(path))
    return results


def set_enabled(queue,account,platform,enabled):
    target=queue.target(account,platform)
    if enabled:
        with queue.db() as db:
            if not db.execute("SELECT 1 FROM android_attempts WHERE account=? AND platform=? AND signature=? AND state='posted'",(account,platform,queue.signature(account,platform))).fetchone():
                raise NeedsUser('First complete a successful native-phone test for this exact handle/device/app configuration')
    target['enabled']=bool(enabled)
    atomic_json(queue.path,queue.config)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--settings',type=Path,default=Path('android-upload.json'))
    sub=parser.add_subparsers(dest='command',required=True)
    init=sub.add_parser('init');init.add_argument('--source',type=Path,default=Path('browser-upload.json'));init.add_argument('--serial',default='')
    for name in ('doctor','status','start','stop','tick','watch','recheck'): sub.add_parser(name)
    views=sub.add_parser('views',help='Read view counts from the phone now (all accounts, or one)')
    views.add_argument('account',nargs='?');views.add_argument('platform',nargs='?',choices=PLATFORMS)
    serial=sub.add_parser('device');serial.add_argument('serial')
    for name in ('verify','capture','preview','publish','enable','disable','resume','reconcile','handle','transfer-test','inspect-composer'):
        p=sub.add_parser(name);p.add_argument('account');p.add_argument('platform',choices=PLATFORMS)
        if name=='publish':p.add_argument('--confirm-post',action='store_true',required=True)
        if name=='reconcile':p.add_argument('attempt');p.add_argument('url')
        if name=='handle':p.add_argument('value')
    bind=sub.add_parser('selector');bind.add_argument('platform',choices=PLATFORMS);bind.add_argument('name');bind.add_argument('spec',help='JSON list of exact selector objects; capture provides the attributes')
    args=parser.parse_args()
    if args.command=='init':print(initialize(args.settings,args.source,args.serial));return
    queue=AndroidQueue(args.settings)
    queue.state.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(filename=queue.state/'android.log',level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    if args.command=='device':
        queue.config['device']['serial']=args.serial;atomic_json(queue.path,queue.config);print('Saved phone serial');return
    if args.command=='doctor':print(json.dumps(doctor(queue),indent=2));return
    if args.command=='handle':
        identity=handle(args.value)
        if args.account not in queue.source['accounts']:raise ValueError('Unknown account set')
        for other,targets in queue.config['accounts'].items():
            value=targets.get(args.platform,{}).get('handle','')
            if other!=args.account and value and handle(value)==identity:raise ValueError('This handle is already assigned to another set')
        target=queue.config['accounts'][args.account].setdefault(args.platform,{'daily_limit':3,'spacing_minutes':480,'schedule_jitter_minutes':30})
        target.update(handle=args.value.strip().lstrip('@'),enabled=False)
        atomic_json(queue.path,queue.config);print('Handle saved; verify and run a new phone test before enabling');return
    if args.command=='status':print(json.dumps(report(queue),indent=2));return
    if args.command in ('start','stop'):
        if args.command=='start' and not any(t.get('enabled') for p in queue.config['accounts'].values() for t in p.values()):
            raise NeedsUser('No tested destinations enabled yet')
        queue.config['enabled']=args.command=='start';atomic_json(queue.path,queue.config);print('Posting '+('ON' if queue.config['enabled'] else 'OFF'));return
    if args.command=='selector':
        specs=json.loads(args.spec)
        if not isinstance(specs,list) or not specs or not all(isinstance(s,dict) for s in specs): raise ValueError('Expected nonempty selector list')
        queue.config['apps'][args.platform]['selectors'][args.name]=specs
        atomic_json(queue.path,queue.config);print('Saved selector; scheduled tests must be repeated after changes');return
    if args.command=='recheck':
        with device_lock(queue):print(json.dumps(recheck_held(queue,force=True),indent=2))
        return
    if args.command=='views':
        only=(args.account,args.platform) if args.account and args.platform else None
        with device_lock(queue):
            result=collect_views(queue,connect,force=True,limit=100,only=only)
        print(json.dumps(result,indent=2));return
    if args.command=='tick':print(json.dumps(tick(args.settings),indent=2));return
    if args.command=='watch':
        with worker_lock(queue.state,'android-watch'):
            while True:
                try:tick(args.settings)
                except Exception:logging.exception('Scheduler cycle failed; will retry in one minute')
                time.sleep(60)
    if args.command in ('enable','disable'):
        set_enabled(queue,args.account,args.platform,args.command=='enable');print('Destination updated');return
    if args.command=='resume':
        with queue.db() as db:
            if db.execute("SELECT 1 FROM android_attempts WHERE account=? AND platform=? AND handle=? AND state IN ('held','submitting')",(args.account,args.platform,handle(queue.target(args.account,args.platform)['handle']))).fetchone(): raise NeedsUser('Reconcile the existing post link before resuming an uncertain submission')
            db.execute('UPDATE android_target_state SET hold=0,retry_after=0,detail=? WHERE account=? AND platform=?',('',args.account,args.platform))
        print('Preflight pause cleared');return
    if args.command=='reconcile':
        with queue.db() as db:
            row=db.execute('SELECT account,platform FROM android_attempts WHERE id=?',(args.attempt,)).fetchone()
            if not row or (row['account'],row['platform'])!=(args.account,args.platform):raise ValueError('Attempt belongs to another destination')
        queue.finish(args.attempt,args.url);print('Existing submission recorded; no video uploaded');return
    if args.command=='transfer-test':
        with device_lock(queue):
            clip=next(queue.candidates(args.account,args.platform),None)
            if clip is None:raise NeedsUser('No eligible ready clip for this account set')
            adb=Adb(queue.config['device'],queue.path.parent);adb.require_device()
            remote,uri=adb.push_video(clip)
            adb.remove_video(remote,uri)
            print('USB transfer and exact MediaStore indexing passed; test phone copy removed. No app opened or post attempted.')
        return
    if args.command=='inspect-composer':
        with device_lock(queue):
            clip=next(queue.candidates(args.account,args.platform),None)
            if clip is None:raise NeedsUser('No eligible ready clip for this account set')
            adb,phone=connect(queue,args.platform)
            expected=queue.target(args.account,args.platform)['handle']
            phone.verify_account(expected)
            remote,uri=adb.push_video(clip)
            atomic_json(queue.state/'composer-inspection.json',{'account':args.account,'platform':args.platform,'handle':expected,'clip_id':clip.clip_id,'digest':clip.digest,'file':str(clip.file),'phone_file':remote,'media_uri':uri,'caption':caption(clip),'posting_attempted':False})
            adb.share(uri,phone.package,phone.app.get('share_component'))
            print('Opened this exact clip for composer calibration. No caption typed; no Post tap sent.')
        return
    if args.command in ('verify','capture'):
        with device_lock(queue):
            adb,phone=connect(queue,args.platform,recalibrating=True)
            if args.command=='verify':
                phone.verify_account(queue.target(args.account,args.platform)['handle']);queue.mark_verified(args.account,args.platform)
                queue.config['apps'][args.platform]['calibrated_version']=phone.version
                atomic_json(queue.path,queue.config)
                print('Verified exact signed-in handle')
            else:
                path=queue.state/'captures'/f'{args.platform}.xml';phone.capture(path);print(path)
        return
    print(json.dumps(publish_one(queue,args.account,args.platform,publish=args.command=='publish'),indent=2))


if __name__=='__main__':
    try: main()
    except (NeedsUser,ValueError,WorkerBusy) as exc:
        print('Stopped:',exc,file=sys.stderr);raise SystemExit(2)
