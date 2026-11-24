import json
import unittest
from pathlib import Path
from phone import native_xml_tree,flatten,is_home,recent_inventory,visible_badged_rows,named_search_result,extract_messages,native_badge_list
from resource_profile import verified_build,resource_id,badge_dump
from receiver import ReceiveError
from fixture_support import native_fixture


class ResourceProfileTests(unittest.TestCase):
    @property
    def raw(self):
        return json.loads(native_fixture(Path(__file__).parent/'fixtures/resource-profile-86360.json'))

    def tree(self,name):return native_xml_tree(self.raw[name],(1080,2408),build='86360')

    def test_build_not_display_version_selects_profile_and_unknown_is_rejected(self):
        self.assertEqual(verified_build(' versionCode=86360 minSdk=24\n versionName=5.0.13'),'86360')
        for raw in (' versionName=5.0.13',' versionCode=90000',' versionCode=84802\n versionCode=86360'):
            with self.assertRaisesRegex(ReceiveError,'build_unsupported'):verified_build(raw)

    def test_colliding_unknown_ids_do_not_become_old_controls(self):
        self.assertEqual(resource_id('com.tencent.wework:id/db5','86360'),
                         'com.tencent.wework:unmapped-86360/db5')
        self.assertEqual(resource_id('com.tencent.wework:id/iu5','86360'),
                         'com.tencent.wework:unmapped-86360/iu5')
        self.assertEqual(resource_id('com.tencent.wework:id/iue','86360'),'com.tencent.wework:id/iu5')

    def test_real_new_list_and_badges_are_recognized_and_search_is_not_home(self):
        tree=self.tree('list')
        self.assertTrue(is_home(flatten(tree)))
        self.assertGreater(len(visible_badged_rows(tree)),0)
        self.assertFalse(is_home(flatten(self.tree('search'))))
        field=[n for n in flatten(self.tree('search'))if n['name']=='com.tencent.wework:id/m0f']
        self.assertEqual(len(field),1)
        self.assertEqual(field[0]['type'],'android.widget.SearchView')

    def test_actual_search_result_and_group_editor_are_unambiguous(self):
        result=named_search_result(self.tree('results'),'测试群聊','non_customer')
        self.assertEqual(result['name'],'com.tencent.wework:id/mid1Txt')
        messages,_=extract_messages(self.tree('chat'),'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertEqual(len(messages),1)
        self.assertEqual(len(messages[0]['display_texts']),2)
        visual,_=extract_messages(self.tree('visual_clipped'),'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertEqual(visual[0]['attachment_kind'],'visual')
        messages,_=extract_messages(self.tree('wechat_card'),'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertEqual(messages[0]['type'],'attachment')
        self.assertEqual(messages[0]['attachment_kind'],'card')
        self.assertEqual(len(messages[0]['display_texts']),2)

    def test_lightweight_badge_hint_normalizes_only_verified_ids(self):
        raw=('  ACTIVITY com.tencent.wework/.launch.WwMainActivity token\nView Hierarchy:\n'
             '  androidx.recyclerview.widget.RecyclerView{abc V.E. x app:id/dbe}\n'
             '    android.widget.RelativeLayout{abd V.E. x}\n'
             '      android.widget.TextView{abe V.E. x app:id/ibs}\n'
             '      android.widget.TextView{abf V.E. x app:id/lbh}\n')
        self.assertEqual(len(native_badge_list(badge_dump(raw,'86360'))),1)
        self.assertIsNone(native_badge_list(raw))

    def test_86656_home_and_badges_only_select_verified_wechat_rows(self):
        def node(rid, text='', bounds='[0,0][1080,2400]', kind='TextView', children=''):
            return (f'<node package="com.tencent.wework" resource-id="com.tencent.wework:id/{rid}" '
                    f'class="android.widget.{kind}" text="{text}" bounds="{bounds}" enabled="true">'
                    f'{children}</node>')
        customer = node('row', kind='RelativeLayout', children=(
            node('ibt', '测试客户', '[200,350][500,405]') + node('pzq', '@微信')
            + node('lbi', '2', '[150,320][210,365]')))
        non_customer = node('row', kind='RelativeLayout', children=(
            node('ibt', '测试应用', '[200,550][500,605]') + node('lbi', '3', '[150,520][210,565]')))
        raw = ('<hierarchy rotation="0">' + node('o6w', '消息') + node('o7n')
               + node('ibt', '通讯录') + node('ibt', '工作台')
               + node('dbe', bounds='[0,240][1080,2099]', kind='RecyclerView', children=customer+non_customer)
               .replace('android.widget.RecyclerView','androidx.recyclerview.widget.RecyclerView')
               + node('lbi','99') + '</hierarchy>')
        tree = native_xml_tree(raw, (1080,2400), build='86656')
        self.assertTrue(is_home(flatten(tree)))
        self.assertEqual([item['kind'] for item in recent_inventory(tree)[0]], ['wechat', 'non_customer'])
        self.assertEqual(set(visible_badged_rows(tree)), {'测试客户', '测试应用'})
        self.assertEqual(set(visible_badged_rows(tree, wechat_only=True)), {'测试客户'})
        self.assertEqual(resource_id('com.tencent.wework:id/lb8','86656'),
                         'com.tencent.wework:unmapped-86656/lb8')

    def test_86656_does_not_bootstrap_non_customer_history_or_report_it_as_unmapped(self):
        import tempfile

        from bootstrap import BootstrapLedger, INVENTORY_SCOPE

        with tempfile.TemporaryDirectory() as folder:
            ledger = BootstrapLedger(Path(folder) / 'receive.sqlite')
            try:
                ledger.register('210', [], None)
                ledger.enable_bootstrap('210')
                ledger.save_inventory('210', {
                    'scope': INVENTORY_SCOPE, 'phase': 'complete',
                    'items': [{'name': '测试企微群', 'kind': 'non_customer'}],
                }, capture_baseline=True, wechat_only=True)
                self.assertEqual(ledger.recent_conversations('210'), [])
                self.assertEqual(ledger.unmapped('210'), [])
                [status] = ledger.bootstrap_summary()
                self.assertEqual(status['status'], 'ready')
                self.assertEqual(status['ignoredNonCustomer'], 1)
            finally:
                ledger.db.close()

    def test_86656_refuses_sending_modes_for_the_test_devices(self):
        from run import Pilot

        config = {'phones': {'212': []}, 'developmentDeviceAllowlist': ['212'],
                  'workbenchReplyEnabled': True}
        with self.assertRaisesRegex(ValueError, 'chat_86656_receive_only'):
            Pilot(config)

    def test_known_wechat_card_at_new_viewport_bottom_is_deferred_not_invented(self):
        tree=self.tree('wechat_clipped')
        messages,body=extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertTrue(body['_deferred_bottom_card'])
        self.assertGreaterEqual(len(messages),2)
        stack=[tree]
        while stack:
            node=stack.pop()
            if node.get('payload',{}).get('name')=='com.tencent.wework:id/j62':
                # The same unknown card shell in the middle cannot be skipped.
                row=node['children'][-1]
                row['payload']['pos'][1]=.5
                break
            stack.extend(node.get('children',[]))
        with self.assertRaisesRegex(ReceiveError,'message_type_unsupported'):
            extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')


if __name__=='__main__':unittest.main()
