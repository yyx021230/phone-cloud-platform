"""Offline delayed post-send frames; never connect to ADB or send an invitation."""
import unittest
from dataclasses import replace
from unittest.mock import patch

import wecom_customer_invitation as invite
import wecom_invite_preview as w
from wecom_element_input import ElementAdbInput
from test_wecom_invite_preview import PHONE, OTHER, PROFILE, PREVIEW, HOME


CONTEXT = dict(taskId='confirmation-wait', androidUser=0, operationFingerprint='a'*64)
READY = dict(status='ready_before_send', remarkPrepared=True,
             remarkSaveStatus='confirmed', remarkPhoneSet=True)
BLANK = w.Screen(w.PACKAGE, ())
NATIVE_LIMIT = w.Screen(w.PACKAGE, (
    w.Node('android.widget.TextView', text='添加好友过于频繁，当前功能暂时被限制',
           name=w.PACKAGE + ':id/message_v2', position=(.50, .48), size=(.66, .05)),
    w.Node('android.widget.TextView', text='取消', name=w.PACKAGE + ':id/action_left',
           position=(.44, .58), size=(.25, .046)),
    w.Node('android.widget.Button', text='确定', name=w.PACKAGE + ':id/action_right',
           position=(.73, .58), size=(.25, .046)),
))


class Clock:
    def __init__(self): self.now = 0; self.sleeps = []
    def monotonic(self): return self.now
    def sleep(self, seconds): self.sleeps.append(seconds); self.now += seconds


class Driver:
    def __init__(self, clock, frames, *, read_cost=0, click_error=False):
        self.clock, self.frames, self.read_cost = clock, list(frames), read_cost
        self.index = 0; self.clicked = False; self.claims = 0; self.inputs = 0
        self.click_error = click_error; self.revoked = False; self.post_reads = 0
        self.read_only = False

    def _guard_host(self):
        if self.revoked: raise w.StopPreview('device_lease_lost')

    def claim(self): self.claims += 1; return True

    def snapshot(self):
        if not self.clicked: return PREVIEW
        if self.read_only: raise AssertionError('post-send read used wake-capable snapshot')
        return self.snapshot_after_send()

    def snapshot_after_send(self):
        self.post_reads += 1; self.clock.now += self.read_cost
        page = self.frames[min(self.index, len(self.frames)-1)]; self.index += 1
        if isinstance(page, Exception): raise page
        return page

    def send_invitation(self, page, budget, before_click=None):
        before_click(); self.clicked = True; self.inputs += 1
        if self.click_error: raise TimeoutError('synthetic lost click reply')


def send(driver, budget=lambda: None):
    with patch.object(invite, 'time', driver.clock):
        return invite.send_once(driver, READY, driver.claim, budget,
            observe_application_ack=True, expected_phone=PHONE, return_context=CONTEXT)


class ConfirmationWaitTests(unittest.TestCase):
    def test_invitation_frame_then_loading_then_target_profile_confirms_once(self):
        d = Driver(Clock(), [PREVIEW, BLANK, PROFILE]); out = send(d)
        self.assertTrue(out.get('invitationRequestConfirmed'))
        self.assertEqual(out['invitationRequestProof'], 'wecom_send_return_v1')
        self.assertEqual((d.claims, d.inputs), (1, 1))
        self.assertEqual(out['sendStatus'], 'unknown')
        self.assertIsNone(out['invitationSent'])

    def test_delayed_return_after_lost_click_reply_never_clicks_again(self):
        d = Driver(Clock(), [PREVIEW, BLANK, PROFILE], click_error=True); out = send(d)
        self.assertTrue(out.get('invitationRequestConfirmed'))
        self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_element_geometry_rejection_cannot_confirm_without_a_tap(self):
        class GeometryFailure(Driver):
            def send_invitation(self, page, budget, before_click=None):
                # The sender marks entry to item.click(), which still has to
                # pass the real input adapter's checks before it can tap.
                before_click()
                adapter = ElementAdbInput(object(), authorize=lambda: True,
                    shell=lambda _: 'Physical size: 1080x2400',
                    screen_size=lambda: (720, 1600), tap=self.tap)
                adapter.click(.5, .5)

            def tap(self, command):
                self.inputs += 1

        d = GeometryFailure(Clock(), [PROFILE])
        out = send(d)
        self.assertEqual(out['code'], 'wecom_element_display_unconfirmed')
        self.assertNotIn('invitationRequestConfirmed', out)
        self.assertEqual(out['sendStatus'], 'unknown')
        self.assertEqual((d.claims, d.inputs, d.post_reads), (1, 0, 0))

    def test_post_send_confirmation_uses_read_only_snapshot(self):
        d = Driver(Clock(), [PREVIEW, PROFILE]); d.read_only = True; out = send(d)
        self.assertTrue(out.get('invitationRequestConfirmed'))
        self.assertEqual(d.inputs, 1)

    def test_lease_lost_during_wait_cannot_confirm_from_later_frame(self):
        d = Driver(Clock(), [PREVIEW, PROFILE])
        def budget():
            if d.post_reads: d.revoked = True
        out = send(d, budget)
        self.assertNotIn('invitationRequestConfirmed', out)
        self.assertEqual(d.inputs, 1)

    def test_timeout_is_bounded_and_does_not_resend(self):
        for page in (PREVIEW, HOME, BLANK):
            d = Driver(Clock(), [page]); out = send(d)
            self.assertNotIn('invitationRequestConfirmed', out)
            self.assertEqual((d.claims, d.inputs), (1, 1))
            self.assertLessEqual(d.clock.now, 12)
            self.assertLessEqual(d.post_reads, 49)
            self.assertEqual(out['sendStatus'], 'unknown')

    def test_wrong_phone_missing_add_or_foreign_application_cannot_confirm(self):
        wrong = replace(PROFILE, nodes=tuple(replace(n, text=OTHER) if n.text==PHONE else n for n in PROFILE.nodes))
        no_add = replace(PROFILE, nodes=tuple(n for n in PROFILE.nodes if n.text!='添加为联系人'))
        for page in (wrong, no_add, replace(PROFILE, package='other')):
            d = Driver(Clock(), [PREVIEW, page]); out = send(d)
            self.assertNotIn('invitationRequestConfirmed', out)
            self.assertEqual(d.inputs, 1)

    def test_late_limit_or_login_overrides_earlier_loading(self):
        limit = w.Screen(w.PACKAGE, (w.Node('android.widget.TextView',
            text='添加好友过于频繁', name='android:id/message'),))
        login = w.Screen(w.PACKAGE, (w.Node('android.widget.TextView', text='重新登录'),))
        for page, code in ((limit, 'wecom_add_friend_too_frequent'), (login, 'login_required')):
            d = Driver(Clock(), [PREVIEW, page]); out = send(d)
            self.assertEqual(out['code'], code)
            self.assertNotIn('invitationRequestConfirmed', out)
            self.assertEqual(d.inputs, 1)

    def test_200_native_limit_without_old_resource_ids_has_failure_proof(self):
        system = replace(NATIVE_LIMIT, nodes=tuple(replace(n, name='android:id/' + resource)
                         for n, resource in zip(NATIVE_LIMIT.nodes, ('message', 'button2', 'button1'))))
        for frames in ([NATIVE_LIMIT], [PREVIEW, BLANK, NATIVE_LIMIT], [system]):
            d = Driver(Clock(), frames, click_error=True)
            out = send(d)
            self.assertEqual(out['code'], 'wecom_add_friend_too_frequent')
            self.assertEqual(out['addFriendLimitProof'], 'wecom_system_dialog_v1')
            self.assertIs(out['addFriendLimitConfirmed'], True)
            self.assertIsNone(out['invitationSent'])
            self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_similar_text_or_uncorroborated_dialog_cannot_create_limit_proof(self):
        text_only = replace(NATIVE_LIMIT, nodes=NATIVE_LIMIT.nodes[:1])
        moved_message = replace(NATIVE_LIMIT.nodes[0], position=(.5, .25))
        wrong_geometry = replace(NATIVE_LIMIT, nodes=(moved_message, *NATIVE_LIMIT.nodes[1:]))
        for frames in ([text_only], [wrong_geometry], [NATIVE_LIMIT, PROFILE]):
            d = Driver(Clock(), frames)
            out = send(d)
            self.assertNotIn('addFriendLimitConfirmed', out)
            self.assertNotIn('invitationRequestConfirmed', out)
            self.assertEqual(out['sendStatus'], 'unknown')
            self.assertEqual(d.inputs, 1)

    def test_preexisting_dialog_and_lost_lease_cannot_confirm_limit_for_original_send(self):
        class PreexistingDialog(Driver):
            def snapshot(self):
                return NATIVE_LIMIT

        d = PreexistingDialog(Clock(), [])
        out = send(d)
        self.assertNotIn('addFriendLimitConfirmed', out)
        self.assertEqual((d.claims, d.inputs), (0, 0))

        d = Driver(Clock(), [NATIVE_LIMIT])
        def budget():
            if d.post_reads == 1:
                d.revoked = True

        out = send(d, budget)
        self.assertNotIn('addFriendLimitConfirmed', out)
        self.assertEqual(d.inputs, 1)

    def test_read_timeout_can_resample_without_reissuing_input(self):
        d = Driver(Clock(), [TimeoutError('synthetic read'), PROFILE]); out = send(d)
        self.assertTrue(out.get('invitationRequestConfirmed'))
        self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_frame_returning_after_the_local_deadline_is_not_accepted(self):
        d = Driver(Clock(), [PROFILE], read_cost=13); out = send(d)
        self.assertNotIn('invitationRequestConfirmed', out)
        self.assertEqual((d.claims, d.inputs), (1, 1))
        self.assertEqual(d.post_reads, 1)

    def test_known_wrong_recipient_stops_instead_of_waiting_through_it(self):
        wrong = replace(PROFILE, nodes=tuple(replace(n, text=OTHER) if n.text==PHONE else n for n in PROFILE.nodes))
        d = Driver(Clock(), [PREVIEW, wrong, PROFILE]); out = send(d)
        self.assertNotIn('invitationRequestConfirmed', out)
        self.assertEqual(out['code'], 'profile_phone_mismatch')
        self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_conflicting_profile_numbers_do_not_confirm_or_release_send_fence(self):
        conflicting = replace(PROFILE, nodes=PROFILE.nodes + (
            w.Node('android.widget.TextView', text='电话 ' + OTHER),))
        for frames in ([conflicting], [PREVIEW, conflicting, PROFILE]):
            with self.subTest(delayed=len(frames) > 1):
                d = Driver(Clock(), frames)
                out = send(d)
                self.assertNotIn('invitationRequestConfirmed', out)
                self.assertEqual(out['code'], 'profile_phone_mismatch')
                self.assertEqual(out['sendStatus'], 'unknown')
                self.assertIsNone(out['invitationSent'])
                self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_same_number_repeated_in_another_format_still_confirms(self):
        number = PHONE[:3] + '-' + PHONE[3:7] + '-' + PHONE[7:]
        repeated = replace(PROFILE, nodes=PROFILE.nodes + (
            w.Node('android.widget.TextView', text='电话 ' + number),))
        d = Driver(Clock(), [PREVIEW, repeated])
        out = send(d)
        self.assertEqual(out.get('invitationRequestProof'), 'wecom_send_return_v1')
        self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_delayed_explicit_native_ack_keeps_two_frame_rule(self):
        ack = w.Screen(w.PACKAGE, (w.Node('android.widget.TextView', text='已发送好友申请',
            name='android:id/message'), w.Node('android.widget.Button', text='确定', name='android:id/button1')))
        d = Driver(Clock(), [PREVIEW, ack, ack]); out = send(d)
        self.assertTrue(out.get('invitationRequestConfirmed'))
        self.assertEqual(out['invitationRequestProof'], 'wecom_system_dialog_v1')
        self.assertEqual((d.claims, d.inputs), (1, 1))

    def test_actual_host_post_send_reader_does_not_invoke_wake(self):
        import wecom_platform_preview as host
        from test_wecom_invite_preview import Poco
        wakes = []
        d = host.PreviewRemarkEntryDriver(Poco(PROFILE), lambda:w.PACKAGE, lambda:True,
                                          lambda:wakes.append('wake'))
        self.assertEqual(invite._post_send_snapshot(d), PROFILE)
        self.assertEqual(wakes, [])


if __name__ == '__main__': unittest.main()
