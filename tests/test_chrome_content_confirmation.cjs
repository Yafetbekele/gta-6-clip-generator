const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const channel='UC'+'a'.repeat(22),title='Example, Public, title | @streamer',url='https://youtube.com/shorts/example123';
let actualChannel=channel,videoId='example123',privacy='Public',actualTitle=title,visible=true;
// A title that itself contains 'Public' must not count as visibility.
const calls=[],noop={addListener(){}};
const home={getAttribute:()=>'/channel/'+actualChannel};
// Mirrors Studio's Shorts list: the title link's label is only the title;
// visibility is a separate column in the same row.
const anchor={getClientRects:()=>visible?[{}]:[],get href(){return'https://studio.youtube.com/video/'+videoId+'/edit';},get innerText(){return actualTitle;},get textContent(){return actualTitle;},getAttribute:()=>actualTitle};
const cell={getClientRects:()=>[{}],get innerText(){return privacy;},get textContent(){return privacy;}};
const row={querySelector:sel=>sel==='a#video-title'?anchor:sel==='.tablecell-visibility'?cell:null};
const document={querySelector:()=>home,querySelectorAll:sel=>sel==='ytcp-video-row'?[row]:[],createElement:()=>({innerText:'',textContent:''})};
const chrome={scripting:{async executeScript({func,args=[]}){return[{result:func(...args)}];}},tabs:{async update(id,options){calls.push(options);}},runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}};
const context=vm.createContext({chrome,document,location:{href:'https://studio.youtube.com/channel/'+channel+'/content',origin:'https://studio.youtube.com'},getComputedStyle:()=>({visibility:'visible'}),console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval});
vm.runInContext(source+'\nglobalThis.subject={pageAction,confirmPublication};',context);
const expected={channel_id:channel,title,url};
(async()=>{
  assert.equal(await context.subject.pageAction(7,'contentPublished',expected),true);
  for(const p of ['Private','Unlisted','Draft']){privacy=p;assert.equal(await context.subject.pageAction(7,'contentPublished',expected),false);}
  privacy='Public';videoId='different';assert.equal(await context.subject.pageAction(7,'contentPublished',expected),false);
  videoId='example123';actualChannel='UC'+'b'.repeat(22);assert.equal(await context.subject.pageAction(7,'contentPublished',expected),false);
  actualChannel=channel;actualTitle='Different title';assert.equal(await context.subject.pageAction(7,'contentPublished',expected),false);
  actualTitle=title;visible=false;assert.equal(await context.subject.pageAction(7,'contentPublished',expected),false);visible=true;
  console.log('PASS Shorts-list confirmation requires exact channel, video ID, visible title and a Public visibility column');
  vm.runInContext(`
    pageAction=async(tab,action)=>action==='contentPublished';
    identity=async()=>{};
    until=async(task,label)=>{const r=await task();if(!r)throw Error('Stopped at '+label+'; inspect the Studio tab');return r;};
  `,context);
  assert.equal(await context.subject.confirmPublication(7,{channel_id:channel,title},url),'public content list');
  assert.equal(calls.length,1);assert.equal(calls[0].url,'https://studio.youtube.com/channel/'+channel+'/videos/short');
  console.log('PASS missing dialog falls back to the read-only Shorts list without publishing twice');
  vm.runInContext(`pageAction=async()=>{throw Error('Permission denied');};`,context);
  await assert.rejects(context.subject.confirmPublication(7,{channel_id:channel,title},url),/Permission denied/);
  assert.equal(calls.length,1);
  console.log('PASS access errors never trigger alternate confirmation navigation');
})().catch(e=>{console.error(e);process.exitCode=1;});
