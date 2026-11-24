import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bootstrap import BootstrapLedger,INVENTORY_SCOPE
from receiver import ReceiveError
from phone import LocalPhone,recent_named_row,extract_messages,named_search_result
from run import Pilot
from mock_cps import create_server


def msg(s):return {'direction':'inbound','type':'text','content':s}
def row(name):return {'name':name,'kind':'wechat'}


class NameLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=str(Path(self.tmp.name)/'db')
        self.l=BootstrapLedger(self.path);self.l.register('200',[],'13000000000');self.l.enable_bootstrap('200')
    def tearDown(self):self.l.db.close();self.tmp.cleanup()
    def inventory(self,names):self.l.save_inventory('200',{'scope':INVENTORY_SCOPE,'phase':'complete','items':list(map(row,names))})
    def keys(self):return [r[0]for r in self.l.db.execute('SELECT lead FROM conversation ORDER BY rowid')]
    def test_name_is_reported_without_inventing_lead_id(self):
        self.inventory(['张三🌟']);key=self.keys()[0];self.assertTrue(key.startswith('local:'))
        self.assertEqual(self.l.read_target('200',key)['conversation_kind'],'wechat')
        self.l.accept('200',key,[msg('A'),msg('A')],at_start=True,dirty_version=0)
        events=[json.loads(r['payload'])for r in self.l.pending()]
        self.assertEqual([e['user_name']for e in events],['张三🌟','张三🌟']);self.assertTrue(all(e['lead_id']is None for e in events))
        self.assertEqual(len({e['message_id']for e in events}),2)
    def test_numeric_remark_keeps_optional_lead_and_name(self):
        self.inventory(['61110200']);self.l.accept('200','61110200',[msg('A')],at_start=True,dirty_version=0)
        event=json.loads(self.l.pending()[0]['payload']);self.assertEqual(event['user_name'],'61110200');self.assertEqual(event['lead_id'],'61110200')
    def test_name_identity_survives_rescan_and_restart(self):
        self.inventory(['客户甲']);key=self.keys()[0];self.l.accept('200',key,[msg('A')],at_start=True,dirty_version=0)
        self.l.db.close();self.l=BootstrapLedger(self.path);self.inventory(['客户甲'])
        self.assertEqual(self.keys(),[key]);self.assertTrue(self.l.state('200',key)['initialized'])
        self.assertEqual(self.l.accept('200',key,[msg('A')],at_start=True,dirty_version=0),0)
    def test_upgrade_rescans_scope_and_preserves_existing_name_identity(self):
        self.inventory(['旧备注客户'])
        key = self.keys()[0]
        self.l.accept('200',key,[msg('A')],at_start=True,dirty_version=0)
        state={'scope':'recent_chats_v1','phase':'complete','items':[row('旧备注客户')],'initialPending':[]}
        with self.l.db:self.l.db.execute('UPDATE bootstrap_account SET state=?',(json.dumps(state,ensure_ascii=False),))
        self.l.db.close();self.l=BootstrapLedger(self.path)
        self.l.enable_bootstrap('200')
        self.assertEqual(self.l.inventory('200')['state']['phase'],'top')
        self.inventory(['旧备注客户'])
        self.assertEqual(self.keys(),[key]);identity=self.l.identity('200',key)
        self.assertEqual(self.l.latest_occurrence('200',key),1)
        self.assertEqual(identity['user_name'],'旧备注客户');self.assertIsNone(identity['lead_id']);self.assertEqual(self.l.unmapped('200'),[])
    def test_same_name_on_different_accounts_does_not_merge(self):
        self.inventory(['客户甲']);key=self.keys()[0]
        self.l.register('202',[],'13000000001');self.l.enable_bootstrap('202')
        self.l.save_inventory('202',{'scope':INVENTORY_SCOPE,'phase':'complete','items':[row('客户甲')]})
        other=self.l.db.execute('SELECT lead FROM conversation WHERE phone=?',('202',)).fetchone()[0]
        self.assertNotEqual(key,other)
    def test_ambiguous_same_name_is_not_collapsed_into_one_customer(self):
        self.inventory(['客户甲','客户甲']);self.assertEqual(self.keys(),[])
        self.assertEqual(self.l.unmapped('200')[0]['reason'],'ambiguous_display_name')
    def test_names_differing_only_in_outer_whitespace_are_not_guessed(self):
        self.inventory(['客户甲','客户甲 ']);self.assertEqual(self.keys(),[])
    def test_truncated_group_prefix_requires_a_unique_two_pass_list_name(self):
        title = '内部会话（成员甲、成员乙、成员丙、成员丁）'
        def group_list(*names):
            self.l.save_inventory('200',{'scope':INVENTORY_SCOPE,'phase':'complete',
                                         'items':[{'name':name,'kind':'non_customer'} for name in names]})
        group_list(title)
        key = self.keys()[0]
        self.assertEqual(self.l.read_target('200',key)['unique_short_title'],title[:12])
        group_list(title,title[:12]+'另一成员）')
        self.assertNotIn('unique_short_title',self.l.read_target('200',key))
    def test_external_short_title_uses_its_own_unique_length_and_kind(self):
        title = '13000000000示例长名称旧备注'
        self.inventory([title])
        key = self.keys()[0]
        target = self.l.read_target('200',key)
        self.assertEqual(target['unique_short_title'],title[:17])
        self.assertEqual(target['short_title_kind'],'wechat')
        self.inventory([title,title[:17]+'另一备注'])
        self.assertNotIn('unique_short_title',self.l.read_target('200',key))
    def test_named_notification_selects_exact_bound_conversation(self):
        self.inventory(['客户甲','客户乙']);a,b=self.keys()
        self.l.ingest('200',{'epoch':'test','events':[{'seq':1,'title':'客户甲','package':'com.tencent.wework','androidUser':0}]})
        self.assertEqual(self.l.state('200',a)['dirty'],1);self.assertEqual(self.l.state('200',b)['dirty'],0)
    def test_existing_event_body_is_not_rewritten_when_name_metadata_changes(self):
        self.inventory(['123']);self.l.accept('200','123',[msg('A')],at_start=True,dirty_version=0)
        before=self.l.pending()[0]['payload'];self.l.bind_conversation('200','123','新显示名称','123')
        self.assertEqual(self.l.pending()[0]['payload'],before)
    def test_missing_name_identity_never_leaks_internal_key_as_customer(self):
        with self.assertRaisesRegex(ReceiveError,'identity_missing'):self.l.identity('200','local:missing')


def node(name,children=None,**kw):return {'payload':dict(name='com.tencent.wework:id/'+name,visible=True,enabled=True,**kw),'children':children or[]}
def recent_tree(name,duplicate=False):
    def contact(y):return node('row',[node('ibi',text=name,pos=[.3,y],size=[.3,.03]),node('pzd',text='＠微信',pos=[.6,y],size=[.1,.03])])
    body=node('db5',[contact(.4)]+([contact(.5)]if duplicate else[]),pos=[.5,.5],size=[1,.8])
    return node('root',[node('o6j',text='消息'),node('o7a'),node('tab',text='通讯录'),node('tab2',text='工作台'),body])
def chat_tree(name):
    body=node('j62',[node('row',[node('ith',text='A',pos=[.3,.4],size=[.2,.03]),node('j3b',pos=[.08,.4])])],pos=[.5,.5],size=[1,.8])
    return node('root',[node('o6j',text=name),node('iu5'),body])


def search_tree(name,section='联系人',other=None):
    def result(text,y):return node('row',[node('mid1Txt',text=text,pos=[.3,y],size=[.3,.03])],
                                   type='android.view.ViewGroup',touchable=True,size=[1,.09])
    rows=[node('section',type='android.widget.TextView',text=section),result(name,.3)]
    if other:rows.append(result(other,.4))
    return node('root',[node('m0f',type='android.widget.SearchView',text=name),node('l_8',rows)])


class NamedNavigationTests(unittest.TestCase):
    def test_chat_header_outer_whitespace_is_not_reported_as_identity_failure(self):
        messages,_=extract_messages(chat_tree('客户甲\n'),'客户甲 ');self.assertEqual(messages,[msg('A')])
        with self.assertRaises(ReceiveError):extract_messages(chat_tree('客户 甲'),'客户甲')
    def test_chinese_name_uses_global_search_without_inventory_scrolling(self):
        name='客户甲🌟'
        empty=node('root',[node('m0f',type='android.widget.SearchView',text='搜索')])
        result=search_tree(name)
        p=object.__new__(LocalPhone);p.phone='203';p.deadline=float('inf')
        with patch.object(p,'go_home',return_value=recent_tree(name)), \
                patch.object(p,'tree',side_effect=[empty,result]),patch.object(p,'monitor_context'), \
                patch.object(p,'tap')as tap,patch.object(p,'inventory_scroll')as scroll, \
                patch('native_search.set_query')as write, \
                patch.object(p,'wait_for_chat',return_value='verified')as verify:
            self.assertEqual(p.open_named_chat(name),'verified')
            self.assertEqual([c.args[0]['name'].split('/')[-1]for c in tap.call_args_list],['o7a','m0f','mid1Txt'])
            scroll.assert_not_called();write.assert_called_once_with(p,name);verify.assert_called_once_with(name)
            self.assertIsNone(p.opening_recent_title)
    def test_search_rejects_duplicate_names_and_does_not_match_history_or_partial_names(self):
        name='客户甲'
        tree=search_tree(name,other=name)
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):named_search_result(tree,name)
        self.assertIsNone(named_search_result(search_tree(name,section='聊天记录'),name))
        self.assertIsNone(named_search_result(search_tree(name+'乙'),name))
        self.assertEqual(named_search_result(search_tree(name),name)['text'],name)
        with self.assertRaisesRegex(ReceiveError,'kind_changed'):
            named_search_result(search_tree(name),name,'wechat')
        incomplete=search_tree(name)
        incomplete['children'][1]['children'].append(node('more',type='android.widget.TextView',text='查看更多联系人'))
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):named_search_result(incomplete,name)
    def test_query_readback_must_match_before_result_is_clicked(self):
        p=object.__new__(LocalPhone);p.phone='203';p.deadline=float('inf')
        empty=node('root',[node('m0f',type='android.widget.SearchView',text='搜索')])
        with patch.object(p,'go_home',return_value=recent_tree('客户甲')), \
                patch.object(p,'tree',side_effect=[empty,search_tree('客户乙')]), \
                patch.object(p,'monitor_context'),patch.object(p,'tap')as tap,patch('native_search.set_query'):
            with self.assertRaisesRegex(ReceiveError,'readback_failed'):p.open_named_chat('客户甲')
            self.assertEqual(tap.call_count,2)
    def test_nonsearchable_entry_has_bounded_exact_recent_fallback(self):
        p=object.__new__(LocalPhone)
        with patch.object(p,'go_home',return_value=recent_tree('系统入口')),patch.object(p,'tap')as tap, \
                patch.object(p,'wait_for_chat',return_value='verified')as verify:
            self.assertEqual(p.open_nonsearchable_recent_entry('系统入口'),'verified')
            self.assertEqual(tap.call_args.kwargs,{'recent_row':True})
            verify.assert_called_once_with('系统入口')
            self.assertIsNone(p.opening_recent_title)
        with patch.object(p,'go_home',return_value=recent_tree('其他会话')),patch.object(p,'tree',return_value=recent_tree('其他会话')), \
                patch.object(p,'inventory_scroll')as scroll,patch.object(p,'tap')as tap:
            with self.assertRaisesRegex(ReceiveError,'missing'):p.open_nonsearchable_recent_entry('系统入口')
            self.assertEqual(scroll.call_count,2);tap.assert_not_called()
    def test_duplicate_visible_rows_are_rejected(self):
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):recent_named_row(recent_tree('同名',True),'同名')
    def test_truncated_group_needs_a_fresh_full_title_click_and_same_activity(self):
        title = '（成员甲、成员乙、成员丙、成员丁）'
        phone = object.__new__(LocalPhone)
        phone.set_receive_target({'key':'local:test','user_name':title,'lead_id':None,'unique_short_title':title[:12]})
        tree = chat_tree(title[:12])
        package = 'com.tencent.wework'
        with patch.object(phone,'resumed_activity',return_value=(package,'.msg.controller.MessageListActivity')) as activity:
            with self.assertRaisesRegex(ReceiveError,'chat_identity_unconfirmed'):
                phone.messages(tree,'local:test')
            phone.opening_recent_title = title
            self.assertEqual(phone.messages(tree,'local:test')[0],[msg('A')])
            phone.opening_recent_title = None
            self.assertEqual(phone.messages(tree,'local:test')[0],[msg('A')])
            activity.return_value = (package,'.msg.controller.ExternalGroupMessageListActivity')
            with self.assertRaisesRegex(ReceiveError,'chat_identity_unconfirmed'):
                phone.messages(tree,'local:test')
    def test_external_short_title_rejects_an_internal_chat_activity(self):
        title = '13000000000示例长名称旧备注'
        prefix = title[:17]
        phone = object.__new__(LocalPhone)
        phone.set_receive_target({'key':'local:test','user_name':title,'lead_id':None,
                                  'unique_short_title':prefix,'short_title_kind':'wechat'})
        phone.opening_recent_title = title
        with patch.object(phone,'resumed_activity',return_value=('com.tencent.wework','.msg.controller.MessageListActivity')) as activity:
            with self.assertRaisesRegex(ReceiveError,'chat_identity_unconfirmed'):
                phone.messages(chat_tree(prefix),'local:test')
            activity.return_value = ('com.tencent.wework','.msg.controller.ExternalWechatUserMessageListActivity')
            self.assertEqual(phone.messages(chat_tree(prefix),'local:test')[0],[msg('A')])


class NameHttpTests(unittest.TestCase):
    def test_external_style_receipt_has_name_null_id_and_stable_retry(self):
        with tempfile.TemporaryDirectory()as tmp:
            server=create_server(str(Path(tmp)/'mock'),fail_first=1);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            cfg={'phones':{'200':[]},'developmentDeviceAllowlist':['200'],'accounts':{'200':'13000000000'},'ledger':str(Path(tmp)/'receive'),
                 'callback':'http://127.0.0.1:'+str(server.server_port)+'/chat/events','autoDiscover':True,'mutexDirectory':'unused','developerLedger':'unused'}
            p=Pilot(cfg)
            class Phone:
                def __init__(self,*a):pass
                def session(self):return self
                def __enter__(self):return self
                def __exit__(self,*a):pass
                def set_receive_target(self,target):self.target=target
                def discover_customers(self,*a,**kw):return {'scope':INVENTORY_SCOPE,'phase':'complete','items':[row('客户甲🌟')]}
                def go_home(self,**kw):pass
                def read_history_slice(self,key,*a,**kw):
                    if self.target['key']!=key:raise AssertionError('identity was not passed to executor')
                    return {'complete':True,'messages':[msg('A'),msg('A'),msg('B')]}
            try:
                with patch('run.LocalPhone',Phone):p.tick('200')
                p.deliver()
                with p.ledger.db:p.ledger.db.execute('UPDATE outbox SET next_try=0')
                p.deliver();self.assertEqual(p.summary()['pending'],0)
                records=server.receipt_db.execute('SELECT body,deliveries FROM received').fetchall();self.assertEqual(len(records),3)
                for raw,_ in records:
                    event=json.loads(raw);self.assertEqual(event['user_name'],'客户甲🌟');self.assertIsNone(event['lead_id'])
                self.assertEqual(sorted(r[1]for r in records),[1,1,2])
            finally:p.ledger.db.close();server.shutdown();server.server_close();thread.join();server.receipt_db.close()


if __name__=='__main__':unittest.main()
