"""Persistent, simple local menu for the USB Android uploader."""
import json
import subprocess
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parent
SETTINGS=ROOT/'android-upload.json'


def run(*args):
    return subprocess.run([sys.executable,'-m','gta_clips.android_upload','--settings',str(SETTINGS),*args],cwd=ROOT).returncode


def choose(items,title):
    print('\n'+title)
    for i,item in enumerate(items,1): print(f' {i}. {item}')
    while True:
        value=input('Number (or q to go back): ').strip()
        if value.lower()=='q':return None
        if value.isdigit() and 1<=int(value)<=len(items):return items[int(value)-1]
        print('Choose one of the listed numbers.')


def main():
    if not SETTINGS.exists():
        run('init')
    while True:
        try:
            action=choose(['Connection / phone check','All account statuses','Select account','Start scheduled posting','Stop scheduled posting','Run scheduler in this window','Quit'],'Android Clip Uploader')
            if action in (None,'Quit'):break
            if action=='Connection / phone check':run('doctor')
            elif action=='All account statuses':run('status')
            elif action=='Start scheduled posting':run('start')
            elif action=='Stop scheduled posting':run('stop')
            elif action=='Run scheduler in this window':
                print('Keep the phone connected and unlocked. Ctrl+C returns to this menu.')
                run('watch')
            else:
                cfg=json.loads(SETTINGS.read_text(encoding='utf-8-sig'))
                account=choose(list(cfg['accounts']),'Account set')
                if account is None:continue
                platform=choose(['instagram','tiktok'],'Phone app')
                if platform is None:continue
                action=choose(['Set account handle','Verify signed-in account','Preview next clip (does not post)','Publish one test clip','Enable automatic posting for this account','Disable this account','Capture current app controls for setup','Clear a preflight pause'],'Action')
                if action is None:continue
                commands={'Verify signed-in account':'verify','Preview next clip (does not post)':'preview','Enable automatic posting for this account':'enable','Disable this account':'disable','Capture current app controls for setup':'capture','Clear a preflight pause':'resume'}
                if action=='Set account handle':run('handle',account,platform,input('Exact @handle: ').strip())
                elif action=='Publish one test clip':
                    if input('This publishes one clip to the verified account. Type POST: ').strip()=='POST':run('publish',account,platform,'--confirm-post')
                else:run(commands[action],account,platform)
            input('\nPress Enter to return to the menu...')
        except KeyboardInterrupt:print('\nReturned to menu.')
        except Exception as exc:
            print('Stopped:',exc);input('Press Enter to return to the menu...')


if __name__=='__main__':main()
