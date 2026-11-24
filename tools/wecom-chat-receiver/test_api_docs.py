"""Exercise delivered documentation/client against isolated CPS routes; no phones."""
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
import urllib.request

from cps_chat import signature
from mock_cps import create_server
from query import serve_queries
from receiver import conversation_id
from run import Pilot


CONTRACT = Path(__file__).resolve().parent / 'contract'
spec = importlib.util.spec_from_file_location('doc_client', CONTRACT / 'downloads/cps_chat_client.py')
client_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client_module)


class ApiDocumentationTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.secret = 'fixture-secret-32bytes'
        self.callback_secret = 'fixture-callback-secret'
        self.pilot = Pilot(dict(phones={'202': ['12']}, developmentDeviceAllowlist=['202'],
            accounts={'202': '13000000001'}, ledger=str(root / 'test.sqlite'),
            callback='http://127.0.0.1:1/chat/events', callbackSecret=self.callback_secret,
            mutexDirectory=str(root), developerLedger=str(root / 'locks.json'),
            cpsChat=dict(appId='cps-test', secret=self.secret, deviceNumber='202',
                         wecomPhone='13000000001', bindingVersion=1, replyLead='12')))
        self.addCleanup(self.pilot.ledger.db.close)
        self.messages = [dict(direction='inbound', type='text', content=t) for t in ['A', 'A', 'B']]
        self.pilot.ledger.accept('202', '12', self.messages, at_start=True, dirty_version=0)
        self.conversation = conversation_id('202', '12')
        _, port = self.enterContext(serve_queries(self.pilot, 'b' * 64, 0))
        self.client = client_module.ChatClient(f'http://127.0.0.1:{port}', 'cps-test', self.secret)
        self.client.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), client_module._NoRedirect())

    def test_documented_vector_matches_client_and_actual_signer(self):
        source = (CONTRACT / 'cps-wecom-chat-api.md').read_text()
        vector = json.loads(re.search(r'```json\n(.*?)\n```', source, re.S)[1])
        expected = '3e40ace6efcbf48ff678cc03fee5aaccda2d30afaf15dca28f352bbd920506ff'
        self.assertEqual(client_module.sign_body(vector, self.secret), expected)
        self.assertIn(expected, source)
        signed_requests = [json.loads(raw) for raw in re.findall(r'```json\n(.*?)\n```', source, re.S)
                           if '"app_id"' in raw and '"sign"' in raw]
        self.assertEqual(len(signed_requests), 3)
        for request in signed_requests:
            self.assertEqual(request['sign'], signature(request, self.secret))
            self.assertEqual(request['sign'], client_module.sign_body(request, self.secret))
        for extra in [dict(z=False, a=0, blank='', omitted=None), dict(text='中文 &= 😀')]:
            data = dict(vector, **extra)
            self.assertEqual(client_module.sign_body(data, self.secret), signature(data, self.secret))
        with self.assertRaises(ValueError):
            client_module.sign_body(dict(vector, nested={}), self.secret)

    def test_downloaded_client_retries_same_business_and_parses_errors(self):
        request = dict(conversation_id=self.conversation, client_message_id='doc-reply-0001', text='文档测试')
        first = self.client.call('/api/v1/chat/messages/send', request)
        self.assertEqual(set(first), {'message_id', 'client_message_id', 'conversation_id', 'status', 'error'})
        self.assertEqual(first['status'], 'queued')
        self.assertEqual(self.client.call('/api/v1/chat/messages/send', request), first)
        self.assertEqual(self.client.call('/api/v1/chat/messages/query', {'client_message_id': request['client_message_id']}), first)
        with self.assertRaises(client_module.ChatApiError) as error:
            self.client.call('/api/v1/chat/messages/send', dict(request, text='冲突'))
        self.assertEqual((error.exception.status, error.exception.payload['error']), (409, 'chat_reply_id_conflict'))
        self.assertEqual(self.pilot.ledger.db.execute('select count(*)from cps_chat_reply').fetchone()[0], 1)
        self.assertIsNone(self.pilot.ledger.db.execute('select * from cps_chat_nonce where nonce is null').fetchone())

    def test_cache_cursor_repeated_text_and_background_merge(self):
        path = '/api/v1/chat/conversations/sync'
        after = 0; rows = []
        while True:
            result = self.client.call(path, dict(conversation_id=self.conversation, after_occurrence=after, limit=1))
            self.assertNotIn('refresh', result)
            rows.extend(result['messages']); after = result['next_after_occurrence']
            if not result['has_more']: break
        self.assertEqual([m['content'] for m in rows], ['A', 'A', 'B'])
        self.assertEqual(len({m['message_id'] for m in rows}), 3)
        first = self.client.call(path, dict(conversation_id=self.conversation, mode='background'))
        again = self.client.call(path, dict(conversation_id=self.conversation, mode='background'))
        self.assertEqual(first['refresh'], again['refresh'])
        self.assertEqual(first['status'], 'cached')
        self.assertEqual(first['refresh']['status'], 'pending')
        with self.assertRaises(client_module.ChatApiError) as error:
            self.client.call(path, dict(conversation_id=self.conversation, mode='sync'))
        self.assertEqual((error.exception.status, error.exception.payload['error']), (400, 'chat_query_invalid'))

    def test_callback_raw_bytes_signature_and_lost_ack_keep_original_event(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        server = create_server(str(Path(folder) / 'callbacks.sqlite'), secret=self.callback_secret, fail_first=1)
        thread = threading.Thread(target=server.serve_forever); thread.start()
        try:
            self.pilot.config['callback'] = f'http://127.0.0.1:{server.server_port}/api/v1/chat/events'
            self.pilot.deliver()
            self.assertEqual(self.pilot.ledger.summary()['pending'], 1)
            with self.pilot.ledger.db:
                self.pilot.ledger.db.execute('update outbox set next_try=0 where acked=0')
            self.pilot.deliver()
            records = server.receipt_db.execute('select event_id,body,deliveries from received').fetchall()
            self.assertEqual(sorted(r[2] for r in records), [1, 1, 2])
            for event_id, raw, _ in records:
                sig = hmac.new(self.callback_secret.encode(), raw, hashlib.sha256).hexdigest()
                headers = {'X-Chat-Signature': sig, 'X-Event-ID': event_id}
                event = client_module.verify_event(bytes(raw), headers, self.callback_secret)
                self.assertEqual(event['event_id'], event_id)
                with self.assertRaises(ValueError):
                    client_module.verify_event(bytes(raw) + b' ', headers, self.callback_secret)
            self.assertEqual(self.pilot.ledger.summary()['pending'], 0)
        finally:
            server.shutdown(); thread.join(3); server.server_close(); server.receipt_db.close()

    def test_openapi_and_markdown_examples_match_real_response_shape(self):
        spec = json.loads((CONTRACT / 'downloads/wecom-chat-openapi.json').read_text())
        self.assertEqual(set(spec['paths']), {'/api/v1/chat/messages/send', '/api/v1/chat/messages/query', '/api/v1/chat/conversations/sync'})
        self.assertEqual(set(spec['webhooks']), {'messageReceived'})
        for operation in (p['post'] for p in spec['paths'].values()):
            schema = operation['requestBody']['content']['application/json']['schema']
            self.assertTrue({'app_id', 'timestamp', 'nonce', 'sign'} <= set(schema['required']))
            self.assertEqual(operation['security'], [])
        for raw in re.findall(r'```json\n(.*?)\n```', (CONTRACT / 'cps-wecom-chat-api.md').read_text(), re.S):
            self.assertIsInstance(json.loads(raw), dict)
        sync = self.client.call('/api/v1/chat/conversations/sync', dict(conversation_id=self.conversation))
        expected = spec['components']['schemas']['CachedConversation']['required']
        self.assertEqual(set(sync), set(expected))


if __name__ == '__main__':
    unittest.main()
