"""Offline notice timing, identity and exactly-once tests. Never opens ADB."""
import copy
import threading
import time
import unittest
from unittest.mock import Mock
from wecom_invitation_observer import InvitationObserver, ParallelInvitationObserver, notices, valid_evidence, PACKAGE, PROOF
from wecom_customer_invitation import send_once
from test_wecom_customer_invitation import PREVIEW
from wecom_invite_preview import Screen, Node


def toast(token='c1', user=0, text='已发送'):
    return ('TextToastRecord{a1 1234:com.tencent.wework/u%da123 isSystemToast=false '
            'token=android.os.BinderProxy@%s text=%s duration=0}') % (user, token, text)


def sample(text='', user=0, package=PACKAGE, hierarchy=None):
    return dict(package=package, androidUser=user, toasts=text, hierarchy=hierarchy)


class NoticeTests(unittest.TestCase):
    def observer(self, read, user=0, task='fixture-task'):
        return InvitationObserver(read, task_id=task, android_user=user, operation='a'*64,
                                  duration=.12, interval=.005, read_seconds=.03)

    def send(self, obs, action=None, guard=None, after=None):
        clicks = []
        snapshots=[]
        class Driver:
            def snapshot(self):
                snapshots.append(1)
                if len(snapshots)<3 or after is None:return PREVIEW
                if isinstance(after,Exception):raise after
                return after
            def _guard_host(self):
                if guard:guard()
            def send_invitation(self, page, budget, before_click=None):
                before_click()
                clicks.append(1)
                if action:action()
        claim = Mock(return_value=True)
        prepared=dict(status='ready_before_send', remarkPrepared=True, remarkPhoneSet=True, remarkSaveStatus='confirmed')
        result=send_once(Driver(),prepared,claim,lambda:None,observe_application_ack=True,observer=obs)
        return result, clicks, claim

    def test_notice_disappears_before_click_rpc_returns_but_proof_survives(self):
        read_count=[]
        def read(until):
            read_count.append(1)
            return sample(toast() if len(read_count)==2 else '')
        obs=self.observer(read)
        def action():
            self.assertTrue(obs.done.wait(.1))
            time.sleep(.01)  # Original native input has not returned yet.
        result,clicks,claim=self.send(obs,action)
        self.assertEqual(result['invitationRequestProof'],PROOF)
        self.assertTrue(valid_evidence(result['invitationRequestEvidence'],'fixture-task',0,'a'*64))
        self.assertEqual(result['code'],'invitation_request_acknowledged')
        self.assertEqual(clicks,[1]);claim.assert_called_once()
        self.assertIsNone(result['invitationSent'])
        self.assertEqual(result['sendStatus'],'unknown')  # Recipient acceptance is a different fact.
        self.assertFalse(obs.worker.is_alive())

    def test_click_transport_times_out_after_success_without_second_input(self):
        calls=[]
        def read(until):
            calls.append(1);return sample(toast() if len(calls)>1 else '')
        obs=self.observer(read)
        def action():
            self.assertTrue(obs.done.wait(.1));raise TimeoutError('synthetic lost RPC response')
        result,clicks,_=self.send(obs,action)
        self.assertTrue(result['invitationRequestConfirmed']);self.assertEqual(clicks,[1])

    def test_known_rate_limit_after_click_keeps_existing_failure_proof_not_success(self):
        limit=Screen(PACKAGE,(Node('android.widget.TextView',text='添加好友过于频繁，当前功能暂时被限制',name=PACKAGE+':id/dnb'),
            Node('android.widget.TextView',text='我知道了',name=PACKAGE+':id/dnc'),
            Node('android.widget.TextView',text='查看详情',name=PACKAGE+':id/dnf')))
        for captured in (False,True):
            seen=[]
            def read(until):seen.append(1);return sample(toast() if captured and len(seen)>1 else '')
            result,clicks,_=self.send(self.observer(read),after=limit)
            self.assertEqual(result['code'],'wecom_add_friend_too_frequent')
            self.assertTrue(result['addFriendLimitConfirmed']);self.assertNotIn('invitationRequestConfirmed',result)
            self.assertEqual(clicks,[1])

    def test_post_click_read_timeout_does_not_erase_a_captured_acknowledgement(self):
        seen=[]
        def read(until):seen.append(1);return sample(toast() if len(seen)>1 else '')
        result,clicks,_=self.send(self.observer(read),after=TimeoutError('synthetic read-only timeout'))
        self.assertTrue(result['invitationRequestConfirmed']);self.assertEqual(clicks,[1])

    def test_old_notices_wrong_user_foreign_package_and_failure_text_never_ack(self):
        for kind in ('old','user','package','failure','userless'):
            calls=[]
            def read(until):
                calls.append(1)
                if kind=='old':return sample(toast())
                if len(calls)==1:return sample()
                if kind=='user':return sample(toast(user=999))
                if kind=='package':return sample(toast().replace(PACKAGE,'com.example.other'))
                if kind=='failure':return sample(toast(text='发送失败'))
                return sample('TextToastRecord{c1 token=a packageName=com.tencent.wework text=已发送 duration=0}')
            with self.subTest(kind=kind):
                result,clicks,_=self.send(self.observer(read))
                self.assertNotIn('invitationRequestConfirmed',result);self.assertEqual(clicks,[1])

    def test_observer_not_ready_stops_before_durable_claim_or_click(self):
        obs=self.observer(lambda until:sample(package='other'))
        result,clicks,claim=self.send(obs)
        self.assertEqual(result['code'],'invitation_observer_not_ready_no_send')
        self.assertEqual(result['sendStatus'],'not_attempted');claim.assert_not_called();self.assertEqual(clicks,[])

    def test_lease_loss_after_a_notice_cannot_be_reported_success(self):
        calls=[]
        def read(until):calls.append(1);return sample(toast() if len(calls)>1 else '')
        obs=self.observer(read)
        checked=[]
        def guard():
            checked.append(1)
            if len(checked)>1:raise RuntimeError('synthetic lease loss')
        result,clicks,_=self.send(obs,lambda:obs.done.wait(.1),guard)
        self.assertNotIn('invitationRequestConfirmed',result);self.assertEqual(clicks,[1])

    def test_failed_reader_join_strips_success_and_never_replays(self):
        calls=[]
        def read(until):calls.append(1);return sample(toast() if len(calls)>1 else '')
        obs=self.observer(read);close=obs.close
        def close_failure():close();return False
        obs.close=close_failure
        result,clicks,_=self.send(obs,lambda:obs.done.wait(.1))
        self.assertNotIn('invitationRequestConfirmed',result)
        self.assertEqual(result['code'],'invitation_observer_close_unconfirmed');self.assertEqual(clicks,[1])

    def test_missing_evidence_never_manufactures_success(self):
        result,clicks,_=self.send(self.observer(lambda until:sample()))
        self.assertEqual(result['code'],'invitation_click_issued_delivery_unknown');self.assertEqual(clicks,[1])

    def test_two_independent_phones_one_waiting_does_not_block_other(self):
        counts=[];one=self.observer(lambda until:sample(),task='one')
        def read(until):counts.append(1);return sample(toast() if len(counts)>1 else '')
        two=self.observer(read,task='two');one.arm();two.arm()
        try:
            one.mark_click();two.mark_click()
            self.assertTrue(two.done.wait(.1));self.assertIsNotNone(two.finish(0))
            self.assertFalse(one.done.is_set())
        finally:one.close();two.close()

    def test_busy_hierarchy_cannot_block_capture_of_disappearing_system_notice(self):
        queue_reads=[];ui_reads=[];release_ui=threading.Event();ui_busy=threading.Event()
        def queue(until):
            queue_reads.append(1);return sample(toast() if len(queue_reads)==2 else '')
        def ui(until):
            ui_reads.append(1)
            if len(ui_reads)>1:
                ui_busy.set();release_ui.wait(.1)
            return sample()
        obs=ParallelInvitationObserver([queue,ui],task_id='fixture-task',android_user=0,
            operation='a'*64,duration=.2,interval=.005,read_seconds=.15)
        def action():
            self.assertTrue(ui_busy.wait(.1))
            self.assertIsNotNone(obs.finish(.05))
            self.assertFalse(release_ui.is_set())
            release_ui.set()
        result,clicks,_=self.send(obs,action)
        self.assertTrue(result['invitationRequestConfirmed']);self.assertEqual(clicks,[1])

    def test_native_dialog_requires_two_samples_and_nickname_never_matches(self):
        def node(name,text,kind='android.widget.TextView'):
            return dict(payload=dict(name=name,text=text,type=kind,visible=True),children=[])
        tree=dict(payload={},children=[node('android:id/message','好友申请已发送'),node('android:id/button1','确定')])
        self.assertEqual(list(notices(sample(hierarchy=tree),0).values()),['native_dialog'])
        bad=copy.deepcopy(tree);bad['children'][0]['payload']['name']='com.tencent.wework:id/nickname'
        self.assertFalse(notices(sample(hierarchy=bad),0))
        seen=[]
        def read(until):seen.append(1);return sample(hierarchy=tree if len(seen)>1 else None)
        obs=self.observer(read);result,_,_=self.send(obs,lambda:obs.done.wait(.1))
        self.assertEqual(result['invitationRequestEvidence']['samples'],2)
        self.assertGreaterEqual(len(seen),3)

    def test_evidence_is_bound_and_strictly_typed(self):
        value=dict(version=1,taskId='task',androidUser=0,operationFingerprint='a'*64,
                   source='android_toast_queue',noticeSha256='b'*64,observedAfterClickMs=2,prearmed=True,samples=1)
        self.assertTrue(valid_evidence(value,'task',0,'a'*64))
        for update in [dict(androidUser=True),dict(prearmed='true'),dict(samples=True),dict(version=True),
                       dict(observedAfterClickMs=-1),dict(observedAfterClickMs=12001),dict(extra='no'),dict(source='unknown')]:
            self.assertFalse(valid_evidence(dict(value,**update)))
        for expected in [('other',0,'a'*64),('task',999,'a'*64),('task',0,'b'*64)]:
            self.assertFalse(valid_evidence(value,*expected))
