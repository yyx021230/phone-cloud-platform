// Fixed metadata only: no notice text, screenshots, phone numbers or credentials.
export const PREARMED_WECOM_ACK = 'wecom_prearmed_ack_v1';
export const SEND_RETURN_ACK = 'wecom_send_return_v1';
export function sendReturnEvidence(value, expected = {}) {
  const keys=['version','taskId','androidUser','operationFingerprint','source','profileSha256','clickIssued','samples'];
  if(!value||typeof value!=='object'||Array.isArray(value)||Object.keys(value).length!==keys.length||keys.some(k=>!Object.hasOwn(value,k))
      ||value.version!==1||typeof value.taskId!=='string'||!/^[A-Za-z0-9_-]{1,100}$/.test(value.taskId)
      ||!Number.isSafeInteger(value.androidUser)||value.androidUser<0||value.androidUser>99999
      ||['operationFingerprint','profileSha256'].some(k=>typeof value[k]!=='string'||!/^[a-f0-9]{64}$/.test(value[k]))
      ||value.source!=='returned_recipient_profile'||value.clickIssued!==true||value.samples!==1
      ||Object.entries(expected).some(([k,v])=>v!==undefined&&value[k]!==v))return null;
  return Object.fromEntries(keys.map(k=>[k,value[k]]));
}
export function prearmedAckEvidence(value, expected = {}) {
  const keys = ['version','taskId','androidUser','operationFingerprint','source','noticeSha256','observedAfterClickMs','prearmed','samples'];
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).length !== keys.length || keys.some(k => !Object.hasOwn(value,k))
      || value.version !== 1 || !/^[A-Za-z0-9_-]{1,100}$/.test(value.taskId || '')
      || typeof value.taskId !== 'string' || !Number.isSafeInteger(value.androidUser) || value.androidUser < 0 || value.androidUser > 99999
      || ['operationFingerprint','noticeSha256'].some(k => typeof value[k] !== 'string' || !/^[a-f0-9]{64}$/.test(value[k]))
      || !['android_toast_queue','native_toast','native_dialog'].includes(value.source)
      || !Number.isSafeInteger(value.observedAfterClickMs) || value.observedAfterClickMs < 0 || value.observedAfterClickMs > 12000
      || value.prearmed !== true || value.samples !== (value.source === 'native_dialog' ? 2 : 1)
      || Object.entries(expected).some(([k,v]) => v !== undefined && value[k] !== v)) return null;
  return Object.fromEntries(keys.map(k => [k,value[k]]));
}

export function confirmedWecomAck(result, expected = {}) {
  if (result?.invitationRequestConfirmed !== true) return {};
  if (result.invitationRequestProof === 'wecom_system_dialog_v1')
    return {invitationRequestConfirmed:true,invitationRequestProof:'wecom_system_dialog_v1'};
  if(result.invitationRequestProof===SEND_RETURN_ACK&&result.remarkPhoneSet===true){
    const evidence=sendReturnEvidence(result.invitationRequestEvidence,expected);
    return evidence?{invitationRequestConfirmed:true,invitationRequestProof:SEND_RETURN_ACK,invitationRequestEvidence:evidence}:{};
  }
  const evidence = prearmedAckEvidence(result.invitationRequestEvidence, expected);
  if (result.invitationRequestProof !== PREARMED_WECOM_ACK || !evidence || result.remarkPhoneSet !== true) return {};
  return {invitationRequestConfirmed:true,invitationRequestProof:PREARMED_WECOM_ACK,invitationRequestEvidence:evidence};
}
