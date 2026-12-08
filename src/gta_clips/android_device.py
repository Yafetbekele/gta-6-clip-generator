"""USB transport and strict native accessibility selectors; no private platform APIs."""
from pathlib import Path
import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

from .android_queue import handle, post_url


class NeedsUser(RuntimeError):
    pass


def resolve_post_link(platform, value):
    try:
        return post_url(platform,value)
    except ValueError:
        u=urlsplit(value)
        if platform!='tiktok' or u.scheme!='https' or u.hostname not in ('vm.tiktok.com','vt.tiktok.com','www.tiktok.com','tiktok.com'):
            raise
    import requests
    for _ in range(5):
        u=urlsplit(value)
        if u.scheme!='https' or u.hostname not in ('vm.tiktok.com','vt.tiktok.com','www.tiktok.com','tiktok.com') or u.username or u.password or u.port:
            raise ValueError('Unexpected short-link redirect')
        with requests.Session() as session:
            session.trust_env=False  # Public link only; never consult .netrc credentials.
            with session.get(value,allow_redirects=False,timeout=15,stream=True) as response:
                if response.status_code in (301,302,303,307,308):
                    value=urljoin(value,response.headers['Location'])
                else:
                    return post_url(platform,value)
        try: return post_url(platform,value)
        except ValueError: pass
    raise ValueError('TikTok did not resolve its short link to a full video URL')


class Adb:
    def __init__(self, settings, root):
        self.serial = settings.get('serial','')
        configured = settings.get('adb_path','tools/android/platform-tools/adb.exe')
        candidate = (Path(root)/configured).resolve()
        self.exe = str(candidate) if candidate.is_file() else shutil.which('adb')
        if not self.exe:
            raise NeedsUser('Android USB tools missing. Run setup-android.ps1 first.')

    def run(self, *args, selected=True, timeout=30):
        command = [self.exe] + (['-s',self.serial] if selected and self.serial else []) + list(args)
        flags = subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
        r = subprocess.run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=timeout,creationflags=flags)
        if r.returncode:
            raise NeedsUser((r.stderr or r.stdout).strip()[:300])
        return r.stdout.strip()

    def shell(self,*args,timeout=30):
        # adb shell parses a remote shell command even with a local argv list.
        # Quote each argument for Android's shell, including captions/SQL/paths.
        return self.run('shell',shlex.join([str(x) for x in args]),timeout=timeout)

    def devices(self):
        rows=[]
        for line in self.run('devices','-l',selected=False).splitlines()[1:]:
            bits=line.split()
            if len(bits)>=2: rows.append({'serial':bits[0],'state':bits[1],'description':' '.join(bits[2:])})
        return rows

    def require_device(self):
        rows=[r for r in self.devices() if not self.serial or r['serial']==self.serial]
        if len(rows)!=1: raise NeedsUser('Configure one exact USB device serial; connect that phone only')
        if rows[0]['state']!='device': raise NeedsUser('Unlock phone and approve Allow USB debugging on the phone')
        self.serial=rows[0]['serial']
        if ':' in self.serial: raise NeedsUser('This setup is USB only; select the USB serial, not a Wi-Fi connection')
        return self.serial

    def app_version(self, package):
        value=self.shell('dumpsys','package',package)
        m=re.search(r'versionName=([^\s]+)',value)
        if not m: raise NeedsUser('Install the official app on the phone: '+package)
        return m.group(1)

    def push_video(self, clip):
        # An opaque generated name prevents filename/shell/SQL injection and lets
        # us verify exactly which MediaStore record is shared.
        name='tc_'+clip.digest[:24]+'.mp4'
        remote='/sdcard/Movies/TwitchClips/'+name
        self.shell('mkdir','-p','/sdcard/Movies/TwitchClips')
        self.run('push',str(clip.file),remote,timeout=300)
        self.shell('am','broadcast','-a','android.intent.action.MEDIA_SCANNER_SCAN_FILE','-d','file://'+remote)
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            output=self.shell('content','query','--uri','content://media/external/video/media',
                              '--projection','_id:_display_name:_data','--where',"_display_name='"+name+"'")
            found=[]
            for line in output.splitlines():
                m=re.search(r'_id=(\d+)',line)
                if m and name in line and '/Movies/TwitchClips/' in line: found.append(m.group(1))
            if len(found)==1: return remote,'content://media/external/video/media/'+found[0]
            if len(found)>1: raise NeedsUser('Ambiguous phone media index; inspect TwitchClips copies')
            time.sleep(1)
        raise NeedsUser('Phone did not index the copied video. Its Android media scanner needs device-specific setup; nothing posted.')

    def share(self, uri, package, component=None):
        if not re.fullmatch(r'content://media/external/video/media/\d+',uri): raise ValueError('Invalid media URI')
        destination=['-p',package]
        if component:
            if not component.startswith(package+'/') or not re.fullmatch(r'[A-Za-z0-9_.$]+/[A-Za-z0-9_.$]+',component):
                raise ValueError('Share component must belong to the configured app')
            available=self.shell('cmd','package','query-activities','--components','-a','android.intent.action.SEND','-t','video/mp4','-p',package)
            if component not in [line.strip() for line in available.splitlines()]:
                raise NeedsUser('Calibrated share component is no longer exported by this app; recalibrate before posting')
            destination=['-n',component]
        output=self.shell('am','start','-a','android.intent.action.SEND','-t','video/mp4',
                          '--eu','android.intent.extra.STREAM',uri,'--grant-read-uri-permission',*destination)
        if 'Error:' in output or 'Exception' in output:
            raise NeedsUser('The native app did not accept the share intent; inspect its installed version')

    def remove_video(self, remote, uri):
        if not re.fullmatch(r'/sdcard/Movies/TwitchClips/tc_[a-f0-9]{24}\.mp4',remote): raise ValueError('Refusing unrelated phone file deletion')
        if not re.fullmatch(r'content://media/external/video/media/\d+',uri): raise ValueError('Invalid media URI')
        row=self.shell('content','query','--uri',uri,'--projection','_display_name:_data')
        if Path(remote).name not in row or '/Movies/TwitchClips/' not in row:
            raise ValueError('MediaStore row no longer points to this uploader copy; refusing deletion')
        self.shell('content','delete','--uri',uri)
        self.shell('rm','-f',remote)


def nodes(xml, spec):
    root=ET.fromstring(xml)
    keys={'text':'text','description':'content-desc','resource_id':'resource-id','class':'class','package':'package'}
    matches=[]
    for node in root.iter('node'):
        if node.get('enabled','true')=='false' or node.get('visible-to-user','true')=='false': continue
        if not all(node.get(attr,'')==str(spec[key]) for key,attr in keys.items() if key in spec): continue
        if 'text_pattern' in spec and not re.fullmatch(spec['text_pattern'],node.get('text','')): continue
        if not any(k in spec for k in (*keys,'text_pattern')): raise ValueError('Selector needs an exact attribute')
        m=re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]',node.get('bounds',''))
        if not m: continue
        x1,y1,x2,y2=map(int,m.groups())
        if x2<=x1 or y2<=y1: continue
        matches.append(node)
    if 'index' in spec:
        index=spec['index']
        if not isinstance(index,int) or index<0: raise ValueError('Selector index must be nonnegative')
        return matches[index:index+1]
    return matches


class PhoneUI:
    def __init__(self, adb, app, *, device=None):
        self.adb,self.app=adb,app
        self.package=app['package']
        self.version=adb.app_version(self.package)
        calibrated=app.get('calibrated_version')
        if calibrated and calibrated!=self.version:
            raise NeedsUser('App updated; verify/calibrate its controls before posting again')
        if device is None:
            import uiautomator2 as u2
            device=u2.connect(adb.serial)
        self.d=device
        if not self.d.info.get('screenOn'): raise NeedsUser('Phone screen is off; unlock it yourself before posting')

    def xml(self):
        # Account switches can briefly have no foreground package while the app
        # relaunches. Wait only on package metadata; never capture another app,
        # a login provider, or the system permission window during that gap.
        deadline=time.monotonic()+3
        while self.d.app_current().get('package')!=self.package:
            if time.monotonic()>=deadline:
                raise NeedsUser('Open the intended app first. Login, system and other app screens are not captured or operated.')
            time.sleep(.2)
        xml=self.d.dump_hierarchy()
        root=ET.fromstring(xml)
        # Exclude keyboard suggestions, notification bars and other windows.
        # Selectors and captures are limited to the configured posting app.
        for parent in list(root.iter()):
            for child in list(parent):
                if child.tag=='node' and child.get('package')!=self.package:
                    parent.remove(child)
        xml=ET.tostring(root,encoding='unicode')
        labels='\n'.join((n.get('text','')+'\n'+n.get('content-desc','')).lower() for n in root.iter('node'))
        blockers=('confirm your identity','verify your identity','account suspended','account has been suspended',
                  'account has been banned','submit an appeal','appeal decision','security check','captcha',
                  'log in to instagram','log in to tiktok','allow usb debugging','allow access to photos')
        if any(v in labels for v in blockers): raise NeedsUser('Login, verification, appeal or permission screen requires your attention; nothing will be posted')
        return xml

    def select(self, name, *, xml=None, optional=False):
        specs=self.app.get('selectors',{}).get(name,[])
        if not specs:
            if optional: return None
            raise NeedsUser('Calibrate the '+name+' selector for this app version')
        return self.find(specs,xml=xml,optional=optional,label=name)

    def find(self, specs, *, xml=None, optional=False, label='control'):
        xml=xml or self.xml()
        for spec in specs:
            found=nodes(xml,spec)
            if len(found)>1: raise NeedsUser('Ambiguous '+label+' control; refusing a guessed tap')
            if found: return found[0]
        if optional: return None
        raise NeedsUser('Missing '+label+'; inspect the app screen')

    def tap_node(self,node):
        x1,y1,x2,y2=map(int,re.findall(r'\d+',node.get('bounds')))
        self.d.click((x1+x2)//2,(y1+y2)//2)

    def tap(self,name):
        self.tap_node(self.select(name))

    def stable_find(self,specs,label,seconds=10):
        """Wait for a named row to stop moving before tapping a sliding sheet."""
        deadline=time.monotonic()+seconds
        previous=None
        while time.monotonic()<deadline:
            node=self.find(specs,optional=True,label=label)
            signature=tuple(node.get(k,'') for k in ('resource-id','text','content-desc','bounds')) if node is not None else None
            if signature is not None and signature==previous:return node
            previous=signature
            time.sleep(.3)
        raise NeedsUser('Account chooser did not settle at '+label)

    def wait(self,name,seconds=30):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            node=self.select(name,optional=True)
            if node is not None: return node
            time.sleep(.5)
        raise NeedsUser('Timed out at '+name)

    def own_profile(self):
        self.d.app_start(self.package)
        self.tap_node(self.wait('profile_tab'))
        self.wait('own_profile')

    def current_handle(self):
        node=self.select('identity')
        return handle(node.get('text') or node.get('content-desc'))

    def verify_account(self, expected, switch=True):
        self.own_profile()
        if self.current_handle()!=handle(expected):
            if not switch: raise NeedsUser('Wrong account is signed in')
            self.tap('switch_account')
            choice=self.stable_find([{'text':expected.lstrip('@')},{'text':'@'+expected.lstrip('@')}],'exact account in switcher')
            self.tap_node(choice)
            deadline=time.monotonic()+25
            while time.monotonic()<deadline:
                try:
                    if self.current_handle()==handle(expected): break
                except NeedsUser: pass
                # TikTok may land on For You after changing accounts. Reopen
                # the own profile rather than expecting the handle on the feed.
                # The selected account must still pass the exact handle check.
                profile=self.select('profile_tab',optional=True)
                if profile is not None and self.select('own_profile',optional=True) is None:
                    self.tap_node(profile)
                time.sleep(.5)
            else: raise NeedsUser('Account switch did not confirm the expected handle')
        self.wait('own_profile')
        if self.current_handle()!=handle(expected): raise NeedsUser('Account identity changed')

    def read_latest_link(self, expected, *, expected_caption=None, allow_empty=False):
        self.verify_account(expected,switch=False)
        xml=self.xml()
        if allow_empty and self.select('empty_profile',xml=xml,optional=True) is not None: return None
        self.tap('first_post')
        self.wait('post_caption')
        if expected_caption is not None:
            node=self.select('post_caption')
            text=' '.join((node.get('text') or node.get('content-desc') or '').split())
            if ' '.join(expected_caption.split()) not in text:
                raise NeedsUser('Newest post caption does not match this clip; submission remains uncertain')
        self.tap('share_post')
        self.d.clipboard=''
        self.tap_node(self.wait('copy_link'))
        # Read only after the app's explicit Copy link action. A previous
        # clipboard value cannot be accepted as new publication evidence.
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            value=str(self.d.clipboard or '').strip()
            try:
                link=resolve_post_link(self.app['platform'],value)
                # Copy link may leave a share sheet or a post viewer open. Exit
                # those before the next account, without making verified link
                # evidence depend on a cosmetic navigation step succeeding.
                try:
                    for _ in range(3):
                        if self.select('own_profile',optional=True) is not None: break
                        tab=self.select('profile_tab',optional=True)
                        if tab is not None:
                            self.tap_node(tab);break
                        self.d.press('back');time.sleep(.5)
                except NeedsUser:
                    pass
                return link
            except ValueError: time.sleep(.5)
        raise NeedsUser('The app did not expose a full public post link; inspect and reconcile manually')

    def prepare(self, expected, uri, text):
        self.verify_account(expected)
        self.adb.share(uri,self.package,self.app.get('share_component'))
        deadline=time.monotonic()+90
        steps=0
        while time.monotonic()<deadline:
            if self.d.app_current().get('package')!=self.package:
                raise NeedsUser('Android opened a chooser/permission screen; choose the intended app manually and calibrate it')
            editor=self.select('caption',optional=True)
            if editor is not None:
                self.tap_node(editor)
                self.d.send_keys(text,clear=True)
                self.d.hide_keyboard()
                updated=self.select('caption')
                if ' '.join(updated.get('text','').split())!=' '.join(text.split()):
                    raise NeedsUser('Caption did not save exactly; no Post tap sent')
                self.set_public()
                return
            advanced=False
            for name in ('reels_choice','next'):
                node=self.select(name,optional=True)
                if node is not None:
                    if steps>=4: raise NeedsUser('Composer exceeded its bounded navigation steps')
                    self.tap_node(node);steps+=1;advanced=True;time.sleep(1);break
            if not advanced: time.sleep(.5)
        raise NeedsUser('Composer did not reach the caption screen')

    def set_public(self):
        if self.select('public_selected',optional=True) is None:
            self.tap('audience')
            self.tap_node(self.wait('everyone_option'))
            done=self.select('audience_done',optional=True)
            if done is not None: self.tap_node(done)
        self.wait('public_selected',15)

    def assert_composer(self, expected, text):
        if self.d.app_current().get('package')!=self.package: raise NeedsUser('Foreground app changed before Post')
        self.xml()
        identity=self.select('composer_identity',optional=True)
        if identity is not None and handle(identity.get('text') or identity.get('content-desc'))!=handle(expected):
            raise NeedsUser('Composer account differs from the verified profile')
        node=self.select('caption')
        if ' '.join(node.get('text','').split())!=' '.join(text.split()): raise NeedsUser('Caption changed before Post')
        self.select('public_selected')
        self.select('publish')

    def submit(self):
        # Exactly one attempt. Never retry this tap after a timeout or disconnect.
        self.d.toast.reset()
        self.tap('publish')

    def wait_submission(self, seconds=180):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            self.xml()
            if self.select('submission_complete',optional=True) is not None: return
            toast=self.d.toast.get_message(wait_timeout=.5,default='') or ''
            if any(s in toast.lower() for s in ('video posted','post shared','reel shared','your video has been uploaded')): return
            time.sleep(1)
        raise NeedsUser('No unambiguous completion signal. Inspect the app; do not repost.')

    def capture(self,path):
        xml=self.xml()
        root=ET.fromstring(xml)
        for n in root.iter('node'):
            if n.get('password')=='true':
                n.set('text','[redacted]');n.set('content-desc','[redacted]')
        Path(path).parent.mkdir(parents=True,exist_ok=True)
        Path(path).write_text(ET.tostring(root,encoding='unicode'),encoding='utf-8')
