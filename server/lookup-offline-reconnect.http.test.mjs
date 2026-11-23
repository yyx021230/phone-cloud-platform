// Real isolated loopback HTTP, JSON persistence and the production task reducer.
// Inventory, execution and stop evidence are synthetic; no native phone/ADB.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import net from 'node:net';
import crypto from 'node:crypto';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {MANAGED_LOOKUP_PROTOCOL} from './managed-lookup-store.mjs';
import {hydrateManagedLookupTask} from '../windows-agent/src/managed-lookup-delivery.mjs';
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
test('offline business hands off, interrupted cleanup retries with proof, then fresh probe accepts next business',{timeout:160000},async()=>{
 const root=path.resolve(import.meta.dirname,'..'),temp=await fs.mkdtemp(path.join(os.tmpdir(),'lookup-offline-reconnect-http-'));
 await fs.cp(path.join(root,'server'),path.join(temp,'server'),{recursive:true,filter:p=>!p.endsWith('.test.mjs')});await fs.symlink(path.join(root,'node_modules'),path.join(temp,'node_modules'),'dir');
 const socket=net.createServer().listen(0,'127.0.0.1');await once(socket,'listening');const port=socket.address().port;await new Promise(r=>socket.close(r));
 const admin=crypto.randomUUID(),apiKey='pclk_'+crypto.randomBytes(32).toString('base64url'),probe='13000009803',base=`http://127.0.0.1:${port}`;
 const env={PATH:process.env.PATH,HOME:process.env.HOME,HOST:'127.0.0.1',PORT:String(port),NODE_ENV:'test',DATA_DIR:path.join(temp,'data'),STORAGE_BACKEND:'json',STRUCTURED_WRITES:'true',DATABASE_URL:'',REDIS_URL:'',ADMIN_PASSWORD:crypto.randomUUID(),ADMIN_API_TOKEN:admin,WINDOWS_AGENT_TOKEN:crypto.randomUUID(),DEVICE_AGENT_TOKEN:crypto.randomUUID(),SCREEN_MEDIA_AUTH_SECRET:crypto.randomUUID(),WINDOWS_AGENT_ONLINE_SECONDS:'2',OPEN_NAME_LOOKUP_API_ENABLED:'true',MANAGED_NAME_LOOKUP_ENABLED:'true',LOOKUP_AI_VISION_ENABLED:'false',LOOKUP_HUMAN_FEISHU_WEBHOOK:'',LOOKUP_HUMAN_FEISHU_WEBHOOK_FILE:'',LOOKUP_READINESS_PROBE_PHONE:probe,OPEN_NAME_LOOKUP_CLIENTS_JSON:JSON.stringify([{clientId:'reconnect',username:'reconnect_user',secret:crypto.randomUUID(),deviceIds:['adb:OFFLINE-51'],apiKeySha256:crypto.createHash('sha256').update(apiKey).digest('hex')}])};
 const child=spawn(process.execPath,['server/index.mjs'],{cwd:temp,env,stdio:['ignore','ignore','pipe']});let stderr='';child.stderr.on('data',b=>stderr=(stderr+String(b)).slice(-1500));
 let run=true,worker,workerError,token,heartbeatEnabled=true,releaseBusiness=false,originalDevice,heldOriginal,cleanupAttempt=0,stalledStop,invalidProofStop;
 const events=[],heldStops=[],executions=[];const inventory={agent:{agentId:'reconnect-agent',managedLookupProtocol:MANAGED_LOOKUP_PROTOCOL,lookupRuntimeId:crypto.randomUUID(),health:{airtest:{enabled:true,ok:true}}},devices:[51,52].map(n=>({adbSerial:'OFFLINE-'+n,state:'device',deviceName:String(n)}))};
 const api=async(method,p,body,auth=admin)=>{const r=await fetch(base+p,{method,signal:AbortSignal.timeout(4000),headers:{Authorization:'Bearer '+auth,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});const j=await r.json();assert.ok(r.ok,`${method} ${p}: ${r.status} ${j.error||j.code}`);return j;};
 const ext=async(method,p,body,key)=>{const r=await fetch(base+'/api/v1/open/name-lookups'+p,{method,signal:AbortSignal.timeout(4000),headers:{'X-API-Key':apiKey,'Content-Type':'application/json',...(key?{'Idempotency-Key':key}:{})},body:body===undefined?undefined:JSON.stringify(body)});const j=await r.json();assert.ok(r.ok,`${p}: ${r.status} ${j.error||j.code}`);return j;};
 const account={currentAccount:'synthetic-account',accountIdentityVerified:true,savedAccounts:[{account:'synthetic-account',current:true}]};
 const proof=t=>({version:1,readerCleanupConfirmed:true,taskId:t.taskId,sessionId:t.payload.automationSessionId,generation:t.payload.managedLookup.generation});
 const finish=(t,result={},status='succeeded')=>api('POST',`/api/v1/windows-agent-tasks/${t.taskId}/status`,{status,managedLookupGeneration:t.payload.managedLookup.generation,result:{...account,...result}},token);
 const sync=()=>api('POST','/api/v1/windows-agents/reconnect-agent/devices/sync',inventory,token);
 const pool=async()=>(await api('GET','/api/v1/admin/lookup-pool')).pool;
 const wait=async(fn,budget=12000)=>{const until=Date.now()+budget;while(Date.now()<until){if(workerError)throw workerError;if(child.exitCode!==null)throw Error('isolated server exited: '+stderr);const result=await fn();if(result)return result;await sleep(50);}throw Error('local HTTP condition timeout; last events '+JSON.stringify(events.slice(-8)));};
 try{
  await wait(async()=>{try{return (await fetch(base+'/readyz')).ok;}catch{return false;}});
  await api('POST','/api/v1/users',{username:'reconnect_user',password:crypto.randomUUID(),role:'user'});({token}=await api('POST','/api/v1/windows-agents',{agentId:'reconnect-agent'}));await sync();
  for(const n of [51,52])await api('PUT','/api/v1/devices/adb:OFFLINE-'+n,{deviceName:String(n),listingStatus:'listed'});
  const devices=(await api('POST','/api/v1/admin/lookup-pool/preview',{})).devices.filter(d=>d.matches===1);
  await api('PUT','/api/v1/admin/lookup-pool',{enabled:true,concurrency:2,devices:devices.map(d=>({...d,enabled:true})),grants:[{clientId:'reconnect',enabled:true,consentReference:'synthetic-consent'}]});
  const prepared=await ext('POST','/prepare',{},'reconnect-prepare');
  worker=(async()=>{let heartbeat=0;while(run){
   if(heartbeatEnabled&&Date.now()-heartbeat>350){await sync();heartbeat=Date.now();}
   const active=[...heldStops.map(t=>t.taskId),...(heldOriginal?[heldOriginal.taskId]:[])];
   const delivery=await api('GET','/api/v1/windows-agents/reconnect-agent/tasks/next?managedLookupDelivery='+MANAGED_LOOKUP_PROTOCOL+'&activeTaskIds='+encodeURIComponent(active.join(',')),undefined,token);
   for(let i=heldStops.length-1;i>=0;i--)if(delivery.cancelledTaskIds?.includes(heldStops[i].taskId))heldStops.splice(i,1);
   if(delivery.task){const hydrated=await hydrateManagedLookupTask(delivery.task,{request:(p,o={})=>api(o.method||'GET',p,o.body,token)});assert.ok(hydrated.acknowledged);const t=hydrated.task;
    events.push({at:Date.now(),type:t.type,device:t.deviceId,taskId:t.taskId,generation:t.payload.managedLookup.generation,probe:t.payload.phoneNumber===probe});
    if(t.type==='alipay_name_start')await finish(t);
    else if(t.type==='alipay_name_query'){
     if(t.payload.phoneNumber===probe)await finish(t,{alipayDisplayName:'探测(*甲)',realNameTailCharacter:'甲'});
     else{executions.push(t);if(!originalDevice){originalDevice=t.deviceId;heldOriginal=t;}else if(releaseBusiness)await finish(t,{alipayDisplayName:'业务(*乙)',realNameTailCharacter:'乙'});else throw Error('unexpected business before handoff');}
    }else if(t.type==='alipay_name_stop'){
     if(t.deviceId!==originalDevice)await finish(t,{diagnostic:{lookupStopProof:proof(t)}});
     else if(++cleanupAttempt===1){stalledStop=t;heldStops.push(t);}
     else if(cleanupAttempt===2){invalidProofStop=t;await finish(t,{diagnostic:{lookupStopProof:{...proof(t),generation:'wrong-generation'}}});}
     else await finish(t,{diagnostic:{lookupStopProof:proof(t)}});
    }else throw Error('unexpected synthetic task');
   }await sleep(35);
  }})().catch(error=>workerError=error);
  await wait(async()=>(await ext('POST','/prepare',{},'reconnect-prepare')).ready);
  const first=await ext('POST','/tasks',{phoneNumber:'13000009804'},'reconnect-business-1');await wait(()=>heldOriginal);
  const old=heldOriginal;inventory.devices.find(d=>'adb:'+d.adbSerial===originalDevice).state='offline';await sync();releaseBusiness=true;
  await wait(async()=>(await pool()).channels.some(c=>c.deviceId===originalDevice&&c.phase==='quarantined'),42000);
  await wait(async()=>(await ext('GET','/tasks/'+first.lookupId)).status==='completed');
  assert.equal(executions.filter(t=>t.payload.phoneNumber==='13000009804').length,2);
  assert.notEqual(executions[1].deviceId,old.deviceId);assert.equal((await ext('POST','/tasks',{phoneNumber:'13000009804'},'reconnect-new-key')).lookupId,first.lookupId);
  assert.equal((await finish(old,{alipayDisplayName:'迟到(*旧)',realNameTailCharacter:'旧'})).ignored,true);heldOriginal=null;
  inventory.devices.find(d=>'adb:'+d.adbSerial===originalDevice).state='device';await sync();await wait(()=>stalledStop);
  const startsBeforeProof=events.filter(e=>e.type==='alipay_name_start'&&e.device===originalDevice).length;
  // A short Agent outage stalls an ACKed stop. It stays <30s, so the offline
  // fence is not repeated and generic delivery must not replay the old stop.
  heartbeatEnabled=false;await sleep(2600);
  await wait(async()=>(await api('GET','/api/v1/windows-agent-tasks/'+stalledStop.taskId)).task.status==='stalled');
  heartbeatEnabled=true;await sync();
  await wait(()=>invalidProofStop,42000);heldStops.splice(0);
  assert.notEqual(invalidProofStop.taskId,stalledStop.taskId);assert.equal((await finish(stalledStop,{diagnostic:{lookupStopProof:proof(stalledStop)}})).ignored,true);
  assert.ok((await pool()).channels.some(c=>c.sessionId===old.payload.automationSessionId));
  assert.equal(events.filter(e=>e.type==='alipay_name_start'&&e.device===originalDevice).length,startsBeforeProof,'invalid or late stop proof cannot authorize a fresh reader');
  await wait(async()=>(await pool()).channels.some(c=>c.deviceId===originalDevice&&c.generation!==old.payload.managedLookup.generation&&c.readinessProof),42000);
  const reprobe=events.find(e=>e.device===originalDevice&&e.type==='alipay_name_query'&&e.probe&&e.generation!==old.payload.managedLookup.generation);assert.ok(reprobe,'reconnected phone must pass a fresh probe before business');
  const next=await ext('POST','/tasks',{phoneNumber:'13000009805'},'reconnect-business-next');
  await wait(async()=>(await ext('GET','/tasks/'+next.lookupId)).status==='completed');
  const nextExecution=executions.find(t=>t.payload.phoneNumber==='13000009805');assert.equal(nextExecution.deviceId,originalDevice);assert.notEqual(nextExecution.payload.managedLookup.generation,old.payload.managedLookup.generation);
  assert.equal((await ext('GET','/tasks/'+first.lookupId)).name,'业务(*乙)');
  assert.equal(executions.filter(t=>t.payload.phoneNumber==='13000009804').length,2,'cleanup/reprobe must not replay the completed original business');
  assert.equal(nextExecution.payload.preparedLookup.verifiedAccount,account.currentAccount);
  await ext('POST','/stop',{preparationId:prepared.preparationId},'reconnect-round-stop');await wait(async()=>!(await pool()).channels.length);
  assert.equal((await ext('GET','/tasks/'+next.lookupId)).name,'业务(*乙)');
  console.log(JSON.stringify({loopbackOnly:true,storage:'isolated JSON',realPhones:0,productionConnections:0,offlineSameIdHandoff:true,stalledStopRetried:true,wrongProofRetained:true,lateOldReportIgnored:true,freshProbeBeforeNextBusiness:true,nextBusinessOnRecoveredPhone:true,drained:true}));
 }finally{run=false;await worker?.catch(()=>{});if(child.exitCode===null){const exit=once(child,'exit');child.kill('SIGTERM');const timer=setTimeout(()=>child.kill('SIGKILL'),2500);await exit;clearTimeout(timer);}await fs.rm(temp,{recursive:true,force:true});}
});
