import contextlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from query import serve_queries
from receiver import Ledger, ReceiveError
from reply import PATH, ReplyPhone, ReplyPilot, observed_reply


def msg(content, direction='outbound'):
    return dict(type='text', content=content, direction=direction)


class ReplyPilotTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.ledger = Ledger(str(Path(folder) / 'test.sqlite'))
        self.addCleanup(self.ledger.db.close)
        self.ledger.register('200', ['12'], '13000000000')
        self.ledger.accept('200', '12', [msg('old')], at_start=True, dirty_version=0)
        self.pilot = SimpleNamespace(ledger=self.ledger, phone_locks={'200': threading.Lock()},
                                     config={'mutexDirectory':'unused', 'developerLedger':'unused'},
                                     queue_conversation=Mock(), wake=threading.Event())
        self.reply = self.pilot.reply = ReplyPilot(self.pilot, '12')
        self.request = dict(conversation_id=self.reply.public_id, client_message_id='a'*32, text='中文预检')

    def test_loopback_http_authenticated_same_id_only_and_no_other_recipient(self):
        with serve_queries(self.pilot, 'f'*64, 0) as (_, port):
            base = 'http://127.0.0.1:' + str(port) + PATH
            def call(path='', body=None, token='f'*64):
                req = urllib.request.Request(base+path, None if body is None else json.dumps(body).encode(),
                                             headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
                try:
                    response = urllib.request.urlopen(req, timeout=2)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response as r:
                    return r.status, json.load(r)
            self.assertEqual(call(body=self.request, token='no')[0], 401)
            self.assertEqual(call(body=dict(self.request, conversation_id='0'*24))[0], 403)
            first = call(body=self.request)
            self.assertEqual(first[0], 202)
            self.assertEqual(call(body=self.request), first)
            self.assertEqual(call(body=dict(self.request, text='changed'))[0], 409)
            self.assertEqual(call('/'+'a'*32)[1], first[1])

    def test_claim_survives_restart_and_blocks_replay(self):
        self.reply.submit(self.request)
        self.reply.transition('a'*32, 'queued', 'preparing')
        self.reply.transition('a'*32, 'preparing', 'send_claimed')
        restored = ReplyPilot(self.pilot, '12')
        self.assertEqual(restored.submit(self.request)['status'], 'unknown')
        self.assertIsNone(restored.next())
        with self.assertRaisesRegex(ReceiveError, 'previous_unresolved'):
            restored.submit(dict(self.request, client_message_id='b'*32))

    def test_http_send_and_status_return_same_confirmed_task_after_retry(self):
        with serve_queries(self.pilot, 'f'*64, 0) as (_, port):
            url = f'http://127.0.0.1:{port}{PATH}'
            headers = {'Authorization': 'Bearer ' + 'f'*64, 'Content-Type': 'application/json'}

            def call(path, body=None):
                req = urllib.request.Request(url + path, body, headers)
                with urllib.request.urlopen(req, timeout=3) as response:
                    return response.status, json.load(response)

            raw = json.dumps(self.request).encode()
            status, queued = call('', raw)
            self.assertEqual((status, queued['status']), (202, 'queued'))
            with patch('reply.LocalPhone') as constructor, patch('reply.ReplyPhone') as adapter:
                constructor.return_value.session.side_effect = contextlib.nullcontext
                phone = adapter.return_value
                phone.prepare.return_value = ([], object())
                phone.click_once.side_effect = lambda body, control, claim: claim()
                phone.confirm.return_value = True
                self.reply.run(self.reply.next())
                self.assertIsNone(self.reply.next())
                phone.click_once.assert_called_once()
            status, confirmed = call('/' + queued['message_id'])
            self.assertEqual((status, confirmed['status']), (200, 'client_confirmed'))
            self.assertEqual(call('', raw), (202, confirmed))
            self.assertEqual(confirmed['message_id'], queued['message_id'])
            self.pilot.queue_conversation.assert_called_once_with(self.reply.public_id, None, 20)

    def test_click_error_is_unknown_and_never_queued_again(self):
        self.reply.submit(self.request)
        job = self.reply.next()
        with patch('reply.LocalPhone') as constructor, patch('reply.ReplyPhone') as adapter:
            constructor.return_value.session.side_effect = contextlib.nullcontext
            phone = adapter.return_value
            phone.prepare.return_value = ([], object())
            def crash(body, control, claim):
                claim()
                self.assertEqual(self.reply.status(job['id'])['status'], 'send_claimed')
                raise TimeoutError
            phone.click_once.side_effect = crash
            self.reply.run(job)
            self.assertEqual(self.reply.status(job['id'])['status'], 'unknown')
            self.assertIsNone(self.reply.next())
            phone.click_once.assert_called_once()
            self.pilot.queue_conversation.assert_not_called()

    def test_preexisting_draft_is_never_cleared(self):
        adapter = ReplyPhone(Mock(), '12')
        adapter.screen = Mock(return_value=([], {'text':'same'}))
        adapter.set_editor = Mock()
        with self.assertRaisesRegex(ReceiveError, 'existing_draft'):
            adapter.prepare('same')
        adapter.clear_owned_draft('same')
        adapter.set_editor.assert_not_called()

    def test_new_outbound_requires_context_and_correct_direction(self):
        before = [msg('before'),msg('same')]
        self.assertFalse(observed_reply(before,before,'same'))
        self.assertFalse(observed_reply(before,before+[msg('same','inbound')],'same'))
        self.assertTrue(observed_reply(before,before+[msg('same')],'same'))
        self.assertFalse(observed_reply(before,[msg('same')],'same'))

    def test_identical_tail_uses_a_longer_unique_context_without_guessing(self):
        before = [msg('different','inbound'), *[msg('same','inbound') for _ in range(3)]]
        self.assertTrue(observed_reply(before,before+[msg('reply')],'reply'))
        self.assertFalse(observed_reply(before,before[-3:]+[msg('reply')],'reply'))

    def test_failed_send_after_open_still_reconciles_new_inbound_messages(self):
        self.reply.submit(self.request)
        with patch('reply.LocalPhone') as constructor, patch('reply.ReplyPhone') as adapter:
            constructor.return_value.session.side_effect = contextlib.nullcontext
            phone = adapter.return_value
            phone.entered = True
            phone.prepare.side_effect = ReceiveError('chat_reply_existing_draft')
            self.reply.run(self.reply.next())
            self.assertEqual(self.reply.status('a'*32)['status'], 'failed_before_send')
            phone.click_once.assert_not_called()
            self.pilot.queue_conversation.assert_called_once_with(self.reply.public_id, None, 20)

    def test_unconfirmed_editor_write_never_claims_or_clears_a_draft(self):
        adapter = ReplyPhone(Mock(), '12')
        adapter.screen = Mock(return_value=([], {'text':'','desc':''}))
        adapter.device.history_latest.return_value = []
        adapter.set_editor = Mock(side_effect=ReceiveError('chat_reply_native_action_unconfirmed'))
        with self.assertRaisesRegex(ReceiveError, 'action_unconfirmed'):
            adapter.prepare('same')
        self.assertFalse(adapter.owned_draft)
        adapter.screen.return_value = ([], {'text':'same','desc':''})
        adapter.clear_owned_draft('same')
        self.assertEqual(adapter.set_editor.call_count, 1)
