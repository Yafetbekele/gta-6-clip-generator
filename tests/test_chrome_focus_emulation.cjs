const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
function load(sendCommand) {
  const calls=[];const noop={addListener(){}};
  const chrome={storage:{local:{async get(){return{};},async set(){}}},runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},
    alarms:{onAlarm:noop,async get(){return{};}},
    debugger:{async attach(t,v){calls.push(['attach',t.tabId,v]);},sendCommand:sendCommand&&(async(t,m,p)=>{calls.push([m,t.tabId,p]);return sendCommand(m);})}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval});
  vm.runInContext(source+`globalThis.subject={attachOwned};`,context);
  return{calls,subject:context.subject};
}
(async()=>{
  let r=load(()=>({}));
  await r.subject.attachOwned(7);
  assert.deepEqual(r.calls.map(c=>c[0]),['attach','Emulation.setFocusEmulationEnabled']);
  assert.equal(r.calls[1][1],7);assert.equal(r.calls[1][2].enabled,true);
  console.log('PASS the owned upload tab is attached and treated as focused, so a covered window still renders');

  r=load(()=>{throw new Error('not supported');});
  await r.subject.attachOwned(7);
  r=load(null);
  await r.subject.attachOwned(7);
  console.log('PASS an older Chrome without focus emulation still attaches and continues');
})().catch(e=>{console.error(e);process.exitCode=1;});
