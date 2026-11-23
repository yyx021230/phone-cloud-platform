import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createManagedLookupStore} from './managed-lookup-store.mjs';
import {createManagedLookupService} from './managed-lookup.mjs';

// Real isolated JSON persistence and service APIs; the phone executor is fake.
async function fixture(t) {
  const dir=await fs.mkdtemp(path.join(os.tmpdir(),'lookup-newest-'));
  const file=path.join(dir,'pool.json'),events=[],observations=new Map();
  let clock=Date.parse('2026-11-23T02:00:00Z'),store,service;
  const adapter={
    clientValid:()=>true,validateDevice:()=>{},health:()=>({ready:true}),canStop:()=>true,
    observe:c=>observations.get(c.deviceId)||{busy:true},
    readinessIdentity:c=>c.sessionId+':account:runtime',
    start:async c=>{c.sessionId='session-'+c.generation;observations.set(c.deviceId,{busy:true});},
    query:async(c,r)=>{
      r.queryId=c.queryId='query-'+r.lookupId+'-'+c.generation;
      events.push({id:r.lookupId,purpose:r.purpose,deviceId:c.deviceId});
      observations.set(c.deviceId,{busy:true});
    },
    stop:async c=>{observations.set(c.deviceId,{stopped:true,ready:false});}
  };
  const open=async()=>{
    store=await createManagedLookupStore({file});
    service=createManagedLookupService({store,adapter,now:()=>clock,probePhone:'13800000000'});
  };
  await open();
  t.after(async()=>{await service.close();await fs.rm(dir,{recursive:true,force:true});});
  await service.configure({enabled:true,concurrency:2,
    devices:[51,52].map(n=>({deviceNumber:n,deviceId:'d'+n,enabled:true})),
    grants:[{clientId:'fixture',enabled:true,consentReference:'synthetic-only'}]},'test');
  await service.prepare({clientId:'fixture',key:'prepare-newest-first'});
  await service.tick();
  for(const c of store.snapshot().channels){observations.set(c.deviceId,{ready:true});await service.tick();}
  const finish=async(id,name='合成姓名')=>{
    const c=store.snapshot().channels.find(c=>c.requestId===id);
    assert.ok(c,'request must be physically assigned before completion');
    observations.set(c.deviceId,{ready:true,result:{resultId:c.queryId,status:'succeeded',name}});
    await service.tick();
  };
  for(const c of store.snapshot().channels)await finish(c.requestId);
  return {
    get service(){return service;},get store(){return store;},events,finish,
    business:()=>events.filter(e=>e.purpose!=='readiness_probe').map(e=>e.id),
    async driveProbes(){
      for(const c of store.snapshot().channels){
        const r=store.snapshot().requests.find(r=>r.lookupId===c.requestId);
        if(r?.purpose!=='readiness_probe'||r.completedAt)continue;
        observations.set(c.deviceId,c.queryId?{ready:true,result:{resultId:c.queryId,status:'succeeded',name:'合成探测'}}:{ready:true});
      }
      await service.tick();
    },
    advance:n=>{clock+=n;},
    submit:(n,key='newest-request-'+n)=>service.submitAsync({clientId:'fixture',key,phoneNumber:'1390000'+String(n).padStart(4,'0')}),
    restart:async()=>{await service.close();await open();}
  };
}

test('newest accepted business runs first, including same-millisecond submissions after reload',async t=>{
  const f=await fixture(t),rows=[];
  for(let i=0;i<5;i++)rows.push(await f.submit(i));
  assert.equal(new Set(f.store.snapshot().requests.filter(r=>r.purpose!=='readiness_probe').map(r=>r.createdAt)).size,1);
  f.advance(61000);await f.restart();await f.service.tick();
  assert.deepEqual(f.business(),[],'reloaded phone proofs must be renewed');
  for(let i=0;i<8&&f.business().length<2;i++)await f.driveProbes();
  assert.deepEqual(f.business(),[rows[4].lookupId,rows[3].lookupId]);
  await f.finish(rows[4].lookupId);
  await f.finish(rows[3].lookupId);
  await f.finish(rows[2].lookupId);
  await f.finish(rows[1].lookupId);
  await f.finish(rows[0].lookupId);
  assert.deepEqual(f.business(),rows.map(r=>r.lookupId).reverse());
  for(const r of rows)assert.equal((await f.service.getAsyncResult(r.lookupId,'fixture')).name,'合成姓名');
});

test('new arrivals do not preempt running work; two-minute retries neither duplicate nor promote old queued work',async t=>{
  const f=await fixture(t),a=await f.submit(0),b=await f.submit(1);
  await f.service.tick();const old=await f.submit(2),fresh=await f.submit(3);
  const running=f.store.snapshot().channels.map(c=>c.requestId);
  f.advance(121000);
  assert.equal((await f.submit(2,'changed-key-after-two-minutes')).lookupId,old.lookupId);
  assert.equal((await f.submit(2)).lookupId,old.lookupId);
  await f.service.tick();assert.deepEqual(f.store.snapshot().channels.map(c=>c.requestId),running);
  await f.finish(a.lookupId);assert.equal(f.business().at(-1),fresh.lookupId);
  await f.finish(b.lookupId);assert.equal(f.business().at(-1),old.lookupId);
  assert.equal(f.business().filter(id=>id===old.lookupId).length,1);
});

test('an excluded newest request cannot idle a phone that can serve older work',async t=>{
  const f=await fixture(t),old=await f.submit(0),blocked=await f.submit(1);
  await f.store.transact(s=>{s.requests.find(r=>r.lookupId===blocked.lookupId).recoveryExcludedDevices=s.devices.map(d=>d.deviceId);});
  await f.service.tick();assert.deepEqual(f.business(),[old.lookupId]);
  assert.equal((await f.service.getAsyncResult(blocked.lookupId,'fixture')).status,'queued');
  await f.finish(old.lookupId);
  await f.store.transact(s=>{delete s.requests.find(r=>r.lookupId===blocked.lookupId).recoveryExcludedDevices;});
  await f.service.tick();assert.deepEqual(f.business(),[old.lookupId,blocked.lookupId]);
});

test('newest-first cannot bypass an older physical reservation waiting to drain',async t=>{
  const f=await fixture(t),running=await f.submit(0);
  await f.service.tick();const old=await f.submit(1),blocked=await f.submit(2);
  await f.store.transact(s=>{s.requests.find(r=>r.lookupId===blocked.lookupId).waitForLookupId=running.lookupId;});
  await f.service.tick();assert.deepEqual(f.business(),[running.lookupId,old.lookupId]);
  assert.equal((await f.service.getAsyncResult(blocked.lookupId,'fixture')).status,'queued');
  await f.finish(running.lookupId);
  assert.deepEqual(f.business(),[running.lookupId,old.lookupId,blocked.lookupId]);
});

test('cancelled and expired newest requests never dispatch, and stop still cancels the remaining queue',async t=>{
  const f=await fixture(t),old=await f.submit(0),expired=await f.submit(1),cancelled=await f.submit(2);
  await f.service.cancel(cancelled.lookupId,'test');
  await f.store.transact(s=>{s.requests.find(r=>r.lookupId===expired.lookupId).deadline=0;});
  await f.service.tick();assert.deepEqual(f.business(),[old.lookupId]);
  const waiting=await f.submit(3);
  await f.service.stopRound({clientId:'fixture',key:'stop-newest-first-round',preparationId:f.store.snapshot().preparations[0].preparationId});
  await f.service.tick();await f.service.tick();
  assert.deepEqual(f.business(),[old.lookupId]);
  assert.equal((await f.service.getAsyncResult(waiting.lookupId,'fixture')).code,'lookup_round_stopped');
  assert.equal((await f.service.getAsyncResult(expired.lookupId,'fixture')).code,'lookup_queue_timeout');
  assert.equal((await f.service.getAsyncResult(cancelled.lookupId,'fixture')).code,'lookup_cancelled');
});
