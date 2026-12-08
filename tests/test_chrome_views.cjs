const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const job={id:'views-1',kind:'metrics',account:'gta6-2',channel_id:'UC'+'a'.repeat(22),channel_label:'GTA 6 Clips 2'};
function load({selectFails=false}={}) {
  const local={enabled:true,pendingResults:[],recentUploads:[],backgroundUploads:true};
  const calls=[];const noop={addListener(){}};
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){for(const k of keys)delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    windows:{async create(o){calls.push(['window',o.focused]);return{id:3,tabs:[{id:9}]};}},
    tabs:{async remove(id){calls.push(['close',id]);},async update(){} },
    debugger:{async attach(){calls.push(['attach']);},async detach(){calls.push(['detach']);}}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval,clearInterval,calls,job,selectFails});
  vm.runInContext(source+`
    api=async(path,data)=>{calls.push([path,data]);if(path==='/next')return{job};if(path==='/metrics')return{ok:true,saved:2};return{ok:true};};
    selectChannel=async()=>{calls.push(['select']);if(selectFails)throw new Error('Stopped at YouTube account menu');};
    readViews=async()=>[{href:'/video/abcdefghijk/edit',views:'1,234'}];
    upload=async()=>{calls.push(['UPLOAD']);};
    globalThis.subject={tick};
  `,context);
  return{calls,local,subject:context.subject};
}
(async()=>{
  let r=load();
  await r.subject.tick();
  const sent=r.calls.find(c=>c[0]==='/metrics');
  assert.equal(sent[1].job_id,'views-1');assert.equal(sent[1].channel_id,job.channel_id);assert.equal(sent[1].rows.length,1);
  assert(!r.calls.some(c=>c[0]==='UPLOAD'||c[0]==='/event'));
  assert.equal(r.calls.find(c=>c[0]==='window')[1],false);
  assert(r.calls.some(c=>c[0]==='close'));  // Closing our tab also ends the debugger session.
  assert(!r.local.activeJob);
  console.log('PASS a views refresh selects the channel, reads its list, reports it and closes its own unfocused window; no upload or event');

  r=load({selectFails:true});
  await r.subject.tick();
  const failed=r.calls.find(c=>c[0]==='/metrics');
  assert.equal(failed[1].failed,true);assert.match(failed[1].detail,/account menu/);
  assert(!r.calls.some(c=>c[0]==='UPLOAD'||c[0]==='/event'));
  assert(r.calls.some(c=>c[0]==='close'));
  console.log('PASS a failed views refresh is reported as a views failure only and never pauses posting');
})().catch(e=>{console.error(e);process.exitCode=1;});
