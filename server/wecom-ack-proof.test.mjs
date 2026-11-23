import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {prearmedAckEvidence,confirmedWecomAck,PREARMED_WECOM_ACK,sendReturnEvidence,SEND_RETURN_ACK} from './wecom-ack-proof.mjs';
import {publicPreview,previewOperationFingerprint} from './wecom-preview.mjs';

const evidence={version:1,taskId:'task-one',androidUser:0,operationFingerprint:'a'.repeat(64),
  source:'android_toast_queue',noticeSha256:'b'.repeat(64),observedAfterClickMs:7,prearmed:true,samples:1};
const result={previewStatus:'send_attempted',previewCode:'invitation_request_acknowledged',remarkPhoneSet:true,
  sendStatus:'unknown',invitationSent:null,invitationRequestConfirmed:true,
  invitationRequestProof:PREARMED_WECOM_ACK,invitationRequestEvidence:evidence};
const source=fs.readFileSync(new URL('../windows-agent/src/index.mjs',import.meta.url),'utf8');
const compact=new Function('compactEventDetail',source.match(/^function compactTaskResultForStatus\(result = \{\}\) \{[\s\S]*?^\}/m)[0]+';return compactTaskResultForStatus;')(x=>x);
test('standalone cloud/Agent validators are identical and actual Agent compactor preserves exact evidence',()=>{
  assert.equal(fs.readFileSync(new URL('./wecom-ack-proof.mjs',import.meta.url),'utf8'),fs.readFileSync(new URL('../windows-agent/src/wecom-ack-proof.mjs',import.meta.url),'utf8'));
  assert.deepEqual(compact(result).invitationRequestEvidence,evidence);
  assert.deepEqual(confirmedWecomAck(result,{taskId:'task-one',androidUser:0,operationFingerprint:'a'.repeat(64)}).invitationRequestEvidence,evidence);
  for(const changes of [{version:true},{taskId:1},{taskId:'bad/path'},{androidUser:true},{androidUser:999999},
    {operationFingerprint:'unknown'},{noticeSha256:''},{source:'screenshot_guess'},{observedAfterClickMs:-1},
    {observedAfterClickMs:12001},{observedAfterClickMs:1.5},{prearmed:'true'},{samples:true},{samples:2},{extra:'private'}]){
    const invalid={...evidence,...changes};assert.equal(prearmedAckEvidence(invalid),null);
    assert.equal(compact({...result,invitationRequestEvidence:invalid}).invitationRequestConfirmed,undefined);
    assert.equal(confirmedWecomAck({...result,invitationRequestEvidence:invalid}).invitationRequestConfirmed,undefined);
  }
});
test('wrong task, account or operation binding cannot prove the current send',()=>{
  for(const expected of [{taskId:'other'},{androidUser:999},{operationFingerprint:'c'.repeat(64)}])
    assert.equal(confirmedWecomAck(result,expected).invitationRequestConfirmed,undefined);
  assert.deepEqual(confirmedWecomAck({...result,remarkPhoneSet:false}),{});
  assert.equal(confirmedWecomAck({...result,previewCode:'preview_cleanup_unconfirmed'}).invitationRequestConfirmed,true);
  assert.deepEqual(confirmedWecomAck({...result,invitationRequestConfirmed:false}),{});
  assert.equal(compact({action:'lookup',...confirmedWecomAck(result)}).invitationRequestConfirmed,undefined);
});
test('platform projection binds the persisted claim, exact Windows task and original operation',()=>{
  const job={jobId:'job',deviceId:'adb:fixture',windowsTaskId:'task-one',wecomDeviceNumber:'200',
    wecomAndroidUser:0,wecomMode:'send',wecomRequireRemarkPhone:true,wecomSendClaimAt:'2026-11-17T00:00:00Z',
    wecomRemarkName:'fixture',wecomDescription:'fixture',phoneNumber:'13800008000',status:'succeeded'};
  const bound={...evidence,operationFingerprint:previewOperationFingerprint(job)};
  job.result={...result,invitationRequestEvidence:bound};
  assert.equal(publicPreview(job).result.invitationRequestConfirmed,true);
  for(const mutation of [{taskId:'other'},{androidUser:999},{operationFingerprint:'c'.repeat(64)}])
    assert.equal(publicPreview({...job,result:{...result,invitationRequestEvidence:{...bound,...mutation}}}).result.invitationRequestConfirmed,undefined);
  assert.equal(publicPreview({...job,wecomSendClaimAt:''}).result.invitationRequestConfirmed,undefined);
  assert.equal(publicPreview({...job,wecomRequireRemarkPhone:false}).result.invitationRequestConfirmed,undefined);
});
test('send-return evidence crosses the real compactor and claimed projection with exact binding',()=>{
  const job={jobId:'job',deviceId:'adb:fixture',windowsTaskId:'task-one',wecomDeviceNumber:'203',wecomAndroidUser:0,
    wecomMode:'send',wecomRequireRemarkPhone:true,wecomSendClaimAt:'2026-11-17T00:00:00Z',wecomRemarkName:'fixture',wecomDescription:'fixture',phoneNumber:'13800008000',status:'succeeded'};
  const proof={version:1,taskId:'task-one',androidUser:0,operationFingerprint:previewOperationFingerprint(job),
    source:'returned_recipient_profile',profileSha256:'b'.repeat(64),clickIssued:true,samples:1};
  const value={...result,previewCode:'invitation_request_confirmed_by_return',invitationRequestProof:SEND_RETURN_ACK,invitationRequestEvidence:proof};
  job.result=compact(value);assert.deepEqual(publicPreview(job).result.invitationRequestEvidence,proof);
  for(const mutation of [{samples:true},{clickIssued:false},{source:'returned_home'},{profileSha256:''},{extra:'private'},{androidUser:true}]){
    const bad={...proof,...mutation};assert.equal(sendReturnEvidence(bad),null);
    assert.equal(compact({...value,invitationRequestEvidence:bad}).invitationRequestConfirmed,undefined);
  }
  for(const expected of [{taskId:'other'},{androidUser:10},{operationFingerprint:'c'.repeat(64)}])
    assert.deepEqual(confirmedWecomAck(value,expected),{});
  assert.equal(publicPreview({...job,wecomSendClaimAt:''}).result.invitationRequestConfirmed,undefined);
  assert.equal(publicPreview({...job,result:{...job.result,remarkPhoneSet:false}}).result.invitationRequestConfirmed,undefined);
});
