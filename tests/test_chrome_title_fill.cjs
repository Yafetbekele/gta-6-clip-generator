const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const LABEL='Add a title that describes your video (type @ to mention a channel)';
// Runs the real page functions against a fake editor whose text is `held`.
function load({held,focused=true}) {
  const calls=[];const noop={addListener(){}};
  const editor={isContentEditable:true,get textContent(){return held.value;},getClientRects:()=>[1],
    getAttribute:n=>n==='aria-label'?LABEL:null,querySelectorAll:()=>[],scrollIntoView(){},getBoundingClientRect:()=>({x:0,y:0,width:10,height:10})};
  const document={querySelectorAll:()=>[editor],get activeElement(){return editor;},visibilityState:'hidden',hasFocus:()=>false};
  const chrome={storage:{local:{async get(){return{};},async set(){}}},runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},
    alarms:{onAlarm:noop,async get(){return{};}},
    scripting:{async executeScript({func,args}){return[{result:func(...args)}];}},
    debugger:{async sendCommand(t,method,p){calls.push(method);if(method==='Input.insertText')held.value=held.typed??p.text;return{};}}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout:f=>{f();return 1;},clearTimeout,setInterval,clearInterval,
    document,getComputedStyle:()=>({visibility:'visible'}),calls,focused});
  vm.runInContext(source+`
    focusEditor=async()=>focused;
    let t=0;Date.now=()=>(t+=30000);
    globalThis.subject={fillField,pageAction};
  `,context);
  return{calls,subject:context.subject};
}
(async()=>{
  const title='Fortnite highlight | @shxrk_updates';
  // Zero-width characters or doubled spaces around a mention are not a mismatch.
  let held={value:'',typed:'Fortnite highlight |  @shxrk_updates​ '};
  let r=load({held});
  assert.equal(await r.subject.fillField(9,LABEL,title,'title',120),true);
  console.log('PASS a title that differs only by invisible characters or spacing is accepted');

  held={value:'',typed:'Fortnite highlight | '};
  r=load({held});
  await assert.rejects(r.subject.fillField(9,LABEL,title,'title',120),e=>{
    assert.match(e.message,/^Stopped at title; inspect the Studio tab \| read 20\/35 chars, differs at 20: "" tags:0 focus:true hidden$/);
    assert(e.message.length<=250);return true;});
  console.log('PASS a real mismatch still stops at the title and says what the editor held');

  held={value:''};
  r=load({held,focused:false});
  await assert.rejects(r.subject.fillField(9,LABEL,title,'title',120),/\| editor not focused$/);
  assert(!r.calls.includes('Input.insertText'));
  console.log('PASS nothing is typed when the exact editor is not focused, and the message says so');

  held={value:'Line one\n\nLine two'};
  r=load({held});
  assert.equal(await r.subject.pageAction(9,'detailsMatch',{[LABEL]:'Line one Line two '}),true);
  assert.equal(await r.subject.pageAction(9,'detailsMatch',{[LABEL]:'Line one Line three'}),false);
  console.log('PASS the saved-details check ignores only whitespace and invisible characters');
})().catch(e=>{console.error(e);process.exitCode=1;});
