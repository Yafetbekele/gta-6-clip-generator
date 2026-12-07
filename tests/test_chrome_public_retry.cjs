const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const job={id:'job-1',account:'minecraft',channel_id:'UC'+'a'.repeat(22),title:'T | @x',description:'D',file:'C:/clip.mp4'};
// selectAfter: how many Public clicks it takes before the option shows as selected (Infinity = never).
function load(selectAfter) {
  const local={enabled:true,pendingResults:[],recentUploads:[]};
  const calls=[];const noop={addListener(){},removeListener(){}};
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){for(const k of keys)delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    windows:{onFocusChanged:noop,async create(){return{id:3,tabs:[{id:9}]};},async get(){return{focused:false};}},
    tabs:{async remove(){}},
    debugger:{async attach(){},async detach(){},async sendCommand(t,m){if(m==='DOM.getDocument')return{root:{nodeId:1}};if(m==='DOM.querySelector')return{nodeId:2};return{};}}};
  let clock=0;
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval:()=>1,clearInterval,
    Date:{now:()=>(clock+=1000)},calls,selectAfter});
  vm.runInContext(source+`
    api=async(path,data)=>{calls.push([path,data]);return{ok:true};};
    selectChannel=async()=>{};identity=async()=>{};fillField=async()=>true;
    let publicClicks=0;
    pageAction=async(tabId,action,value)=>{
      calls.push(['page',action,value]);
      if(action==='click'&&(value||[]).includes('Public'))publicClicks++;
      if(action==='publicSelected')return publicClicks>=selectAfter;
      if(action==='visibilityState')return 'Visibility; Private:false,Unlisted:false,Public:false; Public matches:1';
      if(action==='videoLink')return 'https://youtube.com/shorts/abcdefghijk';
      return true;
    };
    confirmPublication=async()=>'publication dialog';reportViews=async()=>{};
    globalThis.subject={upload};
  `,context);
  return{calls,subject:context.subject};
}
const clicks=r=>r.calls.filter(c=>c[0]==='page'&&c[1]==='click'&&(c[2]||[]).includes('Public')).length;
const published=r=>r.calls.some(c=>c[0]==='page'&&c[1]==='click'&&(c[2]||[]).includes('Publish'));
(async()=>{
  let r=load(2);
  await r.subject.upload(job);
  assert.equal(clicks(r),2);assert(published(r));
  assert(!r.calls.some(c=>c[0]==='/event'&&c[1].event==='failed'));
  console.log('PASS a Public click that did not take is retried, then the upload publishes');

  r=load(1);
  await r.subject.upload(job);
  assert.equal(clicks(r),1);
  console.log('PASS when the first click works, Public is clicked once');

  r=load(Infinity);
  await r.subject.upload(job);
  assert(!published(r));
  const failed=r.calls.find(c=>c[0]==='/event'&&c[1].event==='failed');
  assert.match(failed[1].detail,/^Stopped at confirmed public visibility; inspect the Studio tab \| Visibility; Private:false,Unlisted:false,Public:false; Public matches:1/);
  console.log('PASS if Public never shows selected, nothing is published and the stop says what the step showed');
})().catch(e=>{console.error(e);process.exitCode=1;});
