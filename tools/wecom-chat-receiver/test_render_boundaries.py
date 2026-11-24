import copy
import json
from fixture_support import native_fixture
import unittest
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch

from phone import LocalPhone,PACKAGE,extract_messages,flatten,native_xml_tree
from receiver import ReceiveError


class QuoteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.windows=json.loads(native_fixture(Path(__file__).parent/'fixtures/quote-boundaries-20261118.json'))

    def parsed(self,window):
        tree=native_xml_tree(window['xml'],window['screen'],build=window['build'])
        return tree,extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')

    def test_actual_quote_body_is_one_message_and_clipped_quote_never_becomes_duplicate_text(self):
        for build in ('84802','86360'):
            full=next(w for w in self.windows if w['build']==build and w['label'].endswith('-full'))
            clipped=next(w for w in self.windows if w['build']==build and w['label'].endswith('-clipped'))
            _,(messages,_)=self.parsed(full);_,(partial,body)=self.parsed(clipped)
            with self.subTest(build=build):
                self.assertEqual(len(messages),4)
                self.assertTrue(all(m['type']=='text'for m in messages))
                self.assertEqual(len(messages[-1]['content']),65)
                self.assertEqual(sum(m.get('content')==messages[-1]['content']for m in messages),1)
                self.assertTrue(body['_deferred_bottom_card'])
                self.assertFalse(any(m.get('content')==messages[-1]['content']for m in partial))

    def test_latest_boundary_cannot_succeed_with_only_the_quote_header_visible(self):
        _,(messages,body)=self.parsed(self.windows[1])
        p=object.__new__(LocalPhone);p.history_current=Mock(return_value=messages)
        p.history_signature=Mock(return_value='same clipped viewport');p.history_body=body;p.scroll=Mock()
        with self.assertRaisesRegex(ReceiveError,'clipped_message_unresolved'):p.history_latest('test')

    def test_a_few_pixels_of_empty_bubble_are_deferred_only_at_the_bottom(self):
        tree,(messages,body)=self.parsed(self.windows[-1])
        self.assertTrue(body['_deferred_bottom_card']);self.assertEqual(len(messages),4)
        for change in ('middle','too_large'):
            altered=copy.deepcopy(tree)
            for p in flatten(altered):
                if p.get('name')==PACKAGE+':id/itm':
                    if change=='middle':p['pos'][1]-=.2
                    else:p['size'][1]=.03
            with self.subTest(change=change),self.assertRaises(ReceiveError):
                extract_messages(altered,'测试群聊',activity='.msg.controller.MessageListActivity')

    def test_unknown_or_middle_only_quote_shape_is_not_silently_skipped(self):
        for change in ('middle','unknown_child'):
            tree,_=self.parsed(self.windows[1]);tree=copy.deepcopy(tree);stack=[tree]
            while stack:
                node=stack.pop()
                if node.get('payload',{}).get('name')==PACKAGE+':id/j62':
                    row=node['children'][-1]
                    if change=='middle':
                        for p in flatten(row):
                            if p.get('name')==PACKAGE+':id/iuo':p['pos'][1]-=.2
                    else:row['children'].append({'payload':dict(row['payload'],name=PACKAGE+':id/new_unknown'),'children':[]})
                    break
                stack.extend(node.get('children',[]))
            with self.subTest(change=change),self.assertRaises(ReceiveError):
                extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')

    def test_opening_a_chat_checks_identity_without_treating_old_partial_rows_as_final_data(self):
        tree,_=self.parsed(self.windows[0]);p=object.__new__(LocalPhone)
        p.deadline=100;p.tree=Mock(return_value=tree)
        p.resumed_activity=Mock(return_value=(PACKAGE,'.msg.controller.MessageListActivity'))
        with patch('phone.time.monotonic',return_value=0),patch('phone.extract_messages',wraps=extract_messages)as extract:
            result=p.wait_for_chat('测试群聊')
        self.assertEqual(result[0],[])
        self.assertTrue(all(c.kwargs.get('navigation_only')for c in extract.call_args_list))

    def test_latest_navigation_can_leave_an_unparsed_old_view_but_never_accepts_it(self):
        tree,(messages,body)=self.parsed(self.windows[0]);p=object.__new__(LocalPhone)
        p.history_current=Mock(side_effect=[ReceiveError('chat_rich_shape_unconfirmed'),messages,messages])
        p.history_signature=Mock(return_value='complete newest boundary');p.history_body=body
        p.tree=Mock(return_value=tree);p.scroll=Mock()
        p.resumed_activity=Mock(return_value=(PACKAGE,'.msg.controller.MessageListActivity'))
        self.assertEqual(p.history_latest('测试群聊'),messages)
        self.assertEqual(p.scroll.call_count,2)
        p.history_current=Mock(side_effect=ReceiveError('chat_message_type_unsupported'));p.scroll.reset_mock()
        with self.assertRaisesRegex(ReceiveError,'chat_message_type_unsupported'):p.history_latest('测试群聊')
        self.assertEqual(p.scroll.call_count,1)
        p.tree=Mock(return_value={'payload':{},'children':[]});p.scroll.reset_mock()
        with self.assertRaisesRegex(ReceiveError,'identity_unconfirmed'):p.history_latest('wrong title')
        p.scroll.assert_not_called()
        hidden=copy.deepcopy(tree)
        for node in flatten(hidden):
            if node.get('name')==PACKAGE+':id/j62':node['visible']=False
        p.tree=Mock(return_value=hidden)
        with self.assertRaisesRegex(ReceiveError,'body_unconfirmed'):p.history_latest('测试群聊')
        p.scroll.assert_not_called()

    def test_real_rich_top_suffix_is_deferred_but_never_a_complete_oldest_boundary(self):
        window=json.loads(native_fixture(Path(__file__).parent/'fixtures/rich-top-suffix-204.json'))
        tree,(messages,body)=self.parsed(window)
        self.assertTrue(body['_deferred_top_rich'])
        self.assertEqual(len(messages),3)
        self.assertTrue(all(m['attachment_kind']=='card'for m in messages))
        p=object.__new__(LocalPhone);p.open_chat=Mock();p.history_latest=Mock(return_value=messages)
        p.history_older=Mock(return_value=messages);p.history_signature=Mock(return_value='same clipped old edge')
        p.history_body=body;p.go_home=Mock()
        with self.assertRaisesRegex(ReceiveError,'clipped_message_unresolved'):p.read_chat('测试群聊',[])
        p.go_home.assert_not_called() # no false successful result
        altered=copy.deepcopy(tree)
        for node in flatten(altered):
            if node.get('name')==PACKAGE+':id/j3i':node['pos'][1]+=.2
        with self.assertRaises(ReceiveError):
            extract_messages(altered,'测试群聊',activity='.msg.controller.MessageListActivity')


if __name__=='__main__':unittest.main()
