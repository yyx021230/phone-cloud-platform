import copy
import json
from fixture_support import native_fixture
import unittest
from unittest.mock import Mock,patch
from pathlib import Path

from phone import LocalPhone,extract_messages,rich_expansion_neighbors
from history_continuity import carry_rich_page, carry_forwarded_titles, merge_observed_older, same_rich_row,bridge_expanded_rich
from receiver import ReceiveError, merge_older, message_key,locate_checkpoint


class RichHistoryTests(unittest.TestCase):
    def setUp(self):
        self.frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-rich-group-203.json'))['frames']

    def page(self,index):
        return extract_messages(copy.deepcopy(self.frames[index]),'测试群聊',
                                activity='.msg.controller.MessageListActivity')

    def test_adjacent_real_viewports_keep_one_complete_rich_message(self):
        previous=None;merged=None
        first,_=self.page(0)
        self.assertEqual(len(first),1)
        self.assertEqual(len(first[0]['display_texts']),2)
        for i in range(len(self.frames)):
            page,body=self.page(i)
            carry_rich_page(page,body,previous)
            merged=page if merged is None else merge_observed_older(page,merged,body)
            previous=body
        self.assertEqual(len(merged),8)
        self.assertEqual(sum(message_key(m)==message_key(first[0])for m in merged),1)
        self.assertEqual(merged[-1],first[0])
        # The standalone policy remains strict; this evidence cannot be used
        # for an unrelated read, a repeated-only page or a second occurrence.
        with self.assertRaisesRegex(ReceiveError,'overlap_ambiguous'):
            merge_older(first,first)
        with self.assertRaisesRegex(ReceiveError,'overlap_ambiguous'):
            merge_observed_older(first,first,{})

    def test_fragment_without_an_observed_complete_predecessor_is_not_publishable(self):
        page,body=self.page(3)
        self.assertFalse(body['_rich_rows'][0]['complete'])
        carry_rich_page(page,body)
        self.assertTrue(body['_deferred_bottom_card'])
        self.assertEqual(len(page),1) # The preceding, independently complete card.

    def test_continuity_requires_bounded_older_motion_exact_fragments_and_long_row(self):
        _,a=self.page(0);_,b=self.page(1)
        old=a['_rich_rows'][0];new=b['_rich_rows'][0]
        self.assertTrue(same_rich_row(old,new,b))
        for mutation in ('backward','large_jump','different_text','short_row','different_side'):
            x,y=copy.deepcopy(old),copy.deepcopy(new)
            if mutation=='backward':y['box']['pos'][1]-=.4
            if mutation=='large_jump':y['box']['pos'][1]+=.4
            if mutation=='different_text':y['message']['display_texts'][0]='different'
            if mutation=='short_row':x['box']['size'][1]=.1
            if mutation=='different_side':y['message']['direction']='outbound'
            with self.subTest(mutation=mutation):self.assertFalse(same_rich_row(x,y,b))

    def test_ambiguous_matching_rows_do_not_supply_continuity(self):
        _,previous=self.page(0);page,body=self.page(1)
        previous['_rich_rows']*=2
        carry_rich_page(page,body,previous)
        self.assertFalse(body['_rich_rows'][0].get('continuous',False))

    def test_sender_and_wechat_card_are_not_added_to_the_long_message(self):
        first,_=self.page(0);card,_=self.page(13)
        self.assertEqual(first[0]['type'],'attachment')
        self.assertEqual(first[0]['attachment_kind'],'card')
        self.assertEqual(len(first[0]['display_texts']),2)
        self.assertEqual(card[0]['type'],'attachment')
        self.assertEqual(len(card[0]['display_texts']),2)
        self.assertNotEqual(first[0],card[0])

    def test_forward_heading_expansion_needs_matching_preview_and_measured_neighbor(self):
        frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-forward-heading-203.json'))
        a,first=extract_messages(frames[0],'测试群聊',activity='.msg.controller.MessageListActivity')
        b,second=extract_messages(frames[1],'测试群聊',activity='.msg.controller.MessageListActivity')
        with self.assertRaisesRegex(ReceiveError,'overlap_missing'):merge_older(b,a)
        first['_safe_older_fraction']=.14
        carry_forwarded_titles(a,first,None)
        for bad in ('no_neighbor','changed_body','large_motion'):
            newer,body=copy.deepcopy(b),copy.deepcopy(second)
            if bad=='no_neighbor':body['_history_rows']=body['_history_rows'][:1]+body['_history_rows'][-1:]
            if bad=='changed_body':newer[-1]['display_texts'][1]+=' altered'
            if bad=='large_motion':body['_history_rows'][-1]['motion_box']['pos'][1]+=.4
            carry_forwarded_titles(newer,body,first)
            with self.subTest(bad=bad),self.assertRaisesRegex(ReceiveError,'overlap_missing'):merge_older(newer,a)
        carry_forwarded_titles(b,second,first)
        merged=merge_older(b,a)
        self.assertEqual(len(merged),5)
        self.assertEqual(merged[-2],a[1])

    def test_wrapped_participant_title_uses_preview_and_neighbor_motion(self):
        frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-wrapped-forward-title-203.json'))
        def forward_page(tree):
            page,body=extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')
            indexes=[i for i,m in enumerate(page)if m['direction'] is not None]
            body['_rich_rows']=[]
            body['_history_rows']=[dict(row,index=indexes.index(row['index']))
                                   for row in body['_history_rows']if row['index']in indexes]
            return [page[i]for i in indexes],body
        a,old=forward_page(frames[0]);b,new=forward_page(frames[1])
        self.assertGreater(new['_history_rows'][0]['box']['size'][1],old['_history_rows'][0]['box']['size'][1])
        old['_narrow_older']=True;new['_narrow_older']=True
        carry_forwarded_titles(a,old,None)
        legacy_old,legacy_new=copy.deepcopy(old),copy.deepcopy(new)
        for body in (legacy_old,legacy_new):
            for row in body['_history_rows']:row.pop('motion_box')
        legacy_page=copy.deepcopy(b);carry_forwarded_titles(legacy_page,legacy_new,legacy_old)
        with self.assertRaisesRegex(ReceiveError,'overlap_missing'):merge_older(legacy_page,a)
        for bad in ('changed_preview','missing_neighbor','clipped_top'):
            page,body=copy.deepcopy(b),copy.deepcopy(new)
            if bad=='changed_preview':page[0]['display_texts'][1]+=' changed'
            if bad=='missing_neighbor':body['_history_rows']=body['_history_rows'][:1]
            if bad=='clipped_top':body['_history_rows'][0]['motion_box']['pos'][1]=0
            carry_forwarded_titles(page,body,old)
            with self.subTest(bad=bad),self.assertRaisesRegex(ReceiveError,'overlap_missing'):merge_older(page,a)
        carry_forwarded_titles(b,new,old)
        self.assertEqual(merge_older(b,a),a)
        third,body=forward_page(frames[2])
        self.assertEqual(len(third),1)
        self.assertEqual(len(body['_history_rows']),1)
        for bad in ('no_prior_proof','too_short_row','changed_preview'):
            prev,page,latest=copy.deepcopy(new),copy.deepcopy(third),copy.deepcopy(body)
            if bad=='no_prior_proof':prev['_history_rows'][0]['title_motion_verified']=False
            if bad=='too_short_row':prev['_history_rows'][0]['title_full_height']=.01
            if bad=='changed_preview':page[0]['display_texts'][1]+=' changed'
            carry_forwarded_titles(page,latest,prev)
            with self.subTest(bad=bad),self.assertRaises(ReceiveError):merge_observed_older(page,a,latest)
        carry_forwarded_titles(third,body,new)
        self.assertEqual(merge_observed_older(third,a,body),a)

    def test_collapsed_rich_bubble_is_expanded_once_after_identity_and_position_recheck(self):
        tree=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-rich-collapsed-203.json'))
        with self.assertRaisesRegex(ReceiveError,'rich_expansion_required'):
            extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')
        p=object.__new__(LocalPhone);p.tree=Mock(return_value=copy.deepcopy(tree))
        p.messages=Mock(side_effect=ReceiveError('chat_rich_expansion_required'))
        p.resumed_activity=Mock(return_value=('com.tencent.wework','.msg.controller.MessageListActivity'))
        p.monitor_context=Mock();p.guard=Mock();p.screen_size=Mock(return_value=(1080,2408));p.shell=Mock()
        with patch('phone.time.sleep'):p.expand_rich_message(tree,'测试群聊')
        self.assertEqual(p.shell.call_count,1)
        self.assertTrue(p.shell.call_args.args[0].startswith('input tap '))
        p.shell.reset_mock();p.messages.side_effect=ReceiveError('chat_identity_unconfirmed')
        with self.assertRaisesRegex(ReceiveError,'identity_unconfirmed'):p.expand_rich_message(tree,'other')
        p.shell.assert_not_called()
        p.messages.side_effect=ReceiveError('chat_rich_expansion_required')
        p.tree.return_value={'payload':{'visible':False},'children':[]}
        with self.assertRaisesRegex(ReceiveError,'expander_changed'):p.expand_rich_message(tree,'测试群聊')
        p.shell.assert_not_called()

    def inline_expansion(self):
        frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-inline-expansion-203.json'))['frames']
        previous=None;newest=None
        for tree in frames[:3]:
            page,body=extract_messages(copy.deepcopy(tree),'测试群聊',activity='.msg.controller.MessageListActivity')
            body['_narrow_older']=True
            carry_rich_page(page,body,previous);carry_forwarded_titles(page,body,previous)
            newest=page if newest is None else merge_observed_older(page,newest,body)
            previous=body
        p=object.__new__(LocalPhone);p._older_rich_body=previous
        p.tree=Mock(side_effect=copy.deepcopy(frames[3:]))
        p.resumed_activity=Mock(return_value=('com.tencent.wework','.msg.controller.MessageListActivity'))
        p.monitor_context=Mock();p.guard=Mock();p.screen_size=Mock(return_value=(1080,2376));p.shell=Mock()
        with patch('phone.time.sleep'):expanded=p.history_current('测试群聊')
        return frames,p,expanded,newest

    def test_inline_expansion_bridges_lost_neighbors_without_losing_or_repeating_occurrences(self):
        frames,p,expanded,newest=self.inline_expansion()
        self.assertEqual(p.shell.call_count,1)
        self.assertEqual(len(expanded),1);self.assertEqual(len(newest),2)
        self.assertIn('_expanded_neighbor_overlap',p.history_body)
        merged=merge_observed_older(expanded,newest,p.history_body)
        self.assertEqual(merged,expanded+newest)
        self.assertEqual(len({message_key(m)for m in merged}),3)
        # Identical boilerplate at another occurrence remains distinct.
        self.assertEqual(merge_observed_older(expanded,newest+expanded,p.history_body),expanded+newest+expanded)
        with self.assertRaises(ReceiveError):merge_observed_older(expanded,newest,{})
        # The same evidence cannot prepend a duplicate on replay.
        with self.assertRaises(ReceiveError):merge_observed_older(expanded,merged,p.history_body)

    def test_inline_expansion_requires_same_avatar_sender_full_prefix_and_real_neighbor_overlap(self):
        frames,p,expanded,newest=self.inline_expansion()
        pruned,evidence=rich_expansion_neighbors(frames[4])
        neighbors,neighbor_body=extract_messages(pruned,'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertEqual(len(neighbors),1)
        for bad in ('avatar','sender','prefix','incomplete','multiple_rows','no_neighbors','wrong_order'):
            page,body,proof=copy.deepcopy(expanded),copy.deepcopy(p.history_body),copy.deepcopy(evidence)
            body.pop('_expanded_neighbor_overlap')
            nearby=copy.deepcopy(neighbors)
            if bad=='avatar':proof['avatar']['pos'][1]+=.01
            if bad=='sender':proof['sender']=['other sender']
            if bad=='prefix':proof['prefix']+='changed'
            if bad=='incomplete':body['_rich_rows'][0]['complete']=False
            if bad=='multiple_rows':page*=2
            if bad=='no_neighbors':nearby=[]
            if bad=='wrong_order':body['_rich_rows'][0]['index']=1
            bridge_expanded_rich(page,body,nearby,neighbor_body,proof)
            with self.subTest(bad=bad):self.assertNotIn('_expanded_neighbor_overlap',body)
        wrong=copy.deepcopy(newest);wrong[0]['display_texts'][1]+=' different occurrence'
        with self.assertRaises(ReceiveError):merge_observed_older(expanded,wrong,p.history_body)

    def test_collapsed_observation_is_not_publishable_and_requires_visible_avatar(self):
        frames,p,expanded,newest=self.inline_expansion()
        self.assertIsNone(rich_expansion_neighbors(frames[2])) # avatar still offscreen
        with self.assertRaisesRegex(ReceiveError,'rich_expansion_required'):
            extract_messages(frames[4],'测试群聊',activity='.msg.controller.MessageListActivity')
        self.assertIsNone(rich_expansion_neighbors(frames[5])) # no controlled expand button

    def test_initial_and_resumed_history_use_only_current_physical_expansion_evidence(self):
        from bootstrap import history_segment
        for resume in (False,True):
            _,p,expanded,newest=self.inline_expansion()
            p.ensure_history_chat=Mock();p.history_should_yield=Mock(return_value=False)
            p.history_latest=Mock(return_value=newest);p.history_older=Mock(return_value=expanded)
            p.history_current=Mock(return_value=expanded)
            p.history_signature=Mock(side_effect=['expanded']if resume else['before','expanded'])
            draft={'messages':newest,'edge':newest,'pages':1,'revision':0}if resume else None
            state=history_segment(p,'测试群聊',draft,page_budget=0 if resume else 1)
            with self.subTest(resume=resume):
                self.assertEqual(state['messages'],expanded+newest)
                self.assertNotIn('_expanded_neighbor_overlap',state)
                self.assertNotIn('complete',state)

    def test_expanded_top_edge_rich_is_retained_until_an_avatar_resolves_direction(self):
        frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-edge-rich-203.json'))['frames']
        previous=None;merged=None
        for index,tree in enumerate(frames):
            page,body=extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')
            body['_narrow_older']=True
            carry_rich_page(page,body,previous);carry_forwarded_titles(page,body,previous)
            merged=page if merged is None else merge_observed_older(page,merged,body)
            previous=body
            if index==len(frames)-2:
                self.assertIsNone(merged[0]['direction'])
        self.assertEqual(len(page),1);self.assertEqual(len(merged),3)
        self.assertEqual(merged[0]['direction'],'inbound')
        self.assertEqual(len(merged[0]['display_texts']),2)
        self.assertTrue(body['_rich_rows'][0]['continuous'])
        self.assertIsNotNone(body['_rich_rows'][0]['avatar'])

    def test_pending_rich_motion_rejects_changed_body_duplicates_and_unbounded_movement(self):
        frames=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-edge-rich-203.json'))['frames']
        _,old=extract_messages(frames[-2],'测试群聊',activity='.msg.controller.MessageListActivity')
        page,new=extract_messages(frames[-1],'测试群聊',activity='.msg.controller.MessageListActivity')
        old['_narrow_older']=True
        self.assertTrue(same_rich_row(old['_rich_rows'][0],new['_rich_rows'][0],new,old))
        for bad in ('changed_body','large_motion','backwards','duplicate_previous','duplicate_current'):
            a,b,p=copy.deepcopy(old),copy.deepcopy(new),copy.deepcopy(page)
            if bad=='changed_body':b['_rich_rows'][0]['message']['display_texts'][0]+=' changed'
            if bad=='large_motion':b['_rich_rows'][0]['box']['pos'][1]+=.4
            if bad=='backwards':b['_rich_rows'][0]['box']['pos'][1]-=.2
            if bad=='duplicate_previous':a['_rich_rows']*=2
            if bad=='duplicate_current':b['_rich_rows']*=2
            carry_rich_page(p,b,a)
            with self.subTest(bad=bad):self.assertFalse(any(r.get('continuous')for r in b['_rich_rows']))

    def test_unresolved_rich_never_creates_a_message_event_and_unknown_shape_is_rejected(self):
        from receiver import Ledger
        from tempfile import TemporaryDirectory
        tree=json.loads(native_fixture(Path(__file__).parent/'fixtures/history-edge-rich-203.json'))['frames'][-2]
        page,_=extract_messages(tree,'测试群聊',activity='.msg.controller.MessageListActivity')
        with TemporaryDirectory()as temporary:
            ledger=Ledger(Path(temporary)/'chat.sqlite')
            try:
                with self.assertRaisesRegex(ReceiveError,'message_shape_invalid'):
                    ledger.accept('203','test',page,at_start=True,dirty_version=0)
                self.assertEqual(ledger.summary()['messages'],0)
                self.assertEqual(ledger.summary()['pending'],0)
            finally:ledger.db.close()
        altered=copy.deepcopy(tree);stack=[altered]
        while stack:
            node=stack.pop()
            if node.get('payload',{}).get('name')=='com.tencent.wework:id/j62':
                for name in ('j77','kj3'):
                    payload=dict(node['children'][0]['payload'],name='com.tencent.wework:id/'+name)
                    node['children'][0]['children'].append({'payload':payload,'children':[]})
                break
            stack.extend(node.get('children',[]))
        with self.assertRaisesRegex(ReceiveError,'rich_shape_unconfirmed'):
            extract_messages(altered,'测试群聊',activity='.msg.controller.MessageListActivity')

    def test_saved_eight_row_checkpoint_accepts_only_one_participant_heading_variant(self):
        def text(value):return {'type':'text','direction':'inbound','content':value}
        card={'type':'attachment','attachment_kind':'card','direction':'inbound','content':'',
              'display_texts':['Tester和测试对象的聊天记录','Tester: 测试一\nTester: 测试二']}
        old=[text('anchor-'+str(i))for i in range(6)]+[text('repeat'),card,text('repeat')]
        current=[*old[:-2],dict(card,display_texts=['测试对象的聊天记录',card['display_texts'][1]]),old[-1],text('new')]
        self.assertEqual(locate_checkpoint(old,current),9)
        for bad in ('body','participant','second_change','repeated_window','short_window'):
            changed=copy.deepcopy(current)
            if bad=='body':changed[7]['display_texts'][1]+=' changed'
            if bad=='participant':changed[7]['display_texts'][0]='Other和测试对象的聊天记录'
            if bad=='second_change':changed[4]['content']='changed'
            if bad=='repeated_window':changed=current[:-1]*2
            if bad=='short_window':changed=current[3:]
            with self.subTest(bad=bad),self.assertRaises(ReceiveError):locate_checkpoint(old,changed)

    def test_slower_new_build_has_one_bounded_backlog_allowance_only_on_204(self):
        records=[{'type':'text','direction':'inbound','content':s}for s in ('A','B')]
        for number,build,budget in [('203','84802',120),('204','84802',120),('204','86360',180)]:
            p=object.__new__(LocalPhone);p.phone=number;p.deadline=120;p.guard=Mock()
            p.receive_target={'conversation_kind':'non_customer'};p.wecom_build=Mock(return_value=build)
            p.open_chat=Mock();p.go_home=Mock();p.history_latest=Mock(return_value=records)
            for _ in range(2):self.assertEqual(p.read_chat('key',records),(records,False))
            self.assertEqual(p.deadline,budget)
        p._slow_history_budget=False;p.guard.side_effect=ReceiveError('chat_device_lease_expired')
        with self.assertRaisesRegex(ReceiveError,'lease_expired'):p.read_chat('key',records)
        self.assertEqual(p.deadline,180)




if __name__=='__main__':unittest.main()
