import ast
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from bootstrap import BootstrapLedger
from receiver import conversation_id


@unittest.skipUnless(os.environ.get('WECOM_STAGE_GATEWAY'), 'prepared local gateway required')
class WorkbenchViewTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = BootstrapLedger(str(self.directory/'chat.sqlite'))
        self.addCleanup(ledger.db.close)
        ledger.register('201',['12'],'13000000000')
        ledger.bind_conversation('201','group','测试群')
        ledger.accept('201','12',[dict(type='text',direction='inbound',content=str(i))for i in range(45)],
                      at_start=True,dirty_version=0)
        ledger.accept('201','group',[dict(type='text',direction='inbound',content='group message')],at_start=True,dirty_version=0)
        with ledger.db:
            ledger.db.execute('insert into bootstrap_account(phone,state)values(?,?)',
                              ('201',json.dumps(dict(phase='complete',initialPending=[]))))
            ledger.db.execute("insert into bootstrap_contact values('201','12','12','wechat','12',NULL,1)")
            ledger.db.execute("insert into bootstrap_contact values('201','group','测试群','non_customer',NULL,NULL,1)")
        with sqlite3.connect(self.directory/'mock.sqlite')as db:db.execute('create table received(event_id text,deliveries integer)')
        parsed=ast.parse(Path(os.environ['WECOM_STAGE_GATEWAY']).read_text())
        function=next(n for n in parsed.body if isinstance(n,ast.FunctionDef)and n.name=='local_recent_chat')
        def upstream(host,port,path,*args,**kwargs):
            if path=='/api/v1/chat/development-devices':return 200,[],json.dumps(dict(devices=['201'],reply_conversation_id=None,reply_mode='conversation')).encode()
            return 404,[],b'{}'
        scope=dict(MANUAL=self.directory,CHAT_DEVICES_ROUTE='/api/v1/chat/development-devices',CHAT_ROUTE='/api/v1/chat/conversations/sync',
                   CHAT_HEADERS={},upstream=upstream,closing=closing,sqlite3=sqlite3,json=json,hashlib=hashlib)
        exec(compile(ast.Module(body=[function],type_ignores=[]),'prepared-gateway','exec'),scope)
        self.snapshot=scope['local_recent_chat']

    def test_latest_page_older_cursor_and_verified_customer_reply_capability(self):
        selected=conversation_id('201','12')
        code,data=self.snapshot('201',selected)
        self.assertEqual(code,200);self.assertTrue(data['replyEnabled'])
        self.assertEqual([r['occurrence']for r in data['initial']],list(range(16,46)))
        code,older=self.snapshot('201',selected,before=16)
        self.assertEqual([r['occurrence']for r in older['initial']],list(range(1,16)))
        self.assertEqual(next(r for r in data['conversations']if r['id']==selected)['last']['occurrence'],45)
        self.assertTrue(self.snapshot('201',conversation_id('201','group'))[1]['replyEnabled'])

    def test_receiver_device_allowlist_still_controls_roster_access(self):
        self.assertEqual(self.snapshot('203')[0],403)


if __name__=='__main__':unittest.main()
