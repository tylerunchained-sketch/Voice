import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from voice.background import Background
from voice.dictation_ui import DictationUI
from voice.t3_integration import BeforeSend, ForegroundWindow, Target
from voice.t3_replies import project_key


class Host(QWidget):
    def __init__(self, root):
        super().__init__()
        self.action = self.background = None
        self.settings = QSettings(str(root / "test.ini"), QSettings.Format.IniFormat)
        self.projects = {}
        self.hold = Mock()
        self.hold.isChecked.return_value = False
        self.hotkey = self.global_stop = self.narration = self.direct = Mock()
        self.direct.isChecked.return_value = True
        self.mute = self.asr = self.stop = self._read = self._notify = self.restart_bridge = Mock()
        self.service, self.remember = Mock(), Mock()
        self.dictation = DictationUI(self, self.service)

    def spec(self, kind):
        return {"name": "test"}

    def input_device(self):
        return None


class CoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.panel = Host(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.panel.close)
        self.ui = self.panel.dictation
        self.addCleanup(self.ui.close)
        self.window = ForegroundWindow(8, 19, "T3 Code.exe", "Chat", "t3code://app/#/local/chat", "main", (4, 1))
        self.enterContext(patch("voice.dictation_ui.read_foreground_window", return_value=self.window))
        self.enterContext(patch("voice.dictation_ui.local_environment_id", return_value="local"))
        self.client = self.enterContext(patch("voice.dictation_ui.CLI")).return_value
        self.client.send.return_value = "started"
        self.cursor = Future()
        self.cursor.set_result(self.window)
        self.enterContext(patch.object(self.ui, "_snapshot", return_value=self.cursor))

    def wait_for(self, condition):
        deadline = time.monotonic() + 4
        while not condition():
            self.app.processEvents()
            time.sleep(0.003)
            self.assertLess(time.monotonic(), deadline)

    def record(self, text="message", **fields):
        self.ui.gesture("toggle")
        item = self.ui.recording
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=item.key, text=text, **fields))
        return item

    def test_slow_timer_still_holds_a_late_release(self):
        self.ui.gesture("toggle")
        item = self.ui.recording
        item.started -= 301
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=item.key, text="limit"))
        self.wait_for(lambda: not self.ui.sessions)
        self.client.send.assert_not_called()
        self.assertIn("5 分钟", self.panel.remember.call_args.args[1])

    def test_only_one_terminal_delivery_even_if_worker_exits_after_dispatch(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        begun = threading.Event()

        def send(*args):
            begun.set()
            gate.wait(3)
            raise ValueError("unexpected exception after dispatch")

        self.client.send.side_effect = send
        item = self.record()
        self.assertTrue(begun.wait(2))
        for event in ("error", "partial", "stopped", "transcript"):
            self.ui.handle(dict(event=event, id=item.key, text="late"))
        self.assertIn(item.key, self.ui.sessions)
        self.assertEqual(item.text, "message")
        gate.set()
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(item.router.receipt.status, "unknown")
        self.panel.remember.assert_called_once_with("message", item.router.receipt.note)
        self.ui.retry()
        self.client.send.assert_called_once_with(Target(None, "chat"), "message")

    def test_no_late_gesture_or_completion_after_shutdown(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.client.send.side_effect = lambda *_: gate.wait(3)
        item = self.record()
        self.ui.close()
        self.ui.gesture("toggle")
        self.ui.retry()
        gate.set()
        self.ui._finish(item, Mock())
        self.assertFalse(self.ui.sessions)
        self.assertFalse(self.ui.indicator.isVisible())
        self.panel.remember.assert_not_called()
        self.panel.service.dictate.assert_called_once()

    def test_correction_failure_keeps_raw_text_and_never_autosends(self):
        self.panel.settings.setValue("dictation", '{"rules": "message = "}')
        with patch("voice.dictation_text.process", return_value=""):
            self.record()
            self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(self.panel.remember.call_args.args[0], "message")
        self.client.send.assert_not_called()

    def test_clicking_retry_twice_during_delivery_is_idempotent(self):
        self.client.send.side_effect = [BeforeSend("offline"), "queued"]
        item = self.record()
        self.wait_for(lambda: not self.ui.sessions)
        self.ui.retry()
        self.ui.retry()
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(item.router.receipt.status, "sent")
        self.assertEqual(self.client.send.call_count, 2)
        self.record(incomplete=True)
        self.assertEqual(self.client.send.call_count, 2)

    def background(self):
        self.enterContext(patch("voice.background.Shortcuts.start"))
        self.enterContext(patch("voice.background.QSystemTrayIcon.isSystemTrayAvailable", return_value=False))
        self.enterContext(patch("voice.background.T3ReplyWatcher.start"))
        self.panel.projects = {r"X:\Alpha": True}
        bg = self.panel.background = Background(self.panel)
        self.addCleanup(bg.close)
        bg.available = True
        return bg

    def test_inflight_narration_gui_handshake_handles_busy_clear_failure_and_timeout(self):
        bg = self.background()
        self.assertEqual(bg._offer("skipped", True)["status"], "skipped")
        self.panel._read = Mock(side_effect=ValueError("test"))
        self.assertEqual(bg._offer("failed", True)["status"], "failed")
        self.panel._read = Mock(side_effect=lambda text: setattr(self.panel, "action", "read"))
        self.assertEqual(bg._offer("accepted", True)["status"], "queued")
        bg.available = False
        self.assertEqual(bg._offer("busy", True)["status"], "busy")
        future = Future()
        old = bg.generation
        bg.clear()
        bg._read("stopped", old, future, (None, True))
        self.assertEqual(future.result()["status"], "cleared")
        bg.available = True
        with ThreadPoolExecutor(1) as pool:
            timed = pool.submit(bg._offer, "timeout", True)
            self.assertEqual(timed.result(1.5)["status"], "busy")
            self.app.processEvents()
        self.panel._read.assert_called_once_with("accepted")

    def test_changing_another_project_preserves_pending_baselines(self):
        bg = self.background()
        watcher = bg.watcher
        watcher.observe(r"X:\Alpha", [])
        self.panel.projects[r"X:\Beta"] = True
        bg.configure()
        self.assertIs(bg.watcher, watcher)
        self.assertIn(project_key(r"X:\Alpha"), watcher._baselined)
        del self.panel.projects[r"X:\Alpha"]
        bg.configure()
        self.assertIs(bg.watcher, watcher)
        self.assertEqual(bg._offer("removed", True, project_key(r"X:\Alpha"))["status"], "cleared")
        self.panel._read.assert_not_called()

    def test_right_alt_requests_silence_before_microphone_open(self):
        self.panel.action = "read"
        self.panel.background = Mock()
        self.ui.gesture("toggle")
        self.panel.background.clear.assert_called_once()
        self.assertEqual([call[0] for call in self.panel.service.method_calls], ["stop", "dictate"])
        self.ui.gesture("toggle")
        self.panel.service.end_dictation.assert_called_once()
