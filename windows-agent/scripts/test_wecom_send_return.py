"""Offline return-page completion, one-use send and negative identities."""
import copy
from dataclasses import replace
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import wecom_invite_preview as w
import wecom_customer_invitation as invite
import wecom_send_return as policy
from test_wecom_invite_preview import PHONE, OTHER, PROFILE, PREVIEW, HOME

CONTEXT=dict(taskId='task-return-one',androidUser=0,operationFingerprint='a'*64)
READY=dict(status='ready_before_send',remarkPrepared=True,remarkSaveStatus='confirmed',remarkPhoneSet=True)

class Driver:
    def __init__(self,after=PROFILE,error=None):self.page=PREVIEW;self.after=after;self.error=error;self.inputs=0;self.claims=0;self.lost=False
    def snapshot(self):
        if self.error=='during_read' and self.inputs:self.lost=True
        return self.page
    def _guard_host(self):
        if self.lost:raise w.StopPreview('device_lease_lost')
    def claim(self):self.claims+=1;return True
    def send_invitation(self,expected,budget,before_click=None):
        if self.error=='before_marker':raise TimeoutError()
        before_click();self.inputs+=1;self.page=self.after
        if self.error=='lease':self.lost=True
        if self.error=='after_marker':raise TimeoutError()

def run(driver,ready=None,context=None,phone=PHONE):
    now = [0.0]
    def sleep(seconds): now[0] += seconds
    clock = SimpleNamespace(monotonic=lambda:now[0], sleep=sleep)
    with patch.object(invite, 'time', clock):
        return invite.send_once(driver,READY if ready is None else ready,driver.claim,lambda:None,
            observe_application_ack=True,expected_phone=phone,return_context=CONTEXT if context is None else context)

class ReturnTests(unittest.TestCase):
    def test_one_click_then_target_profile_confirms_without_any_notice_reader(self):
        d=Driver();out=run(d)
        self.assertEqual((d.claims,d.inputs),(1,1));self.assertEqual(out['invitationRequestProof'],policy.PROOF)
        self.assertEqual(out['code'],'invitation_request_confirmed_by_return')
        self.assertTrue(policy.valid_evidence(out['invitationRequestEvidence'],CONTEXT['taskId'],0,'a'*64))
        self.assertEqual(out['sendStatus'],'unknown') # durable no-replay protection remains

    def test_lost_click_reply_with_observed_target_return_does_not_repeat(self):
        d=Driver(error='after_marker');out=run(d);self.assertTrue(out['invitationRequestConfirmed']);self.assertEqual(d.inputs,1)

    def test_stay_send_home_wrong_recipient_and_no_add_button_do_not_confirm(self):
        wrong=replace(PROFILE,nodes=tuple(replace(n,text=OTHER)if n.text==PHONE else n for n in PROFILE.nodes))
        no_add=replace(PROFILE,nodes=tuple(n for n in PROFILE.nodes if n.text!='添加为联系人'))
        for after in (PREVIEW,HOME,wrong,no_add):
            d=Driver(after);out=run(d);self.assertNotIn('invitationRequestConfirmed',out);self.assertEqual(d.inputs,1)

    def test_no_issued_click_and_lost_lease_cannot_confirm_from_a_profile(self):
        for error in ('before_marker','lease','during_read'):
            d=Driver(error=error);out=run(d);self.assertNotIn('invitationRequestConfirmed',out)
            self.assertLessEqual(d.inputs,1)

    def test_unverified_remark_and_bad_context_stop_before_claim(self):
        for ready,context,phone in ((dict(READY,remarkPhoneSet=False),CONTEXT,PHONE),(READY,dict(CONTEXT,androidUser=True),PHONE),(READY,CONTEXT,'bad')):
            d=Driver();out=run(d,ready,context,phone);self.assertEqual((d.claims,d.inputs),(0,0));self.assertFalse(out['invitationSent'])

    def test_foreign_app_login_and_frequency_return_are_not_success(self):
        for page in (replace(PROFILE,package='other'),w.Screen(w.PACKAGE,(w.Node('android.widget.TextView',text='重新登录'),)),
                     w.Screen(w.PACKAGE,(w.Node('android.widget.TextView',name='android:id/message',text='添加好友过于频繁'),))):
            d=Driver(page);out=run(d);self.assertNotIn('invitationRequestConfirmed',out)

    def test_metadata_rejects_extras_false_marker_wrong_binding_and_bool_counts(self):
        good=policy.confirmation(PROFILE,PHONE,CONTEXT,click_issued=True)['invitationRequestEvidence']
        for change in ({'samples':True},{'clickIssued':False},{'source':'returned_home'},{'extra':'private'},{'profileSha256':'bad'}):
            self.assertFalse(policy.valid_evidence(dict(good,**change)))
        for expected in (('wrong',0,'a'*64),(CONTEXT['taskId'],10,'a'*64),(CONTEXT['taskId'],0,'b'*64)):
            self.assertFalse(policy.valid_evidence(good,*expected))
