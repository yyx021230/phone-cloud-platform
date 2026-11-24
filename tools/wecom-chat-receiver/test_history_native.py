"""Regression from sanitized native 200 tall-bubble page geometry."""
import json
from fixture_support import native_fixture
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

from phone import LocalPhone,MESSAGE_ACTIVITY,extract_messages,flatten,is_home,native_xml_tree
from receiver import Ledger,ReceiveError,merge_older
from requests.exceptions import ReadTimeout
from wecom_rpc_budget import RpcDeliveryUnknown


class NativeHistoryTests(unittest.TestCase):
    def test_201_personal_cards_preserve_visible_metadata_in_both_directions(self):
        tree=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-personal-cards-201.json'))
        messages,_=extract_messages(tree,'测试联系人')
        self.assertEqual([(m['direction'],m['type'])for m in messages],
                         [('outbound','text'),('outbound','attachment'),('inbound','text'),('inbound','attachment')])
        self.assertEqual([len(messages[i]['display_texts'])for i in (1,3)],[4,5])
        self.assertTrue(all(messages[i]['display_texts'][-1]=='个人名片'for i in (1,3)))
        # An unrelated card label is not silently handled as a person card.
        stack=[tree]
        while stack:
            n=stack.pop();p=n.get('payload',{})
            if p.get('name')=='com.tencent.wework:id/iyf':p['text']='未知应用'
            stack.extend(n.get('children',[]))
        with self.assertRaisesRegex(ReceiveError,'message_type_unsupported'):extract_messages(tree,'测试联系人')

    def test_personal_card_clipped_at_bottom_is_pending_and_unknown_middle_is_rejected(self):
        tree=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-personal-cards-201.json'))
        stack=[tree]
        while stack:
            node=stack.pop()
            if node.get('payload',{}).get('name')=='com.tencent.wework:id/j62':body=node;break
            stack.extend(node.get('children',[]))
        row=next(n for n in reversed(body['children']) if any(
            p.get('name')=='com.tencent.wework:id/kee'for p in flatten(n)))
        bottom=body['payload']['pos'][1]+body['payload']['size'][1]/2
        dy=bottom-.12-(row['payload']['pos'][1]-row['payload']['size'][1]/2)
        def crop(node):
            p=node['payload'];start=p['pos'][1]-p['size'][1]/2+dy;end=p['pos'][1]+p['size'][1]/2+dy
            if start>=bottom:return None
            end=min(end,bottom);p['pos'][1]=(start+end)/2;p['size'][1]=end-start
            node['children']=[v for child in node.get('children',[])if (v:=crop(child))is not None]
            return node
        crop(row)
        messages,bp=extract_messages(tree,'测试联系人')
        self.assertEqual(len(messages),3);self.assertTrue(bp['_deferred_bottom_card'])
        row['payload']['pos'][1]=.5
        with self.assertRaisesRegex(ReceiveError,'message_type_unsupported'):extract_messages(tree,'测试联系人')

    def test_native_snapshot_rechecks_context_before_one_read_retry(self):
        phone = object.__new__(LocalPhone)
        phone.phone = '201'
        phone.guard = Mock()
        phone.resumed_activity = Mock(return_value=MESSAGE_ACTIVITY)
        phone.monitor_context = Mock()
        phone.screen_size = Mock(return_value=(100, 200))
        phone.wecom_build = Mock(return_value='84802')
        phone.native_snapshot = Mock(side_effect=['no root', '<hierarchy rotation="0"></hierarchy>'])
        self.assertEqual(phone.tree()['children'], [])
        self.assertEqual(phone.native_snapshot.call_count, 2)
        self.assertEqual(phone.monitor_context.call_count, 4)

    def test_native_xml_preserves_wecom_coordinates_and_ignores_other_apps(self):
        raw = (
            'UI hierarchy dumped\n<hierarchy rotation="0">'
            '<node package="com.tencent.wework" resource-id="com.tencent.wework:id/ibi"'
            ' class="android.widget.TextView" text="测试会话" enabled="true" bounds="[20,40][60,80]"/>'
            '<node package="com.android.systemui" text="overlay" bounds="[0,0][100,200]"/>'
            '</hierarchy>'
        )
        nodes = flatten(native_xml_tree(raw, (100, 200)))
        self.assertEqual(len(nodes), 1)
        self.assertEqual((nodes[0]['name'], nodes[0]['text'], nodes[0]['pos'], nodes[0]['size']),
                         ('com.tencent.wework:id/ibi', '测试会话', [0.4, 0.3], [0.4, 0.2]))
        with self.assertRaisesRegex(ReceiveError, 'chat_native_rotation_unconfirmed'):
            native_xml_tree(raw.replace('rotation="0"', 'rotation="1"'), (100, 200))

    def test_203_compact_image_is_metadata_and_requires_a_single_image_view(self):
        def node(name, *, children=(), kind='android.widget.RelativeLayout', x=.5, text=''):
            return {'payload': {'name': 'com.tencent.wework:id/' + name, 'type': kind,
                                'visible': True, 'text': text, 'pos': [x,.5], 'size': [.8,.2]},
                    'children': list(children)}

        image = node('kj3',kind='android.widget.ImageView')
        row = node('cyi',children=[node('izi',children=[node('izk',children=[node('iuc',text='测试时间')])]),
                                   node('ixq',children=[node('j3n',children=[node('ixa',children=[image])])]),
                                   node('j3b',kind='android.widget.ImageView',x=.18)])
        tree = node('root',children=[node('o6j',text='测试会话'),node('iu5'),node('j62',children=[row])])
        messages, _ = extract_messages(tree,'测试会话')
        self.assertEqual(messages,[{'direction':'inbound','type':'attachment','attachment_kind':'visual',
                                    'content':'','display_texts':[],'media_status':'not_collected'}])
        row['children'][1] = node('ixq',children=[node('j3o',children=[node('ixb',children=[node('ixa',children=[image])])])])
        self.assertEqual(extract_messages(tree,'测试会话')[0],messages)
        image['payload']['type'] = 'android.widget.TextView'
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):
            extract_messages(tree,'测试会话')

    def test_202_visual_with_clipped_sender_name_retains_the_attachment(self):
        fixture = Path(__file__).parent/'fixtures/history-202-clipped-image.json'
        tree = json.loads(native_fixture(fixture))
        messages, _ = extract_messages(tree, '测试群聊')
        self.assertEqual(messages, [{'direction': 'inbound', 'type': 'attachment',
                                     'attachment_kind': 'visual', 'content': '',
                                     'display_texts': [], 'media_status': 'not_collected'}])
        row = tree['children'][-1]['children'][0]
        row['payload']['pos'][1] = .5
        with self.assertRaisesRegex(ReceiveError, 'chat_message_type_unsupported'):
            extract_messages(tree, '测试群聊')
        row['children'].append({'payload': {'name': 'com.tencent.wework:id/j77', 'visible': True}})
        self.assertEqual(extract_messages(tree, '测试群聊')[0], messages)

    def test_202_group_clipped_sender_header_with_timestamp_does_not_hide_prior_messages(self):
        fixture=Path(__file__).parent/'fixtures/history-group-202-clipped-header.json'
        expectations = (
            ['text', 'attachment', 'text', 'attachment'],
            ['text', 'text', 'attachment', 'text'],
            ['text', 'text', 'attachment'],
            ['attachment', 'attachment'],
        )
        for tree, expected in zip(json.loads(native_fixture(fixture)), expectations, strict=True):
            messages,body=extract_messages(tree,'测试群聊')
            self.assertTrue(body['_deferred_bottom_card'])
            self.assertEqual([m['type'] for m in messages], expected)
            # The same unknown row in the middle of the viewport is not an edge.
            tree['children'][-1]['children'][-1]['payload']['pos'][1]=.5
            with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):
                extract_messages(tree,'测试群聊')

    def test_native_system_cards_are_not_silently_dropped_or_timestamps_invented(self):
        cases=json.loads(native_fixture(Path(__file__).parent/'fixtures/all-conversations-system-200.json'))
        for key,activity in [('2','MessageListActivity'),('3','EnterpriseCustomerMessageListActivity')]:
            with self.subTest(frame=key),self.assertRaisesRegex(ReceiveError,'chat_readonly_content_unavailable'):
                extract_messages(cases[key],'测试系统会话',activity='.msg.controller.'+activity)
        for key,activity in [('5','MessageListActivity'),('6','MessageListActivity'),('7','MessageListJobSummaryActivity')]:
            with self.subTest(frame=key):
                messages,_=extract_messages(cases[key],'测试系统会话',activity='.msg.controller.'+activity)
                self.assertEqual(len(messages),1)
                self.assertEqual(messages[0]['direction'],'system')
                self.assertEqual(messages[0]['type'],'system_card')
                self.assertTrue(messages[0]['display_texts'])
        records,body=extract_messages(cases['group_bottom'],'测试群聊')
        self.assertEqual(len(records),7)
        self.assertTrue(body.get('_deferred_bottom_card'))
    @classmethod
    def setUpClass(cls):
        cls.fixture=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-tall-bubble-200.json'))
        cls.frames=cls.fixture['frames']

    def messages(self,tree):return extract_messages(tree,'测试会话')[0]

    def test_original_fling_crosses_tall_bubble_without_a_parsed_anchor(self):
        frames=self.frames['before']
        with self.assertRaisesRegex(ReceiveError,'chat_page_overlap_(missing|ambiguous)'):
            merge_older(self.messages(frames[1]),self.messages(frames[0]))

    def test_short_drags_retain_ordered_overlap_without_losing_the_tall_message(self):
        # Consecutive older-page observations, without rewriting their order.
        frames=self.frames['after'];messages=self.messages(frames[0])
        for tree in frames[1:]:messages=merge_older(self.messages(tree),messages)
        expected=['message-12','message-8','message-9','message-10','message-11','message-1',
                  'message-2','message-3','message-4','message-5','message-6','message-7']
        self.assertEqual([m['content']for m in messages if m['direction']is not None],expected)
        # A fresh read of the captured edge does not create another occurrence.
        self.assertEqual(merge_older(self.messages(frames[-1]),messages),messages)

    def test_chat_history_gesture_is_short_slow_and_does_not_change_inventory_gesture(self):
        p=object.__new__(LocalPhone);commands=[];p.guard=lambda:True
        p.phone='202'
        p.shell=commands.append
        class Screen:
            def get_screen_size(self):return (1000,2000)
        p.poco=Screen()
        with patch('phone.time.sleep'):
            for name in ('j62','db5'):
                p.scroll({'name':'com.tencent.wework:id/'+name,'pos':[.5,.5],'size':[1,.8]},True)
            p.scroll({'name':'com.tencent.wework:id/j62','pos':[.5,.5],'size':[1,.8]},False)
            p.scroll({'name':'com.tencent.wework:id/j62','pos':[.5,.5],'size':[1,.8], '_narrow_older': True},True)
        history=list(map(int,commands[0].split()[2:]));inventory=list(map(int,commands[1].split()[2:]))
        newest=list(map(int,commands[2].split()[2:]))
        narrow=list(map(int,commands[3].split()[2:]))
        self.assertLessEqual(abs(history[3]-history[1]),.16*.8*2000+1)
        self.assertGreaterEqual(history[-1],800)
        self.assertEqual(inventory,[500,680,500,1320,450])
        self.assertEqual(newest,[500,1512,500,488,800])
        self.assertEqual(narrow,[500,930,500,1070,800])

    def test_isolated_scroll_tears_down_before_the_single_gesture_even_if_setup_fails(self):
        for device in ('201', '204'):
            with self.subTest(device=device):
                phone=object.__new__(LocalPhone)
                phone.phone=device
                phone.deadline=120
                phone.poco=Mock()
                phone.poco.get_screen_size.return_value=(1000,2000)
                body={'name':'com.tencent.wework:id/db5','pos':[.5,.5],'size':[1,.8]}
                steps=[]
                with patch('phone.NATIVE_SNAPSHOT_TARGETS', {'203'}), patch.object(phone,'guard'), patch.object(
                    phone,'resumed_activity',return_value=MESSAGE_ACTIVITY,
                ), patch.object(phone,'monitor_context'), patch.object(
                    phone,'require_reader_idle',
                ), patch.object(phone,'cleanup',side_effect=lambda:steps.append('cleanup')), patch.object(
                    phone,'shell',side_effect=lambda command:steps.append(command),
                ), patch.object(phone,'setup',side_effect=ReceiveError('chat_reader_start_timeout')) as setup, patch(
                    'phone.time.sleep',
                ) as settle:
                    with self.assertRaisesRegex(ReceiveError,'chat_reader_start_timeout'):
                        phone.scroll(body,older=False)
                self.assertEqual(steps,['cleanup','input swipe 500 1320 500 680 450'])
                self.assertEqual(phone.deadline,120)
                setup.assert_called_once_with(resume_activity=MESSAGE_ACTIVITY)
                settle.assert_called_once_with(.8)

    def test_204_read_timeout_can_use_one_fresh_reader_in_a_lease(self):
        phone=object.__new__(LocalPhone)
        phone.phone='204'
        phone.hierarchy_recovery_used=False
        phone.poco=Mock()
        error=RpcDeliveryUnknown('wecom_rpc_delivery_unknown_no_replay')
        error.__cause__=ReadTimeout()
        phone.poco.agent.hierarchy.dump.side_effect=[error, {'fresh':True}, error]
        with patch('phone.NATIVE_SNAPSHOT_TARGETS', {'203'}), patch.object(phone,'guard'), patch.object(
            phone,'resumed_activity',return_value=MESSAGE_ACTIVITY,
        ), patch.object(
            phone,'monitor_context',
        ), patch.object(phone,'retire_reader') as retire, patch.object(phone,'setup') as setup:
            self.assertEqual(phone.tree(),{'fresh':True})
            with self.assertRaises(RpcDeliveryUnknown):
                phone.tree()
        retire.assert_called_once_with()
        setup.assert_called_once_with(resume_activity=MESSAGE_ACTIVITY)

    def test_204_recent_row_tap_reopens_reader_only_on_a_known_destination(self):
        chat = (MESSAGE_ACTIVITY[0], '.msg.controller.MessageListActivity')
        for destination in (chat, ('com.android.settings', '.Settings')):
            with self.subTest(destination=destination):
                phone = object.__new__(LocalPhone)
                phone.deadline = float('inf')
                calls = Mock()
                phone.monitor_context = calls.context
                phone.retire_reader = calls.retire
                phone.require_reader_idle = calls.idle
                phone.shell = calls.shell
                phone.guard = Mock()
                phone.resumed_activity = Mock(return_value=destination)
                phone.setup = calls.setup
                if destination == chat:
                    phone.tap_recent_between_readers('input tap 500 600')
                else:
                    with self.assertRaisesRegex(ReceiveError, 'chat_identity_unconfirmed'):
                        phone.tap_recent_between_readers('input tap 500 600')
                self.assertEqual([c[0] for c in calls.mock_calls],
                                 ['context', 'retire', 'idle', 'context', 'shell']
                                 + (['setup'] if destination == chat else []))
                calls.shell.assert_called_once_with('input tap 500 600')
                if destination == chat:
                    calls.setup.assert_called_once_with(resume_activity=chat)

    def test_reader_ownership_groups_worker_tid_but_rejects_a_second_process(self):
        phone = object.__new__(LocalPhone)
        phone.reader_pid = phone.reader_birth = ''
        def shell_status(command):
            if command.startswith('pidof'):
                return '8350 8322\n'
            pid = command.split('/')[-2]
            return f'Tgid:\t{leaders[pid]}\nPid:\t{pid}\n'

        leaders = {'8322': '8322', '8350': '8322'}
        with patch.object(phone, 'shell', side_effect=shell_status), patch.object(
            phone, 'start_token', return_value='804396',
        ) as start:
            self.assertTrue(phone.remember_reader())
            self.assertEqual((phone.reader_pid, phone.reader_birth), ('8322', '804396'))
            start.assert_called_once_with('8322')
            leaders['8350'] = '8350'
            with self.assertRaisesRegex(ReceiveError, 'chat_reader_pid_unknown'):
                phone.remember_reader()
            self.assertEqual((phone.reader_pid, phone.reader_birth), ('8322', '804396'))

    def test_replacement_reader_requires_owned_forwards_and_matching_runner(self):
        package = 'com.netease.open.pocoservice'
        runner = package + '/androidx.test.runner.AndroidJUnitRunner'
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                phone = object.__new__(LocalPhone)
                phone.reader_owners = {}
                phone.serial, phone.identity = 'target', (1, 2, 'adb')
                phone.reader_pid, phone.reader_birth = '100', 'old'
                phone.ports = [(12000, 10080), (12001, 10081)]
                phone.instrument = Mock()
                phone.instrument.fileno.return_value = 3
                forwards = [('target', 'tcp:12000', 'tcp:10080'), ('target', 'tcp:12001', 'tcp:10081')]
                if foreign:
                    forwards.append(('target', 'tcp:15000', 'tcp:10080'))
                phone.device_forwards = Mock(return_value=forwards)
                phone.reader_processes = Mock(return_value=['101'])
                phone.start_token = Mock(return_value='new')
                phone.shell = Mock(return_value=(
                    '  Active instrumentation:\n'
                    f'    Instrumentation #0: ActiveInstrumentation{{ab {{{runner}}} 1 procs}}\n'
                    f'      mClass=ComponentInfo{{{runner}}} mFinished=false\n'
                    f'        #0: ProcessRecord{{ab 101:{package}/u0a7}}\n'
                ))
                phone.remember_instrumentation_replacement()
                if foreign:
                    self.assertEqual(phone.reader_pid, '100')
                    phone.shell.assert_not_called()
                else:
                    self.assertEqual(phone.reader_owners['target'], (phone.identity, '101', 'new'))

    def test_residual_reader_cleanup_rejects_a_reused_pid(self):
        phone = object.__new__(LocalPhone)
        phone.serial, phone.identity = 'target', (1, 2, 'adb')
        phone.reader_owners = {'target': (phone.identity, '101', 'old')}
        phone.guard = Mock()
        phone.device_forwards = Mock(return_value=[])
        phone.reader_processes = Mock(return_value=['101'])
        phone.start_token = Mock(return_value='new')
        phone.shell = Mock()
        self.assertFalse(phone.recover_owned_reader(['101']))
        phone.shell.assert_not_called()

    def test_login_screen_does_not_start_poco_on_either_device_path(self):
        login=(MESSAGE_ACTIVITY[0],'.login.controller.LoginWxAuthActivity')
        for number in ('203', '204'):
            with self.subTest(phone=number):
                phone=object.__new__(LocalPhone)
                phone.phone=number
                with patch.object(phone,'require_reader_idle'), patch.object(phone,'wake'), patch.object(
                    phone,'resumed_activity',return_value=login,
                ), patch.object(phone,'wire') as wire, self.assertRaisesRegex(
                    ReceiveError,'chat_wecom_login_required',
                ):
                    phone.setup()
                wire.assert_not_called()

    def test_receiving_header_requires_recent_list_and_cannot_accept_search_or_chat(self):
        nodes=[{'text':t}for t in ('消息','通讯录','工作台')]+[
            {'name':'com.tencent.wework:id/o7a'},
            {'name':'com.tencent.wework:id/o6j','text':'收取中...'}]
        self.assertFalse(is_home(nodes))
        nodes.append({'name':'com.tencent.wework:id/db5'})
        self.assertTrue(is_home(nodes))
        for name in ('m0f','iu5'):
            self.assertFalse(is_home(nodes+[{'name':'com.tencent.wework:id/'+name}]))
        nodes[-2]['text']='其他页面';self.assertFalse(is_home(nodes))

    def test_network_status_header_requires_list_body_and_no_chat_overlay(self):
        for title in ('消息(未连接)', '连接中...', '连接中…'):
            with self.subTest(title=title):
                nodes=[{'text':t} for t in ('消息','通讯录','工作台')]+[
                    {'name':'com.tencent.wework:id/o7a'},
                    {'name':'com.tencent.wework:id/o6j','text':title}]
                self.assertFalse(is_home(nodes))
                nodes.append({'name':'com.tencent.wework:id/db5'})
                self.assertTrue(is_home(nodes))
                self.assertFalse(is_home(nodes+[{'name':'com.tencent.wework:id/m0f'}]))
                self.assertFalse(is_home(nodes+[{'name':'com.tencent.wework:id/iu5'}]))

    def test_native_voice_is_typed_metadata_and_not_a_transcribed_text_message(self):
        messages=self.messages(self.fixture['voice'])
        self.assertEqual(messages,[{'direction':'inbound','type':'voice','content':'','duration_seconds':6,
                                   'transcript':'页面转写样例','media_status':'not_collected'}])

    def test_unknown_media_cannot_be_disguised_as_voice(self):
        tree=copy.deepcopy(self.fixture['voice']);row=tree['children'][-1]['children'][0]
        row['children']=[n for n in row['children']if not n['payload']['name'].endswith('/pri')]
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):self.messages(tree)

    def test_mini_program_is_display_metadata_without_a_fabricated_destination(self):
        messages=self.messages(self.fixture['mini_program'])
        self.assertEqual(messages,[{'direction':'outbound','type':'mini_program','content':'',
                                   'media_status':'not_collected','display_texts':['应用显示名称','卡片显示标题']}])
        with tempfile.TemporaryDirectory()as tmp:
            ledger=Ledger(str(Path(tmp)/'db'));ledger.register('200',['123'])
            self.assertEqual(ledger.accept('200','123',messages,at_start=True,dirty_version=0),1)
            event=json.loads(ledger.pending()[0]['payload'])
            self.assertEqual(event['msg_type'],'mini_program');self.assertEqual(event['display_texts'],messages[0]['display_texts'])
            self.assertNotIn('url',event);self.assertEqual(event['media_status'],'not_collected');ledger.db.close()

    def test_mini_program_without_its_label_is_not_guessed_from_generic_card_fields(self):
        tree=copy.deepcopy(self.fixture['mini_program']);row=tree['children'][-1]['children'][0]
        for node in row['children']:
            if node['payload']['name'].endswith('/iyf'):node['payload']['text']='其他卡片'
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):self.messages(tree)

    def test_bottom_clipped_card_waits_for_overlap_instead_of_guessing_its_type(self):
        messages,body=extract_messages(self.fixture['partial_mini_program'],'测试会话')
        self.assertEqual(messages,[]);self.assertTrue(body['_deferred_bottom_card'])
        tree=copy.deepcopy(self.fixture['partial_mini_program']);tree['children'][-1]['children'][0]['payload']['pos']=[.5,.5]
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):self.messages(tree)

    def test_203_mini_program_shell_waits_for_the_complete_bottom_row(self):
        tree = copy.deepcopy(self.fixture['partial_mini_program'])
        body = tree['children'][-1]
        bottom = body['payload']['pos'][1] + body['payload']['size'][1] / 2

        def node(name, y, text=''):
            return {'payload': {'name': 'com.tencent.wework:id/' + name, 'visible': True,
                                'pos': [.5, y], 'size': [.5, .04], 'text': text}}

        for header in ([], ['gbt','nw4']):
            row = node('cyi', bottom - .02)
            row['children'] = [node(name, bottom - .02) for name in ('ixq','j3n','ixa','iv1','j3b',*header)]
            row['children'][4]['payload']['pos'][0] = .9
            body['children'] = [row]
            messages, geometry = extract_messages(tree, '测试会话')
            self.assertEqual(messages, [])
            self.assertTrue(geometry['_deferred_bottom_card'])
            for part in [row, *row['children']]:
                part['payload']['pos'][1] = .5
            with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):
                self.messages(tree)

    def test_200_compact_card_requires_a_complete_view_before_reading(self):
        tree = copy.deepcopy(self.fixture['partial_mini_program'])
        body = tree['children'][-1]
        bottom = body['payload']['pos'][1] + body['payload']['size'][1] / 2

        def node(name, y, text=''):
            return {'payload': {'name': 'com.tencent.wework:id/' + name, 'visible': True,
                                'pos': [.5, y], 'size': [.5, .04], 'text': text}}

        row = node('cyi', bottom - .02)
        row['children'] = [node(name, bottom - .02) for name in ('ixq', 'j3n', 'ixa', 'j4b', 'j3b')]
        row['children'][-1]['payload']['pos'][0] = .9
        row['children'].append(node('j4a', bottom - .02, '测试卡片标题'))
        body['children'] = [row]
        messages, geometry = extract_messages(tree, '测试会话')
        self.assertEqual(messages, [])
        self.assertTrue(geometry['_deferred_bottom_card'])
        for part in [row, *row['children']]:
            part['payload']['pos'][1] = .5
        with self.assertRaisesRegex(ReceiveError, 'chat_message_type_unsupported'):
            self.messages(tree)
        row['children'].append(node('j4_', .5, '测试卡片摘要'))
        self.assertEqual(self.messages(tree)[0]['display_texts'], ['测试卡片标题', '测试卡片摘要'])

    def test_200_clipped_quote_waits_for_visible_reply_text(self):
        tree = copy.deepcopy(self.fixture['partial_mini_program'])
        body = tree['children'][-1]
        bottom = body['payload']['pos'][1] + body['payload']['size'][1] / 2

        def node(name):
            return {'payload': {'name': name, 'visible': True, 'pos': [.5, bottom - .02],
                                'size': [.5, .04], 'text': ''}}

        row = node('com.tencent.wework:id/cyi')
        parts = ('ixq', 'j3b', 'j3o', 'j77', 'ixb', 'ixa', 'ibi', 'itm', 'iuo', 'kzk', 'iul', 'kzl')
        row['children'] = [node('com.tencent.wework:id/' + name) for name in parts]
        row['children'][1]['payload']['pos'][0] = .1
        row['children'].append(node('android.widget.TextView'))
        body['children'] = [row]
        messages, geometry = extract_messages(tree, '测试会话')
        self.assertEqual(messages, [])
        self.assertTrue(geometry['_deferred_bottom_card'])

        for part in [row, *row['children']]:
            part['payload']['pos'][1] = .5
        with self.assertRaisesRegex(ReceiveError, 'chat_message_type_unsupported'):
            self.messages(tree)
        reply = node('com.tencent.wework:id/ith')
        reply['payload'].update(pos=[.4, .5], text='测试回复正文')
        row['children'].append(reply)
        self.assertEqual(self.messages(tree), [{'direction': 'inbound', 'type': 'text', 'content': '测试回复正文'}])

    def test_native_top_avatar_sliver_is_not_reported_as_unknown_media(self):
        tree = copy.deepcopy(self.fixture['partial_mini_program'])
        body = tree['children'][-1]
        top = body['payload']['pos'][1] - body['payload']['size'][1] / 2

        def node(name, center, height, children=()):
            return {
                'payload': {'name': 'com.tencent.wework:id/' + name, 'visible': True,
                            'pos': [.5, center], 'size': [1, height]},
                'children': list(children),
            }

        avatar = node('j3b', top + .0004, .0008)
        avatar['payload']['pos'][0] = .08
        body['children'] = [node('cyi', top + .006, .013, [node('ixq', top + .0004, .0008, [avatar])])]
        messages, geometry = extract_messages(tree, '测试会话')
        self.assertEqual(messages, [])
        self.assertTrue(geometry['_deferred_top_avatar'])
        avatar['payload']['size'][1] = .04
        with self.assertRaisesRegex(ReceiveError, 'chat_message_type_unsupported'):
            self.messages(tree)

    def test_203_top_transcript_summary_waits_for_its_title(self):
        tree = copy.deepcopy(self.fixture['partial_mini_program'])
        body = tree['children'][-1]
        top = body['payload']['pos'][1] - body['payload']['size'][1] / 2

        def node(name, y, height=.09, text=''):
            return {'payload': {'name': 'com.tencent.wework:id/' + name, 'visible': True,
                                'pos': [.5, y], 'size': [.5, height], 'text': text}}

        row = node('cyi',top+.045)
        row['children'] = [node(name,top+.045) for name in ('ixq','j3n','iup','izm','ixa','j4b')]
        row['children'] += [node('j4_',top+.045,text='测试摘要'),node('j3b',top+.002,.004)]
        row['children'][-1]['payload']['pos'][0] = .1
        body['children'] = [row]
        messages, geometry = extract_messages(tree,'测试会话')
        self.assertEqual(messages,[])
        self.assertTrue(geometry['_deferred_top_card'])
        for part in [row,*row['children']]:
            part['payload']['pos'][1] = .5
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):
            self.messages(tree)
        row['children'].append(node('j4a',.5,text='测试标题'))
        self.assertEqual(self.messages(tree)[0]['type'],'attachment')

    def test_oldest_boundary_cannot_drop_an_unread_top_row(self):
        phone = object.__new__(LocalPhone)
        for marker in ('_deferred_top_avatar','_deferred_top_card'):
            phone.history_body = {marker: True}
            with self.subTest(marker=marker), patch('bootstrap.history_slice', return_value={'complete': True}), self.assertRaisesRegex(
                ReceiveError, 'chat_clipped_message_unresolved',
            ):
                phone.read_history_slice('123')

    def test_latest_boundary_cannot_silently_drop_a_clipped_newest_card(self):
        p=object.__new__(LocalPhone);p.scroll=lambda *a,**kw:None;p.history_signature=lambda lead:'stable'
        def current(lead):
            messages,p.history_body=extract_messages(self.fixture['partial_mini_program'],'测试会话');return messages
        p.history_current=current
        with self.assertRaisesRegex(ReceiveError,'chat_clipped_message_unresolved'):p.history_latest('123')

    def test_voice_callback_replay_keeps_occurrences_and_missing_audio_visible(self):
        with tempfile.TemporaryDirectory()as tmp:
            ledger=Ledger(str(Path(tmp)/'db'));ledger.register('200',['123'],'13000000000')
            voice=self.messages(self.fixture['voice'])[0]
            messages=[{'direction':'inbound','type':'text','content':'A'},voice,voice,
                      {'direction':'inbound','type':'text','content':'B'}]
            self.assertEqual(ledger.accept('200','123',messages,at_start=True,dirty_version=0),4)
            ledger.db.close();ledger=Ledger(str(Path(tmp)/'db'))
            self.assertEqual(ledger.accept('200','123',messages,at_start=True,dirty_version=0),0)
            events=[json.loads(r['payload'])for r in ledger.pending()]
            self.assertEqual([m['msg_type']for m in events],['text','voice','voice','text'])
            self.assertTrue(all(m['content']==''and m['media_status']=='not_collected'for m in events[1:3]))
            self.assertEqual(len({m['event_id']for m in events}),4);ledger.db.close()

    def test_invalid_voice_cannot_advance_checkpoint(self):
        with tempfile.TemporaryDirectory()as tmp:
            ledger=Ledger(str(Path(tmp)/'db'));ledger.register('200',['123'])
            voice=self.messages(self.fixture['voice'])[0]
            for delta in ({'duration_seconds':True},{'duration_seconds':0},{'media_status':'complete'},{'content':'fake transcript'}):
                with self.assertRaisesRegex(ReceiveError,'chat_message_shape_invalid'):
                    ledger.accept('200','123',[{**voice,**delta}],at_start=True,dirty_version=0)
            self.assertFalse(ledger.state('200','123')['initialized']);ledger.db.close()

    def test_partial_long_text_directions_resolve_without_lowering_two_row_overlap(self):
        def m(s,d='inbound'):return {'direction':d,'type':'text','content':s}
        latest=[m('A',None),m('B'),m('C')]
        combined=merge_older([m('X',None),m('A','outbound'),m('B')],latest)
        self.assertEqual(combined,[m('X',None),m('A','outbound'),m('B'),m('C')])
        self.assertEqual(merge_older([m('X'),m('A','outbound')],combined),[m('X'),m('A','outbound'),m('B'),m('C')])
        with self.assertRaisesRegex(ReceiveError,'ambiguous'):merge_older([m('A',None)],[m('A')])
        with self.assertRaisesRegex(ReceiveError,'missing'):merge_older([m('A','outbound'),m('B')],[m('A','inbound'),m('B'),m('C',None)])

    def test_native_two_long_bubbles_preserve_unknown_sender_as_an_observation(self):
        messages=self.messages(self.fixture['two_long_texts'])
        self.assertEqual(messages,[{'direction':None,'type':'text','content':'long-text-1'},
                                   {'direction':'outbound','type':'text','content':'long-text-2'}])

    def test_pending_direction_can_never_enter_message_or_outbox_tables(self):
        with tempfile.TemporaryDirectory()as tmp:
            ledger=Ledger(str(Path(tmp)/'db'));ledger.register('200',['123'])
            with self.assertRaisesRegex(ReceiveError,'chat_message_shape_invalid'):
                ledger.accept('200','123',[{'direction':None,'type':'text','content':'A'}],at_start=True,dirty_version=0)
            self.assertEqual(ledger.summary()['messages'],0);self.assertEqual(ledger.summary()['pending'],0);ledger.db.close()


if __name__=='__main__':unittest.main()
