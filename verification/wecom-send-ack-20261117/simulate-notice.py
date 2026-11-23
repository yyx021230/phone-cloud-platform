"""Actual observer/send orchestration with fake UI; stdin/stdout, no device I/O."""
import json
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'windows-agent/scripts'))
from wecom_invitation_observer import InvitationObserver
from wecom_customer_invitation import send_once
from test_wecom_customer_invitation import PREVIEW

value=json.load(sys.stdin)
reads=[];clicks=[];claims=[]
def read(until):
    reads.append(1)
    text=('TextToastRecord{a1 1234:com.tencent.wework/u%da123 isSystemToast=false '
          'token=android.os.BinderProxy@c1 text=已发送 duration=0}')%value['androidUser'] if len(reads)==2 else ''
    return dict(package='com.tencent.wework',androidUser=value['androidUser'],toasts=text)
observer=InvitationObserver(read,task_id=value['taskId'],android_user=value['androidUser'],
                            operation=value['operationFingerprint'],duration=.5,interval=.005)
class Driver:
    def snapshot(self):return PREVIEW
    def _guard_host(self):pass
    def send_invitation(self,page,budget,before_click=None):
        before_click();clicks.append(1)
        assert observer.done.wait(.4), 'fake transient notice not captured during the input RPC'
def claim():claims.append(1);return True
r=send_once(Driver(),dict(status='ready_before_send',remarkPrepared=True,remarkSaveStatus='confirmed',remarkPhoneSet=True),
            claim,lambda:None,observe_application_ack=True,observer=observer)
assert len(claims)==len(clicks)==1 and r.get('invitationRequestConfirmed') is True
print(json.dumps(dict(previewStatus=r['status'],previewCode=r['code'],sendStatus=r['sendStatus'],
    invitationSent=r['invitationSent'],remarkSaveStatus=r['remarkSaveStatus'],remarkPhoneSet=r['remarkPhoneSet'],
    invitationRequestConfirmed=r['invitationRequestConfirmed'],invitationRequestProof=r['invitationRequestProof'],
    invitationRequestEvidence=r['invitationRequestEvidence'])))
