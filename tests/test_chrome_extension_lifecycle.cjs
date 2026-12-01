const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
async function scenario({background, failAt, lostReceipt, createFailure,focused=false,channel_label='Test channel',channel_handle}={}) {
  const local={enabled:true,recentUploads:[],backgroundUploads:background};
  if(background===undefined)delete local.backgroundUploads;
  const calls=[],events=[],noop={addListener(){}};
  const chrome={
    tabs:{async create(options){calls.push(['create',options]);if(createFailure)throw Error('No window');return{id:77};},async remove(id){assert(!local.activeJob,'Busy flag must be cleared before closing the last debugger tab');calls.push(['remove',id]);}},
    windows:{onFocusChanged:{addListener(){},removeListener(){}},async create(options){calls.push(['window',options]);if(createFailure)throw Error('No window');return{id:88,focused,tabs:[{id:77,active:true}]};},async get(){return{id:88,focused};}},
    debugger:{async attach(){},async detach(target){calls.push(['detach',target]);},async sendCommand(target,method){if(method==='DOM.getDocument')return{root:{nodeId:1}};if(method==='DOM.querySelector')return{nodeId:2};return{};}},
    storage:{local:{async get(){return{...local};},async set(update){Object.assign(local,update);},async remove(keys){for(const key of keys)delete local[key];}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}
  };
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout,clearTimeout,
    setInterval:()=>1,clearInterval(){},events,failAt,lostReceipt});
  vm.runInContext(source+`
    selectChannel=async()=>{};
    identity=async()=>{};
    pageAction=async(tab,action)=>{
      if(action===failAt)throw Error('Studio interrupted');
      if(action==='videoLink')return 'https://youtube.com/shorts/example123';
      return true;
    };
    api=async(path,data)=>{events.push(data);if(lostReceipt&&data.event==='receipt')throw Error('Receipt lost');return{ok:true};};
    globalThis.run=upload;
  `,context);
  await context.run({id:'job',account:'test',channel_id:'UC'+'a'.repeat(22),file:'clip.mp4',title:'Title',description:'Credit',channel_label,channel_handle});
  return{local,calls,events};
}
(async()=>{
  let r=await scenario();
  assert.equal(r.calls[0][0],'window');assert.equal(r.calls[0][1].focused,false);assert.equal(r.calls[0][1].state,'normal');
  assert.equal(r.calls[0][1].url,'https://www.youtube.com/account');
  assert.deepEqual(r.calls.filter(c=>c[0]==='remove'),[['remove',77]]);
  assert(r.local.recentUploads[0].confirmed&&r.local.recentUploads[0].recorded);
  assert.equal(r.local.recentUploads[0].windowMode,'unfocused_window');
  assert.equal(r.local.recentUploads[0].windowFocusedDuringUpload,false);
  assert(!r.local.activeJob&&!r.local.activeTab);
  console.log('PASS unfocused normal window is default; confirmed post records focus status and closes only its owned tab');

  r=await scenario({background:false});assert.equal(r.calls[0][1].active,true);
  console.log('PASS visible mode remains available');

  r=await scenario({channel_label:'',channel_handle:'@test'});
  assert(r.calls[0][1].url.startsWith('https://www.youtube.com/channel_switcher?next='));
  r=await scenario({channel_label:'',channel_handle:''});
  assert.equal(r.calls[0][1].url,'https://studio.youtube.com/channel/UC'+'a'.repeat(22));
  console.log('PASS initial destination matches the configured account-selection method');

  r=await scenario({focused:true});
  assert.equal(r.local.recentUploads[0].windowFocusedDuringUpload,true);
  console.log('PASS unexpected window focus is recorded rather than claiming a quiet upload');

  r=await scenario({failAt:'fill'});
  assert(r.events.some(e=>e.event==='failed'));
  assert(!r.events.some(e=>e.event==='receipt'));
  assert.equal(r.local.recentUploads[0].url,'https://youtube.com/shorts/example123');
  assert.equal(r.local.recentUploads[0].confirmed,false);
  assert.deepEqual(r.calls.filter(c=>c[0]==='remove'),[['remove',77]]);
  console.log('PASS interrupted draft link and failure survive closing its owned tab; no repost');

  r=await scenario({lostReceipt:true});
  assert.equal(r.local.recentUploads[0].confirmed,true);
  assert.equal(r.local.recentUploads[0].recorded,false);
  assert(!r.events.some(e=>e.event==='failed'));
  assert.equal(r.events.filter(e=>e.event==='receipt').length,3);
  assert.equal(r.local.pendingResults[0].event,'receipt');
  assert.deepEqual(r.calls.filter(c=>c[0]==='remove'),[['remove',77]]);
  console.log('PASS confirmed publication receipt is durably queued and retried without reporting a false upload failure');

  r=await scenario({createFailure:true});
  assert(r.events.some(e=>e.event==='failed'));
  assert.equal(r.calls.filter(c=>c[0]==='remove').length,0);
  console.log('PASS tab creation failure releases the attempt without touching other tabs');
})().catch(e=>{console.error(e);process.exitCode=1;});
