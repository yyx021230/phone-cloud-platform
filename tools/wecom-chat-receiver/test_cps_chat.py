import contextlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

from cps_chat import QUERY_PATH, signature
from mock_cps import create_server as create_mock_cps
from query import PATH, create_server, serve_queries
from receiver import conversation_id
from reply import PATH as SEND
from run import Pilot


class CpsChatHttpTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.secret = 'fixture-secret-32bytes'
        self.app = 'cps-test'
        self.lead = '61110202'
        self.conversation = conversation_id('202', self.lead)
        self.config = {
            'phones': {'202': [self.lead, '12']}, 'developmentDeviceAllowlist': ['202'],
            'accounts': {'202': '13000000001'}, 'ledger': str(self.root / 'chat.sqlite'),
            'callback': 'http://127.0.0.1:1/chat/events', 'callbackSecret': 'fixture-callback-secret',
            'mutexDirectory': str(self.root), 'developerLedger': str(self.root / 'locks.json'),
            'cpsChat': {'appId': self.app, 'secret': self.secret, 'deviceNumber': '202',
                        'wecomPhone': '13000000001', 'bindingVersion': 1, 'replyLead': self.lead},
        }
        self.pilot = Pilot(self.config)
        self.addCleanup(self.pilot.ledger.db.close)
        self.pilot.ledger.accept('202', self.lead, [], at_start=True, dirty_version=0)
        self.business = {'conversation_id': self.conversation, 'client_message_id': 'cps-chat-001',
                         'text': '你好，已收到。'}
        self.token = 'b'*64
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def sign(self, data, **auth):
        body = {'app_id': self.app, 'timestamp': time.time_ns()//1_000_000, 'nonce': uuid.uuid4().hex,
                **data, **auth}
        return {**body, 'sign': signature(body, self.secret)}

    def request(self, port, route, body, *, timeout=3, bearer=None):
        headers = {'Content-Type': 'application/json'}
        if bearer:
            headers['Authorization'] = 'Bearer ' + bearer
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(f'http://127.0.0.1:{port}'+route, raw, headers)
        try:
            response = self.opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_signature_matches_existing_node_cps_protocol(self):
        body = {'app_id': 'cps-test', 'timestamp': 1794196800000, 'nonce': 'nonce_vector',
                'conversation_id': '0123456789abcdef01234567', 'client_message_id': 'cps-chat-001',
                'text': '你好 & 收到'}
        self.assertEqual(signature(body, self.secret), '3e40ace6efcbf48ff678cc03fee5aaccda2d30afaf15dca28f352bbd920506ff')

    def test_signed_callbacks_cache_and_submit_after_lost_http_response(self):
        callback = create_mock_cps(str(self.root / 'callback.sqlite'),
                                   secret=self.config['callbackSecret'], delay_first_ack=2.3)
        self.addCleanup(callback.receipt_db.close)
        self.addCleanup(callback.server_close)
        thread = threading.Thread(target=callback.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(callback.shutdown)
        self.config['callback'] = f'http://127.0.0.1:{callback.server_port}/api/v1/chat/events'
        incoming = {'direction': 'inbound', 'type': 'text', 'content': 'test-inbound'}
        self.pilot.ledger.accept('202', self.lead, [incoming], at_start=True, dirty_version=0)
        self.pilot.deliver()
        self.assertEqual(self.pilot.ledger.summary()['pending'], 1)
        # Advance the retry schedule without altering the payload or collecting again.
        with self.pilot.ledger.lock, self.pilot.ledger.db:
            self.pilot.ledger.db.execute('UPDATE outbox SET next_try=0 WHERE acked=0')
        self.pilot.deliver()
        raw, deliveries = callback.receipt_db.execute('SELECT body,deliveries FROM received').fetchone()
        event = json.loads(raw)
        self.assertEqual(deliveries, 2)
        self.assertEqual(self.pilot.ledger.summary()['pending'], 0)

        gate, accepted = threading.Event(), threading.Event()
        server = self.enterContext(create_server(self.pilot, self.token, 0))
        handler = server.RequestHandlerClass
        original = handler.respond

        def delay_response(handler_instance, code, result):
            if code == 202 and handler_instance.path == SEND and not accepted.is_set():
                accepted.set()
                gate.wait(5)
            return original(handler_instance, code, result)

        handler.respond = delay_response
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            port = server.server_port
            code, cached = self.request(port, PATH, self.sign({'conversation_id': event['conversation_id']}))
            self.assertEqual((code, cached['messages']), (200, [event]))
            self.assertIsNone(self.pilot.ledger.next_refresh('202'))
            self.assertEqual(self.request(port, PATH, self.sign({'conversation_id': event['conversation_id'],
                                                                'mode': 'background'}))[0], 202)
            with self.assertRaises(TimeoutError):
                self.request(port, SEND, self.sign(self.business), timeout=.2)
            self.assertTrue(accepted.wait(2))
            code, queued = self.request(port, QUERY_PATH, self.sign({'client_message_id': self.business['client_message_id']}))
            self.assertEqual((code, queued['status']), (200, 'queued'))
            self.assertEqual(self.request(port, SEND, self.sign(self.business)), (202, queued))
            self.assertEqual(self.request(port, SEND, self.sign({**self.business, 'text': 'changed'}))[0], 409)
            with patch('reply.LocalPhone') as constructor, patch('reply.ReplyPhone') as adapter, patch(
                'run.LocalPhone', side_effect=AssertionError('phone refresh is simulated'),
            ):
                constructor.return_value.session.side_effect = contextlib.nullcontext
                adapter.return_value.prepare.return_value = ([], object())
                adapter.return_value.click_once.side_effect = lambda body, control, claim: claim()
                adapter.return_value.confirm.return_value = True
                self.config['tickSeconds'] = .05
                runner = threading.Thread(target=self.pilot.run, kwargs={'poll': False})
                runner.start()
                try:
                    deadline = time.monotonic()+3
                    status_body = {'client_message_id': self.business['client_message_id']}
                    while self.request(port, QUERY_PATH, self.sign(status_body))[1]['status'] != 'client_confirmed':
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                finally:
                    self.pilot.stop.set()
                    self.pilot.wake.set()
                    runner.join(4)
                constructor.assert_called_once_with('202', self.config['mutexDirectory'], self.config['developerLedger'])
                adapter.return_value.click_once.assert_called_once()
            code, confirmed = self.request(port, QUERY_PATH,
                                           self.sign({'client_message_id': self.business['client_message_id']}))
            self.assertEqual((code, confirmed['message_id'], confirmed['status']),
                             (200, queued['message_id'], 'client_confirmed'))
            self.assertEqual(self.request(port, SEND, self.sign(self.business)), (202, confirmed))
            self.assertIsNone(self.pilot.cps_chat.next())
        finally:
            gate.set()
            server.shutdown()
            worker.join(5)

    def test_rejects_replay_tampering_foreign_app_and_unverified_recipient(self):
        with serve_queries(self.pilot, self.token, 0) as (_, port):
            signed = self.sign({'client_message_id': 'missing'})
            self.assertEqual(self.request(port, QUERY_PATH, signed)[0], 404)
            self.assertEqual(self.request(port, QUERY_PATH, signed), (409, {'error': 'chat_cps_nonce_replayed'}))
            self.assertEqual(self.request(port, QUERY_PATH, {**signed, 'client_message_id': 'tampered'})[0], 401)
            self.assertEqual(self.request(port, QUERY_PATH, self.sign({'client_message_id': 'x'}, app_id='foreign'))[0], 401)
            expired = self.sign({'client_message_id': 'x'}, timestamp=time.time_ns()//1_000_000-301_000)
            self.assertEqual(self.request(port, QUERY_PATH, expired)[0], 401)
            self.assertEqual(self.request(port, QUERY_PATH, b'{"sign":"a","sign":"b"}')[0], 400)
            other = {**self.business, 'conversation_id': conversation_id('202', '12')}
            self.assertEqual(self.request(port, SEND, self.sign(other))[0], 403)
            self.assertEqual(self.request(port, SEND, self.business, bearer=self.token)[0], 404)
            self.assertIsNone(self.pilot.cps_chat.next())

    def test_claim_after_timeout_and_binding_version_change_remain_fenced(self):
        with serve_queries(self.pilot, self.token, 0) as (_, port):
            _, job = self.request(port, SEND, self.sign(self.business))
            with patch('reply.LocalPhone') as constructor, patch('reply.ReplyPhone') as adapter:
                constructor.return_value.session.side_effect = contextlib.nullcontext
                adapter.return_value.prepare.return_value = ([], object())

                def lose_result(body, control, claim):
                    claim()
                    raise TimeoutError

                adapter.return_value.click_once.side_effect = lose_result
                self.pilot.cps_chat.run(self.pilot.cps_chat.next())
                adapter.return_value.click_once.assert_called_once()
        reopened = Pilot(dict(self.config, cpsChat=dict(self.config['cpsChat'], bindingVersion=2)))
        self.addCleanup(reopened.ledger.db.close)
        with serve_queries(reopened, self.token, 0) as (_, port):
            code, prior = self.request(port, SEND, self.sign(self.business))
            self.assertEqual((code, prior['message_id'], prior['status']), (202, job['message_id'], 'unknown'))
            self.assertEqual(self.request(port, SEND, self.sign({**self.business, 'client_message_id': 'new'}))[0], 409)
            self.assertIsNone(reopened.cps_chat.next())

    def test_queued_task_and_signed_nonce_survive_restart_with_new_binding(self):
        first_request = self.sign(self.business, timestamp=time.time_ns()//1_000_000+250_000)
        with serve_queries(self.pilot, self.token, 0) as (_, port):
            code, original = self.request(port, SEND, first_request)
            self.assertEqual((code, original['status']), (202, 'queued'))
        config = dict(self.config, cpsChat=dict(self.config['cpsChat'], bindingVersion=2, replyLead='12'))
        reopened = Pilot(config)
        self.addCleanup(reopened.ledger.db.close)
        self.assertIsNone(reopened.cps_chat.next())
        with serve_queries(reopened, self.token, 0) as (_, port):
            self.assertEqual(self.request(port, SEND, first_request), (409, {'error': 'chat_cps_nonce_replayed'}))
            code, prior = self.request(port, SEND, self.sign(self.business))
            self.assertEqual((code, prior['message_id'], prior['status'], prior['error']),
                             (202, original['message_id'], 'failed_before_send', 'chat_reply_binding_changed'))
