import concurrent.futures
import contextlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

from receiver import Ledger,ReceiveError,locate_checkpoint,merge_older,parse_notification_snapshot,remark_id
from phone import DEVICE_DISCONNECTED,LocalAdb,extract_messages,is_home,external_contact,developer_available,native_badge_rows,visible_badged_rows
from bootstrap import INVENTORY_SCOPE
from run import Pilot
from mock_cps import create_server


def msg(text,direction='inbound'):return {'direction':direction,'type':'text','content':text}
def batch(*titles,epoch='a',start=1):
    return {'epoch':epoch,'events':[{'seq':i,'title':title,'package':'com.tencent.wework','androidUser':0}for i,title in enumerate(titles,start)],'droppedThrough':0}

def badge_node(name, *children, text='', kind='android.widget.TextView'):
    return {'payload': {'name': f'com.tencent.wework:id/{name}', 'text': text, 'type': kind,
                        'visible': True, 'enabled': True, 'pos': [.5, .5], 'size': [1, .2]},
            'children': list(children)}


def badged_list(*rows):
    body = badge_node('db5', *rows, kind='androidx.recyclerview.widget.RecyclerView')
    body['payload']['size'] = [1, .8]
    return badge_node('root', body, badge_node('o7a'), badge_node('o6j', text='消息'),
                      badge_node('tab', text='通讯录'), badge_node('tab', text='工作台'),
                      badge_node('lb8', text='9'))


def badge_row(name, *, unread=True, external=True):
    nodes = [badge_node('ibi', text=name)]
    if external:
        nodes.append(badge_node('pzd', text='＠微信'))
    if unread:
        nodes.append(badge_node('lb8', text='1'))
    return badge_node('row', *nodes, kind='android.widget.RelativeLayout')

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=str(Path(self.tmp.name)/'receive.db');self.l=Ledger(self.path)
        self.l.register('200',['61110200'],'13000000000');self.l.register('202',['61110202'],'13000000001')
    def tearDown(self):self.l.db.close();self.tmp.cleanup()
    def accept(self,messages,**kw):return self.l.accept('200','61110200',messages,at_start=kw.get('at_start',True),dirty_version=kw.get('dirty',0))
    def test_same_content_occurrences_and_restart_no_duplicate(self):
        self.assertEqual(self.accept([msg('A'),msg('A'),msg('B')]),3)
        self.l.db.close();self.l=Ledger(self.path)
        self.assertEqual(self.accept([msg('A'),msg('A'),msg('B')]),0)
        self.assertEqual(self.l.summary()['messages'],3)
        ids=[json.loads(r['payload'])['message_id']for r in self.l.pending()]
        self.assertEqual(len(set(ids)),3)
    def test_attachment_metadata_preserves_occurrences_and_rejects_fake_media_body(self):
        a={'direction':'inbound','type':'attachment','content':'','media_status':'not_collected',
           'attachment_kind':'card','display_texts':['标题','说明']}
        self.assertEqual(self.accept([a,a,msg('anchor')]),3)
        events=[json.loads(r['payload'])for r in self.l.pending()]
        self.assertEqual(events[0]['msg_type'],'attachment')
        self.assertEqual(events[0]['display_texts'],['标题','说明'])
        self.assertNotEqual(events[0]['event_id'],events[1]['event_id'])
        self.assertEqual(self.accept([a,a,msg('anchor')]),0)
        with self.assertRaisesRegex(ReceiveError,'chat_message_shape_invalid'):
            self.accept([dict(a,content='假定完整附件')])
    def test_forwarded_preview_alias_requires_unchanged_body_and_unique_neighbors(self):
        old = {'direction':'inbound','type':'attachment','content':'','media_status':'not_collected',
               'attachment_kind':'card','display_texts':['测试的聊天记录','00000000000旧称: 第一行\n00000000000旧称: 第二行']}
        current = dict(old,display_texts=['测试和乙的聊天记录','乙: 第一行\n乙: 第二行'])
        before, after = msg('前一条'), msg('后一条')
        saved = [dict(before,direction=None),old,after,msg('稍后')]
        self.assertEqual(merge_older([msg('更早'),before,current,after],saved),
                         [msg('更早'),before,current,after,msg('稍后')])
        altered = dict(current,display_texts=['测试和乙的聊天记录','乙: 第一行\n乙: 不同正文'])
        for page in ([before,altered,after],[current,after],[before,before,current,after]):
            with self.subTest(page=page), self.assertRaisesRegex(ReceiveError,'chat_page_overlap_missing'):
                merge_older(page,saved)
        context = [before,old,after,*(msg(str(i)) for i in range(5))]
        visible = [before,current,after,*context[3:],msg('新增')]
        self.assertEqual(self.accept(context),8)
        self.assertEqual(self.accept(visible),1)
        cards = [json.loads(r['payload']) for r in self.l.pending() if json.loads(r['payload'])['msg_type']=='attachment']
        self.assertEqual(len(cards),1)
        self.assertEqual(cards[0]['display_texts'],old['display_texts'])
    def test_title_only_change_at_history_edge_needs_several_verified_following_rows(self):
        old = {'direction':'inbound','type':'attachment','content':'','media_status':'not_collected',
               'attachment_kind':'card','display_texts':['测试的聊天记录','乙: 原正文']}
        current = dict(old,display_texts=['乙和测试的聊天记录','乙: 原正文'])
        following = [msg('重复'),msg('重复'),msg('第一个唯一项'),msg('第二个唯一项')]
        self.assertEqual(merge_older([current,*following],[old,*following]),[current,*following])
        for page in ([current,*following[:3]],
                     [dict(current,display_texts=['丙和测试的聊天记录','乙: 原正文']),*following],
                     [dict(current,display_texts=['乙和测试的聊天记录','乙: 改了正文']),*following],
                     [current,*following[:-1],following[-2]]):
            with self.subTest(page=page), self.assertRaisesRegex(ReceiveError,'chat_page_overlap_missing'):
                merge_older(page,[old,*following])
    def test_speaker_alias_change_at_first_card_requires_unique_following_evidence(self):
        old = {'direction':'inbound','type':'attachment','content':'','media_status':'not_collected',
               'attachment_kind':'card','display_texts':['测试的聊天记录',
                   '00000000000旧称: 第一行\n00000000000旧称: 第二行']}
        current = dict(old,display_texts=['测试和乙的聊天记录','乙: 第一行\n乙: 第二行'])
        following = [msg('重复'),msg('重复'),msg('唯一甲'),msg('唯一乙')]
        self.assertEqual(merge_older([current,*following],[old,*following]),[current,*following])
        bad_body = dict(current,display_texts=[current['display_texts'][0],'乙: 不同正文\n乙: 第二行'])
        bad_alias = dict(current,display_texts=['测试和丙的聊天记录',current['display_texts'][1]])
        for page in ([bad_body,*following],[bad_alias,*following],
                     [dict(current,direction='outbound'),*following],
                     [current,*following[:3]],[current,*following[:-1],following[-2]]):
            with self.subTest(page=page), self.assertRaisesRegex(ReceiveError,'chat_page_overlap_missing'):
                merge_older(page,[old,*following])
    def test_system_card_has_separate_event_type_and_cannot_be_customer_inbound(self):
        card={'direction':'system','type':'system_card','content':'','media_status':'not_collected',
              'display_texts':['系统提示','详情']}
        self.accept([card,card])
        events=[json.loads(r['payload'])for r in self.l.pending()]
        self.assertEqual([e['event_type']for e in events],['message.system_observed']*2)
        self.assertNotEqual(events[0]['message_id'],events[1]['message_id'])
        with self.assertRaisesRegex(ReceiveError,'chat_message_shape_invalid'):
            self.accept([dict(card,direction='inbound')])
        with self.assertRaisesRegex(ReceiveError,'chat_message_shape_invalid'):
            self.accept([dict(msg('客户消息'),direction='system')])
    def test_new_messages_each_return_without_waiting_other_phone(self):
        self.accept([msg('old'),msg('anchor')]);self.assertEqual(self.accept([msg('old'),msg('anchor'),msg('new'),msg('new')]),2)
        self.assertFalse(self.l.state('202','61110202')['initialized'])
        self.assertEqual(json.loads(self.l.pending()[-1]['payload'])['history_mode'],'live')
    def test_initial_partial_history_does_not_commit(self):
        with self.assertRaisesRegex(ReceiveError,'initial_history'):self.accept([msg('recent')],at_start=False)
        self.assertEqual(self.l.summary()['messages'],0)
    def test_missing_anchor_preserves_old_state(self):
        self.accept([msg('A'),msg('B')]);before=self.l.state('200','61110200')
        with self.assertRaisesRegex(ReceiveError,'missing'):self.accept([msg('X'),msg('Y')],at_start=False)
        self.assertEqual(self.l.state('200','61110200'),before)
    def test_repeated_context_ambiguity_does_not_guess(self):
        self.accept([msg('A'),msg('B')])
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):self.accept([msg('A'),msg('B'),msg('A'),msg('B')])
    def test_repeated_only_visible_window_with_new_hint_is_gap(self):
        self.accept([msg('A'),msg('A')])
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):self.accept([msg('A'),msg('A')],dirty=1)
    def test_checkpoint_and_outbox_atomic_on_failure(self):
        self.l.db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT,'disk_error'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.accept([msg('A')])
        self.assertEqual(self.l.summary()['messages'],0);self.assertFalse(self.l.state('200','61110200')['initialized'])
    def test_notification_replay_and_update_same_key(self):
        self.l.ingest('200',batch('61110200','61110200'));self.l.ingest('200',batch('61110200','61110200'))
        self.assertEqual(self.l.state('200','61110200')['dirty'],2)
        self.assertEqual(self.l.cursor('200')['seq'],2)
    def test_only_unambiguous_notification_schedules_one_of_many_conversations(self):
        self.l.register('200',[str(i) for i in range(1, 2001)],'13000000000')
        self.l.bind_conversation('200','1','重复名字','1')
        self.l.bind_conversation('200','2','重复名字','2')
        unknown=batch('某客户','61110200','99999','重复名字')
        unknown['events'][1]['summary']=True
        self.l.ingest('200',unknown)
        self.assertEqual(self.l.work('200',time.time()+3600),[])
        self.l.ingest('200',batch('61110200',start=5))
        self.assertEqual([row['lead'] for row in self.l.work('200',time.time())],['61110200'])
        self.assertEqual(self.l.work('202',time.time()),[])
    def test_wrong_package_user_and_out_of_order_roll_back(self):
        for change in ({'package':'com.other'},{'androidUser':10}):
            b=batch('61110200');b['events'][0].update(change)
            with self.assertRaises(ReceiveError):self.l.ingest('200',b)
        b=batch('61110200','61110200');b['events'].reverse()
        with self.assertRaises(ReceiveError):self.l.ingest('200',b)
        self.assertEqual(self.l.cursor('200')['seq'],0)
    def test_epoch_and_overflow_report_gap_without_scheduling_reads(self):
        self.l.ingest('200',batch('陌生通知'));b=batch(epoch='b');b['droppedThrough']=99
        self.l.ingest('200',b);self.assertEqual(self.l.cursor('200')['seq'],0)
        self.assertEqual(json.loads(self.l.cursor('200')['health'])['notificationIssue'],'notification_queue_gap')
        self.assertEqual(self.l.work('200',time.time()+60),[])
    def test_upgrade_discards_legacy_notification_work_but_keeps_records_and_explicit_refresh(self):
        self.accept([msg('A')])
        refresh=self.l.queue_refresh('200','61110200',None,5)['refresh']
        with self.l.db:
            self.l.db.execute('UPDATE conversation SET dirty=1')
            self.l.db.execute('PRAGMA user_version=1')
        self.l.db.close();self.l=Ledger(self.path)
        self.assertEqual(self.l.work('200',time.time()),[])
        self.assertEqual(self.l.latest_occurrence('200','61110200'),1)
        self.assertEqual(self.l.pending()[0]['attempts'],0)
        self.assertEqual(self.l.next_refresh('200')['id'],refresh['id'])
        self.assertEqual(self.l.claim_badge('200','61110200',['61110200']),'61110200')
        self.l.db.close();self.l=Ledger(self.path)
        self.assertEqual(self.l.work('200',time.time())[0]['lead'],'61110200')
    def test_accept_does_not_consume_arriving_notification(self):
        self.l.ingest('200',batch('61110200'));version=self.l.state('200','61110200')['dirty']
        self.l.ingest('200',batch('61110200',start=2));self.accept([msg('A')],dirty=version)
        self.assertEqual(self.l.state('200','61110200')['dirty'],1)
    def test_account_change_is_not_old_cursor_reuse(self):
        with self.assertRaisesRegex(ReceiveError,'binding_changed'):self.l.register('200',['61110200'],'13900000000')
    def test_directions_and_history_markers(self):
        self.accept([msg('A'),msg('B','outbound')]);events=[json.loads(r['payload'])for r in self.l.pending()]
        self.assertEqual(events[1]['event_type'],'message.outbound_observed');self.assertEqual(events[0]['history_mode'],'backfill')
    def test_gap_retry_has_cooldown_and_other_phone_continues(self):
        self.l.ingest('200',batch('61110200'));self.l.ingest('202',batch('61110202'))
        self.l.fail('200','61110200','chat_anchor_missing')
        self.assertEqual(self.l.work('200',time.time()),[]);self.assertEqual(len(self.l.work('202',time.time())),1)

    def test_read_retry_backoff_survives_restart_and_clears_on_success(self):
        self.l.ingest('200',batch('61110200'))
        for now, delay in [(100,15),(115,30),(145,60),(205,120),(325,120)]:
            with patch('receiver.time.time',return_value=now):
                self.l.fail('200','61110200','chat_receive_transport_error')
            self.assertEqual(self.l.work('200',now+delay-1),[])
            self.assertEqual(len(self.l.work('200',now+delay)),1)
        self.l.db.close();self.l=Ledger(self.path)
        self.assertEqual(self.l.state('200','61110200')['retry_after'],445)
        self.accept([msg('fresh')],dirty=1)
        self.assertEqual(self.l.state('200','61110200')['read_failures'],0)

    def test_three_history_failures_suspend_auto_work_across_restart_but_preserve_pending(self):
        self.accept([msg('A'),msg('B')]);self.l.ingest('200',batch('61110200'))
        self.l.ingest('202',batch('61110202'))
        frozen=self.l.state('200','61110200')['context']
        for index in range(3):
            self.assertEqual(len(self.l.work('200',time.time()+1000)),1)
            self.l.fail('200','61110200','chat_page_overlap_missing')
        self.assertEqual(self.l.work('200',time.time()+86400),[])
        self.assertEqual(len(self.l.work('202',time.time()+86400)),1)
        self.l.db.close();self.l=Ledger(self.path)
        state=self.l.state('200','61110200')
        self.assertEqual((state['dirty'],state['read_failures'],state['context']),(1,3,frozen))
        self.assertEqual(self.l.work('200',time.time()+86400),[])
        # A persistent unread marker must not bypass the stop on another pass.
        self.assertIsNone(self.l.claim_badge('200','61110200',{'61110200'}))
        # Explicit reads still use the normal accept path and can recover.
        self.assertEqual(self.accept([msg('A'),msg('B'),msg('new')],dirty=1),1)
        self.assertEqual(self.l.state('200','61110200')['read_failures'],0)
        self.assertEqual(self.l.claim_badge('200','61110200',{'61110200'}),'61110200')

    def test_stopped_clean_conversation_is_not_reopened_by_same_unread_badge(self):
        self.accept([msg('A'),msg('B')])
        for _ in range(3):self.l.fail('200','61110200','chat_anchor_missing')
        self.assertIsNone(self.l.claim_badge('200','61110200',{'61110200'}))
        self.assertEqual(self.l.state('200','61110200')['dirty'],0)


class ParsingTests(unittest.TestCase):
    def test_known_visual_row_is_metadata_and_unknown_row_still_stops(self):
        avatar=badge_node('j3b');avatar['payload']['pos']=[.08,.4]
        row=badge_node('row',avatar,badge_node('j77'),badge_node('kj3'))
        body=badge_node('j62',row,kind='android.widget.ListView');body['payload']['size']=[1,.8]
        tree=badge_node('root',badge_node('o6j',text='内部会话'),badge_node('iu5'),body)
        messages,_=extract_messages(tree,'内部会话')
        self.assertEqual(messages,[{'direction':'inbound','type':'attachment','content':'',
                                   'media_status':'not_collected','attachment_kind':'visual','display_texts':[]}])
        row['children'].pop()
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):
            extract_messages(tree,'内部会话')

    def test_readonly_empty_card_container_cannot_be_accepted_as_empty_history(self):
        body=badge_node('j62',badge_node('row',badge_node('lob'),badge_node('pmh')),
                        kind='android.widget.ListView')
        tree=badge_node('root',badge_node('o6j',text='只读会话'),body)
        with self.assertRaisesRegex(ReceiveError,'chat_readonly_content_unavailable'):
            extract_messages(tree,'只读会话',activity='.msg.controller.MessageListActivity')
    def test_readonly_card_keeps_display_labels_but_not_timestamp_as_message(self):
        row=badge_node('cyi',badge_node('iuc',text='昨天 10:00'),badge_node('j52',text='标题'),
                       badge_node('j4z',text='正文'),badge_node('j50',text='查看'))
        body=badge_node('j62',row,kind='android.widget.ListView');body['payload']['size']=[1,.8]
        tree=badge_node('root',badge_node('o6j',text='系统会话'),body)
        records,_=extract_messages(tree,'系统会话',activity='.msg.controller.MessageListActivity')
        self.assertEqual(records,[{'direction':'system','type':'system_card','content':'',
                                  'media_status':'not_collected','display_texts':['标题','正文','查看']}])
        row['children'].pop()
        with self.assertRaisesRegex(ReceiveError,'chat_readonly_content_unavailable'):
            extract_messages(tree,'系统会话',activity='.msg.controller.MessageListActivity')

    def test_foreground_badge_uses_all_unique_conversation_rows(self):
        tree = badged_list(badge_row('目标'), badge_row('群聊', external=False),
                           badge_row('同名'), badge_row('同名 ', unread=False))
        self.assertEqual(list(visible_badged_rows(tree)), ['目标', '群聊'])
        tree['children'].append(badge_node('m0f'))
        self.assertEqual(visible_badged_rows(tree), {})

    def test_native_hint_includes_non_customer_rows_but_excludes_bottom_badge(self):
        raw = """  ACTIVITY com.tencent.wework/.launch.WwMainActivity abcd pid=1234
    View Hierarchy:
      android.widget.FrameLayout{abcd V.E 0,0-100,100}
        androidx.recyclerview.widget.RecyclerView{abcd V.E 0,0-100,80 app:id/db5}
          android.widget.RelativeLayout{abcd V.E 0,0-100,20}
            android.widget.TextView{abcd V.E 0,0-10,10 app:id/ibi}
            android.widget.TextView{abcd V.E 0,0-10,10 app:id/lb8}
          com.tencent.wework.msg.views.ConversationListBaseItemViewV2{abcd V.E 0,20-100,40}
            android.widget.TextView{abcd V.E 0,0-10,10 app:id/ibi}
            android.widget.TextView{abcd G.E 0,0-10,10 app:id/lb8}
        android.widget.TextView{abcd V.E 0,80-10,90 app:id/lb8}
"""
        self.assertEqual(len(native_badge_rows(raw)), 1)
        self.assertEqual(len(native_badge_rows(raw.replace('G.E', 'V.E'))), 2)
        oppo = raw.replace(' app:id/db5}', ' app:id/db5 viewInfo = }').replace(
            ' app:id/ibi}', ' app:id/ibi viewInfo = }').replace(
            ' app:id/lb8}', ' app:id/lb8 viewInfo = }')
        self.assertEqual(len(native_badge_rows(oppo)), 1)
        self.assertEqual(len(native_badge_rows(oppo.replace('G.E', 'V.E'))), 2)

    def test_verified_group_title_suffix_cannot_admit_a_different_chat(self):
        title = badge_node('o6j', text='项目组(12)')
        body = badge_node('j62', kind='android.widget.ListView')
        tree = badge_node('root', title, body)
        activity = '.msg.controller.ExternalGroupMessageListActivity'
        self.assertEqual(extract_messages(tree, '项目组群', activity=activity)[0], [])
        with self.assertRaisesRegex(ReceiveError, 'identity_unconfirmed'):
            extract_messages(tree, '其他组群', activity=activity)
        with self.assertRaisesRegex(ReceiveError, 'identity_unconfirmed'):
            extract_messages(tree, '项目组群', activity='.Settings')
    def test_other_phone_task_does_not_block_this_phone(self):
        self.assertTrue(developer_available({'leads':[{'stage':'running','target':{'deviceNumber':'202'}}]},'200'))
        self.assertFalse(developer_available({'leads':[{'stage':'running','target':{'deviceNumber':'200'}}]},'200'))
        self.assertFalse(developer_available({'leads':[{'stage':'running','target':{}}]},'200'))
    def test_external_marker_must_belong_to_same_result_row(self):
        def node(name,children=[],**kw):return {'payload':dict(name=name,visible=True,size=[1,.08],**kw),'children':children}
        title=node('com.tencent.wework:id/mid1Txt',text='61110200')
        internal=node('row',[title]);other=node('row',[node('marker',text='＠微信')])
        root=node('root',[internal,other])
        root['payload']['size']=[1,1]
        with self.assertRaises(ReceiveError):external_contact(root,'61110200')
        internal['children'].append(node('marker',text='＠微信'))
        self.assertEqual(external_contact(root,'61110200'),title['payload'])
    def test_search_overlay_is_not_home_even_when_bottom_tabs_visible(self):
        nodes=[{'text':t}for t in ('消息','通讯录','工作台')]+[{'name':'com.tencent.wework:id/o7a'},{'name':'com.tencent.wework:id/o6j','text':'消息'}]
        self.assertTrue(is_home(nodes))
        self.assertFalse(is_home(nodes+[{'name':'com.tencent.wework:id/m0f'}]))
        self.assertFalse(is_home(nodes+[{'name':'com.tencent.wework:id/iu5'}]))
    def test_tiny_partial_context_does_not_match_old_checkpoint(self):
        with self.assertRaisesRegex(ReceiveError,'missing'):
            locate_checkpoint(list(map(msg,'ABCDEFGH')),list(map(msg,'GHXY')))
    def test_exact_id_only(self):
        for text in ('61110200',' 61110200 '):self.assertEqual(remark_id(text),'61110200')
        for text in ('客户61110200','61110200(2)','0','００１','1'*20,None):self.assertIsNone(remark_id(text))
    def test_snapshot_title_and_group_not_message_stream(self):
        raw='''    NotificationRecord(x: pkg=com.tencent.wework user=UserHandle{0} id=1)
      key=0|com.tencent.wework|1|null|1
      flags=0x11
                android.title=String (61110200)
                android.text=SpannableString ([3条]B)
    NotificationRecord(x: pkg=com.other user=UserHandle{0} id=1)
      key=other
                android.title=String (61110200)
'''
        out=parse_notification_snapshot(raw);self.assertEqual(len(out),1);self.assertEqual(out[0]['title'],'61110200');self.assertEqual(out[0]['source'],'adb_current_snapshot')
    def test_snapshot_replay_and_disappearance_reappearance(self):
        with tempfile.TemporaryDirectory()as tmp:
            l=Ledger(str(Path(tmp)/'db'));l.register('200',['61110200'])
            raw='    NotificationRecord(x: pkg=com.tencent.wework user=UserHandle{0} id=1)\n      key=test\n      android.title=String (61110200)\n'
            l.snapshot('200',raw);l.snapshot('200',raw);self.assertEqual(l.state('200','61110200')['dirty'],1)
            l.snapshot('200','');l.snapshot('200',raw);self.assertEqual(l.state('200','61110200')['dirty'],2);l.db.close()
    def test_overlap_merge_and_unknown_overlap(self):
        self.assertEqual(merge_older([msg('A'),msg('B'),msg('C')],[msg('B'),msg('C'),msg('D')]),list(map(msg,'ABCD')))
        with self.assertRaises(ReceiveError):merge_older([msg('A')],[msg('A'),msg('B')])
        with self.assertRaises(ReceiveError):merge_older([msg('A'),msg('A')],[msg('A'),msg('A')])
    def test_direction_comes_from_avatar_not_text_center(self):
        def node(name,**attrs):return {'payload':dict(name='com.tencent.wework:id/'+name,visible=True,**attrs),'children':[]}
        row=node('row');row['children']=[node('ith',text='a very wide inbound bubble',pos=[.55,.4],size=[.7,.1]),node('j3b',pos=[.08,.4])]
        body=node('j62',pos=[.5,.5],size=[1,.7]);body['children']=[row]
        tree=node('root');tree['children']=[node('o6j',text='61110200'),node('iu5'),body]
        messages,_=extract_messages(tree,'61110200');self.assertEqual(messages[0]['direction'],'inbound')
        with self.assertRaises(ReceiveError):extract_messages(tree,'999')


class TransportTests(unittest.TestCase):
    def test_only_a_confirmed_missing_transport_is_classified_as_disconnected(self):
        from io import BytesIO

        client = object.__new__(LocalAdb)
        client.serial = 'test-serial'
        client.check = Mock()
        missing = b"device 'test-serial' not found"
        failure = b'FAIL' + f'{len(missing):04x}'.encode() + missing
        for response, expected, commands in (
            (failure, DEVICE_DISCONNECTED, 1),
            (failure.replace(b'test-serial', b'fake-serial'), 'local_adb_rejected', 1),
            (b'OKAY' + failure, 'local_adb_rejected', 2),
        ):
            with self.subTest(expected=expected, commands=commands):
                socket_stub = Mock()
                socket_stub.recv.side_effect = BytesIO(response).read
                with patch('phone.socket.create_connection', return_value=socket_stub):
                    with self.assertRaisesRegex(ReceiveError, '^' + expected + '$'):
                        client.wire(shell='unused', stream=True)
                self.assertEqual(socket_stub.sendall.call_count, commands)
                socket_stub.close.assert_called_once()


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.server=create_server(str(Path(self.tmp.name)/'cps.db'),secret='test-only-secret',fail_first=1)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.config={'phones':{'200':['61110200'],'202':['61110202']},
          'developmentDeviceAllowlist':['200','202'],'accounts':{'200':'13000000000','202':'13000000001'},
          'ledger':str(Path(self.tmp.name)/'receive.db'),'callback':'http://127.0.0.1:'+str(self.server.server_port)+'/chat/events','callbackSecret':'test-only-secret'}
        self.p=Pilot(self.config)
    def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join();self.server.receipt_db.close();self.p.ledger.db.close();self.tmp.cleanup()
    def test_full_http_callback_failed_ack_retries_same_event(self):
        self.p.ledger.accept('200','61110200',[msg('A'),msg('A'),msg('B')],at_start=True,dirty_version=0)
        ids=[r['id']for r in self.p.ledger.pending()];self.p.deliver();self.assertEqual(self.p.ledger.summary()['pending'],1)
        self.p.ledger.db.execute('UPDATE outbox SET next_try=0');self.p.ledger.db.commit();self.p.deliver()
        self.assertEqual(self.p.ledger.summary()['pending'],0)
        rows=self.server.receipt_db.execute('SELECT event_id,deliveries FROM received').fetchall()
        self.assertEqual(set(r[0]for r in rows),set(ids));self.assertEqual(sorted(r[1]for r in rows),[1,1,2])
    def test_external_callback_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'local_callback_only'):Pilot(dict(self.config,callback='http://example.com/chat/events'))

    def test_disconnected_phone_retains_pending_read_until_it_reconnects(self):
        self.p.config.update(mutexDirectory='unused', developerLedger='unused')
        lead = '61110200'
        old = [msg('old'), msg('anchor')]
        self.p.ledger.accept('200', lead, old, at_start=True, dirty_version=0)
        self.p.ledger.claim_badge('200', lead, [lead])
        state = self.p.ledger.state('200', lead)
        with patch('run.LocalPhone') as local, patch('run.time.time', return_value=100) as clock:
            phone = local.return_value
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.badge_hint.return_value = ()
            phone.session.side_effect = ReceiveError(DEVICE_DISCONNECTED)
            with self.assertLogs('wecom.chat', level='WARNING'):
                self.p.tick('200')
            self.assertEqual(self.p.ledger.state('200', lead), state)
            self.assertEqual(self.p.badge_monitor['200']['state'], DEVICE_DISCONNECTED)

            clock.return_value = 159
            self.p.tick('200')
            phone.session.assert_called_once()

            clock.return_value = 160
            self.p.tick('200')
            self.assertEqual(phone.session.call_count, 2)
            self.assertEqual(self.p.ledger.state('200', lead), state)

            clock.return_value = 220
            phone.session.side_effect = contextlib.nullcontext
            phone.read_chat.return_value = (old + [msg('after reconnect')], False)
            self.p.tick('200')

        self.assertEqual(self.p.ledger.latest_occurrence('200', lead), 3)
        self.assertEqual(self.p.ledger.state('200', lead)['dirty'], 0)
        self.assertNotIn('200', self.p.errors)
        self.assertNotIn('200', self.p.badge_monitor)

    def test_foreground_badges_drain_in_order_without_opening_other_rows_or_repeating(self):
        self.p.config.update(mutexDirectory='unused', developerLedger='unused')
        self.p.config['phones']['200'].append('2')
        old = [msg('old'), msg('anchor')]
        self.p.ledger.register('200',['2','3'],'13000000000')
        for lead in ('61110200','2','3'):
            self.p.ledger.accept('200',lead,old,at_start=True,dirty_version=0)
        tree = badged_list(badge_row('3'), badge_row('2'), badge_row('61110200'))
        rows = visible_badged_rows(tree)
        with patch('run.LocalPhone') as local, patch('run.time.monotonic', return_value=0) as clock:
            phone = local.return_value
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.reader.side_effect = lambda **_: contextlib.nullcontext()
            phone.badge_hint.return_value = ('hint',)
            phone.tree.return_value = tree
            phone.read_chat.return_value = (old + [msg('new')], False)
            self.p.tick('200')
            self.assertEqual(phone.read_chat.call_count,1)
            self.p.tick('200')
            clock.return_value = 21
            self.p.tick('200')
            self.assertEqual(
                [(call.args,call.kwargs['unread_row']) for call in phone.read_chat.call_args_list],
                [(('2',old),rows['2']),(('61110200',old),rows['61110200'])],
            )
        self.assertEqual(self.p.ledger.latest_occurrence('200','61110200'),3)
        self.assertEqual(self.p.ledger.latest_occurrence('200','2'),3)
        self.assertEqual(self.p.ledger.latest_occurrence('200','3'),2)
        self.assertEqual(self.p.last['200']['trigger'],'foreground_badge')

    def test_202_first_sync_transitions_to_offscreen_group_badge_and_one_callback(self):
        p = self.p
        number = '202'
        p.config.update(mutexDirectory='unused', developerLedger='unused')
        p.bootstrap[number] = True
        p.ledger.enable_bootstrap(number)
        p.ledger.save_inventory(number, {'scope': INVENTORY_SCOPE, 'phase': 'complete',
                                         'items': [{'name': '项目组', 'kind': 'non_customer'},
                                                   {'name': '打卡', 'kind': 'non_customer'}]},
                                capture_baseline=True)
        leads = {p.ledger.identity(number, row['lead'])['user_name']: row['lead']
                 for row in p.ledger.recent_conversations(number)}
        group = leads['项目组']
        self.assertNotIn('打卡',leads)
        old = [msg('first'), msg('anchor')]
        p.ledger.accept(number, group, old, at_start=True, dirty_version=0, complete_initial=True)
        self.assertTrue(p.ledger.initial_sync_complete(number))
        app_view = badged_list(badge_row('打卡', external=False))
        group_view = badged_list(badge_row('项目组', external=False), badge_row('打卡', external=False))
        with patch('run.LocalPhone') as constructor:
            phone = constructor.return_value
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.reader.side_effect = lambda **_: contextlib.nullcontext()
            phone.badge_hint.side_effect = [(), ('group hint',), ('group hint',)]
            phone.tree.side_effect = [app_view, group_view, group_view]
            phone.sweep_badge_viewport.return_value = True
            phone.read_chat.return_value = (old + [msg('new')], False)
            p.tick(number)
            phone.sweep_badge_viewport.assert_called_once()
            phone.read_chat.assert_not_called()
            p.tick(number)
            p.tick(number)
            phone.read_chat.assert_called_once_with(group, old, unread_row=visible_badged_rows(group_view)['项目组'])
        self.assertEqual(p.ledger.latest_occurrence(number, group), 3)
        live = [json.loads(row['payload']) for row in p.ledger.pending()
                if json.loads(row['payload'])['history_mode'] == 'live']
        self.assertEqual(len(live), 1)
        p.deliver()
        self.assertEqual(self.server.receipt_db.execute('SELECT deliveries FROM received WHERE event_id=?',
                                                       (live[0]['event_id'],)).fetchone()[0], 1)

    def test_new_customer_badge_backfills_once_then_uses_the_original_conversation(self):
        number, old_lead, new_lead = '202', '61110202', '61110203'
        self.config.update(mutexDirectory='unused', developerLedger='unused', autoDiscover=True)
        self.p.bootstrap[number] = True
        ledger = self.p.ledger
        ledger.enable_bootstrap(number)
        old_row = {'name': old_lead, 'kind': 'wechat'}
        new_row = {'name': new_lead, 'kind': 'wechat'}
        ledger.save_inventory(number, {'scope': INVENTORY_SCOPE, 'phase': 'complete', 'items': [old_row]},
                              capture_baseline=True)
        ledger.accept(number, old_lead, [msg('old')], at_start=True, dirty_version=0, complete_initial=True)
        old_state = ledger.state(number, old_lead)
        for event in ledger.pending():
            ledger.delivered(event['id'], True)
        history = [msg('first'), msg('first'), msg('anchor')]
        tree = badged_list(badge_row(new_lead), badge_row(old_lead, unread=False))

        with patch('run.LocalPhone') as constructor:
            phone = constructor.return_value
            phone.session.side_effect = contextlib.nullcontext
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.reader.side_effect = lambda **_: contextlib.nullcontext()
            phone.badge_hint.return_value = ('new-customer',)
            phone.tree.return_value = tree
            phone.sweep_badge_viewport.return_value = True
            phone.discover_customers.side_effect = lambda state, **_: dict(
                state, phase='complete', items=[new_row, old_row])
            phone.read_history_slice.return_value = {'messages': history, 'complete': True}
            phone.read_chat.return_value = (history, True)

            self.p.tick(number)
            self.assertEqual(ledger.inventory(number)['state']['phase'], 'top')
            self.p.tick(number)
            self.assertEqual(ledger.initial_pending(number), {new_lead})
            self.p.tick(number)
            self.assertTrue(ledger.initial_sync_complete(number))

            original_events = [json.loads(row['payload']) for row in ledger.pending()]
            self.assertEqual([event['content'] for event in original_events], ['first', 'first', 'anchor'])
            self.assertTrue(all(event['lead_id'] == new_lead for event in original_events))
            self.assertEqual(len({event['conversation_id'] for event in original_events}), 1)
            event_ids = [event['event_id'] for event in original_events]

            self.p.deliver()
            self.assertEqual(ledger.summary()['pending'], 1)
            ledger.db.execute('UPDATE outbox SET next_try=0 WHERE acked=0')
            ledger.db.commit()
            self.p.deliver()
            self.assertEqual(ledger.summary()['pending'], 0)

            ledger.db.close()
            self.p = Pilot(self.config)
            ledger = self.p.ledger
            # A persisted checkpoint still wins if the same badge is seen after a restart.
            self.p.tick(number)
            self.assertEqual(ledger.state(number, old_lead), old_state)
            self.assertEqual(ledger.latest_occurrence(number, new_lead), 3)
            self.assertEqual(ledger.pending(), [])
            self.assertEqual({row['lead'] for row in ledger.recent_conversations(number)}, {old_lead, new_lead})
            phone.discover_customers.assert_called_once()
            phone.read_history_slice.assert_called_once_with(new_lead, None, page_budget=3)
            self.assertEqual(phone.read_chat.call_args.args, (new_lead, history))
            receipts = dict(self.server.receipt_db.execute('SELECT event_id,deliveries FROM received'))
            self.assertEqual(set(receipts), set(event_ids))
            self.assertEqual(sorted(receipts.values()), [1, 1, 2])

    def test_due_retry_yields_to_a_new_badge_after_one_attempt(self):
        self.p.config.update(mutexDirectory='unused', developerLedger='unused')
        self.p.config['phones']['200'].append('2')
        old = [msg('old'), msg('anchor')]
        self.p.ledger.register('200',['2'],'13000000000')
        for lead in ('2','61110200'):
            self.p.ledger.accept('200',lead,old,at_start=True,dirty_version=0)
        self.p.ledger.claim_badge('200','2',['2'])
        with patch('run.LocalPhone') as local, patch('run.time.time', return_value=100) as clock:
            phone = local.return_value
            phone.session.side_effect = contextlib.nullcontext
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.reader.side_effect = lambda **_: contextlib.nullcontext()
            phone.badge_hint.return_value = ('hint',)
            phone.tree.return_value = badged_list(badge_row('61110200'))
            phone.read_chat.side_effect = [ReceiveError('chat_anchor_missing'), (old + [msg('new')], False)]
            self.p.tick('200')
            self.assertEqual(self.p.ledger.state('200','2')['error'],'chat_anchor_missing')
            clock.return_value = 115
            self.p.tick('200')
            self.assertEqual([call.args[0] for call in phone.read_chat.call_args_list],['2','61110200'])
        self.assertEqual(self.p.ledger.latest_occurrence('200','61110200'),3)
        self.assertEqual(self.p.ledger.state('200','2')['dirty'],1)
    def test_legacy_config_cannot_enable_notification_or_periodic_conversation_reads(self):
        self.p.config.update(reconcileSeconds=1,mutexDirectory='unused',developerLedger='unused')
        with patch('run.LocalPhone') as local, patch('phone.LocalAdb.wire') as wire:
            phone = local.return_value
            phone.device_lock.side_effect = contextlib.nullcontext
            phone.badge_hint.return_value = ()
            for source in ('snapshot','listener'):
                self.p.config['notificationSource'] = source
                self.p.tick('200')
            self.assertEqual(phone.badge_hint.call_count,2)
            phone.reader.assert_not_called()
            phone.read_chat.assert_not_called()
            wire.assert_not_called()
        self.assertNotIn('200',self.p.errors);self.assertEqual(self.p.ledger.summary()['messages'],0)
    def test_one_phone_blocked_does_not_hold_other_worker(self):
        p=self.p
        p.ledger.accept('202','61110202',[msg('old'),msg('anchor')],at_start=True,dirty_version=0)
        p.ledger.claim_badge('202','61110202',['61110202'])
        class Phone:
            def __init__(self,*a):pass
            def device_lock(self):
                time.sleep(.3)
                raise ReceiveError('chat_device_busy')
            def session(self):return self
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read_chat(self,*a):return [msg('old'),msg('anchor'),msg('fresh')],True
        p.config.update(mutexDirectory='not-used',developerLedger='not-used')
        with patch('run.LocalPhone',Phone),concurrent.futures.ThreadPoolExecutor(2)as pool:
            a=pool.submit(p.tick,'200');b=pool.submit(p.tick,'202');b.result(timeout=.2)
            self.assertFalse(a.done());self.assertEqual(p.ledger.summary()['messages'],3)
            a.result();self.assertIn('200',p.errors)


if __name__=='__main__':unittest.main()
