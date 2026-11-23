"""Synthetic frames through the actual sender; no Android/ADB/network I/O."""
import json
from pathlib import Path
import sys
from dataclasses import replace
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'windows-agent/scripts'))
import wecom_customer_invitation as invite
import wecom_invite_preview as w
from test_wecom_invite_preview import PREVIEW, PROFILE, PHONE

value = json.load(sys.stdin)
context = {key:value[key] for key in ('taskId', 'androidUser', 'operationFingerprint')}
phone = value['phoneNumber']
profile = replace(PROFILE, nodes=tuple(replace(n, text=phone) if n.text==PHONE else n for n in PROFILE.nodes))


class Clock:
    now = 0
    def monotonic(self): return self.now
    def sleep(self, seconds): self.now += seconds


class Driver:
    inputs = 0; claims = 0; post_reads = 0
    def snapshot(self):
        assert self.inputs == 0, 'post-send snapshot must be read-only'
        return PREVIEW
    def snapshot_after_send(self):
        frames = [PREVIEW, w.Screen(w.PACKAGE, ()), profile]
        self.post_reads += 1
        return frames[min(self.post_reads-1, len(frames)-1)]
    def _guard_host(self): pass
    def claim(self): self.claims += 1; return True
    def send_invitation(self, page, budget, before_click=None):
        before_click(); self.inputs += 1
        raise TimeoutError('synthetic lost send RPC reply; never replay input')


d = Driver()
with patch.object(invite, 'time', Clock()):
    result = invite.send_once(d, dict(status='ready_before_send', remarkPrepared=True,
        remarkSaveStatus='confirmed', remarkPhoneSet=True), d.claim, lambda:None,
        observe_application_ack=True, expected_phone=phone, return_context=context)
assert d.inputs == d.claims == 1 and d.post_reads == 3
assert result.get('invitationRequestProof') == 'wecom_send_return_v1'
print(json.dumps(dict(previewStatus=result['status'], previewCode=result['code'],
    sendStatus=result['sendStatus'], invitationSent=result['invitationSent'],
    remarkSaveStatus=result['remarkSaveStatus'], remarkPhoneSet=result['remarkPhoneSet'],
    invitationRequestConfirmed=True, invitationRequestProof=result['invitationRequestProof'],
    invitationRequestEvidence=result['invitationRequestEvidence'])))
