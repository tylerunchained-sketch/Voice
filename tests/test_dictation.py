import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from dataclasses import replace
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from voice.dictation import Dictation
from voice.hotkeys import RightAlt
from voice.t3_integration import BeforeSend, ForegroundWindow, Target, UnknownDelivery
from voice.widgets import RecordingIndicator

MAIN = ForegroundWindow(1, 9, "T3 Code.exe", "Chat", "t3code://app/#/local/test", "main", (41, 9))
SIDE = replace(MAIN, composer="side", editor_id=(41, 10))
DRAFT = replace(MAIN, url="t3code://app/#/draft/blank")
BROWSER = ForegroundWindow(5, 26, "browser.exe", "Writing", editor_id=(11, 2))


class DictationTests(unittest.TestCase):
    def session(self, start=MAIN, direct=True):
        self.cli = Mock()
        self.cli.send.return_value = "queued"
        self.focus = Mock(return_value=start)
        self.insert = Mock()
        return Dictation(start, direct=direct, focus=self.focus, environment=lambda: "local",
                         cli=self.cli, insert=self.insert)

    def test_primary_editor_sends_exactly_once_and_waits_for_receipt(self):
        task = self.session()
        result = task.deliver("example 文本", MAIN)
        self.assertEqual(result.status, "sent")
        self.assertIs(task.deliver("duplicate", MAIN), result)
        self.assertIs(task.retry(), result)
        self.cli.send.assert_called_once_with(Target(None, "test"), "example 文本")
        self.insert.assert_not_called()

    def test_unconfirmed_delivery_never_pastes_or_automatically_retries(self):
        task = self.session()
        self.cli.send.side_effect = UnknownDelivery("timeout")
        self.assertEqual(task.deliver("text", MAIN).status, "unknown")
        self.assertFalse(task.retry().retryable)
        self.cli.send.assert_called_once()
        self.insert.assert_not_called()

    def test_retry_stays_bound_to_original_thread(self):
        task = self.session()
        self.cli.send.side_effect = [BeforeSend("missing"), "started"]
        self.assertTrue(task.deliver("text", MAIN).retryable)
        self.focus.return_value = BROWSER  # A manual click takes focus away from T3.
        self.assertEqual(task.retry().status, "sent")
        self.assertEqual(self.cli.send.call_args_list[0], self.cli.send.call_args_list[1])

    def test_retry_never_targets_another_environment_or_reissues_after_cancel(self):
        for cancelled in (True, False):
            task = self.session()
            self.cli.send.side_effect = BeforeSend("missing")
            self.assertTrue(task.deliver("text", MAIN).retryable)
            if cancelled:
                task.cancelled.set()
            else:
                task.environment = lambda: "another"
            self.assertEqual(task.retry().status, "held")
            self.cli.send.assert_called_once()

    def test_plain_edit_side_chat_draft_and_direct_disabled_type_without_sending(self):
        for window in (SIDE, DRAFT, BROWSER, MAIN):
            with self.subTest(window=window):
                task = self.session(window, direct=window != MAIN)
                self.assertEqual(task.deliver("你好 👋", window).status, "inserted")
                task.deliver("duplicate", window)
                self.insert.assert_called_once_with("你好 👋", window.hwnd)
                self.cli.send.assert_not_called()

    def test_recheck_on_release_and_before_insert_or_send(self):
        for window in (SIDE, MAIN, DRAFT, BROWSER):
            for changed in (replace(window, editor_id=(31,)), replace(window, hwnd=10),
                            replace(window, pid=82), None):
                for edge in ("release", "after_asr", "dispatch"):
                    task = self.session(window)
                    if edge == "dispatch":
                        self.focus.side_effect = [window, changed]
                    elif edge == "after_asr":
                        self.focus.return_value = changed
                    self.assertEqual(task.deliver("hello", changed if edge == "release" else window).status, "held")
                    self.insert.assert_not_called()
                    self.cli.send.assert_not_called()

    def test_limit_is_copy_only_even_with_a_known_target(self):
        for window in MAIN, BROWSER, SIDE:
            task = self.session(window)
            receipt = task.deliver("keep", window, limited=True)
            self.assertIn("5 分钟", receipt.note)
            self.assertEqual(task.text, "keep")
            self.assertFalse(task.retry().retryable)
            self.insert.assert_not_called()
            self.cli.send.assert_not_called()

    def test_cancel_during_the_final_focus_check_avoids_typing(self):
        task = self.session(BROWSER)

        def cancelled(*_):
            task.cancelled.set()
            return BROWSER

        self.focus.side_effect = cancelled
        self.assertEqual(task.deliver("text", BROWSER).status, "held")
        self.insert.assert_not_called()

    def test_right_alt_only_toggles_once_per_press(self):
        actions = []
        toggle = RightAlt(actions.append)
        for state in [True, True, True, False, False, True, False]:
            toggle.transition(state)
        self.assertEqual(actions, ["toggle", "toggle"])
        key = RightAlt(actions.append, hold=True)
        for state in [True, True, False, False]:
            key.transition(state)
        self.assertEqual(actions[2:], ["start", "stop"])

    def test_indicator_matches_top_center_and_cannot_take_focus(self):
        app = QApplication.instance() or QApplication([])
        label = RecordingIndicator()
        self.addCleanup(label.close)
        with patch.object(time, "perf_counter", return_value=223.9):
            label.begin(100)
        app.processEvents()
        self.assertTrue(label.isVisible())
        self.assertIn("录音中", label.text())
        self.assertIn("02:03</b> / 05:00", label.text())
        self.assertIn("右 Alt 停止", label.text())
        self.assertTrue(label.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        self.assertTrue(label.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        self.assertTrue(label.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        area = app.primaryScreen().availableGeometry()
        self.assertEqual(label.y(), area.top() + 16)
        self.assertLessEqual(abs(label.geometry().center().x() - area.center().x()), 1)
        with patch.object(time, "perf_counter", return_value=400):
            label.refresh()
        self.assertFalse(label.isVisible())
        self.assertFalse(label.timer.isActive())
