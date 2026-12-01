const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
async function scenario({terminal=true,pending=[],offline=false}={}) {
  const local={enabled:true,activeJob:'old-job',activeTab:77,pendingResults:pending,recentUploads:[{jobId:'old-job',recorded:false}]};
  const calls=[];const noop={addListener(){}};
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){calls.push(['remove',keys]);for(const k of keys)delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval,clearInterval,calls,terminal,offline});
  vm.runInContext(source+`
    api=async(path,data)=>{
      calls.push([path,data]);
      if(offline)throw Error('Connection lost');
      if(path==='/job-status')return{terminal};
      if(path==='/next')return{job:null,reason:'Waiting'};
      return{ok:true};
    };
    globalThis.subject={tick};
  `,context);
  await context.subject.tick();
  return{local,calls};
}
(async()=>{
  let r=await scenario();
  assert(!r.local.activeJob);assert(r.calls.some(c=>c[0]==='/next'));
  console.log('PASS terminal failed job clears only local busy flag and lets other accounts continue');
  r=await scenario({terminal:false});
  assert.equal(r.local.activeJob,'old-job');assert(!r.calls.some(c=>c[0]==='/next'));
  console.log('PASS a genuinely unfinished upload remains blocked for inspection');
  r=await scenario({pending:[{job_id:'old-job',event:'receipt',channel_id:'channel',url:'https://youtube.com/shorts/abc'}]});
  assert.equal(r.calls[0][0],'/event');assert.equal(r.calls[0][1].event,'receipt');
  assert.equal(r.local.pendingResults.length,0);assert(r.local.recentUploads[0].recorded);
  assert(r.calls.some(c=>c[0]==='/next'));
  console.log('PASS persisted receipt is acknowledged before selecting another video');
  r=await scenario({offline:true,pending:[{job_id:'old-job',event:'receipt'}]});
  assert.equal(r.local.pendingResults.length,1);assert(!r.calls.some(c=>c[0]==='/next'));
  assert.equal(r.local.activeJob,'old-job');
  console.log('PASS offline receipt remains durable; no file is uploaded or published again');
})().catch(e=>{console.error(e);process.exitCode=1;});
