"""User-approved send completion: one issued click, same-recipient profile return.

Pure validation only. No UI, connection, storage, claim, input or retry.
"""
import hashlib
import json
import re
import wecom_invite_preview as w

PROOF='wecom_send_return_v1'
CONTEXT={'taskId','androidUser','operationFingerprint'}
FIELDS=CONTEXT|{'version','source','profileSha256','clickIssued','samples'}

def valid_context(value):
    return (isinstance(value,dict) and set(value)==CONTEXT
        and isinstance(value['taskId'],str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value['taskId']) is not None
        and type(value['androidUser'])is int and 0<=value['androidUser']<=99999
        and isinstance(value['operationFingerprint'],str) and re.fullmatch(r'[a-f0-9]{64}',value['operationFingerprint']) is not None)

def valid_evidence(value,task_id=None,android_user=None,operation=None):
    return (isinstance(value,dict) and set(value)==FIELDS
        and valid_context({key:value[key] for key in CONTEXT})
        and type(value['version'])is int and value['version']==1
        and value['source']=='returned_recipient_profile' and value['clickIssued']is True
        and type(value['samples'])is int and value['samples']==1
        and isinstance(value['profileSha256'],str) and re.fullmatch(r'[a-f0-9]{64}',value['profileSha256']) is not None
        and (task_id is None or value['taskId']==task_id)
        and (android_user is None or value['androidUser']==android_user)
        and (operation is None or value['operationFingerprint']==operation))

def confirmation(screen,phone,context,*,click_issued):
    if click_issued is not True or not valid_context(context):return {}
    w.validate_request({'phoneNumber':phone});w.guard(screen)
    if screen.has(w.SEND) or not screen.has('添加为联系人') or not w.profile_matches(screen,phone):return {}
    # A target number can also appear as a remark or another profile value.
    # Reject conflicting visible numbers before creating any success proof.
    for node in screen.nodes:
        if not node.visible:
            continue
        normalized = re.sub(r'[\s-]', '', node.text)
        number = re.fullmatch(r'(?:电话)?(1[3-9][0-9]{9})', normalized)
        if number and number[1] != phone:
            raise w.StopPreview('profile_phone_mismatch')
    view=[screen.package,sorted((n.kind,n.name,n.text,n.desc,n.enabled,n.position,n.size) for n in screen.nodes if n.visible)]
    digest=hashlib.sha256(json.dumps(view,ensure_ascii=False,separators=(',',':')).encode('utf8')).hexdigest()
    evidence=dict(context,version=1,source='returned_recipient_profile',profileSha256=digest,clickIssued=True,samples=1)
    return dict(invitationRequestConfirmed=True,invitationRequestProof=PROOF,invitationRequestEvidence=evidence)
