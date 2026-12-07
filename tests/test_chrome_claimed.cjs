const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const job={id:'job-1',account:'lacy',channel_id:'UC'+'a'.repeat(22),title:'T | @x',description:'D',file:'C:/clip.mp4'};
function load(checks) {
  const local={enabled:true,pendingResults:[],recentUploads:[]};
  const calls=[];const noop={addListener(){},removeListener(){}};
  const chrome={storage:{local:{async get(k){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){for(const k of keys)delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    windows:{onFocusChanged:noop,async create(){return{id:3,tabs:[{id:9}]};},async get(){return{focused:false};}},
    tabs:{async remove(id){calls.push(['close',id]);}},
    debugger:{async attach(){},async detach(){},async sendCommand(t,m){if(m==='DOM.getDocument')return{root:{nodeId:1}};if(m==='DOM.querySelector')return{nodeId:2};return{};}}};
  const elements=[];
  const document={querySelectorAll:()=>elements};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval:()=>1,clearInterval,
    document,getComputedStyle:()=>({visibility:'visible'}),calls,checks,elements});
  vm.runInContext(source+`
    api=async(path,data)=>{calls.push([path,data]);return{ok:true};};
    selectChannel=async()=>{};identity=async()=>{};fillField=async()=>true;
    pageAction=async(tabId,action,value)=>{
      calls.push(['page',action,value]);
      if(action==='checks')return checks;
      if(action==='videoLink')return 'https://youtube.com/shorts/abcdefghijk';
      return true;
    };
    confirmPublication=async()=>'publication dialog';reportViews=async()=>{};
    globalThis.subject={upload};
  `,context);
  return{calls,local,subject:context.subject,context};
}
(async()=>{
  // The page check itself: Studio's finished line decides, nothing else.
  const page=vm.createContext({chrome:{scripting:{async executeScript({func,args}){return[{result:func(...args)}];}},
    runtime:{onInstalled:{addListener(){}},onStartup:{addListener(){}},onMessage:{addListener(){}}},alarms:{onAlarm:{addListener(){}},async get(){return{};}},storage:{local:{async get(){return{};}}}},
    console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval,getComputedStyle:()=>({visibility:'visible'}),
    document:{querySelectorAll:()=>page.nodes}});
  vm.runInContext(source+'\nglobalThis.subject={pageAction};',page);
  const node=t=>({innerText:t,textContent:t,children:[],getClientRects:()=>[{}]});
  page.nodes=[node('Checks complete. Claimed content found.')];
  assert.equal(await page.subject.pageAction(9,'checks'),'claimed');
  page.nodes=[node('Checks complete. No issues found.')];
  assert.equal(await page.subject.pageAction(9,'checks'),true);
  page.nodes=[node('Checking...')];
  assert.equal(await page.subject.pageAction(9,'checks'),false);
  console.log('PASS Studio\'s "Claimed content found" line is recognised; unfinished checks are not');

  let r=load('claimed');
  await r.subject.upload(job);
  const actions=r.calls.filter(c=>c[0]==='page').map(c=>c[1]);
  assert(!actions.includes('click')||!r.calls.some(c=>c[0]==='page'&&c[1]==='click'&&String(c[2]).includes('Publish')));
  assert(!r.calls.some(c=>c[0]==='page'&&c[1]==='click'&&(c[2]||[]).includes('Public')));
  const sent=r.calls.find(c=>c[0]==='/event'&&c[1].event==='claimed');
  assert(sent,'claimed result reported');assert.equal(sent[1].channel_id,job.channel_id);assert.equal(sent[1].url,'https://youtube.com/shorts/abcdefghijk');
  assert(!r.calls.some(c=>c[0]==='/event'&&c[1].event==='failed'));
  assert(r.calls.some(c=>c[0]==='close'));
  assert.equal(r.local.recentUploads[0].skipped,true);
  console.log('PASS a claimed video is never set Public or published, is reported as skipped (not failed), and its window closes');

  r=load(true);
  await r.subject.upload(job);
  assert(r.calls.some(c=>c[0]==='page'&&c[1]==='click'&&(c[2]||[]).includes('Publish')));
  assert(!r.calls.some(c=>c[0]==='/event'&&c[1].event==='claimed'));
  console.log('PASS clean checks still go on to publish as before');
})().catch(e=>{console.error(e);process.exitCode=1;});
