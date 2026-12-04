const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
function load({activeJob,alarmExists=true,now=0}={}) {
  const local={enabled:true,pendingResults:[],recentUploads:[],...(activeJob?{activeJob}:{})};
  const calls=[];const noop={addListener(){}};
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){for(const k of keys)delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},
    alarms:{onAlarm:noop,async get(name){calls.push(['alarms.get',name]);return alarmExists?{name}:undefined;},async create(name){calls.push(['alarms.create',name]);alarmExists=true;}}};
  const clock={now};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval,clearInterval,calls,
    Date:{now:()=>clock.now}});
  vm.runInContext(source+`
    api=async(path,data)=>{calls.push([path,data]);if(path==='/next')return{job:null,reason:'Waiting'};return{ok:true};};
    globalThis.subject={tick,setBusy(since){running=true;runningSince=since;},isBusy:()=>running};
  `,context);
  return{local,calls,clock,subject:context.subject};
}
(async()=>{
  // Missing minute timer is recreated when the worker wakes.
  let r=load({alarmExists:false});
  await new Promise(res=>setImmediate(res));
  assert(r.calls.some(c=>c[0]==='alarms.create'));
  console.log('PASS a lost minute timer is recreated when the worker wakes');

  // Existing timer is left alone (not reset every tick).
  r=load({alarmExists:true});
  await r.subject.tick();
  assert(!r.calls.some(c=>c[0]==='alarms.create'));assert(r.calls.some(c=>c[0]==='/next'));
  console.log('PASS an existing timer is not reset');

  // Recently busy: tick waits.
  r=load({now:5*60*1000});r.subject.setBusy(0);
  await r.subject.tick();
  assert(!r.calls.some(c=>c[0]==='/next'));
  console.log('PASS a recent attempt is never skipped');

  // Stuck after finishing (no active job) for over 10 minutes: tick continues.
  r=load({now:11*60*1000});r.subject.setBusy(0);
  await r.subject.tick();
  assert(r.calls.some(c=>c[0]==='/next'));assert(!r.subject.isBusy());
  console.log('PASS an attempt frozen while closing its tab no longer stops posting');

  // Stuck with a live upload recorded: never bypassed, however old.
  r=load({now:60*60*1000,activeJob:'live-job'});r.subject.setBusy(0);
  await r.subject.tick();
  assert(!r.calls.some(c=>c[0]==='/next'||c[0]==='/job-status'));
  console.log('PASS an unfinished upload is never bypassed');
})().catch(e=>{console.error(e);process.exitCode=1;});
