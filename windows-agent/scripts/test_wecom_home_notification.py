"""Synthetic WeCom toolbar and heads-up notification, with no recorded user data."""
from dataclasses import replace
import unittest

import wecom_invite_preview as w
from test_wecom_invite_preview import ACTIONS, Device, PATH, PHONE, Poco, frame, run


def synthetic_home_pages():
    tabs = frame("消息", "工作台", "通讯录")
    clear = replace(tabs, nodes=tabs.nodes + (
        w.Node("android.widget.TextView", name=w.PACKAGE + ":id/o7a", position=(.80, .07), size=(.13, .06)),
        w.Node("android.widget.TextView", name=w.PACKAGE + ":id/o70", position=(.93, .07), size=(.13, .06)),
    ))
    occluded = replace(tabs, nodes=tabs.nodes + (
        w.Node("android.view.View", name="com.android.systemui:id/backgroundNormal",
               position=(.5, .12), size=(.89, .16)),
        w.Node("android.view.ViewGroup", name="android:id/notification_top_line", position=(.53, .07)),
        w.Node("android.widget.TextView", name="android:id/app_name_text", position=(.24, .07)),
    ))
    return occluded, clear


class ReplayHome(Device):
    def __init__(self, frames, clear):
        super().__init__([clear, *PATH[1:]])
        self.pending_home = iter(frames)
        self.clear_home_reads = 0

    def snapshot(self):
        if self.index == 0:
            page = next(self.pending_home, self.frames[0])
            self.clear_home_reads += page == self.frames[0]
            self.reads += 1
            return page
        return super().snapshot()

    def apply(self, action, page, phone, check_budget):
        if action == "open_menu":
            assert self.clear_home_reads >= 2
            assert w.resolve_action(action, page, phone).name == "com.tencent.wework:id/o70"
        super().apply(action, page, phone, check_budget)


class HomeNotificationTests(unittest.TestCase):
    def test_notification_settles_then_uses_one_verified_shortcut(self):
        occluded, clear = synthetic_home_pages()
        device = ReplayHome([occluded] * 6, clear)
        result = run(device)
        self.assertEqual(result["code"], "stopped_before_send")
        self.assertEqual(device.calls, ACTIONS)

    def test_persistent_notification_stops_without_input_after_bounded_observation(self):
        occluded, clear = synthetic_home_pages()
        device = ReplayHome([occluded] * 40, clear)
        result = run(device)
        self.assertEqual(result["code"], "wecom_home_notification_blocking")
        self.assertLessEqual(device.reads, 13)
        self.assertEqual(device.calls, [])

    def test_notification_at_action_time_wins_even_if_the_shortcut_is_still_visible(self):
        occluded, clear = synthetic_home_pages()
        occluded = replace(occluded, nodes=occluded.nodes + tuple(n for n in clear.nodes if n.name.endswith("/o70")))
        poco = Poco(occluded)
        driver = w.PocoPreviewDriver(poco, lambda: w.PACKAGE, lambda: True)
        with self.assertRaisesRegex(w.StopPreview, "wecom_home_notification_blocking"):
            driver.apply("open_menu", clear, PHONE)
        self.assertEqual(poco.effects, [])

    def test_notification_between_observation_and_tap_rechecks_two_clear_frames(self):
        occluded, clear = synthetic_home_pages()

        class ArrivesBeforeCommit(ReplayHome):
            arrived = False

            def apply(self, action, page, phone, check_budget):
                if action == "open_menu" and not self.arrived:
                    self.arrived = True
                    self.pending_home = iter([occluded] * 3)
                    self.clear_home_reads = 0
                    raise w.HomeNotificationBlocked()
                super().apply(action, page, phone, check_budget)

        device = ArrivesBeforeCommit((), clear)
        self.assertEqual(run(device)["code"], "stopped_before_send")
        self.assertEqual(device.calls, ACTIONS)

    def test_wait_checks_cancellation_before_next_read(self):
        occluded, clear = synthetic_home_pages()
        device = ReplayHome([occluded] * 15, clear)
        self.assertEqual(run(device, cancelled=lambda: device.reads >= 1)["code"], "cancelled")
        self.assertEqual(device.calls, [])

    def test_notification_position_and_os_header_are_both_required(self):
        occluded, clear = synthetic_home_pages()
        variants = [
            replace(occluded, nodes=tuple(n for n in occluded.nodes if n.name != "android:id/notification_top_line")),
            replace(occluded, nodes=tuple(replace(n, position=(.5, .42)) if n.name.endswith("/backgroundNormal")
                                          else n for n in occluded.nodes)),
        ]
        for page in variants:
            device = ReplayHome([page] * 6, clear)
            self.assertEqual(run(device)["code"], "wecom_home_shortcut_missing")
            self.assertEqual(device.calls, [])

    def test_unobscured_duplicate_shortcuts_keep_protective_exit(self):
        _, clear = synthetic_home_pages()
        shortcut = next(n for n in clear.nodes if n.name.endswith("/o70"))
        duplicate = replace(clear, nodes=clear.nodes + (replace(shortcut, position=(.88, .08)),))
        device = ReplayHome([duplicate] * 5, clear)
        self.assertEqual(run(device)["code"], "wecom_home_shortcut_ambiguous")
        self.assertEqual(device.calls, [])
