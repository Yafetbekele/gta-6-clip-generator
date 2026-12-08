// Only this extension's newly created Studio tab is controlled. Existing tabs
// and sign-ins are never closed, copied, reset or modified by the uploader.
const BASE = 'http://127.0.0.1:18761';
const ACCOUNT_PAGE = 'https://www.youtube.com/account';
let running = false;
let runningSince = 0, runId = 0;
// What the last title/description attempt saw, for the failure message only.
let lastEdit = '';
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
// Cleanup calls into Chrome can occasionally never settle. Give up waiting on
// them after a bound; the tab/debugger is ours alone and nothing is retried.
const bounded = (promise, ms=15000) => Promise.race([Promise.resolve(promise).catch(()=>{}), pause(ms)]);
const STUCK_AFTER_MS = 10*60*1000;

// Windows this extension opened, kept until each is seen closed. Studio shows a
// "Leave site?" prompt when a stopped upload still has a draft open, and that
// prompt blocks a plain close, which left stopped uploads' windows open.
async function trackWindow(id, add) {
  if(id==null)return;
  const {ownedWindows=[]}=await chrome.storage.local.get('ownedWindows');
  const next=ownedWindows.filter(w=>w!==id);
  if(add)next.push(id);
  await chrome.storage.local.set({ownedWindows:next.slice(-50)});
}
const tabOpen = tabId => Promise.resolve().then(()=>chrome.tabs.get(tabId)).then(t=>!!t,()=>false);
// Close our own tab (and its window). While our debugger is attached, accept a
// leave prompt; the draft stays in Studio as a private video. Returns true once closed.
async function closeOwned(tabId, attached, windowId) {
  let onEvent;
  if(attached) {
    onEvent=(source,method)=>{
      if(source.tabId===tabId&&method==='Page.javascriptDialogOpening')
        Promise.resolve(chrome.debugger.sendCommand({tabId},'Page.handleJavaScriptDialog',{accept:true})).catch(()=>{});
    };
    chrome.debugger.onEvent?.addListener(onEvent);
    await bounded(Promise.resolve().then(()=>chrome.debugger.sendCommand({tabId},'Page.enable')),5000);
  }
  await bounded(chrome.tabs.remove(tabId));
  let open=true;
  for(let i=0;i<10&&(open=await tabOpen(tabId));i++)await pause(500);
  if(open&&windowId!=null&&chrome.windows.remove) {
    await bounded(chrome.windows.remove(windowId));
    open=await tabOpen(tabId);
  }
  if(onEvent)chrome.debugger.onEvent?.removeListener(onEvent);
  if(attached&&open)await bounded(chrome.debugger.detach({tabId}));
  if(!open)await trackWindow(windowId,false);
  else await note('Could not close the uploader window; it will be retried');
  return !open;
}
// Close windows we opened that are still open, e.g. after the worker restarted
// mid-attempt. Only ids we recorded this browser session; never while a job is active.
async function sweepOwnedWindows() {
  const {ownedWindows=[]}=await chrome.storage.local.get('ownedWindows');
  for(const id of ownedWindows) {
    const win=await Promise.resolve().then(()=>chrome.windows.get(id,{populate:true})).catch(()=>null);
    if(!win){await trackWindow(id,false);continue;}
    const tabs=win.tabs||[];
    if(tabs.length!==1||!/^https:\/\/(?:studio|www)\.youtube\.com\//.test(tabs[0].url||'')) {
      await trackWindow(id,false);continue;  // Not one of our single Studio windows any more; leave it.
    }
    let attached=false;
    try{await chrome.debugger.attach({tabId:tabs[0].id},'1.3');attached=true;}catch{}
    await closeOwned(tabs[0].id,attached,id);
  }
}

async function api(path, data) {
  const {token} = await chrome.storage.local.get('token');
  if (!token) throw new Error('Pair the local queue first');
  const response = await fetch(BASE + path, {
    method: data === undefined ? 'GET' : 'POST',
    headers: {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    body: data === undefined ? undefined : JSON.stringify(data),
    signal: AbortSignal.timeout(30000), cache: 'no-store'
  });
  const result = await response.json();
  if (!response.ok) {
    const error=new Error(result.error || 'Local queue unavailable');
    error.permanent=response.status>=400&&response.status<500;
    throw error;
  }
  return result;
}

// Persist terminal events before releasing Chrome's debugger keepalive. Sending
// an event again records the same attempt; it never sends a file or clicks Publish.
async function queueResult(event) {
  const {pendingResults=[]}=await chrome.storage.local.get('pendingResults');
  await chrome.storage.local.set({pendingResults:[...pendingResults.filter(e=>e.job_id!==event.job_id),event]});
}

async function flushResults(attempts=1) {
  const {pendingResults=[]}=await chrome.storage.local.get('pendingResults');
  for(const event of pendingResults) {
    let rejected='';
    for(let attempt=0;;attempt++) {
      try {await api('/event',event);break;}
      catch(error) {
        // The queue refused this result outright. Keep it for review instead of
        // retrying it forever ahead of every other account; the job stays held.
        if(error.permanent){rejected=String(error.message).slice(0,200);break;}
        if(attempt+1>=attempts)throw error;
        await pause(1000*(attempt+1));
      }
    }
    const current=await chrome.storage.local.get(['pendingResults','recentUploads','rejectedResults']);
    await chrome.storage.local.set({
      pendingResults:(current.pendingResults||[]).filter(e=>e.job_id!==event.job_id),
      rejectedResults:rejected?[{...event,rejected,at:Date.now()},...(current.rejectedResults||[])].slice(0,20):(current.rejectedResults||[]),
      recentUploads:(current.recentUploads||[]).map(r=>r.jobId!==event.job_id?r:
        rejected?{...r,error:'Queue rejected the '+event.event+' result: '+rejected}:
        event.event==='receipt'?{...r,recorded:true,error:''}:r)
    });
  }
}

async function recoverFinishedJob(jobId) {
  const result=await api('/job-status',{job_id:jobId});
  if(!result.terminal)return false;
  // The backend keeps the clip/account hold. Only the worker's obsolete busy
  // flag is removed; unrelated accounts can continue without retrying this clip.
  await chrome.storage.local.remove(['activeJob','activeTab']);
  return true;
}

async function note(status) {
  await chrome.storage.local.set({status, updated: Date.now()});
}

async function executePageScript(options) {
  // A missing result is different from a legitimate false DOM condition.
  // Keep permission/injection errors fatal; do not work around denied access.
  const results=await chrome.scripting.executeScript(options);
  if(results?.some(r=>r.error||r.exceptionDetails))throw new Error('Chrome reported a page injection error');
  if(results?.[0]?.result!==undefined)return results;
  await chrome.storage.local.set({lastScriptDiagnostic:{
    at:Date.now(),world:options.world||'ISOLATED',
    resultCount:results?.length||0,resultKeys:Object.keys(results?.[0]||{}),
    fallback:'debugger page read'
  }});
  const read=await chrome.debugger.sendCommand({tabId:options.target.tabId},'Runtime.evaluate',{
    expression:'('+options.func.toString()+')(...'+JSON.stringify(options.args||[])+')',
    returnByValue:true,awaitPromise:true,timeout:10000
  });
  if(read.exceptionDetails)throw new Error('Page read failed in the owned uploader tab');
  if(!read.result||!Object.prototype.hasOwnProperty.call(read.result,'value'))throw new Error('Chrome returned no page-read result');
  return [{result:read.result.value}];
}

async function trustedClick(tabId, point) {
  if(!point || !Number.isFinite(point.x) || !Number.isFinite(point.y))return false;
  const target={tabId};
  await chrome.debugger.sendCommand(target,'Input.dispatchMouseEvent',{type:'mouseMoved',x:point.x,y:point.y});
  await chrome.debugger.sendCommand(target,'Input.dispatchMouseEvent',{type:'mousePressed',x:point.x,y:point.y,button:'left',clickCount:1});
  await chrome.debugger.sendCommand(target,'Input.dispatchMouseEvent',{type:'mouseReleased',x:point.x,y:point.y,button:'left',clickCount:1});
  return true;
}

async function clickFrom(tabId, func, args=[]) {
  const [r]=await executePageScript({target:{tabId},func,args});
  return await trustedClick(tabId,r?.result);
}

// Chrome reports a covered, unfocused window as hidden, and YouTube then never
// draws its account button. DevTools focus emulation treats only this owned
// tab as focused; the user's real window focus is not touched.
async function attachOwned(tabId) {
  await chrome.debugger.attach({tabId},'1.3');
  try {await bounded(chrome.debugger.sendCommand({tabId},'Emulation.setFocusEmulationEnabled',{enabled:true}),5000);}
  catch {}
}

async function focusEditor(tabId,label) {
  const target={tabId};
  const selected=await chrome.debugger.sendCommand(target,'Runtime.evaluate',{
    expression:'(()=>{const fields=[...document.querySelectorAll(\'[contenteditable="true"][role="textbox"],input,textarea\')].filter(e=>e.getClientRects().length&&e.getAttribute("aria-label")==='+JSON.stringify(label)+');return fields.length===1?fields[0]:null;})()',
    returnByValue:false
  });
  if(selected.exceptionDetails)throw new Error('Could not resolve the exact metadata editor');
  const objectId=selected.result?.objectId;
  if(!objectId)return false;
  try {
    const {nodeId}=await chrome.debugger.sendCommand(target,'DOM.requestNode',{objectId});
    if(!nodeId)return false;
    await chrome.debugger.sendCommand(target,'DOM.focus',{nodeId});
    const [focused]=await executePageScript({target,world:'MAIN',args:[label],func:label=>{
      const fields=[...document.querySelectorAll('[contenteditable="true"][role="textbox"],input,textarea')]
        .filter(e=>e.getClientRects().length&&e.getAttribute('aria-label')===label);
      return fields.length===1&&document.activeElement===fields[0];
    }});
    return focused?.result===true;
  } finally {await chrome.debugger.sendCommand(target,'Runtime.releaseObject',{objectId}).catch(()=>{});}
}

// Runs in the owned Studio tab. Deliberately supports known labels only and
// refuses ambiguous controls instead of clicking by screen coordinates.
async function pageAction(tabId, action, value, world) {
  const [result] = await executePageScript({
    // YouTube's share dialog uses its page-world DOM compatibility layer.
    // Read only the final public confirmation there; credentials never enter it.
    world: world || (['published','contentPublished'].includes(action) ? 'MAIN' : 'ISOLATED'),
    target: {tabId}, args: [action, value ?? null],
    func: (action, value) => {
      const visible = el => !!el && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
      const text = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      const controls = () => [...document.querySelectorAll('button, ytcp-button, [role="button"], [role="tab"], [role="radio"], tp-yt-paper-radio-button, ytcp-text-menu')].filter(visible);
      const find = names => controls().filter(el => names.includes(el.getAttribute('aria-label')) || names.includes(text(el)));
      const click = names => {
        let found = find(names);
        // Polymer wraps the same inner button: retain the innermost control.
        found = found.filter(el => !found.some(other => other !== el && el.contains(other)));
        if (found.length !== 1) return false;
        if (found[0].disabled || found[0].getAttribute('aria-disabled') === 'true') return false;
        found[0].scrollIntoView({block:'center',inline:'center',behavior:'instant'});
        const r=found[0].getBoundingClientRect();
        return {click:{x:r.x+r.width/2,y:r.y+r.height/2}};
      };
      const identity = () => {
        const home = document.querySelector('a#home-button');
        const href = home?.getAttribute('href') || '';
        return href.match(/\/channel\/(UC[\w-]{22})(?:[/?]|$)/)?.[1] || null;
      };
      if (action === 'identity') return identity();
      if (action === 'click') return click(value);
      if (action === 'openUploadDom') {
        let found=find(['Upload videos']);
        found=found.filter(el=>!found.some(other=>other!==el&&el.contains(other)));
        if(found.length!==1||found[0].disabled||found[0].getAttribute('aria-disabled')==='true')return false;
        found[0].click();
        return true;
      }
      if (action === 'probeUploadState') return {
        source:'page-world DOM',readyState:document.readyState,
        visibility:document.visibilityState,documentFocused:document.hasFocus(),
        uploadButtons:find(['Upload videos']).length,
        fileInputs:document.querySelectorAll('input[type="file"]').length,
        dialogHeadings:[...document.querySelectorAll('[role="dialog"] h1,[role="dialog"] h2')].filter(visible).map(text).slice(0,5)
      };
      if (action === 'fileReady') return !!document.querySelector('input[type="file"]');
      if (action === 'fill') {
        const editors = [...document.querySelectorAll('[contenteditable="true"][role="textbox"],input,textarea')]
          .filter(el => visible(el) && el.getAttribute('aria-label') === value.label);
        if (editors.length !== 1) return false;
        editors[0].scrollIntoView({block:'center',inline:'center',behavior:'instant'});
        const r=editors[0].getBoundingClientRect();
        return {edit:{x:r.x+r.width/2,y:r.y+r.height/2,text:value.text,label:value.label}};
      }
      if (action === 'checks') {
        const nodes = [...document.querySelectorAll('h1,h2,h3,ytcp-video-upload-progress,ytcp-uploads-checks,ytcp-ve,span,div')].filter(visible);
        const labels = nodes.map(text);
        // Studio's own finished-checks line. A claimed video is never published.
        if (labels.includes('Checks complete. Claimed content found.')) return 'claimed';
        return labels.includes('Checks complete. No issues found.') ||
          (labels.includes('Initial check') && nodes.filter(el => text(el) === 'No issues found' && ![...el.children].some(child => text(child) === 'No issues found')).length === 2);
      }
      if (action === 'publicSelected') {
        return controls().some(el => (text(el) === 'Public' || el.getAttribute('aria-label') === 'Public') &&
          (el.getAttribute('aria-checked') === 'true' || el.hasAttribute('checked')));
      }
      if (action === 'visibilityState') {
        const radios=[...document.querySelectorAll('tp-yt-paper-radio-button,[role="radio"]')].filter(visible);
        const heading=[...document.querySelectorAll('h1')].filter(visible).map(text)[0]||'no heading';
        return heading+'; '+(radios.map(r=>text(r).split(' ')[0]+':'+(r.getAttribute('aria-checked')||'?')).join(',')||'no options')+
          '; Public matches:'+find(['Public']).length;
      }
      if (action === 'audienceSelected') {
        return controls().some(el=>(text(el)==="No, it's not made for kids"||el.getAttribute('aria-label')==="No, it's not made for kids")&&
          (el.getAttribute('aria-checked')==='true'||el.hasAttribute('checked')));
      }
      if (action === 'detailsMatch') {
        return Object.entries(value).every(([label,expected])=>{
          const fields=[...document.querySelectorAll('[contenteditable="true"][role="textbox"],input,textarea')]
            .filter(el=>visible(el)&&el.getAttribute('aria-label')===label);
          const norm=s=>(s||'').replace(/[\u200b-\u200d\ufeff]/g,'').replace(/\s+/g,' ').trim();
          return fields.length===1&&norm(fields[0].isContentEditable?fields[0].textContent:fields[0].value)===norm(expected);
        });
      }
      if (action === 'videoLink') return document.querySelector('a#video-link')?.href || '';
      if (action === 'contentPublished') {
        if(identity()!==value.channel_id)return false;
        let id;
        try {
          const u=new URL(value.url);
          if(u.protocol!=='https:'||!['youtube.com','www.youtube.com','youtu.be'].includes(u.hostname))return false;
          id=u.hostname==='youtu.be'?u.pathname.slice(1):u.pathname.startsWith('/shorts/')?u.pathname.slice(8):u.pathname==='/watch'?u.searchParams.get('v'):null;
          if(!id||!/^[\w-]+$/.test(id))return false;
        } catch{return false;}
        const title=value.title.replace(/\s+/g,' ').trim();
        // Studio's Shorts list: one row per video, the exact title link to
        // /video/<id>/edit, and a separate visibility column.
        return [...document.querySelectorAll('ytcp-video-row')].some(row=>{
          const a=row.querySelector('a#video-title');
          if(!a||!visible(a)||text(a)!==title)return false;
          const link=new URL(a.href,location.href);
          if(link.origin!==location.origin||link.pathname!=='/video/'+id+'/edit')return false;
          return text(row.querySelector('.tablecell-visibility')||document.createElement('i'))==='Public';
        });
      }
      if (action === 'published') {
        const heading = [...document.querySelectorAll('ytcp-video-share-dialog #dialog-title,[role="heading"],h1,h2,h3')]
          .some(el => visible(el) && text(el) === 'Video published');
        const link = document.querySelector('a#share-url');
        if (!heading || !link || !visible(link)) return false;
        try {
          const actual = new URL(link.href), expected = new URL(value);
          return actual.origin === expected.origin && actual.pathname === expected.pathname &&
            actual.searchParams.get('v') === expected.searchParams.get('v');
        } catch { return false; }
      }
      throw new Error('Unknown Studio action');
    }
  });
  const response=result?.result;
  if(response?.click)return await trustedClick(tabId,response.click);
  if(response?.edit) {
    // A background-tab coordinate click can miss the editor while still
    // returning successfully. Focus the exact DOM node and verify it before
    // Ctrl+A, so keyboard input cannot act on the page or another editor.
    if(!await focusEditor(tabId,response.edit.label)){lastEdit='editor not focused';return false;}
    await chrome.debugger.sendCommand({tabId},'Input.dispatchKeyEvent',{type:'keyDown',key:'a',code:'KeyA',windowsVirtualKeyCode:65,modifiers:2});
    await chrome.debugger.sendCommand({tabId},'Input.dispatchKeyEvent',{type:'keyUp',key:'a',code:'KeyA',windowsVirtualKeyCode:65,modifiers:2});
    await chrome.debugger.sendCommand({tabId},'Input.insertText',{text:response.edit.text});
    const [read]=await executePageScript({target:{tabId},args:[response.edit.label,response.edit.text],func:(label,expected)=>{
      const norm=s=>(s||'').replace(/[\u200b-\u200d\ufeff]/g,'').replace(/\s+/g,' ').trim();
      const fields=[...document.querySelectorAll('[contenteditable="true"][role="textbox"],input,textarea')].filter(e=>e.getClientRects().length&&e.getAttribute('aria-label')===label);
      if(fields.length!==1)return {ok:false,diag:'editors:'+fields.length};
      const f=fields[0],got=norm(f.isContentEditable?f.textContent:f.value),want=norm(expected);
      if(got===want)return {ok:true};
      let i=0;while(i<got.length&&got[i]===want[i])i++;
      return {ok:false,diag:'read '+got.length+'/'+want.length+' chars, differs at '+i+': '+JSON.stringify(got.slice(i,i+24))+
        ' tags:'+f.querySelectorAll('*').length+' focus:'+(document.activeElement===f)+' '+document.visibilityState+(document.hasFocus()?'+focus':'')};
    }});
    const outcome=read?.result;
    if(outcome?.ok)return true;
    lastEdit=outcome?.diag||'no readback';
    return false;
  }
  return response;
}

// Same exact-editor fill; a failure says what the editor last held.
async function fillField(tabId,label,text,step,seconds) {
  lastEdit='';
  try {return await until(()=>pageAction(tabId,'fill',{label,text}),step,seconds);}
  catch(error) {throw new Error((error.message+(lastEdit?' | '+lastEdit:'')).slice(0,250));}
}

async function until(task, label, seconds=60) {
  const deadline = Date.now() + seconds * 1000;
  while (Date.now() < deadline) {
    const result = await task();
    if (result) return result;
    await pause(1000);
  }
  throw new Error('Stopped at ' + label + '; inspect the Studio tab');
}

async function identity(tabId, expected) {
  await until(async () => {
    const actual = await pageAction(tabId, 'identity');
    if (actual && actual !== expected) throw new Error('Wrong channel signed in; no clip will be posted');
    return actual === expected;
  }, 'channel verification', 45);
}

async function youtubeIdentity(tabId,expected) {
  const [r]=await executePageScript({target:{tabId},args:[expected],func:expected=>
    [...document.querySelectorAll('a')].some(a=>{
      if(!a.getClientRects().length || !(a.getAttribute('aria-label')==='Your channel'||a.closest('#channel-info')))return false;
      try {
        const url=new URL(a.href);
        // YouTube sometimes renders its own channel link with http:// even
        // inside the HTTPS account page. Read its host and ID; never follow it.
        return ['youtube.com','www.youtube.com'].includes(url.hostname) &&
          ['http:','https:'].includes(url.protocol) &&
          url.pathname.replace(/\/$/,'')==='/channel/'+expected;
      } catch {return false;}
    })
  });
  return !!r?.result;
}

function initialUploadUrl(job) {
  if(job.channel_label)return ACCOUNT_PAGE;
  const studio='https://studio.youtube.com/channel/'+job.channel_id;
  if(job.channel_handle)return 'https://www.youtube.com/channel_switcher?next='+encodeURIComponent(studio);
  return studio;
}

// Why the account page had no usable profile button. Records only page state,
// never page text, query strings or account names.
async function accountPageDiagnostic(tabId) {
  try {
    const tab=await chrome.tabs.get(tabId);
    const win=await chrome.windows.get(tab.windowId);
    const [r]=await executePageScript({target:{tabId},func:()=>{
      const a=document.querySelector('#avatar-btn');
      return {host:location.hostname,path:location.pathname,visibility:document.visibilityState,
        focused:document.hasFocus(),ready:document.readyState,avatar:a?(a.getClientRects().length?'shown':'not rendered'):'missing',
        width:innerWidth,height:innerHeight};
    }});
    const d=r?.result||{};
    return `${d.host}${d.path} ${d.visibility}${d.focused?'+focus':''} ${d.ready} avatar:${d.avatar} `+
      `${d.width}x${d.height} win:${win.state}${win.focused?'+focus':''} tab:${tab.active?'active':'inactive'}`;
  } catch(error) {return 'no diagnostic: '+String(error.message).slice(0,40);}
}

async function selectChannel(tabId, job, initialUrl='') {
  if (job.channel_label) {
    // The full account menu includes channels under other signed-in Google
    // accounts; /channel_switcher alone lists only the current Google account.
    if(initialUrl!==ACCOUNT_PAGE)await chrome.tabs.update(tabId,{url:ACCOUNT_PAGE});
    const openMenu=seconds=>until(async()=>{
      return await clickFrom(tabId,()=>{
        const avatar=document.querySelector('#avatar-btn');
        if(!avatar?.getClientRects().length)return false;
        avatar.scrollIntoView({block:'center',inline:'center',behavior:'instant'});
        const r=avatar.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};
      });
    },'YouTube account menu',seconds);
    try {await openMenu(45);}
    catch(error) {
      // Nothing account-specific has happened yet: reload the same page once.
      const before=await accountPageDiagnostic(tabId);
      await chrome.tabs.update(tabId,{url:ACCOUNT_PAGE});
      try {await openMenu(30);}
      catch {throw new Error('Stopped at YouTube account menu; '+before+' | reloaded: '+await accountPageDiagnostic(tabId));}
    }
    await until(async()=>{
      return await clickFrom(tabId,()=>{
        const links=[...document.querySelectorAll('a')].filter(el=>el.getClientRects().length&&(el.innerText||'').trim()==='Switch account');
        if(links.length!==1)return false;links[0].scrollIntoView({block:'center',inline:'center',behavior:'instant'});const r=links[0].getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};
      });
    },'Switch account menu');
    await until(async()=>{
      return await clickFrom(tabId,(label)=>{
        const cards=[...document.querySelectorAll('ytd-account-item-renderer')].filter(el=>el.getClientRects().length);
        const matches=cards.filter(el=>(el.innerText||'').split('\n').some(line=>line.trim()===label));
        if(matches.length!==1)return false;
        const option=matches[0].querySelector('[role="option"]');
        if(!option||option.getAttribute('aria-disabled')==='true')return false;
        option.scrollIntoView({block:'center',inline:'center',behavior:'instant'});
        const r=option.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};
      },[job.channel_label]);
    },'exact signed-in channel name',45);
    await until(()=>youtubeIdentity(tabId,job.channel_id),'selected YouTube channel identity',45);
    await chrome.tabs.update(tabId,{url:'https://studio.youtube.com/channel/'+job.channel_id});
    await identity(tabId,job.channel_id);
    return;
  }
  // A saved handle selects a channel in the ordinary picker, but never proves
  // identity: the exact Studio channel ID is still checked after selection.
  if (job.channel_handle) {
    const picker=initialUploadUrl(job);
    if(initialUrl!==picker)await chrome.tabs.update(tabId,{url:picker});
    await until(async()=>{
      return await clickFrom(tabId,(handle)=>{
        const cards=[...document.querySelectorAll('ytd-account-item-renderer')].filter(el=>el.getClientRects().length);
        const exact=cards.filter(el=>(el.innerText||'').split('\n').some(line=>line.trim().toLowerCase()===handle.toLowerCase()));
        if(exact.length!==1)return false;
        const option=exact[0].querySelector('[role="option"]');
        if(!option||option.getAttribute('aria-disabled')==='true')return false;
        option.scrollIntoView({block:'center',inline:'center',behavior:'instant'});
        const r=option.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};
      },[job.channel_handle]);
    },'signed-in channel picker',45);
  }
  await identity(tabId,job.channel_id);
}

async function openUploadDialog(tabId) {
  if(await pageAction(tabId,'fileReady',null,'MAIN'))return 'existing upload dialog';
  await until(()=>pageAction(tabId,'click',['Upload videos']),'Upload videos button',30);
  try {
    await until(()=>pageAction(tabId,'fileReady'),'empty upload dialog',8);
    return 'trusted mouse';
  } catch(error) {
    if(!String(error.message).startsWith('Stopped at empty upload dialog;'))throw error;
    if(await pageAction(tabId,'fileReady',null,'MAIN'))return 'trusted mouse, page-world confirmation';
    await until(()=>pageAction(tabId,'openUploadDom',null,'MAIN'),'page Upload button',20);
    await until(()=>pageAction(tabId,'fileReady',null,'MAIN'),'page-world empty upload dialog',20);
    return 'page button activation';
  }
}

async function confirmPublication(tabId,job,url) {
  try {
    await until(()=>pageAction(tabId,'published',url),'publication dialog',20);
    return 'publication dialog';
  } catch(error) {
    if(!String(error.message).startsWith('Stopped at publication dialog;'))throw error;
  }
  // The new Studio dialog is not consistently readable. Verify the exact
  // uploaded video in its owner's content list instead of publishing again.
  // Shorts are listed only on the Shorts tab; /content opens the Videos tab.
  await chrome.tabs.update(tabId,{url:'https://studio.youtube.com/channel/'+job.channel_id+'/videos/short'});
  await identity(tabId,job.channel_id);
  await until(()=>pageAction(tabId,'contentPublished',{channel_id:job.channel_id,title:job.title,url}),
    'public video in the correct channel content list',90);
  return 'public content list';
}

// Read-only: the first page of the channel's Shorts list in Studio.
async function readViews(tabId, channelId) {
  await chrome.tabs.update(tabId,{url:'https://studio.youtube.com/channel/'+channelId+'/videos/short'});
  await identity(tabId, channelId);
  return await until(async()=>{
    const [r]=await executePageScript({target:{tabId},func:()=>{
      const rows=[...document.querySelectorAll('ytcp-video-row')];
      if(!rows.length)return false;
      return rows.slice(0,60).map(e=>({
        href:e.querySelector('a#video-title')?.getAttribute('href')||undefined,
        title:e.querySelector('a#video-title')?.getAttribute('aria-label')||undefined,
        description:(e.querySelector('.description')?.innerText||'').slice(0,1000)||undefined,
        views:e.querySelector('.tablecell-views')?.innerText||undefined,
        comments:e.querySelector('.tablecell-comments')?.innerText||undefined,
        visibility:e.querySelector('.tablecell-visibility')?.innerText||undefined
      }));
    }});
    return r?.result;
  },'Studio Shorts list',45);
}

async function reportViews(tabId, job) {
  const rows=await readViews(tabId, job.channel_id);
  const result=await api('/metrics',{job_id:job.id,channel_id:job.channel_id,rows});
  await note('Read views on '+job.account+' ('+(result.saved??0)+' new numbers)');
  return result;
}

// Read-only: each listed post's Studio Analytics (Engagement) page, for how many people stayed
// to watch, average view duration, likes and shares. The bridge picks posts about a day old of
// this channel; a page that never shows its numbers is skipped and asked for again later.
async function readAnalytics(tabId, job) {
  const videos=(job.analytics||[]).filter(v=>/^[\w-]{11}$/.test(v)).slice(0,8);
  const rows=[];
  for(const video of videos) {
    await chrome.tabs.update(tabId,{url:'https://studio.youtube.com/video/'+video+'/analytics/hub_engagement'});
    const page=await until(async()=>{
      const [r]=await executePageScript({target:{tabId},args:[video],func:video=>{
        if(!location.pathname.includes('/video/'+video+'/analytics'))return false;
        const all=document.body.innerText||'';
        const start=all.indexOf('Key metrics');
        if(start<0||!all.includes('Average view duration'))return false;
        // Wait for the stayed-to-watch section itself ("Not enough data" also appears above it).
        const engaged=all.indexOf('How viewers engaged',start);
        if(engaged<0||!/Stayed to watch|Not enough data/.test(all.slice(engaged)))return false;
        // The video's length sits just above "Your video" in the side panel.
        const top=all.slice(0,all.indexOf('Your video')).trim().split('\n');
        return {text:all.slice(start,start+4000),length:(top[top.length-1]||'').trim().slice(0,10)};
      }});
      return r?.result;
    },'Analytics for '+video,30).catch(()=>null);
    if(page)rows.push({video_id:video,...page});
  }
  if(!rows.length)return 0;
  const result=await api('/analytics',{job_id:job.id,channel_id:job.channel_id,rows});
  await note('Read Analytics on '+job.account+' ('+(result.saved??0)+' posts)');
  return result.saved??0;
}

// Read-only views refresh for a channel that has not posted recently.
async function refreshViews(job) {
  const {backgroundUploads = true} = await chrome.storage.local.get('backgroundUploads');
  const initialUrl=initialUploadUrl(job);
  let tab, attached=false, windowId;
  try {
    if(backgroundUploads) {
      const win=await chrome.windows.create({url:initialUrl,type:'normal',state:'normal',focused:false});
      tab=win?.tabs?.[0];windowId=win?.id;await trackWindow(windowId,true);
      if(!tab?.id)throw new Error('Views window did not return its owned tab');
    } else {
      tab=await chrome.tabs.create({url:initialUrl,active:false});
    }
    await note('Reading views on '+job.account);
    await attachOwned(tab.id); attached=true;
    await selectChannel(tab.id,job,initialUrl);
    await reportViews(tab.id,job);
    // Views are saved first; an Analytics problem never fails the views read.
    await readAnalytics(tab.id,job).catch(error=>note(job.account+' Analytics: '+error.message));
  } catch(error) {
    await api('/metrics',{job_id:job.id,channel_id:job.channel_id,failed:true,detail:String(error.message).slice(0,250)}).catch(()=>{});
    await note(job.account+' views: '+error.message);
  } finally {
    if(tab) await closeOwned(tab.id,attached,windowId);
  }
}

async function upload(job) {
  const {backgroundUploads = true} = await chrome.storage.local.get('backgroundUploads');
  const initialUrl=initialUploadUrl(job);
  let tab, attached = false, confirmed = false, posted = false, skipped = false, heartbeat, url = '', failure = '';
  let confirmationMethod='';
  let ownedWindow,windowFocusedDuringUpload=false;
  const focusEvents=[];
  const onWindowFocus=id=>focusEvents.push(id);
  if(backgroundUploads)chrome.windows.onFocusChanged.addListener(onWindowFocus);
  try {
    if(backgroundUploads) {
      ownedWindow=await chrome.windows.create({url:initialUrl,type:'normal',state:'normal',focused:false});
      tab=ownedWindow?.tabs?.[0];await trackWindow(ownedWindow?.id,true);
      if(!tab?.id)throw new Error('Upload window did not return its owned tab');
    } else {
      tab = await chrome.tabs.create({url:initialUrl,active:true});
    }
    await chrome.storage.local.set({activeJob: job.id, activeTab: tab.id});
    await note('Preparing upload on ' + job.account + (backgroundUploads ? ' in an unfocused window' : ''));
    // Active debugger sessions keep the service worker alive through long uploads.
    await attachOwned(tab.id); attached = true;
    heartbeat = setInterval(() => api('/event', {job_id:job.id,event:'heartbeat'}).catch(() => {}), 20000);
    await selectChannel(tab.id,job,initialUrl);
    // The owned tab opens the dashboard, which has a direct Upload videos
    // button. This avoids the Create menu's account-dependent hydration race.
    await openUploadDialog(tab.id);
    await identity(tab.id, job.channel_id);
    // Retry only the start record, and only before any file is sent. The queue
    // treats a repeated start for the same job as the same hold, never a new one.
    for(let attempt=0;;attempt++) {
      try {await api('/event',{job_id:job.id,event:'start',channel_id:job.channel_id});break;}
      catch(error) {
        if(error.permanent||attempt>=2)throw new Error('Local queue did not confirm the upload start; this tab sent no file. '+error.message);
        await pause(2000*(attempt+1));
      }
    }
    const doc = await chrome.debugger.sendCommand({tabId:tab.id},'DOM.getDocument',{depth:0});
    const node = await chrome.debugger.sendCommand({tabId:tab.id},'DOM.querySelector',{nodeId:doc.root.nodeId,selector:'input[type="file"]'});
    if (!node.nodeId) throw new Error('Studio file input missing');
    await chrome.debugger.sendCommand({tabId:tab.id},'DOM.setFileInputFiles',{nodeId:node.nodeId,files:[job.file]});
    await fillField(tab.id,'Add a title that describes your video (type @ to mention a channel)',job.title,'title',120);
    await fillField(tab.id,'Tell viewers about your video (type @ to mention a channel)',job.description,'description',60);
    await until(async()=>{
      if(await pageAction(tab.id,'audienceSelected'))return true;
      await pageAction(tab.id,'click',["No, it's not made for kids"]);
      return await pageAction(tab.id,'audienceSelected');
    },'saved audience choice');
    await until(()=>pageAction(tab.id,'detailsMatch',{
      'Add a title that describes your video (type @ to mention a channel)':job.title,
      'Tell viewers about your video (type @ to mention a channel)':job.description
    }),'saved title and description');
    await until(() => pageAction(tab.id,'click',['Checks','Initial check']),'checks tab');
    if (await until(() => pageAction(tab.id,'checks'),'YouTube checks',600) === 'claimed') {
      // Leave it as Studio's private draft, never publish it, and let the
      // channel continue with its next clip instead of pausing.
      url = await pageAction(tab.id,'videoLink').catch(() => '') || '';
      if (!/^https:\/\/(?:www\.)?(?:youtube\.com\/(?:shorts\/|watch\?v=)|youtu\.be\/)[\w-]+$/.test(url)) url = '';
      skipped = true;
      await queueResult({job_id:job.id,event:'claimed',channel_id:job.channel_id,url});
      await flushResults(3).catch(()=>{});
      await note('Skipped on ' + job.account + ': YouTube found claimed content; left as a private draft');
      return;
    }
    await until(() => pageAction(tab.id,'click',['Visibility']),'visibility tab');
    // A single click can land while the step is still laying out and do nothing.
    // Choosing the Public option publishes nothing; Publish below is separate.
    try {
      await until(async()=>{
        if(await pageAction(tab.id,'publicSelected'))return true;
        await pageAction(tab.id,'click',['Public']);
        return await pageAction(tab.id,'publicSelected');
      },'confirmed public visibility',90);
    } catch(error) {
      const state=await pageAction(tab.id,'visibilityState').catch(()=>null);
      throw new Error((error.message+(state?' | '+state:'')).slice(0,250));
    }
    url = await pageAction(tab.id,'videoLink');
    if (!/^https:\/\/(?:www\.)?(?:youtube\.com\/(?:shorts\/|watch\?v=)|youtu\.be\/)[\w-]+$/.test(url)) throw new Error('Missing publication URL');
    await identity(tab.id, job.channel_id);
    // Stop button takes effect before the irreversible publish action too.
    if (!(await chrome.storage.local.get('enabled')).enabled) throw new Error('Posting stopped before Publish');
    await until(() => pageAction(tab.id,'click',['Publish']),'Publish');
    await note('Waiting for YouTube to confirm publication on ' + job.account);
    confirmationMethod=await confirmPublication(tab.id,job,url);
    confirmed = true;
    await queueResult({job_id:job.id,event:'receipt',channel_id:job.channel_id,url});
    await flushResults(3);
    posted = true;
    await note('Posted on ' + job.account + ': ' + url);
    // Same tab, same verified channel: read its Shorts list once. Never
    // affects the recorded upload result.
    await reportViews(tab.id, job).catch(()=>{});
  } catch (error) {
    failure = String(error.message).slice(0,250);
    if (tab && !url) url = await pageAction(tab.id,'videoLink').catch(() => '') || '';
    if (!/^https:\/\/(?:www\.)?(?:youtube\.com\/(?:shorts\/|watch\?v=)|youtu\.be\/)[\w-]+$/.test(url)) url = '';
    if(!confirmed) {
      await queueResult({job_id:job.id,event:'failed',detail:(failure+(url?' Draft: '+url:'')).slice(0,300)});
      await flushResults(3).catch(()=>{});
    }
    await note(job.account + ': ' + error.message);
  } finally {
    clearInterval(heartbeat);
    if(backgroundUploads) {
      if(ownedWindow) {
        const last=await chrome.windows.get(ownedWindow.id).catch(()=>null);
        windowFocusedDuringUpload=!!ownedWindow.focused||!!last?.focused||focusEvents.includes(ownedWindow.id);
      }
      chrome.windows.onFocusChanged.removeListener(onWindowFocus);
    }
    // Preserve the result before closing our tab, including uncertain drafts.
    // This never clears the ledger hold or causes a failed clip to be retried.
    try {
      const {recentUploads = []} = await chrome.storage.local.get('recentUploads');
      await chrome.storage.local.set({recentUploads:[{
        jobId:job.id, account:job.account, channelId:job.channel_id,
        tabId:tab?.id, windowId:ownedWindow?.id,windowMode:backgroundUploads?'unfocused_window':'visible_tab',
        windowFocusedDuringUpload,url,confirmed,confirmationMethod,recorded:posted,skipped,error:failure,finished:Date.now()
      },...recentUploads].slice(0,30)});
    } finally {
      // Closing/detaching releases MV3's keepalive and may terminate the worker.
      // Persist terminal state first, so the next alarm cannot inherit a busy flag.
      await chrome.storage.local.remove(['activeJob','activeTab']);
      if (tab) await closeOwned(tab.id,attached,ownedWindow?.id);
    }
  }
}

async function tick() {
  if (running) {
    // Checked before any await, so two ticks can never both start.
    if (Date.now()-runningSince < STUCK_AFTER_MS) return;
    runningSince = Date.now();  // Claim the stale check; later ticks wait again.
    // Only an attempt already marked finished (no active job) can be left
    // behind here, e.g. stuck closing its tab. A live upload is never skipped.
    const busy = await chrome.storage.local.get(['activeJob','probeRunning']);
    if (busy.activeJob || busy.probeRunning) return;
    await note('Previous attempt never finished closing its tab; continuing');
  }
  running = true; runningSince = Date.now();
  const mine = ++runId;
  try {
    const {enabled, activeJob} = await chrome.storage.local.get(['enabled','activeJob']);
    if (!enabled) return;
    await ensureAlarm();
    await flushResults(3);
    if(activeJob&&!await recoverFinishedJob(activeJob)) {
      await note('Interrupted upload: inspect its tab before resuming');return;
    }
    if(!activeJob)await sweepOwnedWindows();
    const {job,reason} = await api('/next',{});
    if (job?.kind === 'metrics') await refreshViews(job);
    else if (job) await upload(job);
    else await note(reason);
  } catch(error) { await note(error.message); }
  finally { if (runId === mine) running = false; }  // A stale attempt waking late never clears a newer one.
}

// Explicit no-file diagnostics. Never reserves a queue job or invokes upload().
async function runWindowProbe() {
  const local = await chrome.storage.local.get(['activeJob','probeRunning']);
  if (running || local.activeJob || local.probeRunning) throw new Error('Wait for the current upload or test to finish first.');
  running = true; runningSince = Date.now();
  const mine = ++runId;
  const results=[];
  try {
    await chrome.storage.local.set({enabled:false,probeRunning:true,windowProbeResults:[]});
    const status=await api('/status');
    const allowed=new Set(status.accounts.map(a=>a.channel_id));
    for(const mode of ['inactive_tab','unfocused_window','minimized_window']) {
      let tab,win,attached=false;
      const focusEvents=[];
      const listener=id=>focusEvents.push(id);
      const result={mode,started:Date.now(),stages:[],passed:false,focusStolen:false,closed:false};
      chrome.windows.onFocusChanged.addListener(listener);
      try {
        await note('Testing '+mode.replaceAll('_',' ')+'; no files will be uploaded');
        if(mode==='inactive_tab') {
          tab=await chrome.tabs.create({url:ACCOUNT_PAGE,active:false});
          win=await chrome.windows.get(tab.windowId);
        } else {
          win=await chrome.windows.create({url:ACCOUNT_PAGE,type:'normal',focused:false,
            state:mode==='minimized_window'?'minimized':'normal'});
          tab=win?.tabs?.[0];
          if(!tab?.id)throw new Error('Test window did not return its owned tab');
        }
        await chrome.debugger.attach({tabId:tab.id},'1.3');attached=true;
        if(mode==='minimized_window')await chrome.windows.update(win.id,{state:'minimized',focused:false});
        const snapshot=async()=>{
          const current=await chrome.windows.get(win.id);
          const ownTab=await chrome.tabs.get(tab.id);
          const [dom]=await executePageScript({target:{tabId:tab.id},world:'MAIN',func:()=>({source:'page-world DOM',visibility:document.visibilityState,documentFocused:document.hasFocus()})});
          if(mode!=='inactive_tab'&&(win.focused||current.focused||focusEvents.includes(win.id)))result.focusStolen=true;
          return {windowFocused:current.focused,windowState:current.state,tabActive:ownTab.active,...dom?.result};
        };
        result.initial=await snapshot();
        if(mode==='minimized_window'&&result.initial.windowState!=='minimized')throw new Error('Chrome did not keep the test window minimized');
        await until(()=>clickFrom(tab.id,()=>{
          const el=document.querySelector('#avatar-btn');
          if(!el?.getClientRects().length)return false;
          const r=el.getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2};
        }),'test account menu',20);
        result.stages.push('account menu');
        await until(()=>clickFrom(tab.id,()=>{
          const links=[...document.querySelectorAll('a')].filter(e=>e.getClientRects().length&&(e.innerText||'').trim()==='Switch account');
          if(links.length!==1)return false;
          const r=links[0].getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2};
        }),'test Switch account',20);
        await until(async()=>{
          const [r]=await executePageScript({target:{tabId:tab.id},func:()=>[...document.querySelectorAll('ytd-account-item-renderer')].some(e=>e.getClientRects().length)});
          return r?.result;
        },'test channel list',20);
        result.stages.push('channel list');
        await snapshot();
        // Keep the current channel; this test never selects a different account.
        await chrome.tabs.update(tab.id,{url:'https://studio.youtube.com/'});
        const channel=await until(()=>pageAction(tab.id,'identity'),'test Studio channel',25);
        if(!allowed.has(channel))throw new Error('Current channel is outside the configured uploader accounts; test stopped');
        result.channelId=channel;
        result.studioBefore=await pageAction(tab.id,'probeUploadState',null,'MAIN');
        result.activation=await openUploadDialog(tab.id);
        result.studioAfter=await pageAction(tab.id,'probeUploadState',null,'MAIN');
        result.stages.push('empty upload dialog');
        result.final=await snapshot();
        result.passed=!result.focusStolen;
        if(result.focusStolen)result.error='Test window took focus';
        if(mode==='minimized_window'&&result.final.windowState!=='minimized') {
          result.passed=false;result.error='Test window was restored during the test';
        }
      } catch(error) {
        result.error=String(error.message).slice(0,250);
      } finally {
        if(win&&mode!=='inactive_tab') {
          const current=await chrome.windows.get(win.id).catch(()=>null);
          result.focusStolen ||= !!win.focused||!!current?.focused||focusEvents.includes(win.id);
        }
        chrome.windows.onFocusChanged.removeListener(listener);
        if(attached)await chrome.debugger.detach({tabId:tab.id}).catch(()=>{});
        if(tab) {
          await chrome.tabs.remove(tab.id).catch(()=>{});
          result.closed=!(await chrome.tabs.get(tab.id).catch(()=>null));
        }
        result.finished=Date.now();
        result.passed &&= !result.focusStolen&&result.closed;
        results.push(result);
        await chrome.storage.local.set({windowProbeResults:results});
      }
    }
    await note('Quiet-window tests finished. No files uploaded. Open the extension to see results.');
    return {ok:true,results};
  } finally {
    await chrome.storage.local.set({probeRunning:false});
    if (runId === mine) running=false;
  }
}
async function alarm() {
  await chrome.alarms.create('clip-queue',{periodInMinutes:1});
}
// The minute timer can be lost (e.g. after Chrome restores a profile). Recreate
// it whenever the worker wakes or posting is started, without resetting it.
async function ensureAlarm() {
  try { if(!await chrome.alarms.get('clip-queue')) await alarm(); } catch {}
}
ensureAlarm();
chrome.runtime.onInstalled.addListener(async()=>{
  // Installing/upgrading never enables public posting automatically.
  await chrome.storage.local.set({enabled:false}); await alarm();
});
// Window ids restart with the browser, so old ones could now name the user's windows.
chrome.runtime.onStartup.addListener(async()=>{await chrome.storage.local.set({ownedWindows:[]});await alarm();});
chrome.alarms.onAlarm.addListener(a=>{if(a.name==='clip-queue') tick();});
chrome.runtime.onMessage.addListener((message, sender, reply)=>{
  if (sender.id !== chrome.runtime.id) return;
  (async()=>{
    if(message.type==='probe-windows')return await runWindowProbe();
    if(message.type==='status') return await api('/status');
    if(message.type==='tick') { tick(); return {ok:true}; }
    if(message.type==='resume' && typeof message.account==='string') return await api('/resume',{account:message.account});
    if(message.type==='finish-test') return await api('/finish-test',{confirm:true});
    if(message.type==='bind' && typeof message.handle==='string') {
      const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
      if(!tab?.url?.startsWith('https://studio.youtube.com/'))throw new Error('Open the intended Studio channel in the active tab first.');
      const channel_id=await pageAction(tab.id,'identity');
      if(!channel_id)throw new Error('Studio channel ID could not be verified.');
      return await api('/bind',{channel_id,handle:message.handle});
    }
    if(message.type==='recover') {
      if(running) throw new Error('An upload is still running. Stop posting and wait for it to finish first.');
      const {activeJob}=await chrome.storage.local.get('activeJob');
      if(activeJob) await api('/event',{job_id:activeJob,event:'failed',detail:'Interrupted upload inspected manually; uncertain clip remains held'}).catch(()=>{});
      await chrome.storage.local.remove(['activeJob','activeTab']);
      return {ok:true};
    }
    throw new Error('Unknown command');
  })().then(reply,error=>reply({error:error.message}));
  return true;
});
