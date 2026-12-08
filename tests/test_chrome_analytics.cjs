const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const job={id:'views-1',kind:'metrics',account:'couriway',channel_id:'UC'+'a'.repeat(22),channel_label:'C',
  analytics:['abcdefghijk','not a video','bbbbbbbbbbb']};
function load({pageFor=()=>({text:'Key metrics...',length:'0:36'}),analyticsFails=false}={}) {
  const local={enabled:true,pendingResults:[],recentUploads:[],backgroundUploads:true};
  const calls=[];const noop={addListener(){},removeListener(){}};
  let url='';
  const chrome={storage:{local:{async get(){return{...local};},async set(v){Object.assign(local,v);},async remove(keys){for(const k of [].concat(keys))delete local[k];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    windows:{async create(){return{id:3,tabs:[{id:9}]};}},
    tabs:{async remove(id){calls.push(['close',id]);},async update(t,o){url=o.url;calls.push(['go',o.url]);}},
    debugger:{async attach(){},async detach(){},async sendCommand(){return{};}}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval,clearInterval,
    Date:{now:(()=>{let t=0;return()=>(t+=1000);})()},calls,job,pageFor,analyticsFails,getUrl:()=>url});
  vm.runInContext(source+`
    api=async(path,data)=>{calls.push([path,data]);if(path==='/next')return{job};
      if(path==='/analytics'){if(analyticsFails)throw new Error('queue said no');return{ok:true,saved:data.rows.length};}
      return{ok:true,saved:1};};
    selectChannel=async()=>{};readViews=async()=>[];
    executePageScript=async({args})=>[{result:pageFor(args&&args[0],getUrl())}];
    globalThis.subject={tick};
  `,context);
  return{calls,local,subject:context.subject};
}
(async()=>{
  let r=load();
  await r.subject.tick();
  const views=r.calls.findIndex(c=>c[0]==='/metrics');
  const sent=r.calls.findIndex(c=>c[0]==='/analytics');
  assert(views>=0&&sent>views);  // Views are saved before Analytics are read.
  const body=r.calls[sent][1];
  assert.equal(body.channel_id,job.channel_id);
  assert.equal(JSON.stringify(body.rows.map(x=>x.video_id)),'["abcdefghijk","bbbbbbbbbbb"]');
  assert.equal(body.rows[0].length,'0:36');
  assert(r.calls.some(c=>c[0]==='go'&&c[1]==='https://studio.youtube.com/video/abcdefghijk/analytics/hub_engagement'));
  assert(!r.calls.some(c=>c[0]==='go'&&/not a video/.test(c[1])));
  assert(!r.calls.some(c=>c[0]==='/event'));
  console.log('PASS a views refresh then reads each listed post\'s Analytics page and sends them for that channel');

  r=load({pageFor:video=>video==='abcdefghijk'?false:{text:'Key metrics',length:'0:20'}});
  await r.subject.tick();
  assert.equal(JSON.stringify(r.calls.find(c=>c[0]==='/analytics')[1].rows.map(x=>x.video_id)),'["bbbbbbbbbbb"]');
  console.log('PASS a page that never shows its numbers is skipped, the rest are still sent');

  r=load({analyticsFails:true});
  await r.subject.tick();
  const failed=r.calls.find(c=>c[0]==='/metrics'&&c[1].failed);
  assert(!failed);  // The views read still counts as done.
  assert(r.calls.some(c=>c[0]==='close'));
  console.log('PASS an Analytics problem never fails the views read, and the window still closes');
})().catch(e=>{console.error(e);process.exitCode=1;});
