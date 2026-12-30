"""Temporary INI, random Windows objects, no desktop hooks, audio or external services."""
from concurrent.futures import Future
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QLockFile, QSettings
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication, QDialog

from voice import control, desktop, lifecycle, settings_cli


# Exercise the real Qt loop, pipe, profile lock, background entry and clean exit.
_CHILD = """
import os, sys
from pathlib import Path
from PySide6.QtCore import QSettings, QTimer
from voice import desktop, win_process
path, key, mode = sys.argv[1:4]
sys.argv[1:] = sys.argv[4:]
win_process.SingleInstance.for_profile = lambda profile: win_process.SingleInstance(key, key + '_event')
desktop.configuration.user_settings = lambda: QSettings(path, QSettings.Format.IniFormat)
desktop._tray_available = lambda *args: mode != 'no_tray'
desktop.QMessageBox.information = lambda *args: sys.exit(91)
def enable(self):
    self._tts_unloaded = os.environ.pop("VOICE_START_WITHOUT_TTS", "") == "1"
    self.service.lifecycle_state = lambda: dict(blockers=[], channel_state="idle")
    attempts = 0
    def check(callback):
        nonlocal attempts
        attempts += 1
        if mode == "disconnect":
            QTimer.singleShot(100, lambda: callback([]))
        else:
            callback(["channel_busy"] if mode == "busy" and attempts <= 2 else [])
    self.service.request_idle_exit = check
    self.service.finish_idle_exit = lambda ok: Path(path+".finished").write_text(str(ok))
    self.service.when_idle_exited = lambda done: QTimer.singleShot(1200, done) if mode == "slow" else done()
    QTimer.singleShot(20000, desktop.QApplication.quit)
desktop.VoicePanel.enable_desktop = enable
raise SystemExit(desktop.main())
"""


class LifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "测试 目录"
        self.root.mkdir()
        self.prefs = QSettings(str(self.root / "test.ini"), QSettings.Format.IniFormat)
        self.prefs.setValue("tts", "windows")
        self.prefs.setValue("preload_tts", True)
        self.prefs.sync()
        self.key = "Local\\Voice_test_" + uuid.uuid4().hex
        self.mode = "normal"
        self.children = []
        self.addCleanup(self.cleanup_children)
        popen = subprocess.Popen

        def isolated(command, **kwargs):
            self.assertEqual(command[-3:], ["-m", "voice", "--background"])
            child = popen([sys.executable, "-B", "-X", "utf8", "-c", _CHILD,
                           self.prefs.fileName(), self.key, self.mode, "--background"], **kwargs)
            self.children.append(child)
            return child

        self.enterContext(patch("voice.lifecycle.subprocess.Popen", isolated))

    def cleanup_children(self):
        for child in self.children:
            if child.poll() is None:
                # The isolated GUI also has a watchdog if the protocol under test fails.
                with patch.object(lifecycle, "EXIT_TIMEOUT", 2):
                    try:
                        self.call("stop")
                    except OSError:
                        pass
            child.wait(timeout=22)

    def call(self, *args):
        return settings_cli.execute(self.prefs, settings_cli._parser().parse_args(["app", *args]))

    def test_offline_start_idempotent_restart_stop_and_stale_protection(self):
        before = Path(self.prefs.fileName()).read_bytes()
        self.assertFalse(self.call("status")["running"])
        self.assertFalse(self.call("stop")["changed"])
        self.assertFalse(self.call("restart", "--dry-run")["changed"])
        self.assertFalse(self.children)
        first = self.call("start", "--without-tts")
        self.assertTrue(first["running"], first)
        self.assertFalse(first["panel_visible"])
        self.assertTrue(first["tts"]["unloaded"])
        self.assertEqual(first["version"], lifecycle.version())
        self.assertEqual(self.call("start")["instance"], first["instance"])
        self.assertEqual(len(self.children), 1)
        for action in ("stop", "restart"):
            result = self.call(action, "--dry-run", "--instance", first["instance"])
            self.assertFalse(result["changed"])
            self.assertNotIn("error", result)
        second = self.call("restart", "--instance", first["instance"])
        self.assertTrue(second["running"], second)
        self.assertNotEqual(first["instance"], second["instance"])
        self.assertTrue(second["tts"]["unloaded"])
        self.assertEqual(self.call("stop", "--instance", first["instance"])["error"], "instance_changed")
        self.assertFalse(self.call("status")["panel_visible"])
        self.assertFalse(self.call("stop", "--instance", second["instance"])["running"])
        self.assertFalse(self.call("status")["running"])
        self.assertEqual(Path(self.prefs.fileName()).read_bytes(), before)
        self.assertTrue(all(p.wait(2) == 0 for p in self.children))

    def test_no_tray_and_simultaneous_controllers(self):
        self.mode = "no_tray"
        self.assertEqual(self.call("start")["error"], "no_tray")
        lock = QLockFile(self.prefs.fileName() + ".lifecycle")
        self.assertTrue(lock.tryLock(0))
        try:
            self.assertEqual(self.call("start")["error"], "operation_in_progress")
            self.assertFalse(self.call("status")["running"])
        finally:
            lock.unlock()
        self.assertEqual(len(self.children), 1)

    def test_silent_start_never_signals_raise_or_opens_a_dialog(self):
        with patch("voice.win_process.SingleInstance.for_profile") as factory, \
                patch("voice.desktop.QMessageBox.information") as message:
            instance = factory.return_value.__enter__.return_value
            instance.primary = False
            instance.raise_event_present = True
            self.assertEqual(desktop._run(True), 10)
            instance.request_raise.assert_not_called()
            message.assert_not_called()
            self.assertEqual(desktop._run(False), 0)
            instance.request_raise.assert_called_once()

    def test_cli_private_errors_and_wait_until_idle(self):
        def cli(*args):
            output = BytesIO()
            with patch("sys.stdout", buffer=output), patch.dict(os.environ):
                code = settings_cli.main(["app", *args], settings=self.prefs)
            data = json.loads(output.getvalue())
            self.assertEqual(code, 0 if data["ok"] else 1)
            self.assertNotIn("private", str(data))
            return data

        self.assertEqual(cli("stop", "--wait-idle", "private")["error"], "invalid_arguments")
        self.prefs.setValue("asr", "private text")
        self.assertEqual(cli("status")["asr"]["engine"], "")
        self.mode = "busy"
        instance = cli("start")["instance"]
        blocked = cli("stop", "--instance", instance)
        self.assertEqual(blocked["error"], "busy")
        self.assertEqual(blocked["blockers"], ["channel_busy"])
        self.assertFalse(blocked["changed"])
        self.assertTrue(cli("stop", "--wait-idle", "2", "--instance", instance)["changed"])

    def test_restart_cannot_silently_drop_temporary_credentials(self):
        _, panel = self.panel()
        panel.channel.setCurrentIndex(panel.channel.findData("discord"))
        with patch.object(desktop, "_tray_available", return_value=True), \
                patch.dict(os.environ, VOICE_DISCORD_TOKEN="fixture"):
            self.assertEqual(panel.restart_error(), "temporary_credentials")
            self.prefs.setValue("options/channel/discord", json.dumps(dict(token_file="example.env")))
            self.assertIsNone(panel.restart_error())

    def test_old_panel_and_other_install_are_never_sent_an_exit_request(self):
        with patch.object(lifecycle, "_send", return_value=dict(running=True, sessions={"private": 1})) as send:
            with control.ControllerHost(self.prefs):
                self.assertEqual(self.call("restart")["error"], "unsupported")
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1]["action"], "status")
            self.assertEqual(send.call_args.args[1]["lifecycle"], "status")
        first = self.call("start")
        with patch.object(lifecycle, "ROOT", self.root):
            for action in ("start", "stop", "restart", "status"):
                self.assertEqual(self.call(action)["error"], "other_installation")
        self.assertEqual(self.call("status")["instance"], first["instance"])
        self.call("stop")

    def test_disconnected_client_cannot_leave_a_pending_shutdown(self):
        self.mode = "disconnect"
        state = self.call("start")
        socket = QLocalSocket()
        socket.connectToServer(control._address(self.prefs).read_text())
        self.assertTrue(socket.waitForConnected(1000))
        request = dict(action="status", lifecycle="stop", deadline=time.monotonic() + 3,
                       owner=lifecycle.owner_id(self.prefs), instance=state["instance"], dry_run=False)
        socket.write(json.dumps(request).encode() + b"\n")
        self.assertTrue(socket.waitForReadyRead(2000))
        self.assertIn("confirm", json.loads(bytes(socket.readLine())))
        socket.abort()
        self.assertEqual(self.call("status")["instance"], state["instance"])
        self.assertEqual(Path(self.prefs.fileName() + ".finished").read_text(), "False")
        self.assertFalse(self.call("stop")["running"])

    def test_controller_timeout_keeps_closing_instance_addressable_without_relaunch(self):
        self.mode = "slow"
        first = self.call("start")
        with patch.object(lifecycle, "EXIT_TIMEOUT", 0):
            self.assertEqual(self.call("restart")["error"], "exit_timeout")
        state = self.call("status")
        self.assertEqual(state["instance"], first["instance"])
        self.assertEqual(state["blockers"], ["closing"])
        self.assertFalse(state["panel_visible"])
        for operation in ("start", "restart", "stop"):
            self.assertEqual(self.call(operation)["error"], "busy")
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.children[0].wait(4), 0)
        self.assertFalse(self.call("status")["running"])

    def test_deadline_and_instance_are_bound_across_wait_and_exit_verification(self):
        for seconds in ("-1", "301"):
            self.assertEqual(self.call("stop", "--wait-idle", seconds)["error"], "invalid_arguments")
        state = dict(instance="seen", running=True, busy=True, blockers=["dictation"], endpoint="test")
        with patch.object(lifecycle, "_query", side_effect=[state, dict(state, instance="other")]), \
                patch.object(lifecycle, "_pin", return_value=[]), patch.object(lifecycle, "_rpc") as rpc, \
                patch.object(lifecycle.time, "sleep"):
            self.assertEqual(self.call("restart", "--wait-idle", "1")["error"], "instance_changed")
            rpc.assert_not_called()
        state["busy"] = False
        with patch.object(lifecycle, "_query", return_value=state), patch.object(lifecycle, "_pin", return_value=[1]), \
                patch.object(lifecycle, "_rpc", return_value=state), \
                patch.object(lifecycle._winapi, "WaitForSingleObject", return_value=lifecycle._winapi.WAIT_TIMEOUT):
            self.assertEqual(self.call("restart")["error"], "exit_timeout")
        self.assertFalse(self.children)

    def panel(self):
        host = self.enterContext(control.ControllerHost(self.prefs))
        p = host.panel = desktop.VoicePanel(self.prefs)
        p.service.lifecycle_state = lambda: dict(channel_state="idle", blockers=[])
        self.addCleanup(p.shutdown)
        return host, p

    def test_gui_rechecks_after_service_callback_and_omits_private_drafts(self):
        host, p = self.panel()
        request = dict(action="status", lifecycle="stop", owner=host.owner, deadline=time.monotonic() + 3,
                       instance=p.control_id, dry_run=False)
        peer = Mock()
        peer.state.return_value = QLocalSocket.LocalSocketState.ConnectedState
        p.service.request_idle_exit = Mock()
        p.service.finish_idle_exit = Mock()
        with patch.object(host, "_reply") as reply:
            host._lifecycle(peer, request)
            p.question.setPlainText("private input")
            p._channel_state = "private account"
            p.service.request_idle_exit.call_args.args[0]([])
            result = reply.call_args.args[1]["result"]
            self.assertIn("draft", result["blockers"])
            self.assertNotIn("private", json.dumps(result))
            self.assertFalse(p._closed)
            p.service.finish_idle_exit.assert_called_once_with(False)
            p.question.clear()
            p.service.request_idle_exit.reset_mock()
            host._lifecycle(peer, request)
            p.service.request_idle_exit.call_args.args[0](["channel_busy"])
            self.assertIn("channel_busy", reply.call_args.args[1]["result"]["blockers"])
            self.assertFalse(p._closed)
            host._lifecycle(peer, request)
            host.address.write_text("voice-config-" + uuid.uuid4().hex)
            p.service.request_idle_exit.call_args.args[0]([])
            peer.write.assert_not_called()
            p.service.finish_idle_exit.assert_called_with(False)
            self.assertFalse(p._closed)

    def test_parked_t3_speech_only_blocks_while_playable_or_being_submitted(self):
        from voice.t3_replies import T3ReplyWatcher

        _, panel = self.panel()
        watcher = T3ReplyWatcher(lambda: (), narrate=lambda: False, speak=Mock(), ready=lambda: False)
        watcher._queue(None, "private reply", True)
        with patch.object(panel, "background", Mock(watcher=watcher)):
            self.assertIn("playback", panel.lifecycle_blockers())
            with patch.object(panel.mute, "isChecked", return_value=True):
                self.assertNotIn("playback", panel.lifecycle_blockers())
            with patch.object(panel, "_tts_unloaded", True):
                self.assertNotIn("playback", panel.lifecycle_blockers())
                watcher._offering = True
                self.assertIn("playback", panel.lifecycle_blockers())
                watcher._offering = False
            self.assertIn("playback", panel.lifecycle_blockers())
            self.assertEqual(len(watcher._pending), 1)

    def test_deadline_during_final_status_query_preserves_last_busy_result(self):
        state = dict(lifecycle._offline(self.prefs), instance="current", running=True, busy=True,
                     blockers=["recording"], recording=True)
        clock = Mock()
        clock.monotonic.return_value = 0

        def query(settings, owner, deadline):
            if deadline <= 1:
                clock.monotonic.return_value = deadline
                raise OSError("status read timed out")
            return state

        with patch.object(lifecycle, "time", clock), patch.object(lifecycle, "_query", side_effect=query), \
                patch.object(lifecycle, "_rpc") as rpc:
            outcome = self.call("stop", "--dry-run", "--wait-idle", "1")
        self.assertEqual(outcome["error"], "busy")
        self.assertEqual(outcome["blockers"], ["recording"])
        self.assertEqual(outcome["instance"], "current")
        rpc.assert_not_called()

    def test_start_reports_launcher_exit_after_early_pipe_close(self):
        for code, expected in ((12, "no_tray"), (14, "start_timeout"), (1, "start_failed")):
            proc = Mock()
            proc.wait.side_effect = [subprocess.TimeoutExpired("Voice", .12), code]
            proc.poll.return_value = code
            with self.subTest(code=code), patch.object(lifecycle.subprocess, "Popen", return_value=proc), \
                    patch.object(lifecycle, "_query", side_effect=[dict(running=False, blockers=[]),
                                                                 OSError("early disconnect")]):
                self.assertEqual(self.call("start")["error"], expected)

    def test_busy_controls_pending_delivery_and_model_states(self):
        host, p = self.panel()
        self.assertFalse(host._snapshot()["busy"])
        future = p.dictation._last_delivery = Future()
        p.dictation.cancel()
        self.assertIn("dictation", p.lifecycle_blockers())
        future.set_result(None)
        self.assertFalse(p.lifecycle_blockers())
        with patch.object(p.dictation, "_has_retryable", return_value=True):
            self.assertIn("retry", p.lifecycle_blockers())
        for field, value in (("_outbox", ["private"]), ("_typed", "private"), ("_posting", ("id", "private")),
                             ("_preview", "private"), ("_pending_model", "private"), ("_editing_groups", {"private"}),
                             ("_addon_windows", {"private": 1}), ("action", "live"), ("_speech", "private")):
            with self.subTest(field=field), patch.object(p, field, value):
                self.assertTrue(host._snapshot()["busy"])
                self.assertNotIn("private", json.dumps(host._snapshot()))
        p.text.setPlainText("draft")
        self.assertIn("draft", p.lifecycle_blockers())
        p.text.clear()
        p.agent_choices._drafts[None] = "private"
        self.assertIn("model_edit", p.lifecycle_blockers())
        p.agent_choices._drafts.clear()
        dialog = QDialog(p)
        dialog.show()
        self.assertIn("editing", p.lifecycle_blockers())
        dialog.close()
        with patch.object(p.service, "preload"):
            p._preload()
        self.assertEqual(host._snapshot()["tts"]["state"], "loading")
        p._prepared(dict(kind="tts", event="done"))
        self.assertEqual(host._snapshot()["tts"]["state"], "ready")
        p._model_status(dict(kind="tts", engine="windows", state="sleeping"))
        self.assertEqual(host._snapshot()["tts"]["state"], "sleeping")
        p._tts_unloaded = True
        self.assertEqual(host._snapshot()["tts"]["state"], "unloaded")


if __name__ == "__main__":
    unittest.main()
