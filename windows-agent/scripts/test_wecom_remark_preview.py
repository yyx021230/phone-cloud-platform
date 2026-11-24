"""Offline remark safety/state tests. No device or network imports."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch
import wecom_invite_preview as w
import wecom_remark_preview as r
from test_wecom_invite_preview import HOME, PHONE, OTHER, PATH, PROFILE, PREVIEW, Poco, frame, text


def remark(name='', description='添加更多备注信息'):
    return frame('设置备注和描述','备注名','企业','电话','描述','保存',
                 w.Node('android.widget.TextView', name=r.BACK_ID, position=(.05,.065)),
                 w.Node('android.widget.EditText', name=r.NAME_ID, text=name),
                 w.Node('android.widget.EditText', name='com.tencent.wework:id/d_f', text='添加企业名称'),
                 w.Node('android.widget.EditText', name='android.widget.EditText', text=PHONE),
                 w.Node('android.widget.EditText', name='android.widget.EditText', text='添加电话号码'),
                 w.Node('android.widget.EditText', name=r.DESCRIPTION_ID, text=description))


OBSERVED_200_REMARK_BACK = w.Node('android.widget.TextView', name=w.PACKAGE + ':id/o6e',
                                  position=(.061, .070), size=(.122, .060))


def observed_200_remark_page(page):
    names = {r.NAME_ID: w.PACKAGE + ':id/d6g', r.DESCRIPTION_ID: w.PACKAGE + ':id/d51',
             w.PACKAGE + ':id/d_f': w.PACKAGE + ':id/dfc'}
    return replace(page, nodes=tuple(OBSERVED_200_REMARK_BACK if node.name == r.BACK_ID
                   else replace(node, name=names[node.name]) if node.name in names else node
                   for node in page.nodes))


def scenario(name='', description='添加更多备注信息', requested_name=r.DEFAULT_REMARK, requested_description=r.DEFAULT_DESCRIPTION):
    pages = PATH[:6] + [remark(name, description)]
    actions = ['open_menu','open_add','open_search','enter_phone','search','open_remark']
    final_name = requested_name if name in r.EMPTY_VALUES[r.NAME_ID] else name
    final_desc = requested_description if description in r.EMPTY_VALUES[r.DESCRIPTION_ID] else description
    if name in r.EMPTY_VALUES[r.NAME_ID]:
        pages.append(remark(final_name, description));actions.append('fill_remark')
    if description in r.EMPTY_VALUES[r.DESCRIPTION_ID]:
        pages.append(remark(final_name, final_desc));actions.append('fill_description')
    if (final_name,final_desc) != (name,description):
        pages += [PROFILE, remark(final_name,final_desc)]
        actions += ['save_remark','open_remark']
    pages += [PROFILE,PREVIEW];actions += ['close_remark','open_preview']
    return pages,actions


class Driver:
    def __init__(self, name='', description='添加更多备注信息', requested_name=r.DEFAULT_REMARK, requested_description=r.DEFAULT_DESCRIPTION):
        self.pages,self.expected_actions = scenario(name,description,requested_name,requested_description)
        self.index=0;self.calls=[]
    def snapshot(self):return self.pages[self.index]
    def apply(self, action, expected, phone, check_budget, context=None):
        check_budget()
        if expected != self.snapshot():raise w.StopPreview('page_changed_before_action')
        if action in r.REMARK_ACTIONS:r.resolve_remark(action,expected,phone,context)
        else:w.resolve_action(action,expected,phone)
        if self.expected_actions[self.index] != action:raise AssertionError('unexpected mutation')
        self.calls.append(action);self.index+=1


def run(driver,**kwargs):
    return r.run_customer_preview(driver,{'phoneNumber':PHONE},sleep=lambda _:None,**kwargs)


class RemarkFlowTests(unittest.TestCase):
    def test_observed_200_back_exits_verified_remark_once(self):
        device = Driver()
        device.pages = [observed_200_remark_page(page) for page in device.pages]
        result = run(device, require_remark_phone=True)
        self.assertTrue(result['readyToSend'])
        self.assertTrue(result['remarkPhoneSet'])
        self.assertEqual(result['remarkSaveStatus'], 'confirmed')
        self.assertEqual(device.calls, device.expected_actions)

    def test_observed_200_back_requires_exact_layout_role_and_uniqueness(self):
        page = observed_200_remark_page(remark())
        back = OBSERVED_200_REMARK_BACK
        for index, nodes in enumerate((
                replace(remark(), nodes=tuple(back if n.name == r.BACK_ID else n
                                             for n in remark().nodes)).nodes,
                tuple(replace(n, position=(.9, .070)) if n == back else n for n in page.nodes),
                tuple(replace(n, desc='保存') if n == back else n for n in page.nodes),
                tuple(replace(n, enabled=False) if n == back else n for n in page.nodes),
                page.nodes + (replace(back, position=(.068, .070)),),
                page.nodes + (replace(back, name=w.PACKAGE + ':id/o6d'),))):
            candidate = replace(page, nodes=nodes)
            with self.subTest(index=index):
                with self.assertRaises(w.StopPreview):
                    r.resolve_remark('close_remark', candidate, PHONE,
                                     r.RemarkContext(r.values(candidate)))

    def test_v2156a_layout_matches_phone_and_closes_using_observed_button(self):
        mapping = {r.NAME_ID: w.PACKAGE + ':id/d6g', r.DESCRIPTION_ID: w.PACKAGE + ':id/d51',
                   r.BACK_ID: w.PACKAGE + ':id/o6d', w.PACKAGE + ':id/d_f': w.PACKAGE + ':id/dfc'}
        device = Driver('已有备注')
        device.pages = [replace(page, nodes=tuple(replace(node, name=mapping.get(node.name, node.name))
                        for node in page.nodes)) for page in device.pages]
        out = run(device, require_remark_phone=True)
        self.assertTrue(out['readyToSend'])
        self.assertTrue(out['remarkPhoneSet'])
        self.assertEqual(device.calls, device.expected_actions)
        self.assertEqual(device.calls.count('save_remark'), 1)
        page = device.pages[6]
        self.assertFalse(r.remark_phone_matches(page, OTHER))
        mixed = replace(page, nodes=tuple(replace(node, name=r.DESCRIPTION_ID)
                        if node.name == mapping[r.DESCRIPTION_ID] else node for node in page.nodes))
        self.assertFalse(r.remark_phone_matches(mixed, PHONE))
        scrolled = replace(page, nodes=tuple(node for node in page.nodes if node.text != '备注名'))
        self.assertTrue(r.remark_phone_matches(scrolled, PHONE))
        self.assertFalse(r.remark_phone_matches(scrolled, OTHER))
        unproven = replace(scrolled, nodes=tuple(replace(node, name='foreign_company')
                           if node.name == r.V2156A_COMPANY_ID else node for node in scrolled.nodes))
        self.assertFalse(r.remark_phone_matches(unproven, PHONE))

    def test_remarks_interrupted_by_real_home_do_not_replay(self):
        class RemarkInterrupted(Driver):
            def snapshot(self):
                return HOME if self.index == 6 else super().snapshot()

            def home_activity_proof(self, screen):
                return 'verified_home_window' if screen is HOME else None

        device = RemarkInterrupted()
        result = run(device, require_remark_phone=True)
        self.assertEqual(result['code'], 'wecom_remark_interrupted_by_home')
        self.assertEqual(device.calls, device.expected_actions[:6])
        self.assertFalse(result['remarkPhoneSet'])

    def test_observed_5013_add_remark_hint_is_filled_and_persisted(self):
        d=Driver();mapping={r.NAME_ID:'com.tencent.wework:id/d67',r.DESCRIPTION_ID:'com.tencent.wework:id/d4r',r.BACK_ID:'com.tencent.wework:id/o62'}
        d.pages=[replace(page,nodes=tuple(replace(n,name=mapping.get(n.name,n.name),
            text='添加备注'if n.name==r.NAME_ID and n.text==''else n.text)for n in page.nodes))for page in d.pages]
        out=run(d);self.assertTrue(out['readyToSend']);self.assertEqual(out['remarkSaveStatus'],'confirmed')
        self.assertEqual(d.calls.count('fill_remark'),1);self.assertEqual(d.calls.count('save_remark'),1)
        self.assertNotIn('添加备注',r.EMPTY_VALUES[r.NAME_ID])
    def test_matching_remark_page_must_finish_animation_before_it_can_be_used(self):
        page=remark();moving=replace(page,nodes=page.nodes+(w.Node('android.view.View',position=(1.3,.7)),))
        frames=iter([moving,page,page]);checks=[]
        class Reader:
            def snapshot(self):return next(frames)
        wrapper=r._RemarkingDriver(Reader(),lambda _:None,(r.DEFAULT_REMARK,r.DEFAULT_DESCRIPTION))
        self.assertEqual(wrapper.read_until(r.remark_page,lambda:checks.append(True)),page)
        self.assertEqual(len(checks),6)

    def test_custom_text_is_saved_once_and_persisted_without_leaking_into_result(self):
        name,desc='客户甲😀','渠道A\n联调备注'
        d=Driver(requested_name=name,requested_description=desc)
        out=r.run_customer_preview(d,{'phoneNumber':PHONE,'remarkName':name,'description':desc},sleep=lambda _:None)
        self.assertTrue(out['readyToSend']);self.assertEqual(out['remarkSaveStatus'],'confirmed')
        self.assertEqual(d.calls.count('save_remark'),1);self.assertFalse(out['invitationSent'])
        self.assertNotIn(name,json.dumps(out,ensure_ascii=False));self.assertNotIn(desc,json.dumps(out,ensure_ascii=False))

    def test_custom_request_preserves_nonempty_fields_and_unknown_save_is_not_replayed(self):
        request={'phoneNumber':PHONE,'remarkName':'新备注','description':'新描述'}
        d=Driver('已有备注','已有描述')
        out=r.run_customer_preview(d,request,sleep=lambda _:None)
        self.assertTrue(out['readyToSend']);self.assertEqual(out['remarkSaveStatus'],'not_needed')
        self.assertNotIn('fill_remark',d.calls);self.assertNotIn('fill_description',d.calls)
        d=Driver(requested_name='新备注',requested_description='新描述');original=d.apply
        def unknown(action,*args,**kwargs):
            if action=='save_remark':d.calls.append(action);raise RuntimeError('private 新备注')
            return original(action,*args,**kwargs)
        d.apply=unknown;out=r.run_customer_preview(d,request,sleep=lambda _:None)
        self.assertEqual(out['remarkSaveStatus'],'unknown');self.assertEqual(d.calls.count('save_remark'),1)
        self.assertNotIn('open_preview',d.calls);self.assertNotIn('新备注',json.dumps(out,ensure_ascii=False))

    def test_remark_validation_and_normalization_precede_all_page_reads(self):
        self.assertEqual(r.validate_remark_input({'remarkName':' \ufeff ','description':'\n '}),(r.DEFAULT_REMARK,r.DEFAULT_DESCRIPTION))
        self.assertEqual(r.validate_remark_input({'remarkName':' 客户甲😀 ','description':'渠道A\r\n联调'}),('客户甲😀','渠道A\n联调'))
        self.assertEqual(len(r.validate_remark_input({'remarkName':'😀'*20})[0]),20)
        class NoRead:
            def snapshot(self):raise AssertionError('must not read phone')
        for field,values in [('remarkName',[None,3,{},'字'*21,'甲\n乙','甲\x00乙','\ud800']),('description',[None,{},'字'*121,'甲\x01乙','\ud800'])]:
            for value in values:
                with self.subTest(field=field,value_type=type(value).__name__):
                    with self.assertRaises(w.StopPreview):r.run_customer_preview(NoRead(),dict({'phoneNumber':PHONE},**{field:value}))

    def test_saved_description_profile_still_verifies_full_phone(self):
        saved = frame('个人信息','电话',PHONE,'设置标签','添加为联系人',
                      text('描述',name='com.tencent.wework:id/csu'))
        self.assertTrue(w.profile_matches(saved,PHONE))
        self.assertFalse(w.profile_matches(saved,OTHER))
        self.assertEqual(r.resolve_remark('open_remark',saved,PHONE).name,'com.tencent.wework:id/csu')
        unknown = replace(saved,nodes=tuple(replace(n,name='unknown') if n.text=='描述' else n for n in saved.nodes))
        self.assertFalse(w.profile_matches(unknown,PHONE))
        d=Driver();d.pages[9]=saved;d.pages[11]=saved
        self.assertTrue(run(d)['readyToSend'])

    def test_defaults_saved_reopened_verified_then_stop_before_send(self):
        d=Driver();out=run(d)
        self.assertTrue(out['readyToSend']);self.assertTrue(out['remarkSaved'])
        self.assertEqual(out['remarkSaveStatus'],'confirmed')
        self.assertEqual(d.calls,d.expected_actions)
        self.assertEqual(d.calls.count('save_remark'),1)
        self.assertEqual(d.calls.count('open_remark'),2)
        self.assertFalse(out['invitationSent']);self.assertEqual(d.snapshot(),PREVIEW)
        self.assertNotIn(PHONE,json.dumps(out));self.assertNotIn(r.DEFAULT_DESCRIPTION,json.dumps(out))

    def test_existing_values_preserved_and_no_redundant_save(self):
        for name,desc in [('已有备注','已有描述'),('已有备注','添加更多备注信息'),('', '已有描述')]:
            d=Driver(name,desc);out=run(d)
            self.assertTrue(out['readyToSend']);self.assertEqual(d.calls,d.expected_actions)
            self.assertEqual(out['remarkSaveStatus'],'not_needed' if name and desc=='已有描述' else 'confirmed')
            self.assertEqual('fill_remark' in d.calls,not name)
            self.assertEqual('fill_description' in d.calls,desc=='添加更多备注信息')

    def test_phone_company_and_all_other_editors_must_survive_readback(self):
        for key in ('android.widget.EditText','com.tencent.wework:id/d_f'):
            d=Driver();page=d.pages[7]
            d.pages[7]=replace(page,nodes=tuple(replace(n,text=OTHER) if n.name==key else n for n in page.nodes))
            out=run(d);self.assertEqual(out['code'],'remark_readback_mismatch')
            self.assertNotIn('save_remark',d.calls);self.assertFalse(out['readyToSend'])

    def test_bad_readback_no_second_write_or_save(self):
        d=Driver();page=d.pages[7]
        d.pages[7]=replace(page,nodes=tuple(replace(n,text='wrong') if n.name==r.NAME_ID else n for n in page.nodes))
        self.assertEqual(run(d)['code'],'remark_readback_mismatch')
        self.assertEqual(d.calls.count('fill_remark'),1);self.assertNotIn('save_remark',d.calls)

    def test_uncertain_save_is_never_replayed_or_claimed_saved(self):
        d=Driver();original=d.apply
        def fail(action,*args,**kwargs):
            if action=='save_remark':
                d.calls.append(action);raise RuntimeError('private '+PHONE)
            return original(action,*args,**kwargs)
        d.apply=fail;out=run(d)
        self.assertEqual(out['code'],'executor_error_no_replay');self.assertFalse(out['remarkSaved'])
        self.assertEqual(out['remarkSaveStatus'],'unknown');self.assertEqual(d.calls.count('save_remark'),1)
        self.assertNotIn('open_preview',d.calls);self.assertNotIn(PHONE,json.dumps(out))

    def test_slow_save_spinner_is_waited_then_persistence_verified_once(self):
        busy=frame(text('请稍候…',name='com.tencent.wework:id/krm'))
        class SlowSave(Driver):
            remaining=40
            def snapshot(self):
                if self.calls and self.calls[-1]=='save_remark' and self.remaining:
                    self.remaining-=1
                    return busy
                return super().snapshot()
        d=SlowSave();out=run(d)
        self.assertTrue(out['readyToSend'])
        self.assertEqual(out['remarkSaveStatus'],'confirmed')
        self.assertEqual(d.calls.count('save_remark'),1)

    def test_permanent_save_spinner_keeps_deadline_and_unknown_outcome(self):
        busy=frame(text('请稍候…',name='com.tencent.wework:id/krm'))
        class PendingSave(Driver):
            def snapshot(self):
                if self.calls and self.calls[-1]=='save_remark':return busy
                return super().snapshot()
        now=[0]
        def sleep(seconds):now[0]+=seconds
        d=PendingSave()
        out=r.run_customer_preview(d,{'phoneNumber':PHONE},timeout=4,
                                  clock=lambda:now[0],sleep=sleep)
        self.assertEqual(out['code'],'timeout')
        self.assertEqual(out['remarkSaveStatus'],'unknown')
        self.assertEqual(d.calls.count('save_remark'),1)
        self.assertNotIn('open_preview',d.calls)

    def test_persistence_not_proven_by_successful_navigation(self):
        d=Driver();d.pages[10]=remark()
        out=run(d);self.assertEqual(out['code'],'remark_persistence_unconfirmed')
        self.assertEqual(out['remarkSaveStatus'],'unknown');self.assertFalse(out['remarkSaved'])
        self.assertNotIn('open_preview',d.calls)

    def test_wrong_target_after_save_stops_before_reopening(self):
        d=Driver();d.pages[9]=frame('个人信息','设置备注和描述',OTHER,'添加为联系人')
        self.assertEqual(run(d)['code'],'profile_phone_mismatch')
        self.assertEqual(d.calls.count('open_remark'),1);self.assertNotIn('open_preview',d.calls)

    def test_unsupported_duplicate_editor_bounded_without_write(self):
        d=Driver();page=d.pages[6]
        d.pages[6]=replace(page,nodes=page.nodes+(w.Node('android.widget.EditText',name=r.NAME_ID),))
        out=run(d);self.assertEqual(out['code'],'remark_observation_budget_exhausted')
        self.assertNotIn('fill_remark',d.calls);self.assertNotIn('save_remark',d.calls)

    def test_cancellation_after_first_write_prevents_save(self):
        d=Driver();out=run(d,cancelled=lambda:'fill_remark' in d.calls)
        self.assertEqual(out['code'],'cancelled');self.assertNotIn('save_remark',d.calls)
        self.assertFalse(out['readyToSend'])

    def test_old_preview_cannot_be_reused_to_edit_someone_else(self):
        d=Driver();d.pages=[PREVIEW]
        self.assertEqual(run(d)['code'],'preview_target_unverified');self.assertFalse(d.calls)


class RemarkAdapterTests(unittest.TestCase):
    def test_saved_remarks_resume_after_presend_page_changes_without_replaying(self):
        from test_wecom_script_acceptance import ScriptHarness

        for affected in ({'close_remark'}, {'open_preview'}, {'close_remark', 'open_preview'}):
            with self.subTest(affected=sorted(affected)):
                h = ScriptHarness()
                freeze = h.poco.freeze
                transitions = set()
                def changed_frame():
                    if (h.commits == 1 and h.index < len(h.actions)
                            and h.pending == h.actions[h.index] and h.pending in affected):
                        transitions.add(h.pending)
                        page = h.poco.screen
                        return Poco(replace(page, nodes=page.nodes + (text('模拟的页面边缘变化', position=(.92, .03)),)))
                    return freeze()

                h.poco.freeze = changed_frame
                with patch.object(r.time, 'sleep'):
                    result = h.run(require_remark_phone=True)
                self.assertTrue(result['readyToSend'], result)
                self.assertIs(result['remarkPhoneSet'], True)
                self.assertEqual(result['remarkSaveStatus'], 'confirmed')
                self.assertEqual(transitions, affected)
                self.assertEqual(h.commits, 1)
                self.assertEqual([item['action'] for item in h.mutations], h.actions)

    def test_post_save_navigation_rejects_changed_phone_ambiguous_or_covered_control(self):
        saved = remark(r.DEFAULT_REMARK, r.DEFAULT_DESCRIPTION)
        back = next(n for n in saved.nodes if n.name == r.BACK_ID)
        contact = w.resolve_action('open_preview', PROFILE, PHONE)
        for action, before, after in [
            ('close_remark', saved, replace(saved, nodes=saved.nodes + (text('遮挡', position=back.position),))),
            ('close_remark', saved, remark('changed', r.DEFAULT_DESCRIPTION)),
            ('open_preview', PROFILE, replace(PROFILE, nodes=PROFILE.nodes + (text(OTHER, position=(.92,.03)),))),
            ('open_preview', PROFILE, replace(PROFILE, nodes=PROFILE.nodes + (replace(contact, name='duplicate'),))),
            ('open_preview', PROFILE, PREVIEW)
        ]:
            with self.subTest(action=action, nodes=len(after.nodes)):
                p = Poco(before)
                d = r.PocoRemarkDriver(p, lambda: w.PACKAGE, lambda: True)
                expected = d.snapshot()
                p.screen = after
                context = r.RemarkContext(r.values(expected)) if action == 'close_remark' else None
                with patch.object(r.time, 'sleep'), self.assertRaises(w.StopPreview):
                    d.apply(action, expected, PHONE, context=context)
                self.assertEqual(p.effects, [])

    def test_same_verified_202_form_can_settle_after_a_non_overlapping_page_change(self):
        names = {r.NAME_ID: w.PACKAGE + ':id/d67', r.DESCRIPTION_ID: w.PACKAGE + ':id/d4r',
                 r.BACK_ID: w.PACKAGE + ':id/o62', w.PACKAGE + ':id/d_f': w.PACKAGE + ':id/df3'}
        original = remark()
        screen = replace(original, nodes=tuple(replace(n, name=names.get(n.name, n.name))
                                               for n in original.nodes))
        p = Poco(screen)
        d = r.PocoRemarkDriver(p, lambda: w.PACKAGE, lambda: True)
        expected = d.snapshot()
        p.screen = replace(screen, nodes=screen.nodes + (text('synthetic transition', position=(.91, .025)),))
        context = r.RemarkContext(r.values(expected), value=r.DEFAULT_REMARK)
        with patch.object(r.time, 'sleep'):
            d.apply('fill_remark', expected, PHONE, context=context)
        self.assertEqual(p.effects, [('input', r.DEFAULT_REMARK)])

    def test_reobserving_remark_never_accepts_new_field_values_or_an_obscured_control(self):
        saved = remark(r.DEFAULT_REMARK, r.DEFAULT_DESCRIPTION)
        for live in (remark('different text', r.DEFAULT_DESCRIPTION),
                     replace(saved, nodes=saved.nodes + (text('synthetic overlay', position=(.5, .5)),)),
                     replace(saved, nodes=tuple(replace(n, text=OTHER) if n.text == PHONE else n
                                                for n in saved.nodes))):
            with self.subTest(number_of_nodes=len(live.nodes)):
                p = Poco(saved)
                d = r.PocoRemarkDriver(p, lambda: w.PACKAGE, lambda: True)
                expected = d.snapshot()
                p.screen = live
                with patch.object(r.time, 'sleep'), self.assertRaises(w.StopPreview):
                    d.apply('save_remark', expected, PHONE, context=r.RemarkContext(r.values(expected)))
                self.assertEqual(p.effects, [])

    def test_actual_adapter_full_flow_with_synthetic_poco(self):
        for name,desc in [(r.DEFAULT_REMARK,r.DEFAULT_DESCRIPTION),('客户甲😀','渠道A\n联调备注')]:
            pages,actions=scenario(requested_name=name,requested_description=desc)
            class Advancing(Poco):
                def __call__(self,**selector):
                    items=super().__call__(**selector)
                    for item in items:
                        click,set_text=item.click,item.set_text
                        def do_click(original=click):
                            original();self.screen=pages[len(self.effects)]
                        def do_set(value,original=set_text):
                            original(value);self.screen=pages[len(self.effects)]
                        item.click,item.set_text=do_click,do_set
                    return items
            p=Advancing(pages[0]);d=r.PocoRemarkDriver(p,lambda:w.PACKAGE,lambda:True)
            out=r.run_customer_preview(d,{"phoneNumber":PHONE,"remarkName":name,"description":desc},sleep=lambda _:None);self.assertTrue(out['readyToSend']);self.assertTrue(out['remarkSaved'])
            self.assertEqual(len(p.effects),len(actions));self.assertFalse(any(v==w.SEND for _,v in p.effects))

    def test_live_lease_lost_page_changed_and_budget_expired_prevent_save(self):
        screen=remark(r.DEFAULT_REMARK,r.DEFAULT_DESCRIPTION)
        for mode in ('lease','page','budget'):
            p=Poco(screen);d=r.PocoRemarkDriver(p,lambda:w.PACKAGE,lambda:True)
            expected=d.snapshot();budget=lambda:None
            if mode=='lease':d.lease_valid=lambda:False
            if mode=='page':p.screen=PREVIEW
            if mode=='budget':
                def budget():raise w.StopPreview('timeout')
            with self.assertRaises(w.StopPreview):d.apply('save_remark',expected,PHONE,budget,context=r.RemarkContext(r.values(screen)))
            self.assertFalse(p.effects)

    def test_never_overwrite_nonempty_or_use_unknown_actions_or_send(self):
        screen=remark('已有备注','已有描述');context=r.RemarkContext(r.values(screen),r.DEFAULT_REMARK)
        for action in ('fill_remark','fill_description','send','发消息','tap'):
            with self.assertRaises(w.StopPreview):r.resolve_remark(action,screen,PHONE,context)
        for action in r.REMARK_ACTIONS:
            with self.assertRaises(w.StopPreview):r.resolve_remark(action,PREVIEW,PHONE,context)


if __name__=='__main__':unittest.main()

class CpsRemarkPhoneTests(unittest.TestCase):
    def test_independent_phone_editor_is_confirmed_and_name_is_not_phone_proof(self):
        d=Driver();out=r.run_customer_preview(d,{'phoneNumber':PHONE},sleep=lambda _:None,require_remark_phone=True)
        self.assertTrue(out['remarkPhoneSet']);self.assertTrue(out['readyToSend']);self.assertFalse(out['invitationSent'])
        self.assertNotIn(PHONE,json.dumps(out))
        page=remark(name=PHONE)
        page=replace(page,nodes=tuple(replace(n,text='添加电话号码')if n.name=='android.widget.EditText'else n for n in page.nodes))
        self.assertFalse(r.remark_phone_matches(page,PHONE))

    def test_missing_duplicate_or_changed_phone_stops_before_saving_or_sending(self):
        for replacement in ('添加电话号码',OTHER):
            d=Driver();page=d.pages[6];d.pages[6]=replace(page,nodes=tuple(replace(n,text=replacement)if n.name=='android.widget.EditText'and n.text==PHONE else n for n in page.nodes))
            out=r.run_customer_preview(d,{'phoneNumber':PHONE},sleep=lambda _:None,require_remark_phone=True)
            self.assertEqual(out['code'],'remark_phone_not_verified');self.assertFalse(out['remarkPhoneSet']);self.assertNotIn('save_remark',d.calls);self.assertNotIn('open_preview',d.calls)
        page=remark();page=replace(page,nodes=tuple(replace(n,text=PHONE)if n.name=='android.widget.EditText'else n for n in page.nodes))
        self.assertFalse(r.remark_phone_matches(page,PHONE))
