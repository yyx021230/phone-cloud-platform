import test from 'node:test';
import assert from 'node:assert/strict';
import {buildDeviceOccupancy,buildLookupCardStatus} from './device-occupancy.mjs';
import {renderLookupCardStatus} from '../public/lookup-card-status.js';
import {buildLookupAdminOverview} from './lookup-admin-console.mjs';
const fixture=()=>({lock:{lockType:'alipay_name_lookup',taskId:'s',ownerUserId:'system',deviceId:'d',status:'active'},lookupSession:{sessionId:'s',deviceId:'d',managedLookupGeneration:'g',status:'stopping',pendingJobId:'',results:[]},lookupChannel:{sessionId:'s',deviceId:'d',generation:'g',phase:'quarantined',offlineHandoffAt:1000,requestId:''}});
test('offline fenced record is rendered as cleanup, retaining the exact lock and session',()=>{
 const f=fixture(),before=structuredClone(f);const card=buildDeviceOccupancy(f);
 assert.equal(card.kind,'alipay_name_lookup');assert.equal(card.lookup.state,'offline_cleanup');assert.equal(card.label,'离线隔离 · 待清理');assert.equal(card.lookup.needsHuman,false);
 const html=renderLookupCardStatus(card);assert.match(html,/data-lookup-state="offline_cleanup"/);assert.match(html,/is-warning/);assert.doesNotMatch(html,/lookup-card-status-action/);assert.deepEqual(f,before);
});
test('unknown stop without a persisted offline fence is not falsely reported detached',()=>{
 const f=fixture();delete f.lookupChannel.offlineHandoffAt;assert.equal(buildLookupCardStatus(f.lookupSession,f.lookupChannel).state,'stopping');
});
test('stale device, session or generation cannot label a different reservation as detached',()=>{
 for(const change of [f=>f.lookupChannel.deviceId='other',f=>f.lookupChannel.sessionId='other',f=>f.lookupChannel.generation='other',f=>delete f.lookupSession.managedLookupGeneration]){const f=fixture();change(f);assert.notEqual(buildDeviceOccupancy(f).lookup.state,'offline_cleanup');}
 const f=fixture();f.lock.taskId='other';assert.equal(buildDeviceOccupancy(f).label,'支付宝查名字');
});
test('round-stop offline isolation has the same presentation, while live stop remains stopping',()=>{
 const f=fixture();delete f.lookupChannel.offlineHandoffAt;f.lookupChannel.roundStopDetachedAt=1000;f.lookupChannel.roundStopPreparationId='p';assert.equal(buildDeviceOccupancy(f).lookup.state,'offline_cleanup');
 f.lookupChannel.phase='stopping';assert.equal(buildDeviceOccupancy(f).lookup.state,'stopping');
});
test('screen-control lock presentation is retained alongside the lookup cleanup notice',()=>{
 const f=fixture();f.lock={lockType:'screen_control',taskId:'screen',ownerUserId:'system'};const x=buildDeviceOccupancy(f);assert.equal(x.label,'实时控制');assert.equal(x.kind,'screen_control');assert.equal(x.lookup.state,'offline_cleanup');
});
test('nine dispatch reservations and two offline obligations count as nine occupied plus two cleanup',()=>{
 const devices=Array.from({length:11},(_,i)=>({deviceId:'d'+i,deviceNumber:i+1,enabled:true,health:{ready:i<9},channel:{deviceId:'d'+i,sessionId:'s'+i,phase:i<9?'idle':'quarantined'}}));
 const pool={revision:1,config:{enabled:true,concurrency:9},devices,requests:[],preparations:[]},state={devices:[],automationSessions:[],automationJobs:[],windowsTasks:[],evidenceAssets:[]};const before=structuredClone(pool);
 const view=buildLookupAdminOverview({pool,state,isReady:()=>false});assert.equal(view.counts.occupied,9);assert.equal(view.counts.cleanupPending,2);assert.equal(view.devices.length,11);assert.deepEqual(pool,before);
});
test('an independent WeCom physical cleanup notice keeps priority over lookup metadata',()=>{
 const f=fixture();f.lock={lockType:'wecom_physical_cleanup',status:'cleanup_pending',deviceId:'d',taskId:'duty',physicalCleanup:{phase:'awaiting_host'}};
 const baseline=buildDeviceOccupancy({lock:f.lock}),combined=buildDeviceOccupancy(f);assert.equal(combined.label,baseline.label);assert.deepEqual(combined.cleanup,baseline.cleanup);assert.equal(combined.kind,'wecom_physical_cleanup');
});
