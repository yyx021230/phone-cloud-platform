import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from bootstrap import BootstrapLedger,INVENTORY_SCOPE
from receiver import ReceiveError,conversation_id
from phone import LocalPhone,PACKAGE
from conversation_policy import application_entry


class ConversationPolicyTests(unittest.TestCase):
    def setUp(self):
        folder=self.enterContext(tempfile.TemporaryDirectory())
        self.path=str(Path(folder)/'chat.sqlite');self.ledger=BootstrapLedger(self.path)
        self.addCleanup(self.ledger.db.close)
        for number in ('201','203'):
            self.ledger.register(number,[],'13000000000');self.ledger.enable_bootstrap(number)

    def inventory(self,number,items):
        self.ledger.save_inventory(number,{'scope':INVENTORY_SCOPE,'phase':'complete','items':items},capture_baseline=True)
        return {self.ledger.identity(number,row['lead'])['user_name']:row['lead']for row in self.ledger.recent_conversations(number)}

    def proof(self,name):
        return {'name':name,'source':'stable_non_chat','samples':3,'stable_seconds':2.2,
                'loaded':True,'composer':False,'other_editor':False}

    def test_configured_application_names_do_not_hide_customer_or_group_substrings(self):
        keys=self.inventory('201',[{'name':'打卡','kind':'non_customer'}, {'name':'客户联系讨论组','kind':'non_customer'},
                                   {'name':'打卡','kind':'wechat'}])
        # Same-name collisions retain the existing ambiguity rule; the group
        # whose full name merely includes an application name stays eligible.
        self.assertIn('客户联系讨论组',keys)
        self.assertTrue(application_entry('打卡','non_customer'))
        self.assertFalse(application_entry('打卡','wechat'))

    def test_learned_application_is_global_persistent_and_preserves_existing_records(self):
        items=[{'name':'新应用入口','kind':'non_customer'},{'name':'真实群聊','kind':'non_customer'}]
        keys={n:self.inventory(n,items)for n in ('201','203')}
        for n in keys:
            self.ledger.accept(n,keys[n]['新应用入口'],[{'type':'text','direction':'inbound','content':'archived'}],at_start=True,dirty_version=0)
            self.ledger.accept(n,keys[n]['真实群聊'],[{'type':'text','direction':'inbound','content':'keep'}],at_start=True,dirty_version=0)
        before=[tuple(r)for r in self.ledger.db.execute('select id,payload from message order by id')]
        self.ledger.mark_system_entry('201',keys['201']['新应用入口'],self.proof('新应用入口'))
        audit=self.ledger.db.execute('SELECT evidence FROM application_entry WHERE name=?',('新应用入口',)).fetchone()[0]
        self.assertEqual(json.loads(audit)['device_number'],'201')
        for n in keys:
            self.assertEqual([r['lead']for r in self.ledger.recent_conversations(n)],[keys[n]['真实群聊']])
            with self.assertRaisesRegex(ReceiveError,'not_found'):
                self.ledger.conversation_target(conversation_id(n,keys[n]['新应用入口']),[n])
            with self.assertRaises(ReceiveError):
                self.ledger.accept(n,keys[n]['新应用入口'],[],at_start=True,dirty_version=0)
        self.assertEqual(before,[tuple(r)for r in self.ledger.db.execute('select id,payload from message order by id')])
        pending=self.ledger.pending()
        self.assertEqual(len(pending),2)
        self.assertTrue(all(json.loads(r['payload'])['user_name']=='真实群聊'for r in pending))
        self.assertEqual(self.ledger.summary()['suppressedPending'],2)
        for row in pending:self.ledger.delivered(row['id'],True)
        self.assertFalse(self.ledger.has_due_events())
        with BootstrapLedgerContext(self.path)as restarted:
            self.assertTrue(restarted.application('新应用入口','non_customer'))
            self.assertFalse(restarted.application('新应用入口','wechat'))
        self.ledger.register('204',[],'13000000001');self.ledger.enable_bootstrap('204')
        self.assertNotIn('新应用入口',self.inventory('204',items))

    def test_incomplete_evidence_does_not_create_global_rule(self):
        keys=self.inventory('201',[{'name':'待核验','kind':'non_customer'}])
        self.inventory('203',[{'name':'待核验','kind':'non_customer'}])
        self.ledger.mark_system_entry('201',keys['待核验'],dict(self.proof('待核验'),samples=1))
        self.assertFalse(self.ledger.application('待核验','non_customer'))
        self.assertEqual(len(self.ledger.recent_conversations('203')),1)


class BootstrapLedgerContext:
    def __init__(self,path):self.path=path
    def __enter__(self):self.ledger=BootstrapLedger(self.path);return self.ledger
    def __exit__(self,*args):self.ledger.db.close()


def page(name,editor=False,loading=False):
    def node(id,type='android.widget.TextView',text=''):
        return {'payload':{'name':PACKAGE+':id/'+id,'type':type,'text':text,'enabled':True,'visible':True},'children':[]}
    nodes=[node('o6j',text=name)]
    if editor:nodes.append(node('iu5','android.widget.EditText'))
    if loading:nodes.append(node('status',text='加载中'))
    return {'children':nodes}


class ClassificationTests(unittest.TestCase):
    def phone(self):
        phone=object.__new__(LocalPhone);phone.deadline=float('inf')
        phone.resumed_activity=Mock(return_value=(PACKAGE,'.msg.controller.MessageListActivity'))
        phone.monitor_context=Mock();phone.read_messages_for_title=Mock(return_value=([],{}))
        return phone

    def clock(self):
        state=[0]
        def tick():state[0]+=.4;return state[0]
        return tick

    def test_stable_missing_controls_produces_evidence_but_late_composer_does_not(self):
        phone=self.phone();phone.tree=Mock(return_value=page('未知应用'))
        with patch('phone.time.monotonic',side_effect=self.clock()),patch('phone.time.sleep'):
            with self.assertRaises(ReceiveError)as caught:phone.wait_for_chat('未知应用')
        self.assertEqual(str(caught.exception),'chat_non_conversation_entry')
        self.assertGreaterEqual(caught.exception.application_evidence['samples'],3)
        phone=self.phone();phone.tree=Mock(side_effect=[page('客户'),page('客户'),page('客户',editor=True)])
        with patch('phone.time.monotonic',side_effect=self.clock()),patch('phone.time.sleep'):
            self.assertEqual(phone.wait_for_chat('客户'),([],{}))

    def test_loading_or_read_failure_never_becomes_global_application_evidence(self):
        phone=self.phone();phone.tree=Mock(return_value=page('待加载',loading=True))
        with patch('phone.time.monotonic',side_effect=self.clock()),patch('phone.time.sleep'):
            with self.assertRaises(ReceiveError)as caught:phone.wait_for_chat('待加载')
        self.assertFalse(hasattr(caught.exception,'application_evidence'))
        phone.tree=Mock(side_effect=ReceiveError('chat_native_hierarchy_unavailable'))
        with self.assertRaises(ReceiveError)as caught:phone.wait_for_chat('待加载')
        self.assertFalse(hasattr(caught.exception,'application_evidence'))
        phone=self.phone();phone.tree=Mock(return_value=page('前台变化'))
        phone.monitor_context.side_effect=ReceiveError('chat_badge_context_changed')
        with self.assertRaises(ReceiveError)as caught:phone.wait_for_chat('前台变化')
        self.assertFalse(hasattr(caught.exception,'application_evidence'))


if __name__=='__main__':unittest.main()
