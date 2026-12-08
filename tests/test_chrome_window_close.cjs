const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
// A Studio tab with a leave prompt: closing it only works once the prompt is accepted.
function load({prompt=true,removeWorks=true}={}) {
  const local={ownedWindows:[]};
  const open=new Map();  // tabId -> windowId
  const listeners=[];const calls=[];const noop={addListener(){},removeListener(){}};
  let waiting=null;
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(){}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    windows:{async get(id,o){const t=[...open].find(([,w])=>w===id);if(!t)throw new Error('gone');return{id,tabs:[{id:t[0],url:'https://studio.youtube.com/channel/UC'}]};},
      async remove(id){calls.push(['windows.remove',id]);for(const [t,w] of open)if(w===id&&!prompt)open.delete(t);}},
    tabs:{async get(id){if(!open.has(id))throw new Error('No tab');return{id};},
      async remove(id){calls.push(['tabs.remove',id]);if(!removeWorks)return;
        if(prompt){waiting=id;listeners.forEach(f=>f({tabId:id},'Page.javascriptDialogOpening',{type:'beforeunload'}));return;}
        open.delete(id);}},
    debugger:{onEvent:{addListener(f){listeners.push(f);},removeListener(f){listeners.splice(listeners.indexOf(f),1);}},
      async attach(t){calls.push(['attach',t.tabId]);},async detach(){},
      async sendCommand(t,m,p){calls.push([m,p]);if(m==='Page.handleJavaScriptDialog'&&p.accept&&waiting===t.tabId)open.delete(t.tabId);return{};}}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval:()=>1,clearInterval,Date});
  vm.runInContext(source+`;note=async()=>{};globalThis.subject={closeOwned,sweepOwnedWindows,trackWindow};`,context);
  return{open,calls,local,subject:context.subject};
}
(async()=>{
  let r=load();
  r.open.set(9,3);await r.subject.trackWindow(3,true);
  assert.equal(await r.subject.closeOwned(9,true,3),true);
  assert(!r.open.has(9));
  assert(r.calls.some(c=>c[0]==='Page.handleJavaScriptDialog'&&c[1].accept));
  assert.deepEqual(r.local.ownedWindows,[]);
  console.log('PASS a "Leave site?" prompt on a stopped upload is accepted and the window closes');

  r=load({prompt:false,removeWorks:false});
  r.open.set(9,3);
  assert.equal(await r.subject.closeOwned(9,false,3),true);
  assert(r.calls.some(c=>c[0]==='windows.remove'&&c[1]===3));
  console.log('PASS if closing the tab does nothing, the window itself is closed');

  r=load();
  r.open.set(9,3);r.open.set(20,7);
  await r.subject.trackWindow(3,true);await r.subject.trackWindow(5,true);
  await r.subject.sweepOwnedWindows();
  assert(!r.open.has(9));assert(r.open.has(20));  // Window 7 was never ours.
  assert.deepEqual(r.local.ownedWindows,[]);
  console.log('PASS the idle sweep closes only windows the uploader opened and forgets ones already gone');
})().catch(e=>{console.error(e);process.exitCode=1;});
