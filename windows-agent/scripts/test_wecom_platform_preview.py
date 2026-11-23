import copy
from types import SimpleNamespace
import io
import os
import subprocess
import sys
from pathlib import Path
import json
import unittest
from unittest.mock import patch
import wecom_platform_preview as host
from wecom_cleanup import ABSENT, MAIN, TEST, pid_command
from wecom_cleanup_contract import CausalLeaseBudget
from wecom_physical_verify import VerifyStop

def checked_pid_shell(fn):
    checked_commands = {pid_command(package): f'pidof {package}' for package in (MAIN, TEST)}
    def invoke(cmd, keep=False):
        original = checked_commands.get(cmd, cmd)
        value = fn(original, keep=True) if keep else fn(original)
        return ABSENT if cmd in checked_commands and not value else value
    return invoke

class HostGuardTests(unittest.TestCase):
    def setUp(self):
        # Exercise the third single-slot profile without publishing its live binding.
        fixture = patch.dict(host.DEVICES, {'201': dict(host.DEVICES['202'], serial='fixture-single-201')})
        fixture.start()
        self.addCleanup(fixture.stop)

    def config(self, number="25"):
        row=host.DEVICES[number]
        return dict(taskId="fixture-task",deviceId="adb:"+row["serial"],serial=row["serial"],deviceNumber=number,
                    androidUser=row["androidUser"],phoneNumber="13800138000",previewOnly=True,
                    agentId="fixture-agent",serverBaseUrl="http://127.0.0.1:8787",agentToken="fixture-only-token")

    def test_send_verifier_records_latest_page_without_waking_or_replaying_input(self):
        before = host.w.Screen(host.w.PACKAGE, ())
        after = host.w.Screen(host.w.PACKAGE, (host.w.Node(
            'android.widget.TextView', '查找失败', 'android:id/message'),))
        with patch.object(host.w.PocoPreviewDriver, 'snapshot', side_effect=[before, after]) as read:
            driver = host.PreviewRemarkEntryDriver(None, None, None,
                wake_if_needed=lambda: self.fail('the send verifier must be read-only'))
            driver.last_observed_page = before
            self.assertEqual(host.invitation._post_send_snapshot(driver), before)
            self.assertEqual(host.invitation._post_send_snapshot(driver), after)
            self.assertEqual(driver.last_observed_page, after)
            self.assertEqual(read.call_count, 2)

    def test_exact_legacy_and_three_registered_single_account_devices_and_users(self):
        self.assertEqual(set(host.DEVICES),{'23','25','43','59','93','145','155','157','200','201','202'})
        for number in host.DEVICES:self.assertEqual(host.validate_config(self.config(number))["androidUser"],999 if number=="155" else 0)
        for number in ('200','201','202'):
            self.assertEqual(host.DEVICES[number]['appSlots'],{'main':0})
            self.assertEqual(host.DEVICES[number]['elementInput'],'adb_v1')
            self.assertEqual(host.DEVICES[number]['rpcSession'],'loopback_v1')
            with self.assertRaises(host.SafeStop):host.validate_config(dict(self.config(number),appSlot='clone',androidUser=999))
        for number in ('23','25','43','59','93','145','155','157'):
            self.assertNotIn('elementInput',host.DEVICES[number])
            self.assertNotIn('rpcSession',host.DEVICES[number])

    def test_actual_agent_causal_envelope_passes_configuration_after_private_bootstrap(self):
        value=dict(self.config('59'),appSlot='main',mode='preview',remarkName='联调客户',description='仅预览')
        binding=dict(version=1,obligationId='fixture-duty',originalTaskId=value['taskId'],executionId='fixture-execution',
                     deviceId=value['deviceId'],serial=value['serial'],agentId=value['agentId'],appSlot='main',androidUser=0,nonce='fixture-nonce')
        value.update(physicalCleanup=binding,causalLease=dict(protocol='wecom-causal-v1',epoch='fixture-epoch',leaseId='fixture-lease',purpose='business'))
        with patch.object(host,'physical_bootstrap_hosts',[object()]),patch.object(host,'physical_bootstrap_runtime',object()),patch.object(host,'physical_bootstrap_causal',dict(bindingNonce='fixture-nonce')):
            parsed=host.validate_config(json.loads(json.dumps(value)))
            self.assertEqual(parsed['causalLease'],value['causalLease'])
            for change in [dict(causalLease={}),dict(causalLease=dict(value['causalLease'],purpose='verification')),dict(extra='not-allowed')]:
                with self.subTest(change=change),self.assertRaises(host.SafeStop):host.validate_config(dict(value,**change))
        with self.assertRaisesRegex(host.SafeStop,'wecom_cleanup_bootstrap_missing'):host.validate_config(value)

    def test_runtime_main_requires_exact_causal_binding_and_cannot_use_clone(self):
        value = dict(self.config('59'), deviceNumber='203', serial='runtime-fixture', deviceId='adb:runtime-fixture',
                     appSlot='main', androidUser=0, runtimeMain=True)
        with self.assertRaisesRegex(host.SafeStop, 'invalid_wecom_runtime_binding'):
            host.validate_config(value)
        value['physicalCleanup'] = dict(version=1, obligationId='fixture-duty', originalTaskId=value['taskId'],
            executionId='fixture-execution', deviceId=value['deviceId'], serial=value['serial'], agentId=value['agentId'],
            appSlot='main', androidUser=0, nonce='fixture-nonce')
        value['causalLease'] = dict(protocol='wecom-causal-v1', epoch='fixture', leaseId='fixture', purpose='business')
        with patch.object(host, 'physical_bootstrap_hosts', [object()]), patch.object(host, 'physical_bootstrap_runtime', object()), \
                patch.object(host, 'physical_bootstrap_causal', {'bindingNonce':'fixture-nonce'}):
            self.assertEqual(host.validate_config(value)['deviceNumber'], '203')
            self.assertEqual(host.device_profile(value)['elementInput'], 'adb_v1')
            for invalid in (dict(value, appSlot='clone', androidUser=999),
                            dict(value, serial='another', deviceId='adb:another'),
                            dict(value, causalLease={})):
                with self.subTest(invalid=invalid), self.assertRaises((host.SafeStop, VerifyStop)):
                    host.validate_config(invalid)

    def test_orphan_causal_ticket_without_physical_binding_cannot_bypass_bootstrap(self):
        with self.assertRaisesRegex(host.SafeStop,'wecom_cleanup_binding_mismatch'):
            host.validate_config(dict(self.config(),causalLease=dict(protocol='wecom-causal-v1',epoch='e',leaseId='l',purpose='business')))

    def test_invalid_binding_or_send_flag_stops_before_network(self):
        changes=[dict(deviceNumber="67"),dict(serial="OTHER"),dict(deviceId="adb:OTHER"),dict(androidUser=999),dict(previewOnly=False),dict(send=True),dict(elementInput='adb_v1'),dict(rpcSession='loopback_v1'),dict(agentId="a/other"),dict(serverBaseUrl="http://user:pass@example.invalid")]
        for change in changes:
            with self.subTest(change=change),patch.object(host,"adb_identity",side_effect=AssertionError("no network")):
                with self.assertRaises((host.SafeStop,host.w.StopPreview)):host.run_host(dict(self.config(),**change))

    def test_explicit_main_and_clone_are_separate_bound_users(self):
        for slot,user in [('main',0),('clone',999)]:
            value=dict(self.config('155'),appSlot=slot,androidUser=user)
            self.assertEqual(host.validate_config(value)['androidUser'],user)

    def test_slot_and_user_mismatch_never_contacts_phone(self):
        for change in [dict(appSlot='main',androidUser=999),dict(appSlot='clone',androidUser=0),dict(appSlot='auto'),dict(appSlot=None),dict(appSlot={})]:
            with self.subTest(change=change),patch.object(host,'adb_identity',side_effect=AssertionError('no network')):
                with self.assertRaises(host.SafeStop):host.run_host(dict(self.config('155'),**change))
        with self.assertRaises(host.SafeStop):host.validate_config(dict(self.config('25'),appSlot='clone',androidUser=999))

    def test_lost_lease_stops_before_any_phone_command(self):
        with patch.object(host,"adb_identity",return_value=1),patch.object(host,"lease_valid",return_value=False),patch.object(host,"shell",side_effect=AssertionError("no shell")):
            with self.assertRaisesRegex(host.SafeStop,"device_lease_lost"):host.run_host(self.config())

    def test_remark_fingerprint_matches_node_and_changed_content_loses_lease(self):
        import datetime,contextlib
        value=host.validate_config(dict(self.config(),appSlot='main',remarkName='客户甲😀',description='渠道A\n联调'))
        expected='0fc7b2b51892ebd2cda9b3f1005a80d148dbf6f143881982c803a845a12c670f'
        self.assertEqual(host.remark_fingerprint(value),expected)
        proof=dict(valid=True,taskId=value['taskId'],deviceId=value['deviceId'],serial=value['serial'],deviceNumber='25',androidUser=0,appSlot='main',remarkFingerprint=expected,expiresAt=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=60)).isoformat())
        ticket=dict(protocol='wecom-causal-v1',epoch='fixture-epoch',leaseId='fixture-lease',purpose='business')
        proof.update(causalLease=ticket,remainingMs=60000)
        response=SimpleNamespace(read=lambda size:json.dumps(proof).encode())
        opener=SimpleNamespace(open=lambda *a,**kw:contextlib.nullcontext(response))
        with patch.object(host,'causal_business_budget',CausalLeaseBudget(ticket)),patch.object(host,'external_authority',None),patch.object(host,'config',value,create=True),patch.object(host,'SERIAL',value['serial'],create=True),patch.object(host,'selected_user',0,create=True),patch.object(host,'budget'),patch.object(host.urllib.request,'build_opener',return_value=opener):
            self.assertTrue(host.lease_valid());proof['remarkFingerprint']='0'*64;self.assertFalse(host.lease_valid())

    def test_instrumentation_failure_cleans_own_process_created_before_health_check(self):
        calls=[]; counts={"pid":0}; clock=[0]
        def now(): clock[0]+=.5;return clock[0]
        stat="123 (poco service) "+" ".join(["S"]+["0"]*18+["789"])
        def shell(cmd,keep=False):
            calls.append(cmd)
            if cmd.startswith("pm "):return "package:fixture"
            if cmd == "pidof com.netease.open.pocoservice":
                counts["pid"]+=1;return "" if counts["pid"]<=2 else "123\n123"
            if cmd.startswith("cat /proc/"):return stat
            if keep:return SimpleNamespace(close=lambda:calls.append("instrument_closed"))
            return ""
        sock=SimpleNamespace(close=lambda:None)
        def capture(driver):
            calls.append("capture_failure")
            self.assertIsNone(driver)
            return {"state": "unavailable", "reason": "page_not_observed"}, None
        with patch.object(host,"adb_identity",return_value=1),patch.object(host,"lease_valid",return_value=True),patch.object(host,"shell",side_effect=checked_pid_shell(shell)),patch.object(host,"host",return_value="12345"),patch.object(host,"health",return_value=False),patch.object(host,"connection",return_value=sock),patch.object(host,"command"),patch.object(host.time,"monotonic",side_effect=now),patch.object(host.time,"sleep"),patch.object(host,"capture_leased_failure",side_effect=capture):
            with self.assertRaisesRegex(host.SafeStop,"poco_not_ready"):host.run_host(self.config(), capture_failures=True)
        self.assertIn("am force-stop com.netease.open.pocoservice",calls)
        self.assertLess(calls.index("capture_failure"), calls.index("am force-stop com.netease.open.pocoservice"))
        self.assertIn("instrument_closed",calls)
        self.assertNotIn("input keyevent 224",calls)

    def test_distinct_poco_processes_after_launch_never_get_claimed_or_stopped(self):
        calls = []
        def shell(command):
            calls.append(command)
            if command.startswith('pm '):
                return 'package:fixture'
            if command == 'pidof ' + MAIN and any('TestActivity' in call for call in calls):
                return '32417\n8350'
            return ''

        def adb_host(command):
            return {'10080': '30000', '10081': '30001'}.get(command.rsplit(':', 1)[-1], '')

        with patch.object(host, 'adb_identity', return_value=1), patch.object(host, 'lease_valid', return_value=True), \
                patch.object(host, 'shell', side_effect=checked_pid_shell(shell)), patch.object(host, 'host', side_effect=adb_host), \
                patch.object(host, 'prepare_screen_before_poco', return_value=True):
            with self.assertRaisesRegex(host.SafeStop, 'poco_owner_unconfirmed'):
                host.run_host(self.config('202'))
        self.assertFalse(any('am instrument' in command or command == 'am force-stop ' + MAIN for command in calls))

    def test_instrumentation_replacement_is_cleaned_when_health_never_becomes_ready(self):
        calls=[]; count=[0]; clock=[0]
        def now():clock[0]+=.5;return clock[0]
        def shell(cmd,keep=False):
            calls.append(cmd)
            if cmd.startswith("pm "):return "package:fixture"
            if cmd == "pidof com.netease.open.pocoservice":
                count[0]+=1;return "" if count[0]==1 else "123" if count[0]==2 else "456"
            if cmd.startswith("cat /proc/"):
                return "123 (poco) "+" ".join(["S"]+["0"]*18+["789" if "123" in cmd else "700"])
            if keep:return SimpleNamespace(close=lambda:None)
            return ""
        with patch.object(host,"adb_identity",return_value=1),patch.object(host,"lease_valid",return_value=True),patch.object(host,"shell",side_effect=checked_pid_shell(shell)),patch.object(host,"host",return_value="12345"),patch.object(host,"health",return_value=False),patch.object(host,"connection",return_value=SimpleNamespace(close=lambda:None)),patch.object(host,"command"),patch.object(host.time,"monotonic",side_effect=now),patch.object(host.time,"sleep"):
            with self.assertRaisesRegex(host.SafeStop,"poco_not_ready"):host.run_host(self.config())
        self.assertIn("am force-stop com.netease.open.pocoservice",calls)
        self.assertNotIn("input keyevent 224",calls)

    def test_every_main_and_clone_restarts_only_bound_slot_once_before_poco(self):
        for number,user in [('25',0),('155',999),('23',0),('155',0),('200',0),('201',0),('202',0)]:
            calls=[];count=[0];clock=[0]
            def now():clock[0]+=.5;return clock[0]
            def shell(cmd,keep=False):
                calls.append(cmd)
                if cmd.startswith('pm '):return 'package:fixture'
                if cmd == 'pidof com.netease.open.pocoservice':
                    count[0]+=1;return '' if count[0]==1 else '123'
                if cmd.startswith('cat /proc/'):
                    return '123 (poco) '+' '.join(['S']+['0']*18+['789'])
                if keep:return SimpleNamespace(close=lambda:None)
                return ''
            with patch.object(host,'adb_identity',return_value=1),patch.object(host,'lease_valid',return_value=True),patch.object(host,'shell',side_effect=checked_pid_shell(shell)),patch.object(host,'host',return_value='12345'),patch.object(host,'health',return_value=False),patch.object(host,'connection',return_value=SimpleNamespace(close=lambda:None)),patch.object(host,'command'),patch.object(host.time,'monotonic',side_effect=now),patch.object(host.time,'sleep'):
                value=self.config(number)
                if (number,user)==('155',0):value.update(appSlot='main',androidUser=0)
                with self.assertRaisesRegex(host.SafeStop,'poco_not_ready'):host.run_host(value)
            restarts=[cmd for cmd in calls if cmd.startswith('am force-stop --user ') and cmd.endswith(' com.tencent.wework')]
            self.assertFalse(any('pm clear' in cmd for cmd in calls))
            restart='am force-stop --user %d com.tencent.wework'%user
            self.assertEqual(restarts,[restart])
            self.assertLess(calls.index(restart),calls.index('am start -n com.netease.open.pocoservice/.TestActivity'))

    def test_restart_rejection_or_unknown_delivery_never_replays_or_starts_reader(self):
        for mode in('denied','timeout'):
            calls=[]
            def shell(cmd,keep=False):
                calls.append(cmd)
                if cmd.startswith('pm '):return 'package:fixture'
                if cmd.startswith('am force-stop --user '):
                    if mode=='timeout':raise TimeoutError('unknown stop delivery')
                    return 'Permission Denial'
                return ''
            with patch.object(host,'adb_identity',return_value=1),patch.object(host,'lease_valid',return_value=True),patch.object(host,'shell',side_effect=checked_pid_shell(shell)):
                expected=TimeoutError if mode=='timeout'else host.SafeStop
                with self.assertRaises(expected):host.run_host(self.config('23'))
            self.assertEqual(calls.count('am force-stop --user 0 com.tencent.wework'),1)
            self.assertFalse(any(cmd.startswith('am start ')or'pm clear'in cmd for cmd in calls))

    def test_warm_task_restarts_wecom_without_launching_another_poco_worker(self):
        calls = []
        value = dict(self.config('202'), reusePoco=True, requireRemarkPhone=True,
                     physicalCleanup={'binding': 'fixture'}, causalLease=dict(protocol='wecom-causal-v1',
                         epoch='fixture-epoch', leaseId='fixture-lease', purpose='business'))
        reader = dict(pid='123', start='789', ports=[30000, 30001])
        cached = SimpleNamespace(read=lambda: reader, reuse=lambda r: r == reader,
                                 owned=lambda r: r == reader, save=lambda *_, **__: None, discard=lambda: None)

        def shell(command):
            calls.append(command)
            if command.startswith('pm '):
                return 'package:fixture'
            if command == 'pidof com.netease.open.pocoservice':
                return '123'
            return ''

        with patch.object(host, 'validate_config', return_value=value), patch.object(host, 'adb_identity', return_value=1), \
                patch.object(host, 'lease_valid', return_value=True), patch.object(host, 'reusable_poco', return_value=cached), \
                patch.object(host, 'shell', side_effect=checked_pid_shell(shell)), patch.object(host, 'health', return_value=True), \
                patch.object(host, 'prepare_screen_before_poco', return_value=True), patch.object(host, 'cleanup_reader', return_value=True), \
                patch.object(host, 'host', side_effect=AssertionError('already has both forwards')):
            with self.assertRaisesRegex(host.SafeStop, 'wecom_activity_unconfirmed'):
                host.run_host(value)
        self.assertEqual(calls.count('am force-stop --user 0 com.tencent.wework'), 1)
        self.assertFalse(any('TestActivity' in command or 'am instrument' in command for command in calls))

    def test_cold_reusable_reader_keeps_the_waiting_android_instrumentation(self):
        for nohup in (True, False):
            with self.subTest(nohup=nohup):
                calls = []
                value = dict(self.config('202'), reusePoco=True, requireRemarkPhone=True,
                             physicalCleanup={'binding': 'fixture'}, causalLease=dict(protocol='wecom-causal-v1',
                                 epoch='fixture-epoch', leaseId='fixture-lease', purpose='business'))
                cache = SimpleNamespace(read=lambda: None, save=lambda *_, **__: None, discard=lambda: None)

                def shell(command, keep=False):
                    calls.append((command, keep))
                    if command.startswith('pm '): return 'package:fixture'
                    if command == 'command -v nohup': return '/system/bin/nohup\n' if nohup else ''
                    if command.startswith('nohup '): return '__WECOM_POCO_BACKGROUND_V1__\n'
                    if command == 'pidof com.netease.open.pocoservice' and any('TestActivity' in cmd for cmd, _ in calls):
                        return '123'
                    if command == 'cat /proc/123/stat': return '123 (poco) ' + ' '.join(['S'] + ['0'] * 18 + ['789'])
                    if keep: return SimpleNamespace(close=lambda: None)
                    return ''

                with patch.object(host, 'validate_config', return_value=value), patch.object(host, 'adb_identity', return_value=1), \
                        patch.object(host, 'lease_valid', return_value=True), patch.object(host, 'reusable_poco', return_value=cache), \
                        patch.object(host, 'shell', side_effect=checked_pid_shell(shell)), patch.object(host, 'health', return_value=True), \
                        patch.object(host, 'prepare_screen_before_poco', return_value=True), patch.object(host, 'cleanup_reader', return_value=True), \
                        patch.object(host, 'host', side_effect=['30000', '30001']):
                    with self.assertRaisesRegex(host.SafeStop, 'wecom_activity_unconfirmed'):
                        host.run_host(value)
                starts = [(command, keep) for command, keep in calls if 'am instrument ' in command]
                self.assertEqual(len(starts), 1)
                command, keep = starts[0]
                self.assertIn('am instrument -w ', command)
                self.assertEqual(command.startswith('nohup '), nohup)
                self.assertEqual(keep, not nohup)

    def test_driver_runs_normal_wake_guard_before_reading_page(self):
        from test_wecom_invite_preview import HOME,Poco
        events=[];poco=Poco(HOME);freeze=poco.freeze
        def observed_freeze():events.append('READ');return freeze()
        poco.freeze=observed_freeze
        driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True,lambda:events.append('WAKE_GUARD'))
        driver.snapshot();self.assertEqual(events[:2],['WAKE_GUARD','READ']);self.assertFalse(poco.effects)

    def test_only_preclick_remark_navigation_reobserves_same_phone_and_clicks_once(self):
        from dataclasses import replace
        from test_wecom_invite_preview import PROFILE,PHONE,Poco,text
        changed=replace(PROFILE,nodes=PROFILE.nodes+(text('服务端资料已加载'),))
        poco=Poco(changed);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
        driver.apply('open_remark',PROFILE,PHONE)
        self.assertEqual(len(poco.effects),1)
        self.assertEqual(poco.effects[0][0],'click')

    def test_reobserved_other_phone_cannot_open_remarks(self):
        from dataclasses import replace
        from test_wecom_invite_preview import PROFILE,PHONE,OTHER,Poco
        wrong=replace(PROFILE,nodes=tuple(replace(n,text=OTHER) if n.text==PHONE else n for n in PROFILE.nodes))
        poco=Poco(wrong);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
        with self.assertRaises(host.w.StopPreview):driver.apply('open_remark',PROFILE,PHONE)
        self.assertFalse(poco.effects)

    def test_home_loading_reobserves_current_home_before_one_menu_click(self):
        from dataclasses import replace
        from test_wecom_invite_preview import HOME,PHONE,Poco,text
        changed=replace(HOME,nodes=HOME.nodes+(text('fixture_loaded_row'),))
        poco=Poco(changed);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
        driver.apply('open_menu',HOME,PHONE)
        self.assertEqual(len(poco.effects),1)
        self.assertEqual(poco.effects[0][0],'click')

    def test_menu_reobserve_rejects_nonhome_and_live_lease_loss(self):
        from dataclasses import replace
        from test_wecom_invite_preview import HOME,MENU,PROFILE,PREVIEW,PHONE,Poco,text
        for page in(MENU,PROFILE,PREVIEW):
            poco=Poco(page);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
            with self.assertRaises(host.w.StopPreview):driver.apply('open_menu',HOME,PHONE)
            self.assertFalse(poco.effects)
        changed=replace(HOME,nodes=HOME.nodes+(text('fixture_loaded_row'),))
        leases=iter([True,False]);poco=Poco(changed);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:next(leases))
        with self.assertRaisesRegex(host.w.StopPreview,'device_lease_lost'):driver.apply('open_menu',HOME,PHONE)
        self.assertFalse(poco.effects)

    def test_menu_reobserve_is_bounded_and_timeout_stops_before_click(self):
        from test_wecom_invite_preview import HOME,PHONE,Poco
        driver=host.PreviewRemarkEntryDriver(Poco(HOME),lambda:host.w.PACKAGE,lambda:True)
        with patch.object(host.remarks.PocoRemarkDriver,'apply',side_effect=host.w.StopPreview('page_changed_before_action'))as apply:
            with self.assertRaises(host.w.StopPreview):driver.apply('open_menu',HOME,PHONE)
        self.assertEqual(apply.call_count,3)
        with patch.object(host.remarks.PocoRemarkDriver,'apply',side_effect=host.w.StopPreview('page_changed_before_action'))as apply:
            def expired():raise host.w.StopPreview('timeout')
            with self.assertRaisesRegex(host.w.StopPreview,'timeout'):driver.apply('open_menu',HOME,PHONE,expired)
        self.assertEqual(apply.call_count,1)

    def test_transport_input_and_save_never_use_navigation_reobserve(self):
        from test_wecom_invite_preview import PROFILE,PHONE,Poco
        driver=host.PreviewRemarkEntryDriver(Poco(PROFILE),lambda:host.w.PACKAGE,lambda:True)
        for action,error in [('open_remark',TimeoutError()),('open_menu',TimeoutError()),('save_remark',host.w.StopPreview('page_changed_before_action')),('enter_phone',host.w.StopPreview('page_changed_before_action')),('search',host.w.StopPreview('page_changed_before_action'))]:
            with patch.object(host.remarks.PocoRemarkDriver,'apply',side_effect=error) as apply:
                with self.assertRaises(type(error)):driver.apply(action,PROFILE,PHONE)
                self.assertEqual(apply.call_count,1)

    def test_input_search_and_save_only_reobserve_after_proven_pre_action_rejection(self):
        from test_wecom_invite_preview import PROFILE,PHONE,Poco,text
        from dataclasses import replace
        different = replace(PROFILE, nodes=PROFILE.nodes + (text("changed"),))
        for action in ("enter_phone", "search", "save_remark"):
            for fresh in (PROFILE, different):
                with self.subTest(action=action, same_frame=fresh == PROFILE):
                    driver = host.PreviewRemarkEntryDriver(Poco(PROFILE),lambda:host.w.PACKAGE,lambda:True)
                    rejected = host.w.PreActionChanged("page_changed_before_action")
                    with patch.object(driver, "snapshot", return_value=fresh), patch.object(host.time, "sleep"), \
                         patch.object(host.remarks.PocoRemarkDriver, "apply", side_effect=[rejected, None]) as apply:
                        if fresh == PROFILE:
                            driver.apply(action, PROFILE, PHONE)
                            self.assertEqual(apply.call_count, 2)
                        else:
                            with self.assertRaises(host.w.PreActionChanged):
                                driver.apply(action, PROFILE, PHONE)
                            self.assertEqual(apply.call_count, 1)

    def test_add_navigation_reobserves_before_click_but_never_replays_transport(self):
        from dataclasses import replace
        from test_wecom_invite_preview import MENU,ADD,PROFILE,PHONE,Poco,text
        for action,page in [('open_add',MENU),('open_search',ADD)]:
            changed=replace(page,nodes=page.nodes+(text('loaded_after_transition'),))
            poco=Poco(changed);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
            driver.apply(action,page,PHONE)
            self.assertEqual(len(poco.effects),1)
            with patch.object(host.remarks.PocoRemarkDriver,'apply',side_effect=TimeoutError())as apply:
                with self.assertRaises(TimeoutError):driver.apply(action,page,PHONE)
                self.assertEqual(apply.call_count,1)
            poco=Poco(PROFILE);driver=host.PreviewRemarkEntryDriver(poco,lambda:host.w.PACKAGE,lambda:True)
            with self.assertRaises(host.w.StopPreview):driver.apply(action,page,PHONE)
            self.assertFalse(poco.effects)

    def test_remark_entry_reobserve_is_bounded_without_any_click(self):
        from test_wecom_invite_preview import PROFILE,PHONE,Poco
        driver=host.PreviewRemarkEntryDriver(Poco(PROFILE),lambda:host.w.PACKAGE,lambda:True)
        with patch.object(host.remarks.PocoRemarkDriver,'apply',side_effect=host.w.StopPreview('page_changed_before_action')) as apply:
            with self.assertRaises(host.w.StopPreview):driver.apply('open_remark',PROFILE,PHONE)
        self.assertEqual(apply.call_count,3)

    def test_late_android_slot_chooser_is_selected_once_while_waiting_for_same_app(self):
        host.deadline=10**12
        with patch.object(host,"foreground",side_effect=['','','',host.w.PACKAGE,host.w.PACKAGE]),patch.object(host,"budget"),patch.object(host,"resolve_observed_wecom_slot",side_effect=[False,True]) as choose,patch.object(host.time,"sleep"):
            host.wait_for_wecom_foreground(None,12)
        self.assertEqual(choose.call_count,2)

    def test_slot_chooser_click_is_not_replayed_when_application_does_not_open(self):
        host.deadline=10**12;clock=[0]
        def now():clock[0]+=.5;return clock[0]
        with patch.object(host,"foreground",return_value=''),patch.object(host,"budget"),patch.object(host,"resolve_observed_wecom_slot",return_value=True) as choose,patch.object(host.time,"monotonic",side_effect=now),patch.object(host.time,"sleep"):
            with self.assertRaisesRegex(host.SafeStop,'wecom_launch_not_ready'):host.wait_for_wecom_foreground(None,2)
        self.assertEqual(choose.call_count,1)

    def test_process_ownership_token_rejects_missing_or_malformed_stat(self):
        self.assertEqual(host.process_start_token("bad"),"")
        self.assertEqual(host.process_start_token("123 (poco) S 0"),"")

    def test_no_redirected_credentials(self):
        self.assertIsNone(host.NoRedirect().redirect_request(None,None,None,None,None,None))

    def test_dependency_exception_never_leaks_credentials_or_target(self):
        value=self.config(); stdout=io.StringIO(); stderr=io.StringIO()
        with patch("sys.stdin",io.StringIO(json.dumps(value)+"\n")),patch("sys.stdout",stdout),patch("sys.stderr",stderr),patch.object(host,"start_control_monitor"),patch.object(host,"run_host",side_effect=RuntimeError(value["phoneNumber"]+value["agentToken"])):
            host.main()
        result=json.loads(stdout.getvalue());self.assertFalse(result["invitationSent"])
        self.assertNotIn(value["phoneNumber"],stdout.getvalue());self.assertNotIn(value["agentToken"],stdout.getvalue())

    def test_parent_pipe_eof_cancels_orphan_before_further_actions(self):
        read,write=os.pipe();os.close(write);host.CANCELLED.clear()
        try:
            host.watch_control_fd(read);self.assertTrue(host.CANCELLED.is_set())
        finally:os.close(read);host.CANCELLED.clear()

    def test_cancel_command_uses_os_pipe_without_buffered_stdin_lock(self):
        read,write=os.pipe();host.CANCELLED.clear()
        try:
            os.write(write,b"cancel\n");host.watch_control_fd(read)
            self.assertTrue(host.CANCELLED.is_set())
        finally:os.close(read);os.close(write);host.CANCELLED.clear()

    def test_native_child_exits_with_control_pipe_open_without_buffered_reader_abort(self):
        process=subprocess.Popen([sys.executable,str(Path(host.__file__))],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            process.stdin.write(b"{}\n");process.stdin.flush()
            self.assertEqual(process.wait(timeout=6),0)
            self.assertEqual(json.loads(process.stdout.read())["previewCode"],"invalid_preview_config")
            records=process.stderr.read().decode().splitlines()
            phases=[line for line in records if line.startswith("WECOM_DIAGNOSTIC ")]
            self.assertEqual(len(phases),2)
            self.assertTrue(all(line.startswith(("WECOM_DIAGNOSTIC ","WECOM_CALL ")) for line in records))
            self.assertEqual(json.loads(phases[-1].split(" ",1)[1])["phase"],"configuration")
            self.assertTrue(any("final_json_flushed" in line for line in records))
        finally:
            if process.poll() is None:process.kill();process.wait()
            process.stdin.close();process.stdout.close();process.stderr.close()

if __name__=="__main__":unittest.main()
