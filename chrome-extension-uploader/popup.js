const status = document.getElementById('status');
async function refresh() {
  const local=await chrome.storage.local.get(['enabled','status','activeJob','backgroundUploads','recentUploads','probeRunning','windowProbeResults','rejectedResults']);
  document.getElementById('probe').disabled=!!local.activeJob||!!local.probeRunning;
  document.getElementById('start').disabled=!!local.probeRunning;
  document.getElementById('probe-status').textContent=(local.probeRunning?'Tests running…\n':'')+(local.windowProbeResults||[]).map(r=>
    r.mode.replaceAll('_',' ')+': '+(r.passed?'PASS':'Needs attention')+'\n'+r.stages.join(' → ')+(r.error?'\n'+r.error:'')+'\nWindow took focus: '+(r.focusStolen?'yes':'no')+'; tab closed: '+(r.closed?'yes':'no')).join('\n\n');
  document.getElementById('background').checked=local.backgroundUploads!==false;
  const recent=document.getElementById('recent');recent.replaceChildren();
  for(const item of local.recentUploads||[]) {
    const p=document.createElement('p');
    p.textContent=item.account+': '+(item.recorded?'Posted':item.confirmed?'Published; recording needs review':'Needs review')+(item.error?' — '+item.error:'')+
      (item.windowMode==='unfocused_window'?' | Window focused during upload: '+(item.windowFocusedDuringUpload?'yes':'no'):'');
    if(/^https:\/\/(?:www\.)?(?:youtube\.com\/(?:shorts\/|watch\?v=)|youtu\.be\/)[\w-]+$/.test(item.url||'')) {
      const a=document.createElement('a');a.href=item.url;a.target='_blank';a.rel='noopener';a.textContent=' Open video or draft';p.append(a);
    }
    recent.append(p);
  }
  document.getElementById('recover').hidden=!local.activeJob;
  const result=await chrome.runtime.sendMessage({type:'status'});
  if(result.error) {status.textContent=result.error;return;}
  status.textContent=(local.enabled?'Posting ON':'Posting OFF')+'\nTransport: '+result.mode+'\n'+(local.status||'Connected');
  if(result.test_accounts)status.textContent+='\n\nTEST RUN\n'+result.test_accounts.map(a=>a.account+': '+a.state+(a.detail?' — '+a.detail:'')).join('\n');
  document.getElementById('finish-test').hidden=!result.test_accounts;
  const rejected=document.getElementById('rejected');rejected.replaceChildren();
  for(const item of local.rejectedResults||[]) {
    const p=document.createElement('p');p.textContent=new Date(item.at).toLocaleString()+': '+item.event+' result refused: '+item.rejected;rejected.append(p);
  }
  const attention=document.getElementById('attention');attention.replaceChildren();
  for(const item of result.attention||[]) {
    const p=document.createElement('p');p.textContent=item.account+': '+item.detail;
    const b=document.createElement('button');b.textContent='I checked Studio — resume '+item.account;
    b.onclick=async()=>{await chrome.runtime.sendMessage({type:'resume',account:item.account});await refresh();};
    attention.append(p,b);
  }
}
document.getElementById('pair').onclick=async()=>{
  const token=document.getElementById('token').value.trim();
  if(token.length<32){status.textContent='Paste the local pairing key from the queue folder.';return;}
  await chrome.storage.local.set({token,enabled:false});document.getElementById('token').value='';await refresh();
};
document.getElementById('start').onclick=async()=>{
  const result=await chrome.runtime.sendMessage({type:'status'});
  if(result.error){status.textContent=result.error;return;}
  await chrome.storage.local.set({enabled:true});await chrome.runtime.sendMessage({type:'tick'});await refresh();
};
document.getElementById('stop').onclick=async()=>{await chrome.storage.local.set({enabled:false});await refresh();};
document.getElementById('probe').onclick=async()=>{
  document.getElementById('probe').disabled=true;
  document.getElementById('probe-status').textContent='Testing quiet windows. Posting is paused. You can close this popup; reopen it for results.';
  const result=await chrome.runtime.sendMessage({type:'probe-windows'});
  if(result.error)status.textContent=result.error;
  await refresh();
};
document.getElementById('background').onchange=async e=>{await chrome.storage.local.set({backgroundUploads:e.target.checked});};
document.getElementById('bind').onclick=async()=>{
  const handle=document.getElementById('handle').value.trim();
  const result=await chrome.runtime.sendMessage({type:'bind',handle});
  status.textContent=result.error||'Channel handle saved. Its exact channel ID will still be checked before every upload.';
};
document.getElementById('finish-test').onclick=async()=>{
  if(!confirm('End the test run? Accounts that have not run yet are marked skipped. Held clips and attention items stay as they are. Posting resumes only while automatic posting is started.'))return;
  const result=await chrome.runtime.sendMessage({type:'finish-test'});
  if(result.error){status.textContent=result.error;return;}
  await refresh();
};
document.getElementById('recover').onclick=async()=>{
  const result=await chrome.runtime.sendMessage({type:'recover'});
  if(result.error){status.textContent=result.error;return;}
  await refresh();
};
refresh().catch(e=>status.textContent=e.message);
