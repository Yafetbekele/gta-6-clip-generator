const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
function load(failures) {
  const calls=[];const noop={addListener(){}};
  const chrome={storage:{local:{async get(){return{};},async set(){}}},
    runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop,async get(){return{};}},
    tabs:{async update(id,u){calls.push(['navigate',u.url]);},async get(){return{windowId:1,active:false};}},
    windows:{async get(){return{state:'normal',focused:false};}},
    scripting:{async executeScript(){return[{result:{host:'www.youtube.com',path:'/account',visibility:'hidden',focused:false,ready:'complete',avatar:'missing',width:1267,height:698}}];}}};
  const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval,calls,failures});
  vm.runInContext(source+`
    until=async(task,label)=>{calls.push(['until',label]);if(label==='YouTube account menu'&&failures.n-->0)throw new Error('Stopped at '+label);if(label==='exact signed-in channel name')throw new Error('stop here');return true;};
    globalThis.subject={selectChannel};
  `,context);
  return{calls,subject:context.subject};
}
const job={channel_id:'UC'+'a'.repeat(22),channel_label:'Example'};
(async()=>{
  let r=load({n:1});
  await assert.rejects(r.subject.selectChannel(7,job,'https://www.youtube.com/account'),/stop here/);
  assert.equal(r.calls.filter(c=>c[0]==='navigate').length,1);
  assert.equal(r.calls.filter(c=>c[1]==='YouTube account menu').length,2);
  console.log('PASS one reload of the account page before giving up; nothing account-specific is repeated');

  r=load({n:2});
  await assert.rejects(r.subject.selectChannel(7,job,'https://www.youtube.com/account'),error=>{
    assert.match(error.message,/^Stopped at YouTube account menu; www\.youtube\.com\/account hidden complete avatar:missing 1267x698 win:normal tab:inactive \| reloaded: /);
    assert(error.message.length<=250);
    return true;
  });
  assert(!r.calls.some(c=>c[1]==='Switch account menu'));
  console.log('PASS a second failure records page, window and tab state, and stops before any account is switched');
})().catch(e=>{console.error(e);process.exitCode=1;});
