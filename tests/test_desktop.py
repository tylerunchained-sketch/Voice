import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from concurrent.futures import Future
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from voice.audio import wav_bytes
from voice.desktop import VoicePanel, apply_app_theme
from voice.hotkeys import RightAlt
from voice.preferences import OptionsDialog, option_key
from voice.t3_integration import ForegroundWindow


def resolve(value):
    future = Future()
    future.set_result(value)
    return future


class DesktopIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_app_theme(cls.app)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "ui.ini"), QSettings.Format.IniFormat)
        self.settings.setValue("asr", "qwen3_asr")
        self.settings.setValue("direct", True)
        self.panel = VoicePanel(self.settings)
        self.addCleanup(self.panel.shutdown)
        self.addCleanup(self.panel.close)
        self.panel.show()
        self.app.processEvents()

    def wait_for(self, condition, timeout=10):
        deadline = time.monotonic() + timeout
        while not condition():
            self.app.processEvents()
            time.sleep(0.005)
            self.assertLess(time.monotonic(), deadline, self.panel.notice.text())

    def test_film_settings_preserve_other_companion_fields_and_cancel(self):
        from voice.afterimage_ui import FilmLibrary

        key = option_key("extension", "companion")
        options = dict(enabled=True, name="小舟", reading=True)
        self.settings.setValue(key, json.dumps(options))
        with patch.object(FilmLibrary, "run"), patch.object(FilmLibrary, "exec", return_value=0):
            self.panel._films()
        self.assertEqual(json.loads(self.settings.value(key)), options)
        with patch("voice.afterimage_ui.FilmLibrary") as dialog:
            dialog.return_value.exec.return_value = 1
            dialog.return_value.changes = dict(afterimage=True, afterimage_program="E:/Afterimage-CLI.exe")
            self.panel._films()
        self.assertEqual(json.loads(self.settings.value(key)), {**options, **dialog.return_value.changes})

    def test_folder_detection_runs_outside_panel_and_does_not_replace_voice_or_tuning(self):
        from voice.breeze import Breeze
        folder = self.root / "本地 引擎"
        for rel in ("models/breeze-1.gguf", "models/breeze-2.gguf",
                    "runtime/portable/breeze-server.exe", "recording.wav"):
            file = folder / rel
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_bytes(b"test")
        original = dict(ref_audio="my.wav", ref_text="你好", top_k=31, temperature=.72, seed=11,
                        model="earlier.gguf", external=True)
        dialog = OptionsDialog(self.panel, "tts", "breeze", original, schema=Breeze.fields())
        self.addCleanup(dialog.reject)
        dialog.show()
        self.app.processEvents()
        before = dialog.options()
        self.assertTrue(dialog.auto_fill.isEnabled())

        with patch("voice.preferences.QFileDialog.getExistingDirectory", return_value=str(folder)), \
                patch("voice.preferences.QInputDialog.getItem", return_value=("", False)):
            dialog.auto_fill.click()
            self.assertFalse(dialog.save.isEnabled())
            self.wait_for(lambda: dialog.scanner is None)
            self.assertEqual(before, dialog.options())
            self.assertIn("取消", dialog.hint.text())
        choice = str(folder / "models/breeze-2.gguf")
        with patch("voice.preferences.QFileDialog.getExistingDirectory", return_value=str(folder)), \
                patch("voice.preferences.QInputDialog.getItem", return_value=(choice, True)):
            dialog.auto_fill.click()
            self.wait_for(lambda: dialog.scanner is None)
        self.assertTrue(dialog.test.isEnabled())
        self.assertEqual(dialog.options(), dict(before, root=str(folder), model=choice, external=False,
                         executable=str(folder / "runtime/portable/breeze-server.exe")))
        self.assertFalse(self.settings.contains(option_key("tts","breeze")))

    def test_automatic_model_fields_replace_stale_weights_but_keep_the_users_vocabulary(self):
        from voice.model_discovery import discover
        from voice.qwen_asr import QwenRecognizer
        model = self.root / "voice"
        for path in ("conv_frontend.onnx", "encoder.onnx", "decoder.onnx", "tokenizer/vocab.json",
                     "tokenizer/merges.txt", "tokenizer/tokenizer_config.json"):
            target = model / path
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(b"test")
        before = dict(model="another", backend="gguf", provider="DML", gguf_python="python-old.exe",
                      vocabulary="航海", threads=3)
        dlg = OptionsDialog(self.panel, "asr", "qwen3_asr", before, schema=QwenRecognizer.fields())
        self.addCleanup(dlg.reject)
        dlg._fill_layout(discover(self.root))
        after = dlg.options()
        self.assertEqual((after["model"], after["backend"], after["provider"]), (str(model), "onnx", "cpu"))
        self.assertEqual(after["encoder"], str(model / "encoder.onnx"))
        self.assertEqual((after["gguf_python"], after["vocabulary"], after["threads"]), ("", "航海", 3))

    def test_grouped_dialog_preserves_all_cli_fields_when_switching_sections(self):
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from voice.configuration import schema
        for kind, name in (("tts", "breeze"), ("asr", "omni_30b"), ("asr", "qwen3_asr"), ("channel", "discord")):
            specs = schema(kind + "." + name)
            with self.subTest(group=name):
                dlg = OptionsDialog(self.panel, kind, name, {}, schema=list(specs.values()))
                try:
                    dlg.show()
                    self.app.processEvents()
                    self.assertTrue(dlg.tabs)
                    if name != "discord":
                        self.assertTrue(dlg.auto_fill.isVisible())
                    seen = set()
                    for key, tab in dlg.tabs.buttons.items():
                        tab.click()
                        self.app.processEvents()
                        self.assertTrue(tab.isChecked())
                        self.assertEqual(dlg.scroll.horizontalScrollBar().maximum(), 0)
                        seen.update(k for k, field in dlg.fields.items() if field.isVisible())
                    self.assertEqual(seen, specs.keys())
                    self.assertEqual(dlg.options(), {key: spec["default"] for key, spec in specs.items()})
                    if name == "breeze":
                        dlg.tabs.buttons["调音"].click()
                        field = dlg.fields["top_k"]
                        dlg.sample.setFocus()
                        self.app.processEvents()
                        event = QWheelEvent(QPointF(4, 4), QPointF(4, 4), QPoint(), QPoint(0, -120),
                                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                            Qt.ScrollPhase.NoScrollPhase, False)
                        QApplication.sendEvent(field, event)
                        self.assertEqual(field.value(), 50)
                        field.setValue(38)
                        dlg.tabs.buttons["音色"].click()
                        self.assertEqual(dlg.options()["top_k"], 38)
                        self.assertFalse(dlg.auto_fill.isVisible())
                finally:
                    dlg.reject()

    def test_bad_service_ports_never_preview_or_save_then_can_be_corrected(self):
        from voice.breeze import Breeze

        dlg = OptionsDialog(self.panel, "tts", "breeze", {}, schema=Breeze.fields())
        self.addCleanup(dlg.close)
        dlg.fields["ws_port"].setValue(dlg.fields["port"].value())
        dlg._preview()
        self.assertNotEqual(dlg.result(), dlg.DialogCode.Accepted)
        self.assertFalse(dlg.preview)
        self.assertIn("端口", dlg.hint.text())
        dlg.fields["ws_port"].setValue(0)
        dlg.accept()
        self.assertEqual(dlg.result(), dlg.DialogCode.Accepted)

    def test_tray_hidden_right_alt_completion_and_five_minute_hold(self):
        panel = self.panel
        panel.hide()
        window = ForegroundWindow(7, 9, "T3 Code.exe", "Test", "t3code://app/#/local/example", "main", (6,))
        cli = Mock()
        cli.send.return_value = "started"
        with patch.object(panel.dictation, "_snapshot", return_value=resolve(window)), \
                patch.object(panel.service, "dictate"), patch.object(panel.service, "end_dictation") as stop, \
                patch("voice.dictation_ui.read_foreground_window", return_value=window), \
                patch("voice.dictation_ui.local_environment_id", return_value="local"), \
                patch("voice.dictation_ui.CLI", return_value=cli), patch("voice.dictation.type_unicode") as insert:
            key = RightAlt(panel.dictation.gesture)
            for limited in (False, True):
                key.transition(True)
                key.transition(True)
                key.transition(False)
                task = panel.dictation.recording
                self.assertTrue(panel.dictation.indicator.isVisible())
                self.assertFalse(panel.isVisible())
                if limited:
                    panel.dictation.timer.timeout.emit()
                else:
                    key.transition(True)
                    key.transition(False)
                stop.assert_called_with(task.key, limited=limited)
                self.assertFalse(panel.dictation.indicator.isVisible())
                self.assertFalse(panel.isVisible())
                for _ in range(2):
                    panel.service.result.emit(dict(id=task.key, event="transcript", text="test", limited=limited))
                self.wait_for(lambda: not panel.dictation.sessions)
                self.assertEqual(panel.transcript.toPlainText(), "test")
                self.assertIn("5 分钟" if limited else "已发往 T3", panel.transcript_note.text())
            cli.send.assert_called_once()
            insert.assert_not_called()

    def test_discord_startup_uses_saved_channel_once_per_launch(self):
        self.assertFalse(self.panel.auto_connect_discord.isChecked())
        self.panel.auto_connect_discord.click()
        self.settings.setValue("channel", "discord")
        self.settings.setValue(option_key("channel", "discord"), json.dumps({"mode": "both"}))
        self.settings.sync()
        with patch("voice.desktop.Background"):
            for _ in range(2):
                panel = VoicePanel(QSettings(self.settings.fileName(), QSettings.Format.IniFormat))
                try:
                    with patch.object(panel.service, "connect_channel") as connect:
                        panel.enable_desktop()
                        connect.assert_called_once()
                        self.assertEqual(connect.call_args.kwargs["channel"]["options"]["mode"], "both")
                        panel.service.bridge = 42
                        with patch.object(panel.service, "bridge_control") as control:
                            panel._connect()
                            control.assert_called_once_with("stop")
                        panel.service.bridge = None
                        panel._channel_event(dict(event="stopped"))
                        panel.raise_panel()
                        self.app.processEvents()
                        connect.assert_called_once()
                finally:
                    panel.shutdown()
                    panel.close()

    def test_discord_startup_is_optional_and_failure_allows_manual_retry(self):
        p = self.panel
        with patch("voice.desktop.Background"), patch.object(p.service, "connect_channel") as connect:
            p.auto_connect_discord.click()
            p.enable_desktop()
            connect.assert_not_called()
            p.channel.setCurrentIndex(p.channel.findData("discord"))
            self.settings.setValue("auto_connect_discord", False)
            p.apply_config_change({"auto_connect_discord"})
            self.assertFalse(p.auto_connect_discord.isChecked())
            p.enable_desktop()
            connect.assert_not_called()
            p.auto_connect_discord.click()
            connect.side_effect = [ValueError("配置缺失"), None]
            p.enable_desktop()
            self.assertIn("自动连接失败", p.notice.text())
            p._connect()
            self.assertEqual(connect.call_count, 2)

    def test_background_menu_and_hotkey_disconnect(self):
        panel = self.panel
        with patch("voice.background.Shortcuts.start") as start, patch("voice.background.Shortcuts.close") as close, \
                patch("voice.background.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), \
                patch.object(panel.service, "start"):
            panel.enable_desktop()
            start.assert_called_once_with(dictation=True, hold=False, stop=True)
            panel.hold.click()
            start.assert_called_with(dictation=True, hold=True, stop=True)
            with patch.object(panel.background.tray, "isVisible", return_value=True):
                panel.close()
                self.assertFalse(panel.isVisible())
                self.assertFalse(panel._closed)
                panel.background.toggle()
                self.assertTrue(panel.isVisible())
            panel.shutdown()
            close.assert_called_once()

    def test_snippet_load_and_volume_speed_restoration(self):
        p = self.panel
        p.text.setPlainText("Hello")
        with patch("voice.desktop.QInputDialog.getText", return_value=("Greeting", True)):
            p.save_snippet.click()
        p.text.clear()
        p.snippet_box.itemAt(0).widget().activated.emit()
        self.assertEqual(p.text.toPlainText(), "Hello")
        p.volume.slider.setValue(150)
        p.rate.slider.setValue(160)
        p.close()
        restored = VoicePanel(self.settings)
        self.addCleanup(restored.close)
        self.assertEqual(restored.volume.slider.value(), 150)
        self.assertEqual(restored.rate.slider.value(), 160)
        self.assertEqual(restored._snippets, [{"label": "Greeting", "text": "Hello"}])

    def test_failed_asr_can_switch_to_windows_and_options_load_in_child(self):
        p = self.panel
        p._request("load", kind="asr")
        self.wait_for(lambda: p.action is None)
        self.assertIn("模型目录", p.notice.text())
        self.assertTrue(p.tts.isEnabled())
        p._request("load", kind="tts")
        self.wait_for(lambda: p.action is None)
        self.assertIn("就绪", p.notice.text())
        dialog = OptionsDialog(p, "tts", "windows", {})
        self.addCleanup(dialog.reject)
        self.wait_for(lambda: dialog.save.isEnabled())
        self.assertIn("voice", dialog.options())
        dialog.sample.clear()
        self.assertFalse(dialog.test.isEnabled())
        dialog.sample.setText("English test")
        self.assertTrue(dialog.test.isEnabled())
        self.assertNotIn("sample", dialog.options())

    def test_preview_rollback_when_synthesis_fails(self):
        p = self.panel
        old = {"voice": "previous"}
        key = option_key("tts", "windows")
        self.settings.setValue(key, json.dumps(old))
        p._preview = (key, {"voice": "not-installed"})
        p._request("read", text="synthetic", tts=dict(name="windows", options=p._preview[1]))
        self.wait_for(lambda: p.action is None)
        self.assertEqual(p.spec("tts")["options"], old)
        self.assertIn("音色未安装", p.notice.text())

    def test_noncooperative_asr_cancel_and_restart(self):
        meta = self.root / "frozen-1.dist-info"
        meta.mkdir()
        (meta / "METADATA").write_text("Name: frozen\nVersion: 1\n")
        (meta / "entry_points.txt").write_text("[voice.v1.asr]\nfrozen = frozen:ASR\n")
        (self.root / "frozen.py").write_text(
            "import time\nfrom pathlib import Path\nclass ASR:\n"
            "    def transcribe(self, data):\n"
            "        Path(__file__).with_suffix('.marker').touch()\n"
            "        time.sleep(15)\n        return 'late'\n")
        wav = self.root / "audio.wav"
        wav.write_bytes(wav_bytes(bytes(3200)))
        panel = self.panel
        with patch.dict(os.environ, PYTHONPATH=str(self.root)):
            panel._request("transcribe", path=str(wav), asr={"name": "frozen"})
            self.wait_for((self.root / "frozen.marker").exists)
            panel.stop()
            self.wait_for(lambda: panel.action is None, 5)
            self.assertIsNone(panel.service.process)
            self.assertFalse(panel.transcript.toPlainText())
            panel._request("load", kind="tts")
            self.wait_for(lambda: panel.action is None)
            self.assertIn("已就绪", panel.notice.text())


    def test_typed_queue_preserves_order_and_returns_unsent_text_on_stop(self):
        p = self.panel
        p.agent.setCurrentIndex(p.agent.findData("chat_api"))
        p._refresh()
        with patch.object(p.service, "request") as request, patch.object(p.service, "stop"):
            for text in ("first", "second", "third"):
                p.question.setPlainText(text)
                p.send.click()
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs["text"], "first")
            self.assertNotIn("channel", request.call_args.kwargs)
            self.assertEqual(p.messages.toPlainText(), "我  ·  first")
            self.assertIn("2 条", p.chat_hint.text())
            p._interrupt()
            p._event(dict(id=1, event="stopped"))
            self.assertEqual(request.call_args.kwargs["text"], "second")
            p.question.setPlainText("draft")
            p.stop()
            p._event(dict(id=2, event="stopped"))
            self.assertEqual(request.call_count, 2)
            self.assertEqual(p.question.toPlainText(), "third\n\ndraft")
            self.assertFalse(p._outbox)

    def test_connected_channel_requires_explicit_click_and_matching_receipt(self):
        p = self.panel
        p.channel.setCurrentIndex(p.channel.findData("discord"))
        p.service.bridge = 17
        p.question.setPlainText("to channel only")
        with patch.object(p.service, "bridge_control") as send:
            p._channel_event(dict(id=17, event="ready_channel", can_post=True))
            self.assertTrue(p.post.isEnabled())
            send.assert_not_called()
            p.post.click()
            send.assert_called_once()
            key = send.call_args.kwargs["post_id"]
            self.assertFalse(p.post.isEnabled())
            p._channel_event(dict(id=17, event="post", post_id="old", delivered=True, text="ok"))
            self.assertEqual(p.question.toPlainText(), "to channel only")
            p.question.setPlainText("unsent edit")
            p._channel_event(dict(id=17, event="post", post_id=key, delivered=True, text="ok"))
            self.assertEqual(p.question.toPlainText(), "unsent edit")
            self.assertTrue(p.post.isEnabled())
            p.post.click()
            key = send.call_args.kwargs["post_id"]
            p._channel_event(dict(id=17, event="post", post_id=key, delivered=True, text="ok"))
            self.assertEqual(p.question.toPlainText(), "")
        p.service.bridge = None


    def test_model_dialog_import_is_explicit_and_background_work_is_cancellable(self):
        from voice.model_ui import ModelDialog
        from voice.model_source import Cancelled

        def copy(parent, *, archive, progress, cancelled):
            self.assertEqual(archive, self.root / "chosen.tar.bz2")
            progress("验证中", 1024, 2048)
            while not cancelled():
                time.sleep(0.005)
            raise Cancelled()

        with patch("voice.model_source.install", side_effect=copy) as install:
            dialog = ModelDialog(self.panel)
            self.addCleanup(dialog.abort)
            dialog.show()
            self.app.processEvents()
            install.assert_not_called()
            dialog.location.setText(str(self.root))
            dialog._start(self.root / "chosen.tar.bz2")
            self.wait_for(lambda: dialog.bar.value() == 1)
            dialog.reject()
            self.wait_for(lambda: dialog.worker is None)
            self.assertIsNone(dialog.result_path)
            install.assert_called_once()

    def test_model_load_failure_preserves_configured_recognizer_and_hotkey(self):
        self.panel.asr.setCurrentIndex(self.panel.asr.findData("omni_30b"))
        self.settings.setValue("asr", "omni_30b")
        self.panel._pending_model = self.root / "missing"
        self.panel._load_pending_model()
        self.wait_for(lambda: self.panel.action is None)
        self.assertEqual(self.panel.asr.currentData(), "omni_30b")
        self.assertEqual(self.settings.value("asr"), "omni_30b")
        self.assertFalse(self.settings.contains(option_key("asr", "qwen3_asr")))
        self.assertTrue(self.panel.hotkey.isChecked())

    @unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN"), "requires a public Qwen3-ASR model")
    def test_choosing_existing_model_proves_it_loads_before_enabling(self):
        self.panel.asr.setCurrentIndex(0)
        self.settings.setValue("asr", "")
        self.panel._refresh()
        self.assertTrue(self.panel.quick_asr.isVisible())
        with patch("voice.model_ui.ModelDialog.exec", return_value=True), \
                patch("voice.model_ui.model_source.install") as installer:
            from voice.model_ui import ModelDialog
            original = ModelDialog.__init__

            def initialize(dialog, *args):
                original(dialog, *args)
                dialog.result_path = Path(os.environ["VOICE_TEST_QWEN"])

            with patch.object(ModelDialog, "__init__", initialize):
                self.panel._quick_asr()
            installer.assert_not_called()
        self.assertEqual(self.settings.value("asr"), "")
        self.wait_for(lambda: self.panel.action is None, 30)
        self.assertEqual(self.settings.value("asr"), "qwen3_asr")
        self.assertEqual(self.panel.spec("asr")["options"]["model"], os.environ["VOICE_TEST_QWEN"])
        self.assertFalse(self.panel.quick_asr.isVisible())


class DeviceSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_device_list_preserves_default_custom_names_and_distinct_duplicates(self):
        from voice.audio import device_choices, device_id

        names = [
            {"name": "Mic", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0},
            {"name": "Mic", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0},
            {"name": "Speakers", "hostapi": 1, "max_input_channels": 0, "max_output_channels": 2},
        ]
        hosts = [{"name": "WASAPI"}, {"name": "DirectSound"}]
        with patch("sounddevice.query_devices", side_effect=lambda i=None, kind=None: names if i is None else names[i]), \
                patch("sounddevice.query_hostapis", side_effect=lambda i=None: hosts if i is None else hosts[i]):
            choices = device_choices()
            self.assertEqual(len(choices["input"]), 2)
            self.assertEqual(choices["output"][0][1], "Speakers, DirectSound")
            dialog = OptionsDialog(None, "agent", "devices", {"input": "Custom"}, schema=[
                dict(type="device", key="input"), dict(type="device", key="output")])
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog.options(), {"input": "Custom", "output": ""})
            dialog.devices["input"].setEditText("Hand entered")
            dialog.process = Mock()
            dialog.process.readAllStandardOutput.return_value = json.dumps(choices).encode("ascii")
            dialog._device_list()
            self.assertEqual(dialog.options(), {"input": "Hand entered", "output": ""})
            dialog.devices["input"].setCurrentIndex(2)
            dialog.devices["output"].setCurrentIndex(1)
            selected = dialog.options()
            self.assertEqual(device_id(selected["input"], "input"), 1)
            self.assertEqual(device_id(selected["output"], "output"), "Speakers, DirectSound")
            names[1]["name"] = "Unrelated input"
            with self.assertRaisesRegex(ValueError, "重新选择"):
                device_id(selected["input"], "input")
            dialog.devices["input"].setCurrentIndex(0)
            self.assertEqual(dialog.options()["input"], "")
            dialog.process = None

    def test_windows_prefix_matches_choose_the_exact_named_device(self):
        import sounddevice as sd
        from voice.audio import device_choices, device_id

        devices = [dict(name=name, hostapi=0, max_input_channels=1, max_output_channels=0)
                   for name in ("Line In", "Front Line In")]
        host = {"name": "Windows WASAPI"}
        with patch.object(sd, "query_devices", return_value=devices), \
                patch.object(sd, "query_hostapis", side_effect=lambda i=None: [host] if i is None else host):
            saved = device_choices()["input"][0][1]
            self.assertEqual(sd._get_device_id(device_id(saved, "input"), "input", True), 0)
