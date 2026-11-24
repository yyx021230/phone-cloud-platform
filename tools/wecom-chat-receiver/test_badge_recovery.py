import contextlib
import unittest
from unittest.mock import Mock, patch

from phone import (HOME_COMPONENT, MESSAGE_ACTIVITY, PACKAGE, LocalPhone,
                   focused_component, native_badge_list)
from receiver import ReceiveError
from run import Pilot


HOME = ('com.bbk.launcher2', '.Launcher')
CHAT = (PACKAGE, '.msg.controller.ExternalWechatUserMessageListActivity')
EMPTY_LIST = (
    '  ACTIVITY com.tencent.wework/.launch.WwMainActivity verified\n'
    '    View Hierarchy:\n'
    '      androidx.recyclerview.widget.RecyclerView{abc V.E. 0,0-10,10 app:id/db5}\n'
)


class BadgeRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.phone = p = object.__new__(LocalPhone)
        p.shell = Mock()
        p.guard = Mock()
        p.require_reader_idle = Mock()
        p.monitor_power = Mock(return_value=('Awake', 30000))
        p.monitor_keyguard = Mock(return_value='nonsecure_clear')
        p.monitor_focus = Mock(return_value=MESSAGE_ACTIVITY)
        p.resumed_activity = Mock(return_value=MESSAGE_ACTIVITY)
        p.badge_native_tree = Mock(return_value=EMPTY_LIST)

    def test_ready_empty_list_is_distinct_from_wrong_tab_or_overlay(self):
        p = self.phone
        self.assertEqual(native_badge_list(EMPTY_LIST), ())
        self.assertEqual(p.badge_probe(), ('message_list', ()))
        p.badge_native_tree.return_value = EMPTY_LIST.replace(' V.E.', ' G.E.')
        self.assertEqual(p.badge_probe(), ('needs_navigation', MESSAGE_ACTIVITY))
        p.monitor_focus.return_value = None
        self.assertEqual(p.badge_probe(), ('waiting_window', None))
        p.shell.assert_not_called()

    def test_existing_uiautomator_reader_blocks_poco_without_stopping_it(self):
        phone=object.__new__(LocalPhone)
        for process in ('io.appium.uiautomator2.server','com.github.uiautomator','uiautomator'):
            with self.subTest(process=process), patch.object(
                phone,'shell',side_effect=lambda cmd:'42' if cmd=='pidof '+process else '',
            ) as shell, self.assertRaisesRegex(ReceiveError,'chat_device_busy'):
                phone.require_reader_idle()
                self.assertTrue(all(call.args[0].startswith('pidof ') for call in shell.call_args_list))

    def test_wake_and_dismiss_only_nonsecure_after_screen_confirmation(self):
        p = self.phone
        p.monitor_power.side_effect = [('Asleep', 0), ('Asleep', 0), ('Awake', 0)]
        p.monitor_keyguard.side_effect = ['nonsecure_showing', 'nonsecure_showing', 'nonsecure_clear']
        with patch('phone.time.sleep'):
            self.assertEqual(p.restore_badge_page('needs_wake', None), 'display_awake')
        self.assertEqual([c.args[0] for c in p.shell.call_args_list],
                         ['input keyevent 224', 'wm dismiss-keyguard'])
        p.shell.reset_mock()
        p.monitor_power.side_effect = None
        p.monitor_keyguard.side_effect = None
        p.monitor_keyguard.return_value = 'secure'
        self.assertEqual(p.restore_badge_page('needs_wake', None), 'waiting_unlock')
        p.shell.assert_not_called()

    def test_busy_reader_prevents_wake(self):
        p = self.phone
        p.require_reader_idle.side_effect = ReceiveError('chat_reader_already_running')
        with self.assertRaisesRegex(ReceiveError, 'chat_reader_already_running'):
            p.restore_badge_page('needs_wake', None)
        p.shell.assert_not_called()

    def test_launch_only_resolved_home_when_still_idle_and_focused(self):
        p = self.phone
        p.shell.return_value = 'priority=0\ncom.bbk.launcher2/.Launcher\n'
        other = ('com.example.app', '.Activity')
        self.assertEqual(p.restore_badge_page('needs_navigation', other), 'waiting_other_app')
        p.shell.assert_called_once_with(HOME_COMPONENT)
        p.shell.reset_mock()
        p.monitor_focus.return_value = p.resumed_activity.return_value = HOME
        p.monitor_power.return_value = ('Awake', 20)
        with self.assertRaisesRegex(ReceiveError, 'context_changed'):
            p.restore_badge_page('needs_navigation', HOME)
        p.shell.assert_called_once_with(HOME_COMPONENT)
        p.monitor_power.return_value = ('Awake', 30000)
        self.assertEqual(p.restore_badge_page('needs_navigation', HOME), 'opening_wecom')
        self.assertTrue(p.shell.call_args.args[0].startswith('am start --user 0 '))

    def test_other_wecom_tab_restarts_only_when_list_is_still_absent(self):
        p = self.phone
        self.assertEqual(p.restore_badge_page('needs_navigation', MESSAGE_ACTIVITY), 'message_list')
        p.shell.assert_not_called()
        p.badge_native_tree.return_value = ''
        p.shell.return_value = 'Starting: Intent'
        self.assertEqual(p.restore_badge_page('needs_navigation', MESSAGE_ACTIVITY), 'restarting_wecom')
        p.shell.assert_called_once_with(
            'am force-stop --user 0 com.tencent.wework && '
            'am start --user 0 -n com.tencent.wework/.launch.LaunchSplashActivity')

    def test_other_wecom_page_does_not_restart_if_window_changed(self):
        p = self.phone
        p.resumed_activity.return_value = CHAT
        p.monitor_focus.return_value = None
        with self.assertRaisesRegex(ReceiveError, 'context_changed'):
            p.restore_badge_page('needs_navigation', CHAT)
        p.shell.assert_not_called()

    def test_focus_parser_rejects_system_window_or_multiple_display_candidates(self):
        focus = 'mCurrentFocus=Window{ab1 u0 com.tencent.wework/com.tencent.wework.launch.WwMainActivity}'
        self.assertEqual(focused_component('mCurrentFocus=null\n'+focus), MESSAGE_ACTIVITY)
        self.assertEqual(focused_component(focus[:-1]+' type=1}'), MESSAGE_ACTIVITY)
        self.assertIsNone(focused_component(focus+'\n'+focus))
        self.assertIsNone(focused_component('mCurrentFocus=Window{ab1 u0 NotificationShade}'))
        self.assertIsNone(focused_component(focus.replace('u0', 'u999')))

    def test_power_activity_time_supports_legacy_single_display_without_guessing(self):
        phone = object.__new__(LocalPhone)
        prefix = 'mWakefulness=Awake\nmWakefulnessChanging=false\n'
        for field in ('lastUserActivityTime', 'mLastUserActivityTime'):
            phone.shell = Mock(return_value=prefix + field + '=12345 (16000 ms ago)\n')
            self.assertEqual(phone.monitor_power(), ('Awake', 16000))
        for timing in ('',
                       'mLastUserActivityTimeNoChangeLights=12345 (16000 ms ago)\n',
                       'mLastUserActivityTime(excludingAttention)=12345\n',
                       'mLastUserActivityTime=12345 (16000 ms ago)\n' * 2,
                       'mLastUserActivityTime=12345 (16000 ms ago)\n'
                       'lastUserActivityTime=12346 (15999 ms ago)\n'):
            phone.shell = Mock(return_value=prefix + timing)
            self.assertEqual(phone.monitor_power(), ('Awake', 0))
        phone.shell = Mock(return_value=prefix.replace('false', 'true')
                          + 'mLastUserActivityTime=12345 (16000 ms ago)\n')
        self.assertIsNone(phone.monitor_power()[0])

    def test_pilot_rate_limits_recovery_without_claiming_any_chat(self):
        p = object.__new__(Pilot)
        p.config = dict(mutexDirectory='unused', developerLedger='unused', autoRecoverMessageList=True)
        p.badge_seen = {'200': {'same': 1}}
        p.badge_hint_checked = {}
        p.badge_monitor = {}
        p.errors = {}
        p.badge_recovery_at = {}
        p.badge_restart_attempts = {}
        p.badge_sweeps = {}
        p.bootstrap = {'200': False}
        with patch('run.LocalPhone') as constructor, patch('run.time.monotonic', return_value=10) as clock:
            dev = constructor.return_value
            dev.device_lock.side_effect = contextlib.nullcontext
            dev.badge_probe.return_value = ('needs_wake', None)
            dev.restore_badge_page.return_value = 'display_awake'
            p.tick_foreground_badge('200')
            clock.return_value = 24
            p.tick_foreground_badge('200')
            dev.restore_badge_page.assert_called_once_with('needs_wake', None)
            self.assertEqual(p.badge_seen['200'], {'same': 1})
            clock.return_value = 25
            dev.badge_probe.return_value = ('message_list', ())
            p.tick_foreground_badge('200')
            self.assertEqual(p.badge_monitor['200']['state'], 'message_list')
            dev.read_chat.assert_not_called()
            dev.reader.assert_not_called()

    def test_restart_is_bounded_until_message_list_is_observed(self):
        p = object.__new__(Pilot)
        p.config = dict(mutexDirectory='unused', developerLedger='unused', autoRecoverMessageList=True)
        p.badge_seen = {}
        p.badge_hint_checked = {}
        p.badge_monitor = {}
        p.errors = {}
        p.badge_recovery_at = {}
        p.badge_restart_attempts = {}
        p.badge_sweeps = {}
        p.bootstrap = {'200': False}
        with patch('run.LocalPhone') as constructor, patch('run.time.monotonic') as clock:
            dev = constructor.return_value
            dev.device_lock.side_effect = contextlib.nullcontext
            dev.badge_probe.return_value = ('needs_navigation', CHAT)
            dev.restore_badge_page.return_value = 'restarting_wecom'
            for clock.return_value in (0, 15, 30, 45):
                p.tick_foreground_badge('200')
            self.assertEqual(dev.restore_badge_page.call_count, 2)
            self.assertEqual(p.badge_monitor['200']['state'], 'waiting_restart_limit')
            dev.badge_probe.return_value = ('message_list', ())
            p.tick_foreground_badge('200')
            self.assertNotIn('200', p.badge_restart_attempts)
