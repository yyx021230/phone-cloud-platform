import contextlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from query import DEVELOPMENT_DEVICES_PATH, PATH, serve_queries
from mock_cps import create_server as create_mock_cps
from phone import LocalPhone, PACKAGE
from receiver import ReceiveError, conversation_id
from run import Pilot


def message(content):
    return {'direction': 'inbound', 'type': 'text', 'content': content}


def chat_page(title,composer=False):
    children=[{'payload':{'name':PACKAGE+':id/o6j','text':title,'visible':True}}]
    if composer:children.append({'payload':{'name':PACKAGE+':id/iu5','type':'android.widget.EditText','visible':True}})
    return {'children':children}


class ConversationQueryTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.pilot = Pilot({
            'phones': {'200': ['1', '2'], '202': ['3']},
            'developmentDeviceAllowlist': ['200'],
            'accounts': {'200': '13000000000'},
            'ledger': str(Path(directory) / 'test.sqlite'),
            'callback': 'http://127.0.0.1:1/chat/events',
            'mutexDirectory': directory,
            'developerLedger': str(Path(directory) / 'dev.json'),
        })
        self.addCleanup(self.pilot.ledger.db.close)
        self.prior = [message('first'), message('checkpoint')]
        self.pilot.ledger.accept('200', '1', self.prior, at_start=True, dirty_version=0)
        self.public_id = conversation_id('200', '1')
        self.token = 'a' * 64
        host, port = self.enterContext(serve_queries(self.pilot, self.token, 0))
        self.url = f'http://{host}:{port}{PATH}'

    def request(self, token=None, **fields):
        req = urllib.request.Request(
            self.url, json.dumps({'conversation_id': self.public_id, **fields}).encode(),
            headers={'Authorization': 'Bearer ' + (self.token if token is None else token),
                     'Content-Type': 'application/json'}, method='POST',
        )
        try:
            response = urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)

    def test_configured_but_unlisted_device_cannot_use_existing_history_or_jobs(self):
        ledger = self.pilot.ledger
        ledger.register('202', ['3'], '13000000001')
        ledger.accept('202', '3', self.prior, at_start=True, dirty_version=0)
        queued = ledger.queue_refresh('202', '3', None, 20)
        excluded_id = conversation_id('202', '3')
        with patch('run.LocalPhone') as phone:
            for mode in ('sync', 'background', 'cache'):
                self.assertEqual(self.request(conversation_id=excluded_id, mode=mode)[0], 404)
            self.pilot.tick('202')
            self.pilot.run_refresh('202', ledger.next_refresh('202'))
            phone.assert_not_called()
        self.assertEqual(ledger.refresh_status('202', '3')['id'], queued['refresh']['id'])
        self.assertTrue(all(json.loads(row['payload'])['device_number'] == '200'
                            for row in ledger.pending(phones=self.pilot.phones)))
        self.assertEqual(len(ledger.pending()), 4)
        self.assertFalse(ledger.has_due_events(phones=[]))
        path = self.url.removesuffix(PATH) + DEVELOPMENT_DEVICES_PATH
        req = urllib.request.Request(path, headers={'Authorization': 'Bearer ' + self.token})
        with urllib.request.urlopen(req, timeout=3) as response:
            self.assertEqual(json.load(response), {'devices': ['200'], 'reply_conversation_id': None})
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(path, timeout=3)
        self.assertEqual(rejected.exception.code, 401)
        rejected.exception.close()

    def test_missing_allowlist_disables_devices_and_reply(self):
        config = {**self.pilot.config, 'replyTestLead': '1'}
        del config['developmentDeviceAllowlist']
        paused = Pilot(config)
        self.addCleanup(paused.ledger.db.close)
        self.assertEqual(paused.development_devices(), {'devices': [], 'reply_conversation_id': None})
        with self.assertRaisesRegex(ReceiveError, 'chat_conversation_not_found'):
            paused.queue_conversation(self.public_id, None, 20)
        for invalid in ('200', ['200', '200'], [200], ['999']):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'allowlist_invalid'):
                Pilot(dict(config, developmentDeviceAllowlist=invalid))

    def test_live_read_returns_increment_with_original_ids_and_paging(self):
        history = self.prior + [message('same text'), message('same text')]
        with patch('run.LocalPhone') as phone:
            phone.return_value.session.side_effect = contextlib.nullcontext
            phone.return_value.read_chat.return_value = (history, True)
            phone.return_value.wake_before = 'Awake'
            code, first = self.request(after_occurrence=2, limit=1)
            self.assertEqual(code, 200)
            self.assertEqual((first['new_messages'], first['latest_occurrence']), (2, 4))
            self.assertEqual(first['next_after_occurrence'], 3)
            self.assertTrue(first['has_more'])
            code, replay = self.request(after_occurrence=2)
            self.assertEqual(code, 200)
            self.assertEqual(replay['new_messages'], 0)
            self.assertFalse(replay['has_more'])
            self.assertEqual([row['occurrence'] for row in replay['messages']], [3, 4])
            self.assertEqual(replay['messages'][0], first['messages'][0])
            self.assertNotEqual(replay['messages'][0]['event_id'], replay['messages'][1]['event_id'])
            self.assertIn('server_ms', replay['timing_ms'])
            self.assertEqual(phone.return_value.read_chat.call_count, 2)
        self.assertEqual(len(self.pilot.ledger.pending()), 4)

    def test_invalid_unknown_uninitialized_and_busy_do_not_access_phone(self):
        with patch('run.LocalPhone') as phone:
            self.assertEqual(self.request(token='wrong')[0], 401)
            self.assertEqual(self.request(after_occurrence=True)[0], 400)
            self.assertEqual(self.request(conversation_id='0' * 24)[0], 404)
            self.assertEqual(self.request(conversation_id=conversation_id('200', '2'))[0], 409)
            self.assertEqual(self.request(after_occurrence=3), (409, {'error': 'chat_cursor_ahead'}))
            with self.pilot.phone_locks['200']:
                self.assertEqual(self.request(), (409, {'error': 'chat_device_busy'}))
            phone.assert_not_called()

    def test_cache_pages_do_not_queue_refresh_or_wait_for_phone(self):
        with patch('run.LocalPhone') as phone, self.pilot.phone_locks['200']:
            self.assertEqual(self.request(mode='cache', token='wrong')[0], 401)
            code, first = self.request(mode='cache', after_occurrence=0, limit=1)
            self.assertEqual((code, first['status']), (200, 'cached'))
            self.assertTrue(first['has_more'])
            self.assertNotIn('refresh', first)
            code, second = self.request(mode='cache', after_occurrence=first['next_after_occurrence'])
            self.assertEqual(code, 200)
            self.assertFalse(second['has_more'])
            self.assertEqual([page['messages'][0]['occurrence'] for page in (first, second)], [1, 2])
            self.assertEqual(self.request(mode='cache', after_occurrence=3), (409, {'error': 'chat_cursor_ahead'}))
            self.assertEqual(self.request(mode='cache', conversation_id=conversation_id('200', '2')),
                             (409, {'error': 'chat_history_not_ready'}))
            phone.assert_not_called()
        self.assertIsNone(self.pilot.ledger.refresh_status('200', '1'))
        self.assertFalse(self.pilot.wake.is_set())

    def test_alignment_failure_keeps_ledger_and_allows_next_request(self):
        with patch('run.LocalPhone') as phone:
            phone.return_value.session.side_effect = contextlib.nullcontext
            phone.return_value.read_chat.side_effect = ReceiveError('chat_anchor_missing')
            self.assertEqual(self.request(), (503, {'error': 'chat_anchor_missing'}))
            phone.return_value.read_chat.side_effect = None
            phone.return_value.read_chat.return_value = (self.prior, True)
            phone.return_value.wake_before = 'Awake'
            code, response = self.request()
            self.assertEqual(code, 200)
            self.assertEqual(response['new_messages'], 0)
            self.assertEqual(response['latest_occurrence'], 2)

    def test_background_returns_cache_before_phone_finishes_and_callbacks_only_new_event(self):
        mock = create_mock_cps(str(Path(self.pilot.config['mutexDirectory']) / 'cps.sqlite'))
        mock_thread = threading.Thread(target=mock.serve_forever)
        mock_thread.start()
        self.pilot.config['callback'] = f'http://127.0.0.1:{mock.server_port}/chat/events'
        self.pilot.config['tickSeconds'] = .05
        for old in self.pilot.ledger.pending():
            self.pilot.ledger.delivered(old['id'], True)
        reading = threading.Event()
        release = threading.Event()
        runner = threading.Thread(target=self.pilot.run, kwargs={'poll': False})
        try:
            with patch('run.LocalPhone') as phone:
                def read_chat(*_):
                    reading.set()
                    if not release.wait(5):
                        raise RuntimeError('test did not release the fake reader')
                    return self.prior + [message('new')], True

                phone.return_value.session.side_effect = contextlib.nullcontext
                phone.return_value.read_chat.side_effect = read_chat
                runner.start()
                try:
                    code, response = self.request(mode='background', after_occurrence=1)
                    self.assertEqual(code, 202)
                    self.assertEqual(response['status'], 'cached')
                    self.assertEqual([row['occurrence'] for row in response['messages']], [2])
                    self.assertTrue(reading.wait(3))
                    self.assertEqual(self.request(mode='background')[1]['refresh']['id'], response['refresh']['id'])
                    self.assertEqual(self.request()[0], 409)
                    self.assertEqual(self.pilot.ledger.latest_occurrence('200', '1'), 2)
                    release.set()
                    deadline = time.monotonic() + 3
                    while True:
                        # The message and outbox insert are atomic. Observe
                        # both under that same lock so an empty old outbox
                        # cannot be combined with a newly committed message.
                        with self.pilot.ledger.lock:
                            pending=self.pilot.ledger.summary()['pending']
                            latest=self.pilot.ledger.latest_occurrence('200','1')
                        if not pending and latest>2:break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    req = urllib.request.Request(
                        self.url + '/' + self.public_id, headers={'Authorization': 'Bearer ' + self.token},
                    )
                    with urllib.request.urlopen(req, timeout=3) as status:
                        refresh = json.load(status)['refresh']
                    self.assertEqual((refresh['status'], refresh['new_messages']), ('synced', 1))
                    self.assertEqual(phone.return_value.read_chat.call_count, 1)
                    body, deliveries = mock.receipt_db.execute('SELECT body,deliveries FROM received').fetchone()
                    self.assertEqual((json.loads(body)['occurrence'], deliveries), (3, 1))
                finally:
                    release.set()
                    self.pilot.stop.set()
                    self.pilot.wake.set()
                    runner.join(6)
        finally:
            mock.shutdown()
            mock_thread.join(3)
            mock.server_close()
            mock.receipt_db.close()

    def test_background_queue_survives_reopen_and_busy_reschedules(self):
        code, initial = self.request(mode='background')
        self.assertEqual(code, 202)
        reopened = Pilot(self.pilot.config)
        try:
            job = reopened.ledger.next_refresh('200')
            self.assertEqual(job['id'], initial['refresh']['id'])
            with patch('run.LocalPhone', side_effect=ReceiveError('chat_device_busy')):
                reopened.run_refresh('200', job)
            self.assertIsNone(reopened.ledger.next_refresh('200'))
            status = reopened.conversation_refresh(self.public_id)['refresh']
            self.assertEqual((status['status'], status['error']), ('pending', 'chat_device_busy'))
            with reopened.ledger.lock, reopened.ledger.db:
                reopened.ledger.db.execute('UPDATE manual_refresh SET next_try=0')
            with patch('run.LocalPhone', side_effect=ReceiveError('chat_anchor_missing')):
                reopened.run_refresh('200', reopened.ledger.next_refresh('200'))
            status = reopened.conversation_refresh(self.public_id)['refresh']
            self.assertEqual((status['status'], status['error']), ('failed', 'chat_anchor_missing'))
            self.assertEqual(reopened.ledger.latest_occurrence('200', '1'), 2)
        finally:
            reopened.ledger.db.close()


class WecomStartupTest(unittest.TestCase):
    def test_activity_does_not_mean_ready_until_window_focus_matches(self):
        phone=object.__new__(LocalPhone);phone.deadline=time.monotonic()+120
        main=(PACKAGE,'.launch.WwMainActivity')
        with patch.object(phone,'guard'),patch('phone.time.sleep'),patch.object(
            phone,'resumed_activity',return_value=main),patch.object(
            phone,'monitor_focus',side_effect=[None,('com.android.systemui','.Dialog'),main])as focus:
            phone.wait_for_wecom();self.assertEqual(focus.call_count,3)
        with patch.object(phone,'guard'),patch('phone.time.sleep'),patch.object(
            phone,'resumed_activity',return_value=main),patch.object(phone,'monitor_focus',return_value=None),patch(
            'phone.time.monotonic',side_effect=[0,0,2,5]),self.assertRaisesRegex(ReceiveError,'chat_wrong_foreground'):
            phone.wait_for_wecom()

    def test_waits_for_wecom_beyond_splash_and_times_out_on_wrong_app(self):
        phone = object.__new__(LocalPhone)
        phone.deadline = time.monotonic() + 120
        with patch.object(phone, 'guard'), patch('phone.time.sleep'), patch.object(
            phone, 'resumed_activity', side_effect=[
                ('com.android.settings', '.Settings'),
                (PACKAGE, '.launch.LaunchSplashActivity'),
                (PACKAGE, '.launch.WwMainActivity'),
            ],
        ) as resumed, patch.object(phone,'monitor_focus',return_value=(PACKAGE,'.launch.WwMainActivity')):
            phone.wait_for_wecom()
            self.assertEqual(resumed.call_count, 3)
        phone.deadline = time.monotonic()
        with patch.object(phone, 'guard'), patch.object(
            phone, 'resumed_activity', return_value=('com.android.settings', '.Settings'),
        ), self.assertRaisesRegex(ReceiveError, '^chat_wrong_foreground$'):
            phone.wait_for_wecom()

    def test_wait_for_chat_rechecks_identity_but_stops_on_other_failures(self):
        phone = object.__new__(LocalPhone)
        phone.deadline = time.monotonic() + 120
        with patch.object(phone, 'tree',return_value=chat_page('1',True)), patch.object(phone, 'resumed_activity', return_value=('com.tencent.wework', '.other')), patch('phone.time.sleep'), patch(
            'phone.extract_messages', side_effect=[ReceiveError('chat_identity_unconfirmed'), ([], {})],
        ) as extract:
            phone.wait_for_chat('1')
            self.assertEqual(extract.call_count, 2)
        with patch.object(phone, 'tree',return_value=chat_page('1',True)), patch.object(phone,'resumed_activity',return_value=(PACKAGE,'.other')), patch(
            'phone.extract_messages', side_effect=ReceiveError('chat_message_type_unsupported'),
        ) as extract, self.assertRaisesRegex(ReceiveError, '^chat_message_type_unsupported$'):
            phone.wait_for_chat('1')
        self.assertEqual(extract.call_count, 1)

    def test_confirmed_function_pages_are_terminal_but_unknown_readonly_chat_is_not(self):
        phone = object.__new__(LocalPhone)
        phone.deadline = time.monotonic() + 120
        cases = [
            ('资讯', '.commonFlutter.IndustryNewsListActivity', 'chat_identity_unconfirmed', True),
            ('打卡', '.msg.controller.MessageListActivity', 'chat_readonly_content_unavailable', True),
            ('客户联系', '.msg.controller.EnterpriseCustomerMessageListActivity', 'chat_readonly_content_unavailable', True),
            ('其他会话', '.msg.controller.MessageListActivity', 'chat_readonly_content_unavailable', True),
            ('打卡', '.msg.controller.ExternalGroupMessageListActivity', 'chat_readonly_content_unavailable', False),
        ]
        for title, activity, original, ignored in cases:
            clock=[0]
            def tick():clock[0]+=.5;return clock[0]
            with self.subTest(title=title, activity=activity), patch.object(phone, 'tree',return_value=chat_page(title)), patch.object(
                phone, 'resumed_activity', return_value=(PACKAGE, activity),
            ), patch.object(phone,'monitor_context'),patch('phone.time.monotonic',side_effect=tick),patch('phone.time.sleep'),patch.object(phone, 'read_messages_for_title', side_effect=ReceiveError(original)) as read:
                expected = 'chat_non_conversation_entry' if ignored else original
                with self.assertRaisesRegex(ReceiveError, '^' + expected + '$'):
                    phone.wait_for_chat(title)
                self.assertGreaterEqual(read.call_count,3 if ignored else 1)

    def test_incremental_read_continues_past_same_messages_at_different_scroll_position(self):
        phone = object.__new__(LocalPhone)
        records = [message(str(i)) for i in range(8)]
        newest = [*records[-3:], message('new')]
        with patch.object(phone, 'open_chat') as open_chat, patch.object(
            phone, 'history_latest', return_value=newest,
        ) as latest, patch.object(
            phone, 'history_signature', side_effect=['latest', 'scrolled', 'scrolled', 'older'],
        ), patch.object(
            phone, 'history_older', side_effect=[newest, records],
        ) as older, patch.object(phone, 'go_home') as go_home:
            self.assertEqual(phone.read_chat('1', records), ([*records, message('new')], False))
        open_chat.assert_called_once_with('1')
        latest.assert_called_once_with('1')
        self.assertEqual(older.call_count, 2)
        go_home.assert_called_once_with(after_read=True)

    def test_native_incremental_search_can_find_a_checkpoint_after_twelve_viewports(self):
        phone = object.__new__(LocalPhone)
        phone.phone = '204'
        records = [message(str(i)) for i in range(8)]
        newest = [*records[-2:], message('new')]
        for expired in (False, True):
            with self.subTest(expired=expired), patch.object(phone,'open_chat'), patch.object(
                phone,'history_latest',return_value=newest,
            ), patch.object(phone,'history_signature',side_effect=map(str,range(60))), patch.object(
                phone,'history_older',side_effect=[newest]*12+[records],
            ) as older, patch.object(phone,'history_should_yield',return_value=expired), patch.object(phone,'go_home'):
                if expired:
                    with self.assertRaisesRegex(ReceiveError,'chat_history_budget_exceeded'):
                        phone.read_chat('1',records)
                    self.assertEqual(older.call_count,12)
                else:
                    self.assertEqual(phone.read_chat('1',records),([*records,message('new')],False))
                    self.assertEqual(older.call_count,13)

    def test_badge_read_taps_verified_row_without_search(self):
        phone = object.__new__(LocalPhone)
        records = [message('first'), message('checkpoint')]
        body = {'viewport': True}
        title = {'text': '1'}
        with patch.object(phone, 'open_chat') as search, patch.object(phone, 'tap') as tap, patch.object(
            phone, 'wait_for_chat', return_value=(records, body),
        ) as wait, patch.object(phone, 'history_latest', return_value=records), patch.object(phone, 'go_home'):
            self.assertEqual(phone.read_chat('1', records, unread_row=(title, 'signature')), (records, False))
        search.assert_not_called()
        tap.assert_called_once_with(title, recent_row=True, unread_signature='signature')
        wait.assert_called_once_with('1')

    def test_return_skips_only_known_activities_and_still_checks_home_tree(self):
        phone = object.__new__(LocalPhone)
        with patch.object(phone, 'guard'), patch('phone.time.sleep'), patch.object(
            phone, 'resumed_activity', side_effect=[
                (PACKAGE, '.msg.controller.ExternalWechatUserMessageListActivity'),
                (PACKAGE, '.contact.controller.globalsearch.GlobalSearchActivityV2'),
                (PACKAGE, '.launch.WwMainActivity'),
            ],
        ), patch.object(phone, 'shell') as shell, patch.object(
            phone, 'tree', return_value={'payload': {}, 'children': []},
        ) as tree, patch('phone.is_home', return_value=True):
            phone.go_home(after_read=True)
        self.assertEqual([call.args for call in shell.call_args_list], [('input keyevent 4',)] * 2)
        tree.assert_called_once_with()
