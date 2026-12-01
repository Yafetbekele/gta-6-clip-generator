const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const calls=[];let elements=[];let home=null;let scriptWorld;let focusWorks=true;
const noop={addListener(){}};
function element(label,extra={}) {
  return {innerText:label,textContent:label,children:[],disabled:false,
    getClientRects:()=>[{}], getBoundingClientRect:()=>({x:10,y:20,width:100,height:40}),
    getAttribute:name=>name==='aria-label'?label:null,contains:()=>false,hasAttribute:()=>false,scrollIntoView(){},
    click(){throw new Error('Synthetic DOM click must not be used');},...extra};
}
const document={querySelectorAll:()=>elements,querySelector:()=>home,activeElement:null};
const chrome={
  scripting:{async executeScript({func,args=[],world}){scriptWorld=world;return [{result:func(...args)}];}},
  debugger:{async sendCommand(target,method,args){calls.push({target,method,args});
    if(method==='Runtime.evaluate')return{result:{objectId:'editor'}};
    if(method==='DOM.requestNode')return{nodeId:15};
    if(method==='DOM.focus'&&focusWorks)document.activeElement=elements[0];
    if(method==='Input.insertText')elements[0].textContent=args.text;
  }},
  runtime:{onInstalled:noop,onStartup:noop,onMessage:noop,id:'test'},
  alarms:{onAlarm:noop},storage:{local:{async get(){return{};}}}
};
const context=vm.createContext({chrome,document,getComputedStyle:()=>({visibility:'visible'}),
  setTimeout,clearTimeout,setInterval,clearInterval,AbortSignal,URL,console});
vm.runInContext(source+'\nglobalThis.subject={pageAction,identity,youtubeIdentity};',context);
(async()=>{
  elements=[element('Publish')];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'click',['Publish']),true);
  assert.deepEqual(calls.map(x=>x.args.type),['mouseMoved','mousePressed','mouseReleased']);
  assert(calls.every(x=>x.target.tabId===7));
  assert.equal(calls[1].args.x,60);assert.equal(calls[1].args.y,40);
  console.log('PASS real mouse input targets the exact tab and control');

  let controlSelector='';
  const queryControls=document.querySelectorAll;
  document.querySelectorAll=selector=>{controlSelector=selector; return elements;};
  elements=[element('Upload videos')];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'click',['Upload videos']),true);
  assert(controlSelector.includes('[role="button"]'));
  assert.equal(calls.filter(x=>x.args.type==='mouseReleased').length,1);
  document.querySelectorAll=queryControls;
  console.log('PASS direct dashboard Upload videos includes accessible icon buttons');

  let activated=0;
  elements=[element('Upload videos',{click(){activated++;}})];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'openUploadDom',null,'MAIN'),true);
  assert.equal(activated,1);assert.equal(scriptWorld,'MAIN');assert.equal(calls.length,0);
  elements=[element('Upload videos',{click(){activated++;}}),element('Upload videos',{click(){activated++;}})];
  assert.equal(await context.subject.pageAction(7,'openUploadDom',null,'MAIN'),false);
  assert.equal(activated,1);
  console.log('PASS diagnostic page activation opens only one exact Upload videos control without selecting a file');

  let box={x:10,y:1560,width:100,height:40},scrolled=false;
  elements=[element('Publish',{getBoundingClientRect:()=>box,scrollIntoView(){scrolled=true;box={...box,y:20};}})];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'click',['Publish']),true);
  assert(scrolled);assert.equal(calls[1].args.y,40);
  console.log('PASS offscreen controls are scrolled into view before mouse coordinates are calculated');

  elements=[element('Publish'),element('Publish')];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'click',['Publish']),false);
  assert.equal(calls.length,0);
  console.log('PASS ambiguous publication controls do not click');

  elements=[element("No, it's not made for kids")];
  assert.equal(await context.subject.pageAction(7,'audienceSelected'),false);
  elements=[element("No, it's not made for kids",{hasAttribute:name=>name==='checked'})];
  assert.equal(await context.subject.pageAction(7,'audienceSelected'),true);
  console.log('PASS audience selection requires checked state, not merely a successful click');

  elements=[element('Title',{isContentEditable:true,textContent:'old'})];calls.length=0;
  assert.equal(await context.subject.pageAction(7,'fill',{label:'Title',text:'New title'}),true);
  assert.deepEqual(calls.map(x=>x.method),['Runtime.evaluate','DOM.requestNode','DOM.focus','Runtime.releaseObject','Input.dispatchKeyEvent','Input.dispatchKeyEvent','Input.insertText']);
  assert.equal(calls.at(-1).args.text,'New title');
  console.log('PASS exact editor focus is verified before keyboard input and resulting text verification');

  focusWorks=false;document.activeElement=null;calls.length=0;
  assert.equal(await context.subject.pageAction(7,'fill',{label:'Title',text:'Another title'}),false);
  assert(!calls.some(c=>c.method.startsWith('Input.')));
  focusWorks=true;
  console.log('PASS failed editor focus sends no selection or typing commands');

  home={getAttribute:()=>'/channel/UC'+'b'.repeat(22)};calls.length=0;
  await assert.rejects(context.subject.identity(7,'UC'+'a'.repeat(22)),/Wrong channel/);
  assert.equal(calls.length,0);
  console.log('PASS wrong channel fails before any mouse or file input');

  const expected='UC'+'a'.repeat(22);
  for(const scheme of ['http','https']) {
    elements=[element('Your channel',{href:scheme+'://www.youtube.com/channel/'+expected})];
    assert.equal(await context.subject.youtubeIdentity(7,expected),true);
  }
  elements=[element('Your channel',{href:'https://evil.example/channel/'+expected})];
  assert.equal(await context.subject.youtubeIdentity(7,expected),false);
  elements=[element('Your channel',{href:'https://www.youtube.com/channel/UC'+'b'.repeat(22)})];
  assert.equal(await context.subject.youtubeIdentity(7,expected),false);
  console.log('PASS YouTube channel identity accepts its HTTP/HTTPS links but rejects wrong hosts and IDs');

  elements=[element('Video published')];
  home=element('Video link',{href:'https://youtube.com/shorts/abc123?feature=share'});
  assert.equal(await context.subject.pageAction(7,'published','https://youtube.com/shorts/abc123'),true);
  assert.equal(scriptWorld,'MAIN');
  assert.equal(await context.subject.pageAction(7,'published','https://youtube.com/shorts/other'),false);
  elements=[element('Uploading')];
  assert.equal(await context.subject.pageAction(7,'published','https://youtube.com/shorts/abc123'),false);
  console.log('PASS publication requires both the success heading and the expected video link');
})().catch(e=>{console.error(e);process.exitCode=1;});
