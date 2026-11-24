"""Offline tests for a Creator Center that is still empty after reopening."""
from contextlib import ExitStack
import copy
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

PACKAGE = Path(__file__).resolve().parent
SCRIPTS = PACKAGE.parents[1] / "windows-agent/scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("collector", PACKAGE / "files/小红书数据同步.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
FOCUS = "mCurrentFocus=Window{test u999 com.xingin.xhs/com.xingin.reactnative.ui.XhsReactActivity type=1}"
TIMEOUT = "Creator Center loading remained empty after bounded wait and reopen"


class CreatorLoading(unittest.TestCase):
    def setUp(self):
        self.native = ET.parse(SCRIPTS / "fixtures/xhs/creator-center-blank-91.xml").getroot()
        self.stock = copy.deepcopy(self.native)
        del self.stock.attrib["native-window-reader"]
        self.loaded = ET.parse(SCRIPTS / "fixtures/xhs/creator-home-data-label-173.xml").getroot()
        self.events = ["collection_slot_requested:app2", "clone_user_requested:999", "creator_center_blank_reopened"]
        self.now = 0
        stack = ExitStack()
        self.addCleanup(stack.close)
        def mock(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))
        mock(collector.time, "monotonic", side_effect=lambda: self.now)
        mock(collector.time, "sleep", side_effect=self.advance)
        self.focus = mock(collector, "focus", return_value=FOCUS)
        self.guard = Mock()
        self.read = mock(collector, "native_window_capture", return_value=self.native)
        self.poll = mock(collector, "navigation_capture", return_value=self.stock)
        self.adb = mock(collector, "adb", side_effect=AssertionError("unexpected device input"))
        mock(collector.subprocess, "run", side_effect=AssertionError("real device calls forbidden"))

    def advance(self, seconds):
        self.now += seconds

    def wait(self, root=None, budget=3):
        return collector.wait_creator_center_loading("unused", "fixture", self.stock if root is None else root,
                                                   self.guard, self.events, budget=budget)

    def test_next_poll_can_read_loaded_creator_home(self):
        self.read.return_value = self.loaded
        self.assertIs(self.wait(), self.loaded)
        self.read.assert_called_once()
        self.poll.assert_not_called()
        self.adb.assert_not_called()
        self.assertFalse(collector.creator_list(self.loaded))

    def test_blank_from_both_readers_keeps_original_retry_reason(self):
        with self.assertRaises(collector.ElementListReadError) as failure:
            self.wait()
        self.assertEqual(str(failure.exception), TIMEOUT)
        self.assertEqual(failure.exception.creator_center_loading,
                         {"nativeProbeAttempted": True, "stockSkeletonReads": 3, "nativeSkeletonReads": 1})
        self.read.assert_called_once()
        self.adb.assert_not_called()

    def test_reentering_same_phase_does_not_trigger_another_probe(self):
        self.read.return_value = self.loaded
        self.poll.return_value = self.loaded
        self.assertIs(self.wait(), self.loaded)
        self.assertIs(self.wait(), self.loaded)
        self.read.assert_called_once()
        self.poll.assert_called_once()

    def test_native_skeleton_or_already_active_reader_is_not_probed_twice(self):
        self.poll.return_value = self.native
        for root in (self.native, self.stock):
            with self.subTest(root=root.attrib):
                if root is self.stock:
                    self.events.append("native_window_elements_enabled")
                with self.assertRaisesRegex(collector.ElementListReadError, TIMEOUT):
                    self.wait(root)
                self.read.assert_not_called()

    def test_missing_native_root_after_cleanup_allows_normal_poll(self):
        self.read.side_effect = collector.CleanNativeRootUnavailable("missing root")
        self.poll.return_value = self.loaded
        self.assertIs(self.wait(), self.loaded)
        self.read.assert_called_once()
        self.poll.assert_called_once()

    def test_foreground_drift_and_cleanup_failure_propagate(self):
        for error in ("native elements foreground changed during read", "native elements temporary file cleanup is unproven"):
            with self.subTest(error=error):
                self.events = [event for event in self.events if event != "creator_center_skeleton_native_recheck"]
                self.read.side_effect = RuntimeError(error)
                with self.assertRaisesRegex(RuntimeError, error):
                    self.wait()
                self.poll.assert_not_called()

    def test_occupancy_lost_during_sleep_or_after_missing_root(self):
        for calls_until_loss in (1, 2):
            with self.subTest(calls_until_loss=calls_until_loss):
                self.guard.side_effect = [None] * calls_until_loss + [RuntimeError("occupied")]
                self.read.side_effect = collector.CleanNativeRootUnavailable("missing root")
                with self.assertRaisesRegex(RuntimeError, "occupied"):
                    self.wait()
                self.assertEqual(self.read.call_count, calls_until_loss - 1)
                self.poll.assert_not_called()

    def test_focus_changes_between_read_and_cleanup(self):
        self.read.return_value = self.loaded
        self.focus.side_effect = [FOCUS, FOCUS.replace("u999", "u0")]
        with self.assertRaisesRegex(collector.ElementListReadError, "foreground changed"):
            self.wait()
        self.poll.assert_not_called()

    def test_wrong_slot_or_lost_occupancy_stops_before_probing(self):
        self.focus.return_value = FOCUS.replace("u999", "u0")
        with self.assertRaisesRegex(RuntimeError, "requested slot"):
            self.wait()
        self.guard.side_effect = RuntimeError("occupied")
        with self.assertRaisesRegex(RuntimeError, "occupied"):
            self.wait()
        self.read.assert_not_called()
        self.poll.assert_not_called()

    def test_read_does_not_start_after_deadline(self):
        with self.assertRaisesRegex(collector.ElementListReadError, TIMEOUT):
            self.wait(budget=0)
        self.read.assert_not_called()
        self.poll.assert_not_called()

    def test_reopen_scan_and_layout_gates(self):
        self.poll.return_value = self.loaded
        self.events.remove("creator_center_blank_reopened")
        self.assertIs(self.wait(), self.loaded)
        self.events.extend(["creator_center_blank_reopened", "collection_scan_as_of:2026-11-23"])
        self.assertIs(self.wait(), self.loaded)
        self.events.pop()
        self.assertIs(self.wait(self.loaded), self.loaded)
        self.read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
