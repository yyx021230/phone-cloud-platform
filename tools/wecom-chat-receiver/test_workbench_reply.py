import contextlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.request
import urllib.error

from receiver import ReceiveError, conversation_id
from run import Pilot
from query import serve_queries
from workbench_reply import WorkbenchReplies
from bootstrap import INVENTORY_SCOPE


class WorkbenchReplyTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.config = dict(phones={'201':['12'], '203':['12']}, developmentDeviceAllowlist=['201','203'],
                           accounts={'201':'13000000000','203':'13000000001'}, ledger=str(Path(folder)/'test.sqlite'),
                           callback='http://127.0.0.1:1/chat/events', mutexDirectory=folder,
                           developerLedger=str(Path(folder)/'dev.json'), autoDiscover=False,
                           workbenchReplyEnabled=True, tickSeconds=.005)
        self.pilot = Pilot(self.config)
        self.addCleanup(self.pilot.ledger.db.close)
        for phone in ('201','203'):
            self.pilot.ledger.accept(phone, '12', [dict(direction='inbound',type='text',content='old')],
                                     at_start=True,dirty_version=0)
        for item in self.pilot.ledger.pending():self.pilot.ledger.delivered(item['id'],True)
        self.sender = self.pilot.reply
        self.request = dict(conversation_id=conversation_id('201','12'),client_message_id='a'*32,text='本地回复')

    def test_http_repeated_submission_and_result_share_one_job(self):
        with serve_queries(self.pilot,'f'*64,0)as(_,port):
            def call(body=None,suffix=''):
                req=urllib.request.Request(f'http://127.0.0.1:{port}/api/v1/chat/messages/send'+suffix,
                     json.dumps(body).encode()if body is not None else None,
                     {'Authorization':'Bearer '+'f'*64,'Content-Type':'application/json'})
                try:response=urllib.request.urlopen(req,timeout=3)
                except urllib.error.HTTPError as exc:response=exc
                with response:return response.status,json.load(response)
            first=call(self.request)
            self.assertEqual(first[0],202)
            self.assertEqual(call(self.request),first)
            self.assertEqual(call(dict(self.request,text='changed'))[0],409)
            self.assertEqual(call(suffix='/'+'a'*32),(200,first[1]))
            self.assertEqual(self.pilot.ledger.db.execute('select count(*)from workbench_reply').fetchone()[0],1)

    def test_unknown_blocks_only_the_same_conversation_and_survives_restart(self):
        self.sender.submit(self.request)
        self.sender.transition('a'*32,'queued','preparing')
        self.sender.transition('a'*32,'preparing','send_claimed')
        restored=WorkbenchReplies(self.pilot)
        self.assertEqual(restored.submit(self.request)['status'],'unknown')
        with self.assertRaisesRegex(ReceiveError,'previous_unresolved'):
            restored.submit(dict(self.request,client_message_id='b'*32))
        other=dict(self.request,conversation_id=conversation_id('203','12'),client_message_id='c'*32)
        self.assertEqual(restored.submit(other)['status'],'queued')
        self.assertIsNone(restored.next('201'))
        self.assertEqual(restored.next('203')['id'],'c'*32)

    def test_named_group_is_allowed_but_changed_binding_is_rejected(self):
        ledger=self.pilot.ledger
        self.pilot.bootstrap['201']=True;ledger.enable_bootstrap('201')
        ledger.save_inventory('201',{'scope':INVENTORY_SCOPE,'phase':'complete',
            'items':[{'name':'12','kind':'wechat'},{'name':'某群聊','kind':'non_customer'}]})
        key=next(row['lead']for row in ledger.recent_conversations('201')if row['lead']!='12')
        ledger.accept('201',key,[dict(direction='inbound',type='text',content='group old')],at_start=True,dirty_version=0)
        group=conversation_id('201',key)
        self.assertTrue(self.sender.capability(group)['enabled'])
        self.assertEqual(self.sender.submit(dict(self.request,client_message_id='b'*32,conversation_id=group))['status'],'queued')
        self.sender.submit(self.request)
        with ledger.db:ledger.db.execute("update phone_cursor set account='13000000002'where phone='201'")
        with self.assertRaisesRegex(ReceiveError,'binding_changed'):
            self.sender.verify_binding(self.sender.next('201'))

    def test_busy_201_does_not_starve_203_reply(self):
        self.sender.submit(self.request)
        self.sender.submit(dict(self.request,conversation_id=conversation_id('203','12'),client_message_id='b'*32))
        self.pilot.queue_conversation=Mock()
        with patch('reply.LocalPhone')as constructor,patch('reply.ReplyPhone')as adapter:
            constructor.return_value.session.side_effect=contextlib.nullcontext
            phone=adapter.return_value
            phone.prepare.return_value=([],object())
            phone.click_once.side_effect=lambda body,control,claim:claim()
            phone.confirm.return_value=True
            with self.pilot.phone_locks['201']:
                self.pilot.run(seconds=.08,poll=False)
                self.assertEqual(self.sender.status('a'*32)['status'],'queued')
                self.assertEqual(self.sender.status('b'*32)['status'],'client_confirmed')
            self.pilot.run(seconds=.08,poll=False)
            self.assertEqual(self.sender.status('a'*32)['status'],'client_confirmed')
            self.assertEqual(phone.click_once.call_count,2)

    def test_feature_is_opt_in_and_cannot_override_cps_mode(self):
        with self.assertRaisesRegex(ValueError,'modes_conflict'):
            Pilot(dict(self.config,replyTestLead='12'))

    def test_named_reply_freezes_recipient_and_retries_keep_the_same_job(self):
        ledger=self.pilot.ledger;self.pilot.bootstrap['201']=True;ledger.enable_bootstrap('201')
        ledger.save_inventory('201',{'scope':INVENTORY_SCOPE,'phase':'complete',
            'items':[{'name':'内部同事','kind':'non_customer'}]})
        key=ledger.recent_conversations('201')[0]['lead']
        ledger.accept('201',key,[dict(direction='inbound',type='text',content='old')],at_start=True,dirty_version=0)
        request=dict(self.request,conversation_id=conversation_id('201',key))
        first=self.sender.submit(request);self.assertEqual(self.sender.submit(request),first)
        self.assertEqual(ledger.db.execute('select count(*) from workbench_reply').fetchone()[0],1)
        ledger.bind_conversation('201',key,'改名同事')
        with ledger.db:ledger.db.execute("update bootstrap_contact set name='改名同事'where phone='201'")
        with self.assertRaisesRegex(ReceiveError,'binding_changed'):self.sender.verify_binding(self.sender.next('201'))


if __name__=='__main__':unittest.main()
