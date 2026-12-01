const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
async function scenario({failMenu=false,stealFocus=false,activeJob,fileMode='normal'}={}) {
  const local={enabled:true,activeJob},calls=[],listeners=new Set(),tabs=new Map([[999,{id:999,windowId:1,active:true}]]),wins=new Map([[1,{id:1,focused:true,state:'normal'}]]);
  let next=10;
  const noop={addListener(){}};
  const chrome={
    tabs:{
      async create(options){calls.push(['tab',options]);const t={id:++next,windowId:1,active:options.active};tabs.set(t.id,t);return t;},
      async get(id){if(!tabs.has(id))throw Error('Tab gone');return tabs.get(id);},
      async update(id,options){calls.push(['update',options]);return tabs.get(id);},
      async remove(id){calls.push(['remove',id]);tabs.delete(id);}
    },
    windows:{
      onFocusChanged:{addListener(fn){listeners.add(fn);},removeListener(fn){listeners.delete(fn);}},
      async get(id){return wins.get(id);},
      async update(id,options){calls.push(['windowUpdate',options]);Object.assign(wins.get(id),options);return wins.get(id);},
      async create(options){calls.push(['window',options]);const id=++next,t={id:++next,windowId:id,active:true};tabs.set(t.id,t);const win={id,focused:stealFocus,state:options.state,tabs:[t]};wins.set(id,win);if(stealFocus)for(const fn of listeners)fn(id);return win;}
    },
    debugger:{async attach(){},async detach(){},async sendCommand(...args){calls.push(['cdp',...args]);}},
    scripting:{async executeScript({func,args=[]}){return[{result:func(...args)}];}},
    storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}
  };
  const document={visibilityState:'hidden',hasFocus:()=>false,querySelectorAll:()=>[{getClientRects:()=>[{}]}]};
  const context=vm.createContext({chrome,document,console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval,calls,failMenu,fileMode});
  vm.runInContext(source+`
    api=async(path)=>{calls.push(['api',path]);return{accounts:[{channel_id:'UC'+'a'.repeat(22)}]};};
    clickFrom=async()=>{if(failMenu)throw Error('Menu unavailable');return true;};
    const domActivated=new Set(),mouseActivated=new Set();
    pageAction=async(tab,action,value,world)=>{
      calls.push(['action',action,world]);
      if(action==='identity')return 'UC'+'a'.repeat(22);
      if(action==='click'){mouseActivated.add(tab);return true;}
      if(action==='openUploadDom'){domActivated.add(tab);return true;}
      if(action==='fileReady'&&fileMode==='permission')throw Error('Permission denied');
      if(action==='fileReady'&&fileMode==='page-read')return world==='MAIN'&&mouseActivated.has(tab);
      if(action==='fileReady'&&fileMode==='dom')return world==='MAIN'&&domActivated.has(tab);
      if(action==='fileReady')return mouseActivated.has(tab);
      return true;
    };
    until=async(task,label)=>{const result=await task();if(!result)throw Error('Stopped at '+label+'; inspect the Studio tab');return result;};
    globalThis.probe=runWindowProbe;
  `,context);
  return {context,local,calls,listeners,tabs};
}
(async()=>{
  let s=await scenario();let r=await s.context.probe();
  assert.equal(r.results.length,3);assert(r.results.every(r=>r.passed&&r.closed&&!r.focusStolen));
  assert.equal(s.calls.filter(c=>c[0]==='tab')[0][1].active,false);
  const options=s.calls.filter(c=>c[0]==='window').map(c=>c[1]);
  assert(options.every(o=>o.focused===false));assert.deepEqual(options.map(o=>o.state),['normal','minimized']);
  assert.deepEqual(s.calls.filter(c=>c[0]==='api').map(c=>c[1]),['/status']);
  assert(!s.calls.some(c=>c[0]==='cdp'));
  assert(s.tabs.has(999));assert.equal(s.tabs.size,1);assert.equal(s.listeners.size,0);
  assert.equal(s.local.enabled,false);assert.equal(s.local.probeRunning,false);
  console.log('PASS three no-file probes compare inactive/unfocused/minimized; close only owned tabs and never reserve a post');

  s=await scenario({failMenu:true});r=await s.context.probe();
  assert(r.results.every(r=>!r.passed&&r.closed&&r.error==='Menu unavailable'));
  assert.equal(s.tabs.size,1);assert.equal(s.listeners.size,0);
  console.log('PASS failed menu probes save errors and clean up test tabs');

  s=await scenario({stealFocus:true});r=await s.context.probe();
  assert(r.results.filter(r=>r.mode!=='inactive_tab').every(r=>r.focusStolen&&!r.passed));
  console.log('PASS unexpected focus events prevent claiming quiet-window success');

  s=await scenario({fileMode:'page-read'});r=await s.context.probe();
  assert(r.results.every(r=>r.passed&&r.activation==='trusted mouse, page-world confirmation'));
  assert(!s.calls.some(c=>c[0]==='action'&&c[1]==='openUploadDom'));
  console.log('PASS a page-world dialog read prevents clicking an already-open upload dialog again');

  s=await scenario({fileMode:'dom'});r=await s.context.probe();
  assert(r.results.every(r=>r.passed&&r.activation==='page button activation'));
  assert(s.calls.some(c=>c[0]==='action'&&c[1]==='openUploadDom'));
  assert.deepEqual(s.calls.filter(c=>c[0]==='api').map(c=>c[1]),['/status']);
  console.log('PASS alternate button activation remains a no-file diagnostic');

  s=await scenario({fileMode:'permission'});r=await s.context.probe();
  assert(r.results.every(r=>!r.passed&&r.error==='Permission denied'));
  assert(!s.calls.some(c=>c[0]==='action'&&c[1]==='openUploadDom'));
  console.log('PASS alternative activation is not attempted after a permission error');

  s=await scenario({activeJob:'live-upload'});
  await assert.rejects(s.context.probe(),/current upload/);assert.equal(s.calls.length,0);
  console.log('PASS diagnostics cannot interrupt an active upload');
})().catch(e=>{console.error(e);process.exitCode=1;});
