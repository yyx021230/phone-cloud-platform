"""Exercise the transport and settings regressions without running ADB."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("collector", ROOT / "files/小红书数据同步.py")
collector = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT.parents[1] / "windows-agent/scripts"))
spec.loader.exec_module(collector)

POWER = ("shell", "dumpsys", "power")
TIMEOUT = ("system", "screen_off_timeout")
PROXIMITY = ("global", "enable_screen_on_proximity_sensor")
CLOSED = subprocess.CompletedProcess([], 1, b"", b"error: closed\r\n")
OK = subprocess.CompletedProcess([], 0, b"mWakefulness=Awake\n", b"")


class PowerRead(unittest.TestCase):
    def test_exact_interruption_retries_only_the_same_power_read(self):
        with patch.object(collector.subprocess, "run", side_effect=[CLOSED, OK]) as run, \
                patch.object(collector.time, "sleep") as sleep:
            self.assertIs(collector.adb_process("adb", "target", *POWER), OK)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        sleep.assert_called_once_with(1)

    def test_persistent_interruption_keeps_error_and_original_budget(self):
        with patch.object(collector.subprocess, "run", return_value=CLOSED) as run, \
                patch.object(collector.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "error: closed"):
                collector.adb("adb", "target", *POWER)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_closed_does_not_repeat_other_operations(self):
        commands = [
            ("shell", "input", "tap", "10", "10"),
            ("shell", "settings", "put", *TIMEOUT, "600000"),
            ("shell", "settings", "get", *TIMEOUT),
            ("shell", "dumpsys", "window"),
        ]
        for cmd in commands:
            with self.subTest(cmd=cmd), patch.object(collector.subprocess, "run", return_value=CLOSED) as run:
                self.assertIs(collector.adb_process("adb", "target", *cmd), CLOSED)
                self.assertEqual(run.call_count, 1)

    def test_noisy_stderr_and_unknown_timeout_are_not_retried(self):
        noisy = subprocess.CompletedProcess([], 1, b"", b"error: closed\npermission denied\n")
        with patch.object(collector.subprocess, "run", return_value=noisy) as run:
            self.assertIs(collector.adb_process("adb", "target", *POWER), noisy)
            self.assertEqual(run.call_count, 1)
        with patch.object(collector.subprocess, "run", side_effect=subprocess.TimeoutExpired("adb", 8)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                collector.adb_process("adb", "target", *POWER)
            self.assertEqual(run.call_count, 1)

    def test_existing_exact_serial_missing_retry_keeps_its_behavior(self):
        missing = subprocess.CompletedProcess([], 1, b"", b"adb: device 'target' not found")
        with patch.object(collector.subprocess, "run", side_effect=[missing, OK]) as run, \
                patch.object(collector.time, "sleep"):
            self.assertIs(collector.adb_process("adb", "target", "shell", "dumpsys", "window"), OK)
        self.assertEqual(run.call_count, 2)


class RestoringSettings(unittest.TestCase):
    def setUp(self):
        self.baseline = [(*TIMEOUT, "30000", "600000"), (*PROXIMITY, "1", "0")]

    def test_one_failed_setting_still_restores_the_other(self):
        results = [RuntimeError("error: closed"), "600000", "", "30000"]
        with patch.object(collector, "adb", side_effect=results) as adb:
            errors = collector.restore_temporary_settings("adb", "target", self.baseline)
        self.assertEqual(errors, ["xhs_data_setting_restore_unconfirmed:global:enable_screen_on_proximity_sensor"])
        self.assertEqual([c.args[3:] for c in adb.call_args_list], [
            ("settings", "get", *PROXIMITY),
            ("settings", "get", *TIMEOUT),
            ("settings", "put", *TIMEOUT, "30000"),
            ("settings", "get", *TIMEOUT),
        ])

    def test_unrelated_drift_and_already_restored_values_are_untouched(self):
        with patch.object(collector, "adb", side_effect=["1", "120000"]) as adb:
            errors = collector.restore_temporary_settings("adb", "target", self.baseline)
        self.assertEqual(errors, ["xhs_data_setting_restore_external_drift:system:screen_off_timeout"])
        self.assertTrue(all(c.args[4] == "get" for c in adb.call_args_list))

    def test_ambiguous_restore_is_read_back_and_never_repeated(self):
        values = ["600000", subprocess.TimeoutExpired("adb", 8), "30000"]
        with patch.object(collector, "adb", side_effect=values) as adb:
            self.assertEqual(collector.restore_temporary_settings("adb", "target", self.baseline[:1]), [])
        self.assertEqual(sum(c.args[4] == "put" for c in adb.call_args_list), 1)

    def run_main(self, output, adb, collect):
        args = ["collector", "--serial", "target", "--device-name", "157", "--device-cache", "fixture",
                "--app-slot", "app2", "--output", str(output)]
        with patch.object(sys, "argv", args), patch.object(collector, "adb", side_effect=adb), \
                patch.object(collector, "assert_idle"), patch.object(collector, "collect", collect):
            return collector.main()

    def test_preserves_collection_error_when_restoration_also_fails(self):
        primary = RuntimeError("ADB ('shell', 'dumpsys', 'power') failed (1): error: closed")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output.json"
            with self.assertRaises(RuntimeError) as raised:
                self.run_main(output, ["30000", "0", "", RuntimeError("device not found")],
                              Mock(side_effect=primary))
            self.assertIs(raised.exception, primary)
            self.assertEqual(primary.collector_restoration_errors,
                             ["xhs_data_setting_restore_unconfirmed:system:screen_off_timeout"])
            self.assertFalse(output.exists())

    def test_ambiguous_initial_setting_change_is_verified_and_restored(self):
        timeout = subprocess.TimeoutExpired("adb", 8)
        collect = Mock()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output.json"
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                self.run_main(output, ["30000", "0", timeout, "600000", "", "30000"], collect)
            self.assertIs(raised.exception, timeout)
            self.assertFalse(hasattr(timeout, "collector_restoration_errors"))
            collect.assert_not_called()
            self.assertFalse(output.exists())

    def test_unconfirmed_settings_prevent_publishing_an_otherwise_complete_snapshot(self):
        collect = Mock(return_value={"complete": True, "notes": [], "scrolls": 0, "warnings": []})
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output.json"
            with self.assertRaisesRegex(RuntimeError, "xhs_data_settings_restore_failed"):
                self.run_main(output, ["30000", "0", "", "120000"], collect)
            self.assertFalse(output.exists())


    def test_unrelated_outer_exception_does_not_mask_the_restoration_failure(self):
        collect = Mock(return_value={"complete": True, "notes": [], "scrolls": 0, "warnings": []})
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "output.json"
            try:
                raise RuntimeError("caller's unrelated exception")
            except RuntimeError as outer:
                with self.assertRaisesRegex(RuntimeError, "xhs_data_settings_restore_failed"):
                    self.run_main(path, ["30000", "0", "", "120000"], collect)
                self.assertFalse(hasattr(outer, "collector_restoration_errors"))
            self.assertFalse(path.exists())


OWNER_HOME = "com.xingin.xhs/.index.v2.IndexActivityV2"
START_TIMEOUT = "Status: timeout\r\nLaunchState: UNKNOWN (-1)\r\nActivity: " + OWNER_HOME + "\r\nWaitTime: 10330\r\nComplete\r\n"


def window(focus=None, owner=OWNER_HOME, user=0, task=6358, display=0, locked=False):
    chosen = f"Window{{f rootTaskId={task} u{user} {focus}}}" if focus else "null"
    return f"""
  KeyguardServiceDelegate
    showing={str(locked).lower()}
    secure=false
    occluded=false
    inputRestricted={str(locked).lower()}
  KeyguardStateMonitor
  Display: mDisplayId=0 (physical)
    mAwake=true mScreenOnEarly=true mScreenOnFully=true
  mCurrentFocus={chosen}
  mFocusedApp=ActivityRecord{{a u{user} {owner} t{task}}}
  mTopFocusedDisplayId={display}
"""


class OwnerLaunchTimeout(unittest.TestCase):
    def setUp(self):
        self.events = ["collection_slot_requested:app1"]

    def prove(self, states):
        with patch.object(collector, "adb", side_effect=states) as read, \
                patch.object(collector.time, "sleep"):
            self.read = read
            collector.wait_for_timed_out_home("adb", "target", lambda: None, self.events)

    def test_late_home_requires_two_same_owner_reads(self):
        self.prove([window(), window(OWNER_HOME), window(OWNER_HOME)])
        self.assertIn("startup_owner_home_verified_after_launch_timeout", self.events)
        self.assertEqual(self.read.call_count, 3)
        self.assertTrue(all(c.args[2:] == ("shell", "dumpsys", "window") for c in self.read.call_args_list))

    def test_focus_drop_invalidates_the_first_sample(self):
        with self.assertRaises(collector.ElementListReadError):
            self.prove([window(), window(OWNER_HOME), window(), window(OWNER_HOME)])
        self.assertEqual(self.read.call_count, 4)

    def test_wrong_slot_owner_locked_or_virtual_display_are_rejected(self):
        for first in (window(OWNER_HOME, user=999), window(OWNER_HOME, owner="another/.App"),
                      window(OWNER_HOME, locked=True), window(OWNER_HOME, display=20)):
            with self.subTest(first=first), self.assertRaises(collector.ElementListReadError):
                self.prove([first])
                self.assertEqual(self.read.call_count, 1)

    def test_owner_task_change_cannot_supply_the_second_sample(self):
        with self.assertRaises(collector.ElementListReadError):
            self.prove([window(OWNER_HOME), window(OWNER_HOME, task=6359)])

    def test_exit_zero_timeout_checks_effect_before_requesting_any_tree(self):
        def shell(_adb, _serial, *args, **kwargs):
            if args[:3] == ("shell", "pm", "list"):
                return "package:com.xingin.xhs"
            if args[:3] == ("shell", "cmd", "package"):
                return OWNER_HOME
            if args[:4] == ("shell", "am", "start", "-W"):
                return START_TIMEOUT
            return ""
        with patch.object(collector, "adb", side_effect=shell) as adb, \
                patch.object(collector, "wake_for_startup"), \
                patch.object(collector, "dismiss_unsecured_keyguard"), \
                patch.object(collector, "wait_for_timed_out_home", side_effect=collector.ElementListReadError("not proven")) as proof, \
                patch.object(collector, "navigation_capture") as capture, patch.object(collector.time, "sleep"):
            with self.assertRaises(collector.ElementListReadError):
                collector.start_xhs("adb", "target", "app1", lambda: None, self.events)
        self.assertEqual(sum(c.args[2:6] == ("shell", "am", "start", "-W") for c in adb.call_args_list), 1)
        proof.assert_called_once()
        capture.assert_not_called()


class PreparationWake(unittest.TestCase):
    def test_verified_preparation_wake_avoids_sending_a_second_key(self):
        awake_lock = window("NotificationShade", locked=True)
        with patch.object(collector, "adb", side_effect=["mWakefulness=Awake", awake_lock]) as adb:
            events = ["collection_slot_requested:app1", "setup_wake_for_sensor_check_completed"]
            collector.wake_for_startup("adb", "target", "app1", lambda: None, events)
        self.assertIn("setup_wake_reused_for_owner_startup", events)
        self.assertEqual([c.args[2:] for c in adb.call_args_list], [POWER, ("shell", "dumpsys", "window")])

    def test_unlit_secure_wrong_user_or_virtual_output_retains_existing_wake(self):
        actual = window("NotificationShade", locked=True)
        for shape in (actual.replace("mScreenOnFully=true", "mScreenOnFully=false"),
                      actual.replace("secure=false", "secure=true"),
                      actual.replace("u0", "u999"), actual.replace("mTopFocusedDisplayId=0", "mTopFocusedDisplayId=20")):
            with self.subTest(shape=shape), patch.object(collector, "adb", side_effect=["mWakefulness=Awake", shape, ""]) as adb:
                events = ["collection_slot_requested:app1", "setup_wake_for_sensor_check_completed"]
                collector.wake_for_startup("adb", "target", "app1", lambda: None, events)
                self.assertNotIn("setup_wake_reused_for_owner_startup", events)
                self.assertEqual(adb.call_args.args[2:], ("shell", "input", "keyevent", "224"))

    def test_unrelated_workflow_does_not_probe_or_skip_wake(self):
        for slot in ("app1", "app2"):
            with self.subTest(slot=slot), patch.object(collector, "adb") as adb:
                events = ["collection_slot_requested:" + slot]
                collector.wake_for_startup("adb", "target", slot, lambda: None, events)
                adb.assert_called_once_with("adb", "target", "shell", "input", "keyevent", "224", timeout=7)


MIUI_HOME = "com.miui.home/com.miui.home.launcher.Launcher"
MIUI_FOCUS = "mCurrentFocus=Window{launcher rootTaskId=2 u0 " + MIUI_HOME + "}"
OWNER_TASK = 6448
START_OK = "Status: ok\r\nLaunchState: COLD\r\nActivity: " + OWNER_HOME + "\r\n"


def miui_over_owner(task=OWNER_TASK, **kwargs):
    return (window(MIUI_HOME, owner="com.miui.home/.launcher.Launcher", task=2, **kwargs)
            .replace("Window{f ", "Window{launcher ")
            + f"  Window #13 Window{{owner mode=0 rootTaskId={task} u0 {OWNER_HOME}}}:\n")


class LauncherAfterOwnerStart(unittest.TestCase):
    def setUp(self):
        self.events = ["collection_slot_requested:app1", "xhs_cold_started"]
        self.guard = Mock()
        self.deadline = float("inf")

    def run_resume(self, reads, launch=START_OK):
        with patch.object(collector, "adb", side_effect=reads) as adb, \
                patch.object(collector.time, "sleep"):
            self.adb = adb
            return collector.resume_141_owner_home(
                "adb", "target", OWNER_HOME, MIUI_FOCUS, launch, self.deadline, self.guard, self.events)

    def test_same_existing_owner_task_returns_from_launcher_once(self):
        desktop = miui_over_owner()
        owner = window(OWNER_HOME, task=OWNER_TASK)
        self.assertTrue(self.run_resume([desktop, desktop, "", owner, owner]))
        self.assertIn("startup_miui_launcher_owner_resume_verified", self.events)
        self.assertEqual([c.args[2:] for c in self.adb.call_args_list], [
            ("shell", "dumpsys", "window"),
            ("shell", "dumpsys", "window"),
            ("shell", "am", "start", "-W", "--user", "0", "-n", OWNER_HOME),
            ("shell", "dumpsys", "window"),
            ("shell", "dumpsys", "window"),
        ])
        self.assertFalse(self.run_resume([]))
        self.adb.assert_not_called()

    def test_invalid_receipt_and_expired_launch_never_send_commands(self):
        for launch in (START_TIMEOUT, START_OK.replace("COLD", "WARM"),
                       START_OK.replace(OWNER_HOME, "other/.App")):
            with self.subTest(launch=launch):
                self.assertFalse(self.run_resume([], launch=launch))
                self.adb.assert_not_called()
        self.deadline = 0
        self.assertFalse(self.run_resume([]))
        self.adb.assert_not_called()

    def test_unproven_launcher_and_background_task_never_send_input(self):
        desktop = miui_over_owner()
        for changed in (miui_over_owner(locked=True), miui_over_owner(display=1),
                        miui_over_owner(task=OWNER_TASK + 1), window(MIUI_HOME),
                        desktop.replace("Window{launcher ", "Window{other "),
                        desktop.replace("u0 " + OWNER_HOME, "u999 " + OWNER_HOME),
                        desktop + f"  Window #14 Window{{other rootTaskId=6449 u0 {OWNER_HOME}}}:\n"):
            with self.subTest(changed=changed):
                self.assertFalse(self.run_resume([desktop, changed]))
                self.assertTrue(all(c.args[2:] == ("shell", "dumpsys", "window") for c in self.adb.call_args_list))

    def test_different_owner_task_after_resume_fails_without_relaunch(self):
        desktop = miui_over_owner()
        with self.assertRaisesRegex(collector.ElementListReadError, "owner home not proven"):
            self.run_resume([desktop, desktop, "", window(OWNER_HOME, task=OWNER_TASK + 1)])
        self.assertNotIn("startup_miui_launcher_owner_resume_verified", self.events)
        self.assertFalse(self.run_resume([]))
        self.adb.assert_not_called()

    def test_unknown_transport_receipt_keeps_attempt_consumed(self):
        desktop = miui_over_owner()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_resume([desktop, desktop, subprocess.TimeoutExpired("adb", 20)])
        self.assertFalse(self.run_resume([]))
        self.adb.assert_not_called()

    def test_start_recaptures_elements_after_owner_task_is_returned(self):
        def shell(_adb, _serial, *args, **kwargs):
            if args[:3] == ("shell", "pm", "list"):
                return "package:com.xingin.xhs"
            if args[:3] == ("shell", "cmd", "package"):
                return OWNER_HOME
            if args[:4] == ("shell", "am", "start", "-W"):
                return START_OK
            return ""

        old_tree, new_tree = object(), object()
        with patch.object(collector, "adb", side_effect=shell) as adb, \
                patch.object(collector, "wake_for_startup"), \
                patch.object(collector, "dismiss_unsecured_keyguard"), \
                patch.object(collector, "navigation_capture", side_effect=[old_tree, new_tree]) as capture, \
                patch.object(collector, "focus", side_effect=[MIUI_FOCUS, "owner"]), \
                patch.object(collector, "resume_141_owner_home", side_effect=[True, False]) as resume, \
                patch.object(collector.time, "sleep"):
            result = collector.start_xhs("adb", "target", "app1", self.guard, self.events,
                                         allow_141_resume=True)
        self.assertIs(result, new_tree)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(resume.call_args_list[0].args[2:5], (OWNER_HOME, MIUI_FOCUS, START_OK))
        self.assertEqual(sum(c.args[2:5] == ("shell", "am", "force-stop") for c in adb.call_args_list), 1)


LOGIN_APP = "com.xingin.xhs/com.xingin.login.halfwelcome.HalfWelcomeActivity"
LOGIN_FOCUS = "mCurrentFocus=Window{focus u999 " + LOGIN_APP + " type=1}"


def login_window(focus_line="mCurrentFocus=null", task=2864, user=999, display=0):
    return ("  mCurrentFocus=null\n  mFocusedApp=null\n  " + focus_line
            + f"\n  mFocusedApp=ActivityRecord{{owner u{user} {LOGIN_APP} t{task} d{display}}}\n")


class FocuslessCloneLogin(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(device_name="159", app_slot="app2", adb="adb", serial="target")
        self.events = ["collection_slot_requested:app2", "clone_user_requested:999"]
        self.guard = Mock()

    def wait(self, reads):
        with patch.object(collector, "adb", side_effect=reads) as read, patch.object(collector.time, "sleep"):
            self.read = read
            return collector.wait_for_159_clone_login_focus(self.args, self.guard, self.events)

    def test_real_focus_on_original_clone_task_is_checked_once(self):
        self.assertEqual(self.wait([login_window(), login_window(LOGIN_FOCUS)]), LOGIN_FOCUS)
        self.assertEqual([c.args[2:] for c in self.read.call_args_list],
                         [("shell", "dumpsys", "window")] * 2)
        self.assertEqual(self.wait([]), "")
        self.read.assert_not_called()

    def test_owner_alone_never_proves_login_even_if_it_persists(self):
        self.assertEqual(self.wait([login_window()] * 3), "")
        self.assertEqual(self.read.call_count, 3)
        self.assertTrue(all(call.kwargs["timeout"] == 4 for call in self.read.call_args_list))

    def test_changed_task_wrong_slot_or_foreign_focus_stops(self):
        for changed in (login_window(LOGIN_FOCUS, task=2865), login_window(LOGIN_FOCUS, user=0),
                        login_window(LOGIN_FOCUS, display=1),
                        login_window(LOGIN_FOCUS.replace("u999", "u0")),
                        login_window(LOGIN_FOCUS) + LOGIN_FOCUS):
            with self.subTest(changed=changed):
                self.setUp()
                self.assertEqual(self.wait([login_window(), changed]), "")
                self.assertEqual(self.read.call_count, 2)

    def test_other_phone_and_unproven_clone_never_enter_new_path(self):
        self.args.device_name = "158"
        self.assertEqual(self.wait([]), "")
        self.read.assert_not_called()
        self.args.device_name = "159"
        self.events.remove("clone_user_requested:999")
        self.assertEqual(self.wait([]), "")
        self.read.assert_not_called()

    def test_profile_reacquires_elements_and_still_uses_strict_confirmation(self):
        stale, fresh = object(), object()
        with patch.object(collector, "focus", return_value=""), \
                patch.object(collector, "wait_for_159_clone_login_focus", return_value=LOGIN_FOCUS), \
                patch.object(collector, "native_window_capture", return_value=fresh), \
                patch.object(collector, "resume_vivo_update_entry", return_value=None), \
                patch.object(collector, "recover_minor_mode_reminder", return_value=None), \
                patch.object(collector, "confirm_logged_out", side_effect=collector.ElementListReadError("unproven")) as confirm:
            with self.assertRaisesRegex(collector.ElementListReadError, "unproven"):
                collector.prove_profile_identity(self.args, stale, self.guard, self.events, "SYNTH")
        confirm.assert_called_once_with("adb", "target", fresh, self.guard, self.events)


if __name__ == "__main__":
    unittest.main()
