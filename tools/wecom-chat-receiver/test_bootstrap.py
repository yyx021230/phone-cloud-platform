import contextlib
import copy
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
import threading
from pathlib import Path
from unittest.mock import patch

from bootstrap import BootstrapLedger,history_slice,inventory_slice,merge_inventory,INVENTORY_SCOPE
from phone import recent_inventory,is_home,extract_messages
from receiver import Ledger,ReceiveError
from run import Pilot
from mock_cps import create_server


def item(name,kind='wechat'):return {'name':name,'kind':kind}
def msg(text):return {'direction':'inbound','type':'text','content':text}


class InventoryDriver:
    def __init__(self,rows,window=4):
        self.pages=[rows[i:i+window]for i in range(0,max(1,len(rows)-window+1),max(1,window//2))]
        if rows and self.pages[-1]!=rows[-window:]:self.pages.append(rows[-window:])
        self.index=0
    def ensure_inventory(self):pass
    def inventory_page(self):return copy.deepcopy(self.pages[self.index]),str(self.index)
    def inventory_scroll(self,*,top):self.index=max(0,self.index-1)if top else min(len(self.pages)-1,self.index+1)


class HistoryDriver:
    def __init__(self,messages,window=6):
        self.pages=[];end=len(messages)
        while True:
            begin=max(0,end-window);self.pages.append(copy.deepcopy(messages[begin:end]))
            if begin==0:break
            end-=window//2
        self.index=0
    def ensure_history_chat(self,lead):pass
    def history_current(self,lead):return copy.deepcopy(self.pages[self.index])
    def history_signature(self,lead):return str(self.index)+json.dumps(self.pages[self.index],sort_keys=True)
    def history_older(self,lead):self.index=min(len(self.pages)-1,self.index+1);return self.history_current(lead)
    def history_latest(self,lead):self.index=0;return self.history_current(lead)


class InventoryTests(unittest.TestCase):
    def test_many_pages_checkpoint_and_second_pass(self):
        rows=[item(str(i))for i in range(1,40)];d=InventoryDriver(rows);state=None
        for _ in range(100):
            state=inventory_slice(d,state,page_budget=2)
            if state['phase']=='complete':break
        self.assertEqual(state['items'],rows);self.assertEqual(state['phase'],'complete');self.assertEqual(state['pass'],2)
    def test_restart_and_navigation_reset_do_not_duplicate_contacts(self):
        rows=[item(str(i))for i in range(1,20)];d=InventoryDriver(rows);s=inventory_slice(d,page_budget=3)
        s=json.loads(json.dumps(s));d.index=0
        for _ in range(100):
            s=inventory_slice(d,s,page_budget=2)
            if s['phase']=='complete':break
        self.assertEqual(s['items'],rows)
    def test_single_empty_account_needs_two_complete_passes(self):
        d=InventoryDriver([]);s=inventory_slice(d,page_budget=20)
        self.assertEqual(s['phase'],'complete');self.assertEqual(s['items'],[])
    def test_missing_overlap_does_not_join_unrelated_lists(self):
        with self.assertRaisesRegex(ReceiveError,'anchor_missing'):merge_inventory([item('A'),item('B')],[item('X')])
    def test_ambiguous_duplicate_window_does_not_guess(self):
        with self.assertRaisesRegex(ReceiveError,'anchor_ambiguous'):merge_inventory([item('A'),item('B'),item('A'),item('B')],[item('A'),item('B')])
    def test_changing_list_requires_new_stable_pass(self):
        d=InventoryDriver([item('1')]);s=inventory_slice(d,page_budget=2)
        d.pages=[[item('1'),item('2')]];s=inventory_slice(d,s,page_budget=2)
        self.assertNotEqual(s['phase'],'complete')
        s=inventory_slice(d,s,page_budget=3);self.assertEqual(s['phase'],'complete');self.assertEqual(s['pass'],3)
    def test_contacts_page_is_not_messages_home(self):
        nodes=[{'text':t}for t in ('消息','通讯录','工作台')]+[{'name':'com.tencent.wework:id/o7a'},{'name':'com.tencent.wework:id/o6j','text':'通讯录'}]
        self.assertFalse(is_home(nodes))
    def test_recent_parser_ignores_headers_and_keeps_groups_separate(self):
        def node(name,children=None,**kw):return {'payload':dict(name='com.tencent.wework:id/'+name,visible=True,**kw),'children':children or[]}
        def row(name,y,marker=None):
            children=[node('ibi',text=name,pos=[.3,y],size=[.3,.03])]
            if marker:children.append(node('pzd',text=marker,pos=[.6,y],size=[.1,.03]))
            return node('row',children)
        body=node('db5',[node('header'),row('123',.4,'＠微信'),row('群聊',.5),row('456',.99,'＠微信')],pos=[.5,.5],size=[1,.8])
        tree=node('root',[node('o6j',text='消息'),node('o7a'),node('tab',text='通讯录'),node('tab2',text='工作台'),body])
        rows,_,_=recent_inventory(tree);self.assertEqual(rows,[item('123'),item('群聊','non_customer')])
        tree['children'][0]['payload']['text']='我的客户'
        with self.assertRaisesRegex(ReceiveError,'recent_list_unconfirmed'):recent_inventory(tree)
    def test_old_all_customer_scope_is_not_reused(self):
        with self.assertRaisesRegex(ReceiveError,'scope_changed'):
            inventory_slice(InventoryDriver([item('1')]),{'phase':'scan','items':[],'previous':None,'pass':1,'pages':0})
    def test_recent_order_change_is_allowed_when_complete_membership_matches(self):
        previous=[item(str(i))for i in range(1,10)]
        state={'scope':INVENTORY_SCOPE,'phase':'top','items':[],'previous':previous,'pass':2,'pages':0}
        d=InventoryDriver(list(reversed(previous)))
        for _ in range(20):
            state=inventory_slice(d,state,page_budget=2)
            if state['phase']=='complete':break
        self.assertEqual(state['phase'],'complete')


class HistoryTests(unittest.TestCase):
    def test_clipped_edge_text_is_pending_but_middle_missing_avatar_blocks(self):
        def node(name,children=None,**kw):return {'payload':dict(name='com.tencent.wework:id/'+name,visible=True,**kw),'children':children or[]}
        clipped=node('cyi',[node('ith',text='clipped old bubble',pos=[.5,.15],size=[.6,.1])],pos=[.5,.15],size=[1,.1])
        full=node('cyi',[node('ith',text='full',pos=[.3,.4],size=[.2,.05]),node('j3b',pos=[.08,.4])],pos=[.5,.4],size=[1,.1])
        body=node('j62',[clipped,full],pos=[.5,.5],size=[1,.8])
        tree=node('root',[node('o6j',text='123'),node('iu5'),body])
        messages,_=extract_messages(tree,'123');self.assertEqual(messages,[dict(msg('clipped old bubble'),direction=None),msg('full')])
        clipped['payload']['pos']=[.5,.3]
        with self.assertRaisesRegex(ReceiveError,'row_shape_unknown'):extract_messages(tree,'123')
    def test_history_spans_many_slices_without_replaying_newest_pages(self):
        messages=[msg(str(i))for i in range(60)];d=HistoryDriver(messages);s=None
        for _ in range(100):
            s=history_slice(d,'1',s,page_budget=2)
            if s.get('complete'):break
        self.assertEqual(s['messages'],messages);self.assertTrue(s['complete']);self.assertGreater(s['pages'],12)
    def test_resume_after_device_navigation_reset(self):
        messages=[msg(str(i))for i in range(40)];d=HistoryDriver(messages);s=history_slice(d,'1',page_budget=3)
        d.index=0
        for _ in range(100):
            s=history_slice(d,'1',s,page_budget=2,seek_budget=1)
            if s.get('complete'):break
        self.assertTrue(s.get('complete'));self.assertEqual(s['messages'],messages)
    def test_same_messages_at_newer_scroll_position_do_not_reset_saved_edge(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                driver=HistoryDriver([])
                page=[msg('A'),msg('B'),msg('C')]
                driver.pages=[page,page,page,[msg('older'),msg('A'),msg('B')]]
                driver.index=2
                signature=hashlib.sha256(driver.history_signature('1').encode()).hexdigest()
                draft={'messages':page,'edge':page,'pages':2}
                if not legacy:
                    draft['edgeSignature']=signature
                driver.index=0
                result=history_slice(driver,'1',draft,page_budget=2)
                self.assertTrue(result['complete'])
                self.assertEqual(result['messages'],[msg('older'),*page])
    def test_short_step_resume_can_recover_beyond_the_old_eight_step_limit(self):
        d=HistoryDriver([msg(str(i))for i in range(80)])
        state=history_slice(d,'1',page_budget=10);pages=state['pages'];d.index=0
        resumed=history_slice(d,'1',state,page_budget=1)
        self.assertFalse(resumed.get('seeking'));self.assertGreater(resumed['pages'],pages)
    def test_failed_swipe_overshooting_saved_edge_restarts_seek_from_latest(self):
        d=HistoryDriver([msg(str(i))for i in range(80)])
        state=history_slice(d,'1',page_budget=1);d.index=12
        resumed=history_slice(d,'1',state,page_budget=1)
        self.assertGreater(resumed['pages'],state['pages'])
    def test_paused_seek_at_the_oldest_edge_recovers_without_losing_saved_history(self):
        messages = [msg(str(i)) for i in range(40)]
        driver = HistoryDriver(messages)
        state = history_slice(driver, '1', page_budget=2)
        state['seeking'] = True
        driver.index = len(driver.pages) - 1
        result = history_slice(driver, '1', state, page_budget=30)
        self.assertTrue(result['complete'])
        self.assertEqual(result['messages'], messages)

    def test_lost_history_edge_keeps_archive_until_a_complete_unique_replay(self):
        archived = [msg('B'),msg('C')]
        draft = {'messages':archived,'edge':archived,'pages':6,'seeking':True}
        with patch('bootstrap.history_segment',side_effect=ReceiveError('bootstrap_history_resume_anchor_missing')):
            pending = history_slice(None,'1',draft)
        self.assertEqual(pending['messages'],archived)
        self.assertEqual(pending['replay'],{})
        driver = HistoryDriver([msg(ch) for ch in 'ABCDEFGH'],window=4)
        partial = history_slice(driver,'1',pending,page_budget=1)
        self.assertEqual(partial['messages'],archived)
        self.assertFalse(partial['replay'].get('complete'))
        complete = history_slice(driver,'1',partial,page_budget=20)
        self.assertTrue(complete['complete'])
        self.assertEqual(complete['messages'],[msg(ch) for ch in 'ABCDEFGH'])

    def test_inconsistent_history_replay_keeps_the_original_and_does_not_repeat(self):
        archived = [msg('A'),msg('B')]
        draft = {'messages':archived,'edge':archived,'pages':6,'replay':{}}
        for letters in ('ABAB','ACB'):
            with self.subTest(letters=letters):
                driver = HistoryDriver([msg(ch) for ch in letters])
                held = history_slice(driver,'1',draft,page_budget=20)
                self.assertEqual(held['deferredError'],'bootstrap_history_replay_mismatch')
                self.assertEqual(held['messages'],archived)
                self.assertTrue(held['replay']['complete'])
                with self.assertRaisesRegex(ReceiveError,'bootstrap_history_replay_mismatch'):
                    history_slice(None,'1',held)

    def test_completed_replay_reconfirms_the_live_boundary_before_acceptance(self):
        messages = [msg(ch) for ch in 'ABCDEFGH']
        replay = history_slice(HistoryDriver(messages,window=4),'1',page_budget=20)
        self.assertTrue(replay['complete'])
        draft = {'messages':messages[2:5],'edge':messages[2:5],'pages':3,'replay':replay}
        driver = HistoryDriver(messages,window=4)
        driver.history_should_yield = lambda:True
        paused = history_slice(driver,'1',draft,page_budget=20)
        self.assertFalse(paused['replay'].get('complete'))
        self.assertEqual(paused['messages'],draft['messages'])
        driver.history_should_yield = lambda:False
        complete = history_slice(driver,'1',paused,page_budget=20)
        self.assertTrue(complete['complete'])
        self.assertEqual(complete['messages'],messages)
    def test_actor_budget_yields_durable_progress_instead_of_losing_the_slice(self):
        d=HistoryDriver([msg(str(i))for i in range(40)]);d.history_should_yield=lambda:d.index>=2
        state=history_slice(d,'1',page_budget=20)
        self.assertEqual(state['pages'],2);self.assertFalse(state.get('complete'))
        d.history_should_yield=lambda:False
        state=history_slice(d,'1',state,page_budget=30)
        self.assertTrue(state['complete']);self.assertEqual(state['messages'],[msg(str(i))for i in range(40)])
    def test_seek_budget_yield_can_continue_from_current_viewport_next_lease(self):
        d=HistoryDriver([msg(str(i))for i in range(80)]);state=history_slice(d,'1',page_budget=10);d.index=0
        d.history_should_yield=lambda:d.index>=2
        paused=history_slice(d,'1',state,page_budget=1)
        self.assertTrue(paused['seeking']);self.assertEqual(paused['pages'],state['pages'])
        d.history_should_yield=lambda:False
        resumed=history_slice(d,'1',paused,page_budget=1)
        self.assertGreater(resumed['pages'],state['pages'])
    def test_new_arrivals_stay_above_frozen_backfill_boundary(self):
        original=[msg(str(i))for i in range(20)];d=HistoryDriver(original);s=history_slice(d,'1',page_budget=1)
        d=HistoryDriver(original+[msg('new'),msg('new')])
        for _ in range(100):
            s=history_slice(d,'1',s,page_budget=2)
            if s.get('complete'):break
        self.assertEqual(s['messages'],original)
    def test_identical_messages_on_overlapping_pages_remain_separate(self):
        messages=[msg(str(i))for i in range(10)]+[msg('A'),msg('A'),msg('B')]+[msg(str(i))for i in range(10,20)]
        d=HistoryDriver(messages);s=None
        for _ in range(30):
            s=history_slice(d,'1',s,page_budget=2)
            if s.get('complete'):break
        self.assertTrue(s['complete']);self.assertEqual(s['messages'],messages)
    def test_ambiguous_identical_history_does_not_complete(self):
        d=HistoryDriver([msg('A')for _ in range(8)])
        with self.assertRaises(ReceiveError):history_slice(d,'1',page_budget=20)


class BootstrapLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=str(Path(self.tmp.name)/'receive.db');self.l=BootstrapLedger(self.path)
        self.l.register('200',[],'13000000000');self.l.enable_bootstrap('200')
    def tearDown(self):self.l.db.close();self.tmp.cleanup()
    def inventory(self,rows):self.l.save_inventory('200',{'scope':INVENTORY_SCOPE,'phase':'complete','items':rows})
    def test_empty_leads_can_discover_and_map_numeric_ids(self):
        self.inventory([item('123'),item('某客户')]);s=self.l.bootstrap_summary()[0]
        self.assertEqual((s['discovered'],s['mapped'],s['unmapped']),(2,2,0));self.assertEqual(s['status'],'backfilling')
        self.assertEqual(self.l.unmapped('200'),[])
    def test_duplicate_id_stays_unmapped_but_other_external_joins_without_lead(self):
        self.inventory([item('123'),item('123'),item('456','other_external')]);s=self.l.bootstrap_summary()[0]
        self.assertEqual(s['mapped'],1);self.assertEqual(s['unmapped'],2)
        key = self.l.recent_conversations('200')[0]['lead']
        self.assertIsNone(self.l.identity('200', key)['lead_id'])
    def test_group_and_system_are_distinguished_after_opening(self):
        self.inventory([item('123'),item('群聊','non_customer'),item('系统入口','non_customer')])
        system = next(row['lead'] for row in self.l.recent_conversations('200')
                      if self.l.identity('200',row['lead'])['user_name'] == '系统入口')
        self.l.mark_system_entry('200', system)
        self.l.save_history('200','123',{'messages':[],'complete':True},0,0);self.l.finish_history('200','123')
        s=self.l.bootstrap_summary()[0];self.assertEqual((s['mapped'],s['ignoredNonCustomer'],s['unmapped']),(2,1,0))
        self.assertEqual(s['status'],'backfilling');self.assertEqual(self.l.unmapped('200'),[])
    def test_scope_change_refuses_old_inventory(self):
        with self.assertRaisesRegex(ReceiveError,'scope_changed'):self.l.save_inventory('200',{'phase':'complete','items':[item('123')]})
        self.assertEqual(self.l.summary()['conversations'],[])
    def test_unknown_badge_rescans_without_replaying_confirmed_history(self):
        state = {'scope': INVENTORY_SCOPE, 'phase': 'complete', 'items': [item('123')]}
        self.l.save_inventory('200', state, capture_baseline=True)
        self.l.accept('200', '123', [msg('old')], at_start=True, dirty_version=0, complete_initial=True)
        self.l.request_inventory_for_badges('200', ['123'])
        self.assertTrue(self.l.initial_sync_complete('200'))
        self.l.request_inventory_for_badges('200', ['内部群'])
        scan = self.l.inventory('200')['state']
        self.assertEqual(scan['phase'], 'top')
        scan.update(phase='complete', items=[item('123'), item('内部群','non_customer')])
        self.l.save_inventory('200', scan, capture_baseline=True)
        keys = self.l.initial_pending('200')
        self.assertEqual([self.l.identity('200', key)['user_name'] for key in keys], ['内部群'])
        self.assertEqual(self.l.latest_occurrence('200', '123'), 1)
    def test_inventory_restart_never_resets_completed_history(self):
        self.inventory([item('123')]);self.l.accept('200','123',[msg('A')],at_start=True,dirty_version=0)
        self.l.inventory_failed('200','bootstrap_inventory_anchor_missing')
        self.assertEqual(self.l.inventory('200')['state']['phase'],'top')
        self.assertTrue(self.l.state('200','123')['initialized']);self.assertEqual(self.l.summary()['messages'],1)
    def test_discovery_partial_does_not_automatically_bind(self):
        self.l.save_inventory('200',{'scope':INVENTORY_SCOPE,'phase':'scan','items':[item('123')]});self.assertEqual(self.l.summary()['conversations'],[])
    def test_saved_history_survives_restart_without_publishing_partial(self):
        self.inventory([item('123')]);d=HistoryDriver([msg(str(i))for i in range(40)]);s=history_slice(d,'123',page_budget=1)
        self.l.save_history('200','123',s,0,0);self.assertEqual(self.l.summary()['messages'],0)
        self.l.db.close();self.l=BootstrapLedger(self.path);draft=self.l.draft('200','123');self.assertEqual(draft['messages'],s['messages'])
        self.assertEqual(self.l.bootstrap_summary()[0]['historyDrafts'],1)
        self.assertFalse(self.l.state('200','123')['initialized'])
    def test_explicit_initial_history_runs_without_a_notification(self):
        self.inventory([item('123')]);self.l.save_history('200','123',{'messages':[msg('A')],'edge':[msg('A')]},0,0)
        self.assertEqual(self.l.work('200',time.time()),[])
        self.assertEqual([r['lead']for r in self.l.work('200',time.time(),include_history=True)],['123'])
        self.l.fail('200','123','chat_anchor_missing');self.assertEqual(self.l.work('200',time.time(),include_history=True),[])
    def test_failed_initial_chat_does_not_repeat_forever_or_hold_other_initial_chats(self):
        self.inventory([item('123'),item('456')])
        for _ in range(3):self.l.fail('200','123','chat_message_type_unsupported')
        self.assertEqual([row['lead']for row in self.l.work('200',time.time()+86400,include_history=True)],['456'])
        self.assertFalse(self.l.initial_sync_complete('200'))
        self.assertFalse(self.l.state('200','123')['initialized'])
    def test_seek_continuation_does_not_precede_urgent_live(self):
        self.inventory([item('123'),item('456')]);self.l.accept('200','123',[msg('old')],at_start=True,dirty_version=0)
        self.l.save_history('200','456',{'messages':[msg('A')],'edge':[msg('A')],'seeking':True},0,0)
        self.assertEqual([r['lead']for r in self.l.work('200',time.time()+100,include_history=True)],['456'])
        with self.l.db:self.l.db.execute("UPDATE conversation SET dirty=1 WHERE lead='123'")
        self.assertEqual([r['lead']for r in self.l.work('200',time.time()+100,include_history=True)],['123','456'])
    def test_stale_revision_and_regressed_progress_rejected(self):
        self.inventory([item('123')]);s={'messages':[msg('A'),msg('B')],'edge':[msg('A'),msg('B')]}
        self.l.save_history('200','123',s,0,0)
        with self.assertRaisesRegex(ReceiveError,'revision_changed'):self.l.save_history('200','123',s,0,0)
        with self.assertRaisesRegex(ReceiveError,'progress_regressed'):self.l.save_history('200','123',dict(s,messages=[msg('A')]),1,0)
    def test_first_finished_conversation_returns_without_waiting_other(self):
        self.inventory([item('123'),item('456')]);s={'messages':[msg('A'),msg('A'),msg('B')],'edge':[],'complete':True}
        self.l.save_history('200','123',s,0,0);self.assertEqual(self.l.finish_history('200','123'),3)
        self.assertEqual(len(self.l.pending()),3);self.assertFalse(self.l.state('200','456')['initialized'])
        self.assertEqual(self.l.bootstrap_summary()[0]['readyConversations'],1)
    def test_large_history_over_old_2000_message_limit(self):
        self.inventory([item('123')]);messages=[msg(str(i))for i in range(2100)]
        self.l.save_history('200','123',{'messages':messages,'complete':True},0,0)
        self.assertEqual(self.l.finish_history('200','123'),2100);self.assertEqual(self.l.summary()['messages'],2100)
    def test_crash_after_accept_before_draft_delete_does_not_duplicate(self):
        self.inventory([item('123')]);messages=[msg('A'),msg('B')]
        self.l.save_history('200','123',{'messages':messages,'complete':True},0,0)
        self.l.accept('200','123',messages,at_start=True,dirty_version=0)
        self.assertEqual(self.l.finish_history('200','123'),0);self.assertEqual(self.l.summary()['messages'],2)
    def test_transaction_failure_keeps_draft_and_does_not_mark_ready(self):
        self.inventory([item('123')]);self.l.save_history('200','123',{'messages':[msg('A')],'complete':True},0,0)
        self.l.db.execute("CREATE TRIGGER stop_event BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT,'disk'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.l.finish_history('200','123')
        self.assertIsNotNone(self.l.draft('200','123'));self.assertFalse(self.l.state('200','123')['initialized']);self.assertEqual(self.l.summary()['messages'],0)
    def test_existing_v1_ledger_is_preserved_by_additive_schema(self):
        self.l.db.close();base=Ledger(self.path);base.register('200',['123'],'13000000000');base.accept('200','123',[msg('A')],at_start=True,dirty_version=0);base.db.close()
        self.l=BootstrapLedger(self.path);self.inventory([item('123')]);self.assertEqual(self.l.summary()['messages'],1)
        self.assertEqual(self.l.bootstrap_summary()[0]['status'],'ready')
    def test_existing_baseline_rescans_once_and_checks_only_current_recent_conversations(self):
        self.inventory([item('123'),item('456')])
        self.l.accept('200','123',[msg('A')],at_start=True,dirty_version=0)
        self.l.enable_bootstrap('200')
        self.assertEqual(self.l.inventory('200')['state']['phase'], 'top')
        state={'scope':INVENTORY_SCOPE,'phase':'complete','items':[item('123'),item('789')]}
        self.l.save_inventory('200',state,capture_baseline=True)
        self.assertEqual(self.l.initial_pending('200'),{'123','789'})
        self.assertEqual({row['lead'] for row in self.l.work('200',time.time(),include_history=True)},{'123','789'})
        with self.l.db:
            self.l.db.execute("CREATE TRIGGER fail_initial_progress BEFORE UPDATE OF state ON bootstrap_account "
                              "BEGIN SELECT RAISE(ABORT,'test initial progress failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.accept('200','123',[msg('A'),msg('B')],at_start=True,dirty_version=0,complete_initial=True)
        self.assertEqual(self.l.latest_occurrence('200','123'),1)
        self.assertEqual(self.l.initial_pending('200'),{'123','789'})
        with self.l.db:
            self.l.db.execute('DROP TRIGGER fail_initial_progress')
        self.l.accept('200','123',[msg('A'),msg('B')],at_start=True,dirty_version=0,complete_initial=True)
        self.l.db.close();self.l=BootstrapLedger(self.path)
        self.l.enable_bootstrap('200')
        self.assertEqual(self.l.inventory('200')['state']['phase'],'complete')
        self.assertEqual(self.l.initial_pending('200'),{'789'})
        self.assertEqual([row['lead'] for row in self.l.work('200',time.time(),include_history=True)],['789'])
        self.assertEqual(self.l.latest_occurrence('200','123'),2)
    def test_arriving_notification_remains_dirty_after_backfill(self):
        self.inventory([item('123')]);self.l.save_history('200','123',{'messages':[msg('A'),msg('B')],'complete':True},0,0)
        self.l.db.execute('UPDATE conversation SET dirty=dirty+1');self.l.db.commit()
        self.l.finish_history('200','123');self.assertEqual(self.l.state('200','123')['dirty'],1)
    def test_named_contacts_need_history_but_not_id_mapping(self):
        self.inventory([item('123'),item('张三')]);self.l.save_history('200','123',{'messages':[],'complete':True},0,0);self.l.finish_history('200','123')
        s=self.l.bootstrap_summary()[0];self.assertEqual(s['status'],'backfilling');self.assertEqual(s['readyConversations'],1);self.assertEqual(s['unmapped'],0)


class BootstrapHttpTests(unittest.TestCase):
    def test_backfill_keeps_the_verified_page_before_an_unsupported_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            pilot = Pilot({'phones': {'200': []}, 'developmentDeviceAllowlist': ['200'],
                           'accounts': {'200': '13000000000'}, 'ledger': str(Path(tmp)/'chat.db'),
                           'callback': 'http://127.0.0.1:8001/chat/events',
                           'mutexDirectory': 'unused', 'developerLedger': 'unused'})
            pilot.ledger.save_inventory('200', {'scope': INVENTORY_SCOPE, 'phase': 'complete',
                                               'items': [item('123')]}, capture_baseline=True)

            class Phone(HistoryDriver):
                def __init__(self, *args):
                    super().__init__([msg(str(i)) for i in range(12)])

                def session(self):
                    return contextlib.nullcontext()

                def history_older(self, lead):
                    if self.index == 1:
                        raise ReceiveError('chat_message_type_unsupported')
                    return super().history_older(lead)

                def read_history_slice(self, lead, draft, **kwargs):
                    return history_slice(self, lead, draft, **kwargs)

            try:
                with patch('run.LocalPhone', Phone):
                    pilot.tick('200')
                draft = pilot.ledger.draft('200', '123')
                self.assertEqual(draft['pages'], 1)
                self.assertEqual(draft['messages'], [msg(str(i)) for i in range(3, 12)])
                self.assertNotIn('deferredError', draft)
                self.assertEqual(pilot.ledger.state('200','123')['error'], 'chat_message_type_unsupported')
                self.assertEqual(pilot.ledger.summary()['messages'], 0)
                self.assertEqual(pilot.ledger.pending(), [])
            finally:
                pilot.ledger.db.close()

    def test_backfill_resumes_same_conversation_but_yields_after_three_slices(self):
        with tempfile.TemporaryDirectory() as tmp:
            pilot = Pilot({'phones': {'200': []}, 'developmentDeviceAllowlist': ['200'],
                           'accounts': {'200': '13000000000'}, 'ledger': str(Path(tmp)/'chat.db'),
                           'callback': 'http://127.0.0.1:8001/chat/events',
                           'mutexDirectory': 'unused', 'developerLedger': 'unused'})
            pilot.ledger.save_inventory('200', {'scope': INVENTORY_SCOPE, 'phase': 'complete',
                                               'items': [item('123'), item('456')]}, capture_baseline=True)
            calls = []

            class Phone:
                def __init__(self, *args):
                    pass

                def session(self):
                    return contextlib.nullcontext()

                def read_history_slice(self, lead, *args, **kwargs):
                    calls.append(lead)
                    return {'complete': False, 'messages': [msg('A')], 'seeking': lead == '123'}

            try:
                with patch('run.LocalPhone', Phone):
                    for _ in range(4):
                        pilot.tick('200')
                self.assertEqual(calls, ['123', '123', '123', '456'])
                self.assertEqual(pilot.ledger.summary()['messages'], 0)
            finally:
                pilot.ledger.db.close()

    def test_only_seeking_draft_yields_to_initialized_conversation_final_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            pilot = Pilot({'phones': {'200': []}, 'developmentDeviceAllowlist': ['200'],
                           'accounts': {'200': '13000000000'}, 'ledger': str(Path(tmp)/'chat.db'),
                           'callback': 'http://127.0.0.1:8001/chat/events',
                           'mutexDirectory': 'unused', 'developerLedger': 'unused'})
            try:
                pilot.ledger.save_inventory('200', {'scope': INVENTORY_SCOPE, 'phase': 'complete',
                                                    'items': [item('123'), item('456')]}, capture_baseline=True)
                pilot.ledger.accept('200', '456', [msg('ready')], at_start=True, dirty_version=0)
                pilot.ledger.save_history('200', '123', {'messages': [msg('draft')], 'seeking': True}, 0, 0)
                pilot.history_resume['200'] = ('123', 3)
                with patch('run.LocalPhone'), patch.object(pilot,'read_increment',return_value=(0,{})) as increment:
                    pilot.tick('200')
                    increment.assert_called_once()
                    self.assertEqual(increment.call_args.args[2], '456')
                self.assertNotIn('200', pilot.history_resume)
            finally:
                pilot.ledger.db.close()

    def test_zero_configured_leads_to_inventory_backfill_live_and_http_retry(self):
        with tempfile.TemporaryDirectory()as tmp:
            server=create_server(str(Path(tmp)/'mock.db'),fail_first=1)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            config={'phones':{'200':[]},'developmentDeviceAllowlist':['200'],'accounts':{'200':'13000000000'},'ledger':str(Path(tmp)/'receive.db'),
                    'callback':'http://127.0.0.1:'+str(server.server_port)+'/chat/events','autoDiscover':True,'mutexDirectory':'unused','developerLedger':'unused'}
            p=Pilot(config)
            class Phone:
                def __init__(self,*a):pass
                def session(self):return self
                def __enter__(self):return self
                def __exit__(self,*a):pass
                def discover_customers(self,*a,**kw):return {'scope':INVENTORY_SCOPE,'phase':'complete','items':[item('123')]}
                def read_history_slice(self,*a,**kw):return {'complete':True,'messages':[msg('A'),msg('B')]}
                def go_home(self,**kw):pass
                def read_chat(self,*a):return [msg('A'),msg('B'),msg('live')],True
            try:
                with patch.object(p,'tick_foreground_badge') as badge,patch('run.LocalPhone',Phone):
                    p.tick('200');self.assertEqual(p.summary()['messages'],2)
                    self.assertTrue(p.summary()['bootstrap'][0]['inventoryComplete'])
                    self.assertEqual(p.summary()['bootstrap'][0]['status'],'backfilling')
                    p.tick('200')
                    self.assertEqual(p.summary()['bootstrap'][0]['status'],'ready')
                    badge.assert_not_called()
                    p.tick('200');self.assertEqual(p.summary()['messages'],3)
                    badge.assert_called_once_with('200')
                p.deliver()
                with p.ledger.db:p.ledger.db.execute('UPDATE outbox SET next_try=0')
                p.deliver();self.assertEqual(p.summary()['pending'],0)
                rows=[json.loads(r[0])for r in server.receipt_db.execute('SELECT body FROM received')]
                self.assertEqual(len(rows),3);self.assertEqual(sorted(r['history_mode']for r in rows),['backfill','backfill','live'])
                self.assertEqual({r['lead_id']for r in rows},{'123'})
            finally:
                p.ledger.db.close();server.shutdown();server.server_close();thread.join();server.receipt_db.close()


if __name__=='__main__':unittest.main()
