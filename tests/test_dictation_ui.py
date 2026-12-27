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
        self.mute = self.asr = self.tts = self.stop = self._read = self._notify = self.restart_bridge = Mock()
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

    def test_right_alt_does_not_reload_the_decoder_during_an_explicit_unload(self):
        messages = []
        self.ui.notice.connect(messages.append)
        self.panel.action = "unload"
        self.panel._loading_kind = "asr"
        self.ui.gesture("toggle")
        self.panel.service.dictate.assert_not_called()
        self.assertIsNone(self.ui.recording)
        self.assertIn("正在卸载", messages[-1])
        self.panel._loading_kind = "tts"
        self.ui.gesture("toggle")
        self.panel.service.dictate.assert_called_once()
        self.assertIsNotNone(self.ui.recording)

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

    def test_overlapping_second_recording_never_hides_previous_transcript_or_notice(self):
        from PySide6.QtCore import Qt

        updates, notices = [], []
        self.ui.update.connect(lambda text, note, retry: updates.append((text, note, retry)))
        self.ui.notice.connect(notices.append)

        # First long recording stops while ASR is still decoding; focus moves away before delivery.
        self.ui.gesture("toggle")
        first = self.ui.recording
        self.ui.gesture("toggle")
        self.assertFalse(self.ui.indicator.isVisible())
        self.assertTrue(self.ui.processing.isVisible())
        self.assertTrue(self.ui.processing.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        self.assertTrue(self.ui.processing.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        self.assertTrue(self.ui.processing.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))

        # User starts a second short recording ("测试测试") before first finishes decoding.
        self.ui.gesture("toggle")
        second = self.ui.recording
        self.assertFalse(self.ui.processing.isVisible())
        self.assertTrue(self.ui.indicator.isVisible())

        # First finishes decoding while second is active; focus changed so first is held.
        other = ForegroundWindow(99, 99, "Voice.exe", "Voice", editor_id=(9,))
        with patch("voice.dictation_ui.read_foreground_window", return_value=other):
            self.ui.handle(dict(event="transcript", id=first.key, text="第一段很长的转录内容"))
            self.wait_for(lambda: first.key not in self.ui.sessions)

        self.assertTrue(any(text == "第一段很长的转录内容" for text, _, _ in updates))
        self.assertTrue(any("历史" in msg for msg in notices))
        self.assertEqual(self.panel.remember.call_args_list[0].args[0], "第一段很长的转录内容")

        # Second finishes and delivers; its status note reminds the user that first is preserved in History.
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=second.key, text="测试测试"))
        self.wait_for(lambda: not self.ui.sessions)
        self.assertFalse(self.ui.processing.isVisible())
        self.assertEqual(updates[-1][0], "测试测试")
        self.assertIn("历史", updates[-1][1])
        self.assertEqual([call.args[0] for call in self.panel.remember.call_args_list],
                         ["第一段很长的转录内容", "测试测试"])

    def test_overlapping_previous_error_without_text_still_notifies(self):
        notices = []
        self.ui.notice.connect(notices.append)
        self.ui.gesture("toggle")
        first = self.ui.recording
        self.ui.gesture("toggle")
        self.ui.gesture("toggle")
        second = self.ui.recording
        self.ui.handle(dict(event="error", id=first.key, text="Qwen3-Omni-30B 转录失败，请重试。"))
        self.assertTrue(any("Qwen3-Omni-30B" in msg for msg in notices))
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=second.key, text="测试测试"))
        self.wait_for(lambda: not self.ui.sessions)

    def test_dictation_log_records_diagnostics_without_transcript_text(self):
        import json

        secret = "绝密私人转录正文不应落盘"
        err_secret = "Bearer_SECRET_TOKEN_12345"
        other = ForegroundWindow(99, 99, "Voice.exe", "Voice", editor_id=(9,))
        with patch("voice.dictation_ui.read_foreground_window", return_value=other):
            self.record(secret)
            self.wait_for(lambda: not self.ui.sessions)
        self.ui.gesture("toggle")
        failed = self.ui.recording
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="error", id=failed.key, text=f"异常包含 {err_secret}"))
        self.assertIsNotNone(self.ui.log.path)
        self.assertTrue(self.ui.log.path.is_file())
        raw = self.ui.log.path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn(err_secret, raw)
        records = [json.loads(line) for line in raw.splitlines()]
        events = [entry["event"] for entry in records]
        for expected in ("gesture_start", "release", "transcript", "deliver_result", "finish", "runtime_terminal"):
            self.assertIn(expected, events)
        deliver = next(entry for entry in records if entry["event"] == "deliver_result")
        self.assertEqual(deliver["status"], "held")
        self.assertEqual(deliver["focus_fail"], "dispatch_mismatch")
        self.assertEqual(deliver["text_len"], len(secret))
        self.assertEqual(deliver["start_proc"], "t3")
        self.assertEqual(deliver["current_proc"], "other")
        self.assertNotIn("Voice.exe", raw)
        self.assertNotIn("T3 Code.exe", raw)

    def test_rotated_diagnostics_do_not_retain_custom_names_or_exception_objects(self):
        import json
        log = self.ui.log
        with patch("voice.dictation_log.MAX_BYTES", 1):
            for index in range(3):
                log.record("gesture_start", pending=index, asr="private-plugin", start_proc="private-app.exe",
                           reason=ValueError("private-message"), transcript="private-text")
        for path, index in ((log.path, 2), (log.path.with_suffix(".log.1"), 1)):
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("private", raw)
            entry = json.loads(raw)
            self.assertEqual(entry["pending"], index)
            self.assertEqual(entry["asr"], "plugin")
            self.assertEqual(entry["start_proc"], "other")
        self.assertEqual(len(list(log.path.parent.iterdir())), 2)

    def test_retrying_previous_session_does_not_steal_latest_from_new_recording(self):
        updates, notices = [], []
        self.ui.update.connect(lambda text, note, retry: updates.append((text, note, retry)))
        self.ui.notice.connect(notices.append)
        self.client.send.side_effect = [BeforeSend("offline"), "started", "queued"]

        # Session A fails with retryable BeforeSend.
        first = self.record("第一条失败内容")
        self.wait_for(lambda: not self.ui.sessions)
        self.assertIs(self.ui._retry_item, first)

        # User starts Session B, then clicks Retry on A while B is still recording.
        self.ui.gesture("toggle")
        second = self.ui.recording
        self.ui.retry()
        self.assertIs(self.ui.latest, second)
        self.wait_for(lambda: first.key not in self.ui.sessions)
        self.assertIs(self.ui.latest, second)

        # Session B finishes and must still own "最近转录".
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=second.key, text="第二条新录音"))
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(updates[-1][0], "第二条新录音")
        self.assertIn("已排队发往 T3", updates[-1][1])

        # Also verify retrying A while B finishes first never overwrites B's display.
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.client.send.side_effect = [BeforeSend("offline"), lambda *_: (gate.wait(2), "started")[1]]
        third = self.record("第三条重试")
        self.wait_for(lambda: not self.ui.sessions)
        self.ui.gesture("toggle")
        fourth = self.ui.recording
        self.ui.retry()
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=fourth.key, text="第四条丢帧", incomplete=True))
        self.assertEqual(updates[-1][0], "第四条丢帧")
        gate.set()
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(updates[-1][0], "第四条丢帧")
        self.assertTrue(any("上一条重试结果" in msg for msg in notices))

    def test_cached_partial_preserved_when_worker_error_omits_partial(self):
        self.ui.gesture("toggle")
        item = self.ui.recording
        self.ui.handle(dict(event="partial", id=item.key, text="已解码的前两段"))
        self.ui.handle(dict(event="error", id=item.key, text="录音进程已退出，请检查设备和识别引擎。"))
        self.assertEqual(self.panel.remember.call_args.args[0], "已解码的前两段")

    def test_late_held_notice_does_not_leak_to_unrelated_future_recording(self):
        updates = []
        self.ui.update.connect(lambda text, note, retry: updates.append((text, note, retry)))
        self.ui.gesture("toggle")
        first = self.ui.recording
        self.ui.gesture("toggle")
        self.ui.gesture("toggle")
        second = self.ui.recording
        self.ui.gesture("toggle")
        # Second completes via incomplete (sync) before first finishes decoding.
        self.ui.handle(dict(event="transcript", id=second.key, text="第二条", incomplete=True))
        other = ForegroundWindow(99, 99, "Voice.exe", "Voice", editor_id=(9,))
        with patch("voice.dictation_ui.read_foreground_window", return_value=other):
            self.ui.handle(dict(event="transcript", id=first.key, text="迟到的第一条"))
            self.wait_for(lambda: not self.ui.sessions)
        # Third unrelated recording must NOT inherit a stale unseen-held reminder.
        self.record("第三条无关录音")
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(updates[-1][0], "第三条无关录音")
        self.assertNotIn("历史", updates[-1][1])

    def test_retry_does_not_overwrite_new_session_partial_and_clears_superseded_held(self):
        updates, notices = [], []
        self.ui.update.connect(lambda text, note, retry: updates.append((text, note, retry)))
        self.ui.notice.connect(notices.append)
        self.panel.update_recent = Mock()
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.client.send.side_effect = [
            BeforeSend("offline"),
            lambda *_: (gate.wait(2), "started")[1],
            "queued",
        ]

        # A fails while B is already started -> A marks B.superseded_held.
        self.ui.gesture("toggle")
        first = self.ui.recording
        self.ui.gesture("toggle")
        self.ui.gesture("toggle")
        second = self.ui.recording
        self.ui.handle(dict(event="transcript", id=first.key, text="第一条重发"))
        self.wait_for(lambda: first.key not in self.ui.sessions)
        self.assertIn(first.key, second.superseded_held)

        # User clicks Retry on A, then B emits partial text before A's retry returns.
        self.ui.retry()
        self.ui.handle(dict(event="partial", id=second.key, text="第二条前段"))
        self.assertEqual(updates[-1][0], "第二条前段")
        gate.set()
        self.wait_for(lambda: first.key not in self.ui.sessions)

        # A's retry must NOT overwrite B's partial display, must clear superseded_held, and update history.
        self.assertEqual(updates[-1][0], "第二条前段")
        self.assertNotIn(first.key, second.superseded_held)
        self.panel.update_recent.assert_called_once_with(first.key, "已发往 T3")
        self.assertTrue(any("上一条重试结果" in msg for msg in notices))

        # When B finishes, it must NOT falsely warn that A was left undelivered in history.
        self.ui.gesture("toggle")
        self.ui.handle(dict(event="transcript", id=second.key, text="第二条全文"))
        self.wait_for(lambda: not self.ui.sessions)
        self.assertEqual(updates[-1][0], "第二条全文")
        self.assertNotIn("历史", updates[-1][1])
