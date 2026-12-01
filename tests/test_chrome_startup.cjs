const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const calls=[],noop={addListener(){}};
const chrome={tabs:{async update(id,options){calls.push(options.url);}},runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}};
const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval});
vm.runInContext(source+`
  clickFrom=async()=>true;youtubeIdentity=async()=>true;identity=async()=>{};
  until=async(task)=>{if(!await task())throw Error('Not ready');};
  globalThis.subject={initialUploadUrl,selectChannel};
`,context);
(async()=>{
  const job={channel_id:'UC'+'a'.repeat(22),channel_label:'Test channel'};
  const first=context.subject.initialUploadUrl(job);
  assert.equal(first,'https://www.youtube.com/account');
  await context.subject.selectChannel(77,job,first);
  assert.deepEqual(calls,['https://studio.youtube.com/channel/'+job.channel_id]);
  console.log('PASS a newly-created account-page window is not immediately navigated again; Studio opens only after selection');
  calls.length=0;
  await context.subject.selectChannel(77,job);
  assert.deepEqual(calls,['https://www.youtube.com/account','https://studio.youtube.com/channel/'+job.channel_id]);
  console.log('PASS selecting from an existing different page still navigates to the account picker');
})().catch(e=>{console.error(e);process.exitCode=1;});
