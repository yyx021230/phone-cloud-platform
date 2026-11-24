import tempfile
import contextlib
import fcntl
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

import wecom_invite_preview as preview
from bootstrap import BootstrapLedger, INVENTORY_SCOPE
from local_customer import WECHAT_PROFILE_ACTIVITY, NativePreview, local_preview, native_label, owned_shortcut_window, require_focused_phone_input
from phone import LocalPhone, MESSAGE_ACTIVITY, PACKAGE, developer_available
from receiver import ReceiveError, conversation_id


class CoexistenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.root / 'chat.db'
        self.ledger = BootstrapLedger(self.database)
        self.addCleanup(self.ledger.db.close)
        self.account = '13000000000'
        self.ledger.register('203', [], self.account)
        self.ledger.enable_bootstrap('203')

    def list_chat(self, name):
        self.ledger.save_inventory('203', {'scope': INVENTORY_SCOPE, 'phase': 'complete',
                                   'items': [{'name': name, 'kind': 'wechat'}]},
                                   capture_baseline=True)

    def test_same_device_rejects_overlap_and_failed_preview_cleanup(self):
        journal = self.root / 'developer.json'
        journal.write_text('{"leads":[]}')
        def device(number):
            phone = object.__new__(LocalPhone)
            phone.phone, phone.lock = number, None
            phone.mutex_dir, phone.developer_ledger = self.root, journal
            phone.check = Mock()
            return phone
        chat, add, other = device('203'), device('203'), device('204')
        with chat.device_lock():
            journal.write_text('{"leads":[{"stage":"queued","target":{"deviceNumber":"203"}}]}')
            chat.guard()
            with self.assertRaisesRegex(ReceiveError, 'chat_device_busy'), add.device_lock():
                self.fail('same device entered twice')
            with other.device_lock():
                other.guard()
        with add.device_lock():
            add.preview_fence.touch(exist_ok=False)
        with self.assertRaisesRegex(ReceiveError, 'cleanup_unconfirmed'), chat.device_lock():
            self.fail('interrupted preview must block next reader')
        with other.device_lock():
            other.guard()
        self.assertFalse(developer_available({'leads': [{'stage':'running','target':{'deviceNumber':'203'}}]},'203'))

    def test_waiting_preview_claims_next_turn_without_interrupting_active_chat(self):
        journal = self.root / 'developer.json'
        journal.write_text('{"leads":[]}')
        def device():
            phone = object.__new__(LocalPhone)
            phone.phone, phone.lock = '203', None
            phone.mutex_dir, phone.developer_ledger = self.root, journal
            phone.check = Mock()
            return phone
        chat, add, next_chat = device(), device(), device()
        preview_entered = threading.Event()
        def wait_for_phone():
            with add.device_lock(preview_wait=2):
                preview_entered.set()
        with chat.device_lock():
            worker = threading.Thread(target=wait_for_phone)
            worker.start()
            with (self.root / '203.preview-turn').open('a') as gate:
                until = time.monotonic() + 1
                while True:
                    try:
                        fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        fcntl.flock(gate, fcntl.LOCK_UN)
                    except BlockingIOError:
                        break
                    self.assertLess(time.monotonic(), until)
                    time.sleep(.01)
            chat.guard()
            self.assertFalse(preview_entered.is_set())
            with self.assertRaisesRegex(ReceiveError, 'chat_device_busy'), next_chat.device_lock():
                self.fail('background reader should yield its next turn')
        worker.join(timeout=2)
        self.assertTrue(preview_entered.is_set())
        with next_chat.device_lock():
            next_chat.guard()

    def test_confirmed_handoff_reuses_checkpoint_and_original_refresh_after_completion(self):
        lead = '170000001'
        self.list_chat(lead)
        messages = [{'direction': 'inbound', 'type': 'text', 'content': 'first checkpoint'}]
        self.ledger.accept('203', lead, messages, at_start=True, dirty_version=0)
        first = self.ledger.record_confirmed_customer('203', self.account, lead)
        original = self.ledger.refresh_status('203', lead)
        self.ledger.accept('203', lead, messages, at_start=True, dirty_version=0,
                           refresh_id=original['id'])
        reopened = BootstrapLedger(self.database)
        self.addCleanup(reopened.db.close)
        duplicate = reopened.record_confirmed_customer('203', self.account, lead)
        self.assertEqual(first['conversation_id'], conversation_id('203', lead))
        self.assertEqual(duplicate, {**first, 'reused': True})
        self.assertEqual(reopened.refresh_status('203', lead)['status'], 'synced')
        self.assertEqual(reopened.summary()['messages'], 1)
        self.assertEqual(reopened.summary()['pending'], 1)

    def test_unverified_alias_and_changed_account_do_not_create_another_chat(self):
        self.list_chat('客户别名')
        key = self.ledger.recent_conversations('203')[0]['lead']
        self.ledger.accept('203', key, [{'direction':'inbound','type':'text','content':'old'}],
                           at_start=True, dirty_version=0)
        with self.assertRaisesRegex(ReceiveError, 'existing_conversation_unverified'):
            self.ledger.record_confirmed_customer('203', self.account, '170000001')
        with self.assertRaisesRegex(ReceiveError, 'account_binding_changed'):
            self.ledger.record_confirmed_customer('203', '13000000001', '170000001')
        self.assertEqual(len(self.ledger.recent_conversations('203')), 1)
        for _ in range(2):
            self.list_chat('170000001')
            self.assertEqual(self.ledger.recent_conversations('203'), [])
            self.assertEqual(self.ledger.summary()['messages'], 1)
            self.assertTrue(self.ledger.state('203',key)['initialized'])

    def test_background_refresh_waiting_behind_preview_retains_original_id_and_retry_budget(self):
        lead = '170000001'
        self.list_chat(lead)
        self.ledger.accept('203', lead, [{'direction':'inbound','type':'text','content':'old'}],
                           at_start=True, dirty_version=0)
        with patch('receiver.time.time', return_value=100) as clock:
            first = self.ledger.queue_refresh('203', lead, None, 20)['refresh']
            for now in (100, 120, 200, 399):
                clock.return_value = now
                job = self.ledger.next_refresh('203')
                self.ledger.fail_refresh('203', job, 'chat_device_busy', retry=True,
                                         waiting_for_preview=True)
                state = self.ledger.refresh_status('203', lead)
                self.assertEqual((state['status'], state['id']), ('pending', first['id']))
                self.assertEqual(job['retries'], 0)
            clock.return_value = 402
            self.ledger.fail_refresh('203', self.ledger.next_refresh('203'), 'chat_device_busy',
                                     retry=True, waiting_for_preview=True)
            self.assertEqual(self.ledger.refresh_status('203', lead)['status'], 'failed')

    def test_observed_home_shortcut_does_not_normalize_other_windows_or_icons(self):
        node = {'name': PACKAGE+':id/o70', 'type':'android.widget.TextView',
                'touchable':True, 'desc':'快捷操作，有新提醒，按钮'}
        self.assertEqual(native_label(node, MESSAGE_ACTIVITY),'')
        self.assertEqual(native_label(node, (PACKAGE,'.other')),node['desc'])
        self.assertEqual(native_label(dict(node,name=PACKAGE+':id/o7a'), MESSAGE_ACTIVITY),node['desc'])

    def test_shortcut_requires_its_single_foreground_window_and_wecom_home_parent(self):
        window = 'Window{com.tencent.wework: parentWindow@abc: def u0 PopupWindow:321 type=1000}'
        raw = (f'  mCurrentFocus=null\n  mCurrentFocus={window}\n  Window #10 {window}:\n'
               '    mDisplayId=0 rootTaskId=10\n'
               '    mOwnerUid=10010 showForAllUsers=false package=com.tencent.wework appop=NONE\n'
               '    mParentWindow=Window{abc u0 com.tencent.wework/com.tencent.wework.launch.WwMainActivity type=1}'
               ' mLayoutAttached=true\n')
        self.assertEqual(owned_shortcut_window(raw), window)
        for changed in (raw.replace('mDisplayId=0', 'mDisplayId=1'),
                        raw.replace('package=com.tencent.wework', 'package=com.android.systemui'),
                        raw.replace('Window{abc u0', 'Window{123 u0'),
                        raw.replace('WwMainActivity', 'OtherActivity'),
                        '  mCurrentFocus=Window{a u0 com.android.systemui/NotificationShade}\n' + raw):
            self.assertIsNone(owned_shortcut_window(changed))

    def test_preview_cannot_click_send_even_with_a_visible_send_button(self):
        phone = Mock()
        driver = NativePreview(phone)
        screen = preview.Screen(preview.PACKAGE, (preview.Node('android.widget.Button', preview.SEND),))
        driver.snapshot = Mock(return_value=screen)
        with self.assertRaisesRegex(preview.StopPreview, 'send_boundary_reached'):
            driver.apply('send', screen, '13000000000', lambda: None)
        phone.shell.assert_not_called()

    def test_focused_native_phone_search_view_must_still_be_empty_and_unique(self):
        field = preview.Node('android.widget.SearchView', '', preview.OBSERVED_PHONE_SEARCH_VIEW)
        editor = (f'<node package="{PACKAGE}" class="{field.kind}" resource-id="{field.name}"'
                  ' text="手机号" focused="true" password="false" enabled="true"/>')
        require_focused_phone_input(f'<hierarchy rotation="0">{editor}</hierarchy>', field)
        for changed in (editor + editor,
                        editor.replace('focused="true"', 'focused="false"'),
                        editor.replace('password="false"', 'password="true"'),
                        editor.replace('手机号', '123'),
                        editor.replace(field.name, PACKAGE + ':id/another')):
            with self.assertRaisesRegex(preview.StopPreview, 'search_input_focus_unconfirmed'):
                require_focused_phone_input(f'<hierarchy rotation="0">{changed}</hierarchy>', field)

    def test_search_result_transition_allows_a_single_read_without_replaying_search(self):
        phone = Mock()
        phone.resumed_activity.return_value = WECHAT_PROFILE_ACTIVITY
        driver = NativePreview(phone)
        driver.awaiting_search_profile = True
        screen = preview.Screen(PACKAGE, ())
        transition = ReceiveError('chat_badge_context_changed')
        driver.capture = Mock(side_effect=[transition, screen, transition])
        self.assertIs(driver.snapshot(), screen)
        phone.monitor_context.assert_called_once_with(WECHAT_PROFILE_ACTIVITY)
        with self.assertRaisesRegex(ReceiveError, 'chat_badge_context_changed'):
            driver.snapshot()
        phone.shell.assert_not_called()

        driver.awaiting_search_profile = True
        driver.capture = Mock(side_effect=transition)
        phone.monitor_context.side_effect = transition
        with self.assertRaisesRegex(ReceiveError, 'chat_badge_context_changed'):
            driver.snapshot()
        driver.capture.assert_called_once()

    def test_handoff_requires_verified_contact_and_successful_device_cleanup(self):
        lead = '170000001'
        self.list_chat(lead)
        self.ledger.accept('203',lead,[{'direction':'inbound','type':'text','content':'old'}],
                           at_start=True,dirty_version=0)
        config = {'developmentDeviceAllowlist':['203'], 'accounts':{'203':self.account},
                  'mutexDirectory':str(self.root), 'developerLedger':'test-ledger'}
        with patch('local_customer.LocalPhone') as factory, patch('local_customer.NativePreview') as driver, patch(
            'local_customer.preview.run_preview') as preview_flow:
            phone = factory.return_value
            phone.preview_fence = self.root/'203.preview-cleanup'
            phone.badge_probe.return_value = ('message_list', ())
            phone.device_lock.return_value = contextlib.nullcontext()
            phone.reader.return_value = contextlib.nullcontext()
            preview_flow.return_value = {'status':'ready_before_send','code':'stopped_before_send','invitationSent':False}
            pending = local_preview(config,self.ledger,'203',self.account,lead)
            self.assertNotIn('handoff', pending)
            driver.return_value.open_confirmed_contact.assert_not_called()
            self.assertIsNone(self.ledger.refresh_status('203',lead))
            self.assertFalse(phone.preview_fence.exists())

            preview_flow.return_value = {'status':'stopped','code':'already_contact','invitationSent':False}
            driver.return_value.return_home.side_effect = ReceiveError('chat_reader_cleanup_unconfirmed')
            with self.assertRaisesRegex(ReceiveError,'chat_reader_cleanup_unconfirmed'):
                local_preview(config,self.ledger,'203',self.account,lead)
            self.assertTrue(phone.preview_fence.exists())
            self.assertIsNone(self.ledger.refresh_status('203',lead))

            phone.preview_fence.unlink()
            driver.return_value.return_home.side_effect = None
            result = local_preview(config,self.ledger,'203',self.account,lead)
            driver.return_value.open_confirmed_contact.assert_called_with(self.account, lead)
            self.assertEqual(result['handoff']['conversation_id'],conversation_id('203',lead))
            self.assertFalse(phone.preview_fence.exists())
            self.assertEqual(self.ledger.summary()['messages'],1)
