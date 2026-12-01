const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../chrome-extension-uploader/worker.js'),'utf8');
const noop={addListener(){}};let injected=[{result:false}],fallback={result:{value:{x:10,y:20}}},injectionError=false;
const calls=[];const chrome={
  scripting:{async executeScript(){if(injectionError)throw Error('Permission denied');return injected;}},
  debugger:{async sendCommand(...args){calls.push(args);return fallback;}},
  storage:{local:{async set(){}}},runtime:{onInstalled:noop,onStartup:noop,onMessage:noop},alarms:{onAlarm:noop}
};
const context=vm.createContext({chrome,console,URL,AbortSignal,setTimeout,clearTimeout,setInterval,clearInterval});
vm.runInContext(source+'\nglobalThis.read=executePageScript;',context);
const options={target:{tabId:77},func:label=>({x:10,y:20,label}),args:['Upload videos']};
(async()=>{
  assert.equal((await context.read(options))[0].result,false);assert.equal(calls.length,0);
  console.log('PASS a valid false DOM result remains false and does not trigger a fallback');
  injected=[{frameId:0}];const r=await context.read(options);
  assert.equal(r[0].result.x,10);assert.equal(calls[0][0].tabId,77);assert.equal(calls[0][1],'Runtime.evaluate');
  assert.equal(calls[0][2].returnByValue,true);assert(calls[0][2].expression.includes('Upload videos'));
  console.log('PASS missing injection result uses the already-attached owned tab for a page read');
  calls.length=0;injectionError=true;
  await assert.rejects(context.read(options),/Permission denied/);assert.equal(calls.length,0);
  console.log('PASS denied injection never falls back to another access method');
  injectionError=false;injected=[{error:{message:'Access denied'}}];
  await assert.rejects(context.read(options),/injection error/);assert.equal(calls.length,0);
  injected=[{frameId:0}];fallback={exceptionDetails:{text:'Error'}};
  await assert.rejects(context.read(options),/Page read failed/);
  fallback={result:{type:'undefined'}};
  await assert.rejects(context.read(options),/no page-read result/);
  console.log('PASS page errors and missing fallback results fail explicitly instead of looking like absent menus');
})().catch(e=>{console.error(e);process.exitCode=1;});
