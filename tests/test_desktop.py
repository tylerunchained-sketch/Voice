import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from concurrent.futures import Future
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings, QTimer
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


def companion_fields():
    import sys
    companion_dir = str(Path(__file__).resolve().parents[1] / "extensions/companion")
    if companion_dir not in sys.path:
        sys.path.insert(0, companion_dir)
    from voice_companion.settings import fields
    return fields()


class DesktopIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_app_theme(cls.app)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "ui.ini"), QSettings.Format.IniFormat)
        self.settings.setValue("asr", "qwen3_asr")
        self.settings.setValue("tts", "windows")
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
        from voice.config_store import backup_directory

        key = option_key("extension", "companion")
        program = str(self.root / "Afterimage-CLI.exe")
        linked = dict(enabled=True, afterimage=True, afterimage_program=program, afterimage_home="")

        def run(dialog, mode):
            if mode == "save":
                dialog.changes = dict(enabled=True, afterimage=True, afterimage_program=dialog.program.currentText(),
                                      afterimage_home=dialog.home.text())
                dialog.accept()

        def edit():
            dialog = self.app.activeModalWidget()
            try:
                self.panel._channel_event(dict(event="extension_settings", extension="companion",
                                               fields={"game_capture_interval": 20}))
                during.append(json.loads(self.settings.value(key)))
                if action == "unlink":
                    dialog.detach.click()
                elif action in ("link", "unchanged", "invalid"):
                    dialog.program.setEditText(program)
                    if action == "invalid":
                        dialog.home.setText("relative")
                    dialog.save.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        self.enterContext(patch("voice.plugins.names", return_value=["companion"]))
        plugin = self.enterContext(patch("voice.plugins.load")).return_value
        plugin.fields.return_value = companion_fields()
        self.enterContext(patch.object(FilmLibrary, "run", autospec=True, side_effect=run))
        cases = {"unlink": {"afterimage": False}, "cancel": {}, "link": linked, "unchanged": {}, "invalid": {}}
        for action, changes in cases.items():
            with self.subTest(action=action), patch.object(self.panel, "_refresh_extensions") as refresh:
                options = dict(name="小舟", reading=True, daily_astra_544k=True, aliases=["舟"],
                               game_capture_interval=30)
                if action not in ("link", "invalid"):
                    options.update(linked)
                self.settings.setValue(key, json.dumps(options))
                during = []
                QTimer.singleShot(0, edit)
                self.panel._films()
                latest = dict(options, game_capture_interval=20)
                self.assertEqual(during, [latest])
                self.assertEqual(json.loads(self.settings.value(key)), {**latest, **changes})
                self.assertEqual(refresh.call_count, 1 if changes else 0)
        self.assertFalse(backup_directory(self.settings).exists())

    def test_extension_dialog_only_saves_edited_fields(self):
        key = option_key("extension", "companion")
        # Qt clamps the old send interval. Saving another field must leave it alone.
        original = dict(name="小舟", game_capture_interval=30, game_send_interval=7,
                        daily_astra_544k=True, aliases=["舟"])
        latest = dict(original, game_capture_interval=20, aliases=["小船"], reading=False)

        def edit():
            try:
                self.settings.setValue(key, json.dumps(latest))
                dialog.fields["name"].setText("小帆")
                if revert:
                    dialog.fields["name"].setText(original["name"])
                dialog.save.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        for revert in (False, True):
            self.settings.setValue(key, json.dumps(original))
            dialog = OptionsDialog(self.panel, "extension", "companion", original, schema=companion_fields())
            with self.subTest(revert=revert), patch("voice.desktop.OptionsDialog", return_value=dialog), \
                    patch.object(self.panel, "_store", wraps=self.panel._store) as store:
                QTimer.singleShot(0, edit)
                self.panel._extension_settings("companion")
                self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
                self.assertEqual(store.call_count, 0 if revert else 1)
                self.assertEqual(json.loads(self.settings.value(key)), latest if revert else dict(latest, name="小帆"))

    def test_single_start_without_tts_does_not_change_next_start(self):
        p = self.panel
        p.preload_asr.setChecked(True)
        p.preload_tts.setChecked(True)
        p.auto_connect_discord.setChecked(True)
        p.channel.setCurrentIndex(p.channel.findData("discord"))
        with patch.dict(os.environ, VOICE_START_WITHOUT_TTS="1"), patch("voice.desktop.Background"), \
                patch.object(p.service, "preload") as warm, patch.object(p.service, "connect_channel") as connect:
            p.enable_desktop()
            self.assertEqual([c.args[0] for c in warm.call_args_list], ["asr"])
            self.assertTrue(connect.call_args.kwargs["tts_unloaded"])
            self.assertFalse(connect.call_args.kwargs["muted"])
            self.assertNotIn("VOICE_START_WITHOUT_TTS", os.environ)
            warm.reset_mock()
            p.enable_desktop()
            self.assertEqual([c.args[0] for c in warm.call_args_list], ["asr", "tts"])
            self.assertFalse(connect.call_args.kwargs["tts_unloaded"])

    def test_disabled_selection_still_releases_channel_and_failed_close_blocks_background(self):
        p = self.panel
        p.service.bridge = 45
        p.tts.setCurrentIndex(p.tts.findData(""))
        p._refresh()
        configure, load, unload = p._picker_widgets["tts"]
        self.assertTrue(unload.isEnabled())
        self.assertFalse(load.isEnabled() or configure.isEnabled())
        p.text.setPlainText("sample")
        with patch.object(p.service, "request") as request, patch.object(p, "background", Mock()) as bg:
            unload.click()
            self.assertEqual(request.call_args.kwargs["channel_id"], 45)
            p._event(dict(id=3, event="error", text="卸载未确认", tts_unloaded=True, tts_unconfirmed=True))
            bg.clear.assert_called_once()
            p.tts.setCurrentIndex(p.tts.findData("windows"))
            p._lost_preloads()
            p._refresh()
            self.assertFalse(bg.available or p.read.isEnabled())
            self.assertIn("卸载未确认", p.engine_label.text())
            self.assertEqual(p._load_labels["tts"].text(), "卸载未确认")
            p._request("chat", text="hello")
            self.assertTrue(request.call_args.kwargs["tts_unloaded"])
            p._event(dict(id=4, event="done"))
            load.click()
            p._event(dict(id=5, event="done", tts_unloaded=False))
            self.assertTrue(bg.available and p.read.isEnabled())
            self.assertNotIn("未确认", p.engine_label.text())

    def test_channel_attach_failure_stops_automatic_reading_until_manual_retry(self):
        panel = self.panel
        panel.text.setPlainText("example")
        _, load, _ = panel._picker_widgets["tts"]
        with patch.object(panel.service, "request"), patch.object(panel, "background", Mock()) as bg:
            for status in ("error", "stopped"):
                load.click()
                panel._event(dict(id=1, event=status, text="attach failed", tts_unloaded=True))
                self.assertFalse(panel.read.isEnabled() or bg.available)
                self.assertEqual(panel._load_labels["tts"].text(), "已卸载")
                self.assertFalse(panel._tts_unconfirmed)
                load.click()
                panel._event(dict(id=2, event="done", text="引擎已就绪", tts_unloaded=False))
                self.assertTrue(panel.read.isEnabled() and bg.available)
                self.assertEqual(panel._load_labels["tts"].text(), "已就绪")
            self.assertEqual(bg.clear.call_count, 2)

    def test_manual_tts_buttons_only_suspend_this_run(self):
        panel = self.panel
        panel.preload_tts.setChecked(True)
        panel.preload_asr.setChecked(True)
        panel.text.setPlainText("sample")
        _, load, unload = panel._picker_widgets["tts"]
        with patch.object(panel.service, "request") as request, patch.object(panel.service, "preload") as warm:
            unload.click()
            self.assertTrue(request.call_args.kwargs["manual_tts"])
            panel._event(dict(id=1, event="done", text="已卸载"))
            self.assertFalse(panel.read.isEnabled())
            self.assertTrue(panel.preload_tts.isChecked())
            self.assertFalse(panel.mute.isChecked())
            panel._preload()
            self.assertEqual([c.args[0] for c in warm.call_args_list], ["asr"])
            with patch.object(panel.service, "connect_channel") as connect:
                panel._request("connect")
                self.assertTrue(connect.call_args.kwargs["tts_unloaded"])
            load.click()
            panel._event(dict(id=2, event="error", text="failed"))
            self.assertFalse(panel.read.isEnabled())
            load.click()
            panel._event(dict(id=3, event="done", text="引擎已就绪"))
            self.assertTrue(panel.read.isEnabled())
            self.assertEqual(panel._load_labels["tts"].text(), "已就绪")
            panel._request("unload", kind="tts")
            self.assertNotIn("manual_tts", request.call_args.kwargs)
            panel._event(dict(id=4, event="done", text="仍有会话使用中"))
            self.assertTrue(panel.read.isEnabled())
            self.assertEqual(panel._load_labels["tts"].text(), "仍有会话使用中")

    def test_asr_picker_replaces_warm_channel_and_unload_preserves_hotkey_and_startup(self):
        p = self.panel
        p.service.bridge = 41
        p.preload_asr.setChecked(True)
        p._refresh()
        _, load, unload = p._picker_widgets["asr"]
        with patch.object(p.service, "request") as request, patch.object(p.service, "cancel_preload") as cancel:
            p.asr.setCurrentIndex(p.asr.findData("omni_30b"))
            p.asr.activated.emit(p.asr.currentIndex())
            self.assertEqual(request.call_args.args, ("load",))
            self.assertTrue(request.call_args.kwargs["manual_asr"])
            self.assertEqual(request.call_args.kwargs["asr"]["name"], "omni_30b")
            self.assertEqual(request.call_args.kwargs["channel_id"], 41)
            self.assertFalse(p.connect_channel.isEnabled())
            p._event(dict(id=10, event="done", asr_unloaded=False, text="引擎已就绪"))
            p.asr.setCurrentIndex(p.asr.findData("qwen3_asr"))
            p.asr.activated.emit(p.asr.currentIndex())
            self.assertEqual(request.call_args.args, ("load",))
            self.assertEqual(request.call_args.kwargs["asr"]["name"], "qwen3_asr")
            p._event(dict(id=11, event="done", asr_unloaded=False, text="引擎已就绪"))
            unload.click()
            self.assertEqual(request.call_args.args, ("unload",))
            self.assertTrue(request.call_args.kwargs["manual_asr"])
            cancel.assert_not_called()
            p._event(dict(id=12, event="done", text="已卸载", asr_unloaded=True))
            p._prepared(dict(kind="asr", event="done"))
            self.assertEqual(p._load_labels["asr"].text(), "已卸载")
            self.assertTrue(p.hotkey.isChecked() and p.record.isEnabled() and p.preload_asr.isChecked())
            self.assertFalse(p._tts_unloaded)
            self.assertEqual(p.settings.value("asr"), "qwen3_asr")
            with patch.object(p.service, "connect_channel") as connect:
                p._request("connect")
                self.assertTrue(connect.call_args.kwargs["asr_unloaded"])
            load.click()
            p._event(dict(id=13, event="done", text="引擎已就绪", asr_unloaded=False))
            self.assertEqual(p._load_labels["asr"].text(), "已就绪")
            self.assertFalse(p._asr_unloaded)

    def test_tts_progress_cannot_overwrite_unload_failure_or_confirm_readiness(self):
        p = self.panel
        label = p._load_labels["tts"]
        progress = dict(id=2, event="load_progress", kind="tts", stage="预热语音生成", elapsed=42)
        p._prepared(progress)
        self.assertEqual(label.text(), "预热语音生成 · 42 秒")
        with patch.object(p.service, "request"), patch.object(p.service, "stop"):
            _, load, unload = p._picker_widgets["tts"]
            load.click()
            p._event(progress)
            self.assertEqual(label.text(), "预热语音生成 · 42 秒")
            self.assertTrue(unload.isEnabled())
            unload.click()
            p._event(progress)
            self.assertEqual(label.text(), "卸载中…")
            p._event(dict(id=2, event="stopped"))
            p._event(dict(id=3, event="done", text="已卸载", tts_unloaded=True))
            p._event(progress)
            self.assertEqual(label.text(), "已卸载")
            load.click()
            p._event(dict(id=4, event="error", text="加载出错"))
            self.assertEqual(label.text(), "加载失败")
            self.assertEqual(label.toolTip(), "加载出错")
            load.click()
            p._event(dict(id=5, event="done", tts_unloaded=False))
            self.assertEqual(label.text(), "已就绪")
            self.assertEqual(label.toolTip(), "")

    def test_unload_button_can_cancel_a_manual_model_start_and_then_confirm_release(self):
        p = self.panel
        p.service.bridge = 41
        for kind in ("asr", "tts"):
            with self.subTest(kind=kind), patch.object(p.service, "request") as request, \
                    patch.object(p.service, "stop") as stop:
                _, load, unload = p._picker_widgets[kind]
                load.click()
                self.assertTrue(unload.isEnabled())
                unload.click()
                self.assertFalse(unload.isEnabled())
                stop.assert_called_once()
                self.assertEqual(request.call_count, 1)
                p._event(dict(id=2, event="stopped"))
                self.assertEqual(request.call_args.args, ("unload",))
                self.assertTrue(request.call_args.kwargs["manual_" + kind])
                self.assertEqual(p._load_labels[kind].text(), "卸载中…")
                p._event(dict(id=3, event="done", text="已卸载", **{kind + "_unloaded": True}))
                self.assertEqual(p._load_labels[kind].text(), "已卸载")

    def test_asr_close_failure_is_not_reported_as_released(self):
        p = self.panel
        p.service.bridge = 41
        _, _, unload = p._picker_widgets["asr"]
        with patch.object(p.service, "request"):
            unload.click()
            p._event(dict(id=2, event="error", text="卸载未确认", asr_unloaded=True, asr_unconfirmed=True))
            self.assertEqual(p._load_labels["asr"].text(), "卸载未确认")
            self.assertTrue(unload.isEnabled())
            unload.click()
            p._event(dict(id=3, event="done", text="已卸载", asr_unloaded=True))
            self.assertEqual(p._load_labels["asr"].text(), "已卸载")
            self.assertFalse(p._asr_unconfirmed)

    def test_busy_channel_keeps_the_previous_asr_choice_for_next_dictation(self):
        p = self.panel
        p.service.bridge = 41
        with patch.object(p.service, "request"):
            p.asr.setCurrentIndex(p.asr.findData("omni_30b"))
            p.asr.activated.emit(p.asr.currentIndex())
            p._event(dict(id=2, event="error", text="频道正在收音或识别", asr_unloaded=False))
            self.assertEqual(p.asr.currentData(), "qwen3_asr")
            self.assertEqual(self.settings.value("asr"), "qwen3_asr")
            self.assertIn("频道正在收音", p.notice.text())
            self.assertIn("使用中", p._load_labels["asr"].text())
            self.assertFalse(p._asr_unloaded)

    def test_unconfirmed_asr_cleanup_survives_channel_updates_and_disabled_selection(self):
        p = self.panel
        p.service._asr_workers.add(Mock())
        with patch.object(p.service, "request") as request:
            p.asr.setCurrentIndex(p.asr.findData(""))
            p.asr.activated.emit(p.asr.currentIndex())
            self.assertTrue(request.call_args.kwargs["manual_asr"])
            p._event(dict(id=2, event="error", text="卸载未确认", asr_unloaded=True, asr_unconfirmed=True))
            _, load, unload = p._picker_widgets["asr"]
            self.assertFalse(load.isEnabled())
            self.assertTrue(unload.isEnabled())
            with patch.object(p.channel_controls, "render"):
                p._channel_event(dict(event="controls", listening=True, asr_engine="large"))
            self.assertEqual(p._load_labels["asr"].text(), "卸载未确认")
            unload.click()
            self.assertEqual(request.call_count, 2)

    def test_picking_a_new_voice_cancels_the_pending_channel_warmup(self):
        p = self.panel
        p.service.bridge = 42
        p.service._preloads[3] = "tts"
        with patch.object(p.service, "request") as request, patch.object(p.service, "cancel_preload") as cancel:
            p.tts.setCurrentIndex(p.tts.findData("breeze"))
            p.tts.activated.emit(p.tts.currentIndex())
            self.assertEqual(request.call_args.args, ("unload",))
            self.assertTrue(request.call_args.kwargs["manual_tts"])
            self.assertEqual(request.call_args.kwargs["channel_id"], 42)
            cancel.assert_not_called()

    def test_retrying_a_failed_unload_clears_warning_only_after_a_confirmed_release(self):
        panel = self.panel
        panel.text.setPlainText("sample")
        _, load, unload = panel._picker_widgets["tts"]
        with patch.object(panel.service, "request"), patch.object(panel, "background", Mock()) as bg:
            unload.click()
            panel._event(dict(id=1, event="error", text="卸载未确认", tts_unloaded=True, tts_unconfirmed=True))
            self.assertEqual(panel._load_labels["tts"].text(), "卸载未确认")
            unload.click()
            panel._event(dict(id=2, event="done", text="已卸载", tts_unloaded=True))
            self.assertEqual(panel._load_labels["tts"].text(), "已卸载")
            self.assertFalse(bg.available or panel.read.isEnabled())
            self.assertFalse(panel._tts_unconfirmed)
            self.assertTrue(panel._tts_unloaded and load.isEnabled())

    def test_companion_watch_interval_ui_and_runtime_sync_respect_open_dialog(self):
        dialog = OptionsDialog(self.panel, "extension", "companion",
                               dict(game_capture_interval=15, game_send_interval=45,
                                    screen_capture_interval=30, screen_send_interval=90, watch_silent=True),
                               schema=companion_fields())
        self.addCleanup(dialog.reject)
        self.assertEqual(dialog.options()["game_capture_interval"], 15)
        self.assertEqual(dialog.options()["game_send_interval"], 45)
        self.assertEqual(dialog.options()["screen_capture_interval"], 30)
        self.assertEqual(dialog.options()["screen_send_interval"], 90)
        self.assertTrue(dialog.options()["watch_silent"])

        key = option_key("extension", "companion")
        self.settings.setValue(key, json.dumps(dict(enabled=True, game_capture_interval=30)))
        with patch("voice.desktop.plugins.names", return_value=["companion"]), \
                patch("voice.desktop.configuration.schema",
                      return_value={f["key"]: {"type": "string", **f, "default": f.get("default", "")}
                                    for f in companion_fields()}):
            dialog.show()
            self.app.processEvents()
            self.panel._channel_event(dict(event="extension_settings", extension="companion",
                                           fields={"game_capture_interval": 20}))
            self.assertEqual(json.loads(self.settings.value(key))["game_capture_interval"], 30)
            dialog.hide()
            self.app.processEvents()
            self.panel._channel_event(dict(event="extension_settings", extension="companion",
                                           fields={"game_capture_interval": 20, "game_send_interval": 50}))
            saved = json.loads(self.settings.value(key))
            self.assertEqual(saved["game_capture_interval"], 20)
            self.assertEqual(saved["game_send_interval"], 50)
            # Out-of-range value is rejected and leaves saved values untouched.
            self.panel._channel_event(dict(event="extension_settings", extension="companion",
                                           fields={"game_capture_interval": 1}))
            self.assertEqual(json.loads(self.settings.value(key))["game_capture_interval"], 20)
            # Disallowed sensitive fields, other extensions, or malformed non-string names are rejected without raising.
            self.panel._channel_event(dict(event="extension_settings", extension="companion",
                                           fields={"enabled": False, "computer_binding": "forged"}))
            self.panel._channel_event(dict(event="extension_settings", extension=["companion"],
                                           fields={"game_capture_interval": 15}))
            self.panel._channel_event(dict(event="extension_settings", extension={"name": "companion"},
                                           fields={"game_capture_interval": 15}))
            self.assertTrue(json.loads(self.settings.value(key))["enabled"])
            self.assertNotIn("computer_binding", json.loads(self.settings.value(key)))
            self.assertEqual(json.loads(self.settings.value(key))["game_capture_interval"], 20)

        # Channel barge toggles persist to desktop settings, while unrelated or malformed options are ignored.
        self.panel.barge.setChecked(True)
        self.settings.setValue("barge", True)
        self.panel._channel_event(dict(event="settings", options={"barge": False, "agent": {"name": "evil"}}))
        self.assertFalse(self.panel.barge.isChecked())
        self.assertFalse(self.settings.value("barge", type=bool))
        self.panel._channel_event(dict(event="settings", options={"barge": "yes"}))
        self.assertFalse(self.panel.barge.isChecked())
        self.panel._channel_event(dict(event="settings", options={"barge": True}))
        self.assertTrue(self.panel.barge.isChecked())
        self.assertTrue(self.settings.value("barge", type=bool))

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

    def test_breeze_reference_switch_saves_both_drafts_and_cancel_preserves_selection(self):
        from voice.breeze import Breeze, reference
        panel = self.panel
        panel.tts.setCurrentIndex(panel.tts.findData("breeze"))
        key = option_key("tts", "breeze")
        old = dict(ref_audio="原声.wav", ref_text="早上好。", top_k=31, external=True)
        self.settings.setValue(key, json.dumps(old))
        dlg = OptionsDialog(panel, "tts", "breeze", old, schema=Breeze.fields())
        self.addCleanup(dlg.close)
        dlg.show()
        dlg.tabs.buttons["音色"].click()
        switch = dlg.reference_switch.buttons
        self.assertTrue(switch["zh"].isChecked())
        self.assertEqual(reference(dlg.options()), ("原声.wav", "早上好。"))
        dlg.sample.setText("我的中文试听")
        switch["en"].click()
        self.assertFalse(dlg.fields["ref_text"].isVisible())
        self.assertTrue(dlg.fields["ref_audio_en"].isVisible())
        self.assertEqual(reference(dlg.options()), ("", ""))
        self.assertIn("Hello", dlg.sample.text())
        dlg.fields["ref_audio_en"].setText("second.wav")
        dlg._preview()
        self.assertFalse(dlg.preview)
        self.assertTrue(dlg.isVisible())
        self.assertIn("英文", dlg.hint.text())
        dlg.fields["ref_text_en"].setPlainText("Good morning.")
        switch["zh"].click()
        self.assertEqual(dlg.sample.text(), "我的中文试听")
        self.assertEqual(reference(dlg.options()), ("原声.wav", "早上好。"))
        switch["en"].click()
        self.assertEqual(reference(dlg.options()), ("second.wav", "Good morning."))
        self.assertEqual(json.loads(self.settings.value(key)), old)
        dlg.accept()
        self.assertEqual(dlg.result(), dlg.DialogCode.Accepted)
        with patch("voice.desktop.OptionsDialog", return_value=dlg), patch.object(dlg, "exec", return_value=1), \
                patch.object(panel.service, "bridge", 15), patch.object(panel.service, "bridge_control") as send:
            panel._options("tts")
            saved = panel.spec("tts")["options"]
            send.assert_called_once_with("breeze_reference", options=saved)
        self.assertEqual(reference(saved), ("second.wav", "Good morning."))
        self.assertEqual(saved["top_k"], 31)
        again = OptionsDialog(panel, "tts", "breeze", saved, schema=Breeze.fields())
        self.assertTrue(again.reference_switch.buttons["en"].isChecked())
        again.reference_switch.buttons["zh"].click()
        self.assertEqual(reference(again.options()), ("原声.wav", "早上好。"))
        again.reject()
        self.assertEqual(panel.spec("tts")["options"], saved)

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
                        if name == "breeze" and key == "音色":
                            dlg.reference_switch.buttons["en"].click()
                            self.app.processEvents()
                            seen.update(k for k, field in dlg.fields.items() if field.isVisible())
                            dlg.reference_switch.buttons["zh"].click()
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

    def test_plugin_startup_and_extension_access_never_follow_another_audience(self):
        from voice import plugins
        from voice.addons import identity

        p = self.panel
        original = plugins.names
        self.enterContext(patch("voice.plugins.names", side_effect=lambda kind:
                               ["discord", "fixture", "other"] if kind == "channel" else original(kind)))
        self.enterContext(patch("voice.desktop.Background"))
        self.enterContext(patch("voice.addons.installed", return_value={"companion": {"enabled": True}}))
        connect = self.enterContext(patch.object(p.service, "connect_channel"))
        control = self.enterContext(patch.object(p.service, "bridge_control"))
        key = option_key("channel", "fixture")
        self.settings.setValue(key, json.dumps(dict(user="owner", channel="room", token="private")))
        self.settings.setValue("channel", "fixture")
        p.agent.setCurrentIndex(p.agent.findData("cli"))
        p.channel.addItem("Fixture", "fixture")
        p.channel.addItem("Other", "other")
        p.channel.setCurrentIndex(p.channel.findData("fixture"))
        self.assertFalse(p._plugin_access.isHidden())
        self.assertTrue(p._discord_access.isHidden())
        audience = identity(self.settings)["channel"]
        self.assertEqual((audience["name"], audience["user"], audience["channel"]), ("fixture", "owner", "room"))
        self.assertNotIn("token", audience)
        p.auto_connect_discord.click()
        p.enable_desktop()
        connect.assert_not_called()
        p._connect()
        self.assertNotIn("extensions", connect.call_args.kwargs)
        self.assertNotIn("channel_extensions", connect.call_args.kwargs)
        p.auto_connect_plugin.click()
        p.channel_extensions.click()
        p.channel.setCurrentIndex(p.channel.findData("other"))
        self.assertFalse(p.auto_connect_plugin.isChecked())
        self.assertFalse(p.channel_extensions.isChecked())
        p.channel.setCurrentIndex(p.channel.findData("fixture"))
        p.enable_desktop()
        self.assertEqual(connect.call_count, 2)
        self.assertTrue(connect.call_args.kwargs["channel_extensions"])
        self.assertEqual(connect.call_args.kwargs["extensions"], {"companion": {"enabled": True}})
        self.assertNotIn("cli_presets", connect.call_args.kwargs)
        p.service.bridge = 42
        p._refresh_extensions()
        control.assert_called_with("extensions", extensions={"companion": {"enabled": True}})
        p.channel_extensions.click()
        control.assert_called_with("extensions", extensions={})
        control.reset_mock()
        p.channel_extensions.click()
        control.assert_not_called()
        p.service.bridge = None
        p._connect()
        p.service.bridge = 43
        p._channel_event(dict(event="ready_channel", can_post=True))
        p.question.setPlainText("send to room")
        p.post.click()
        self.assertEqual(control.call_args.args, ("post",))
        self.assertEqual(control.call_args.kwargs["text"], "send to room")
        self.settings.setValue(key, json.dumps(dict(user="other", channel="room", token="private")))
        p.apply_config_change({key})
        control.assert_called_with("extensions", extensions={})
        self.assertFalse(p.channel_extensions.isChecked())
        p.service.bridge = None
        p._connect()
        self.assertNotIn("extensions", connect.call_args.kwargs)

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

    def test_model_idle_status_cannot_be_overwritten_by_unrelated_receipts(self):
        p = self.panel
        label = p._load_labels["asr"]
        event = dict(event="model_status", kind="asr", engine="qwen3_asr", state="sleeping")
        p.service.model_status.emit(event)
        self.assertEqual(label.text(), "空闲已释放")
        p.service.model_status.emit(dict(event, engine="transducer", state="ready"))
        with patch.object(p.channel_controls, "render"):
            p._channel_event(dict(event="controls", asr_engine="qwen3_asr", listening=True))
        self.assertEqual(label.text(), "空闲已释放")
        p.service.model_status.emit(dict(event, state="waking"))
        self.assertIn("加载", label.text())
        p.service.model_status.emit(dict(event, state="release_failed"))
        p.action = "transcribe"
        with patch.object(p.service, "_asr_workers", {object()}):
            p._event(dict(id=1, event="error", text="无法识别"))
        self.assertIn("未确认", label.text())
        p.service.model_status.emit(dict(event, state="ready"))
        self.assertEqual(label.text(), "已就绪")

    def test_manual_load_cannot_erase_an_unconfirmed_idle_release(self):
        p = self.panel
        for kind in ("asr", "tts"):
            label = p._load_labels[kind]
            p.service.model_status.emit(dict(event="model_status", kind=kind,
                                             engine=getattr(p, kind).currentData(), state="release_failed"))
            with patch.object(p.service, "request"):
                p._model_button("load", kind)
                self.assertEqual(label.text(), "加载中…")
                p._event(dict(id=1, event="error", text="请先卸载", idle_release_failed=True))
                self.assertEqual(label.text(), "空闲释放未确认")
                p._model_button("unload", kind)
                p._event(dict(id=2, event="done", text="已卸载", **{kind + "_unloaded": True}))
                self.assertEqual(label.text(), "已卸载")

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

    def test_history_dialog_uses_snapshot_when_new_transcript_arrives_mid_selection(self):
        p = self.panel
        p.remember("第一条历史", "已保留")
        self.assertEqual(p.history.text(), "历史 (1)")

        def pick(parent, title, label, choices, index, editable):
            p.remember("新插入的第二条", "已输入")
            return choices[0], True

        with patch("voice.desktop.QInputDialog.getItem", side_effect=pick):
            p._history()
        self.assertEqual(p.transcript.toPlainText(), "第一条历史")
        self.assertEqual(p.transcript_note.text(), "已保留")
        self.assertEqual(p.history.text(), "历史 (2)")

    def test_update_recent_targets_exact_session_id_even_for_duplicate_text(self):
        p = self.panel
        p.remember("重复文本", "发送失败")
        p.tag_recent("sess-old")
        p.remember("重复文本", "已保留")
        p.tag_recent("sess-new")
        p.update_recent("sess-old", "已发往 T3")
        self.assertEqual(p._recent[0][1], "已保留")
        self.assertEqual(p._recent[0][3], "sess-new")
        self.assertEqual(p._recent[1][1], "已发往 T3")
        self.assertEqual(p._recent[1][3], "sess-old")

    def test_retry_button_stays_visible_until_new_recording_produces_text_and_clicks_through(self):
        from concurrent.futures import Future
        from voice.t3_integration import BeforeSend, ForegroundWindow

        p = self.panel
        p.asr.setCurrentIndex(p.asr.findData("omni_30b"))
        p.direct.setChecked(True)
        p.show()
        self.app.processEvents()
        window = ForegroundWindow(8, 19, "T3 Code.exe", "Chat", "t3code://app/#/local/chat", "main", (4, 1))
        cursor = Future()
        cursor.set_result(window)
        cli = Mock()
        cli.send.side_effect = [BeforeSend("offline"), "started", "queued"]
        with patch.object(p.service, "dictate"), patch.object(p.service, "end_dictation"), \
                patch.object(p.dictation, "_snapshot", return_value=cursor), \
                patch("voice.dictation_ui.read_foreground_window", return_value=window), \
                patch("voice.dictation_ui.local_environment_id", return_value="local"), \
                patch("voice.dictation_ui.CLI", return_value=cli):
            # A fails with retryable BeforeSend -> retry button visible.
            p.dictation.gesture("toggle")
            first = p.dictation.recording
            p.dictation.gesture("toggle")
            p.dictation.handle(dict(event="transcript", id=first.key, text="第一条失败"))
            self.wait_for(lambda: not p.dictation.sessions)
            self.assertTrue(p.retry.isVisible())
            self.assertEqual(p.transcript.toPlainText(), "第一条失败")

            # B starts and releases without text yet -> retry button stays visible and clickable.
            p.dictation.gesture("toggle")
            second = p.dictation.recording
            self.app.processEvents()
            self.assertTrue(p.retry.isVisible())
            p.dictation.gesture("toggle")
            self.app.processEvents()
            self.assertTrue(p.retry.isVisible())

            # Clicking the real retry button resends A without stealing latest from B.
            p.retry.click()
            self.wait_for(lambda: first.key not in p.dictation.sessions)
            self.assertFalse(p.retry.isVisible())
            self.assertIs(p.dictation.latest, second)
            self.assertEqual(p._recent[0][1], "已发往 T3")

            # B finishes normally and takes over the textbox.
            p.dictation.handle(dict(event="transcript", id=second.key, text="第二条正常"))
            self.wait_for(lambda: not p.dictation.sessions)
            self.assertEqual(p.transcript.toPlainText(), "第二条正常")
            self.assertFalse(p.retry.isVisible())

            # When a new recording emits partial text, any stale retry button hides.
            cli.send.side_effect = [BeforeSend("offline2")]
            p.dictation.gesture("toggle")
            third = p.dictation.recording
            p.dictation.gesture("toggle")
            p.dictation.handle(dict(event="transcript", id=third.key, text="第三条失败"))
            self.wait_for(lambda: not p.dictation.sessions)
            self.assertTrue(p.retry.isVisible())
            p.dictation.gesture("toggle")
            fourth = p.dictation.recording
            self.assertTrue(p.retry.isVisible())
            p.dictation.handle(dict(event="partial", id=fourth.key, text="第四条前段"))
            self.app.processEvents()
            self.assertFalse(p.retry.isVisible())
            p.dictation.cancel()

    def test_selecting_other_history_item_clears_stale_retry_across_next_recording(self):
        from concurrent.futures import Future
        from voice.t3_integration import BeforeSend, ForegroundWindow

        p = self.panel
        p.asr.setCurrentIndex(p.asr.findData("omni_30b"))
        p.direct.setChecked(True)
        p.show()
        self.app.processEvents()
        p.remember("更早的历史记录", "已输入")
        window = ForegroundWindow(8, 19, "T3 Code.exe", "Chat", "t3code://app/#/local/chat", "main", (4, 1))
        cursor = Future()
        cursor.set_result(window)
        cli = Mock()
        cli.send.side_effect = [BeforeSend("offline"), "started"]
        with patch.object(p.service, "dictate"), patch.object(p.service, "end_dictation"), \
                patch.object(p.dictation, "_snapshot", return_value=cursor), \
                patch("voice.dictation_ui.read_foreground_window", return_value=window), \
                patch("voice.dictation_ui.local_environment_id", return_value="local"), \
                patch("voice.dictation_ui.CLI", return_value=cli):
            # A fails -> retry button visible.
            p.dictation.gesture("toggle")
            first = p.dictation.recording
            p.dictation.gesture("toggle")
            p.dictation.handle(dict(event="transcript", id=first.key, text="失败的 A"))
            self.wait_for(lambda: not p.dictation.sessions)
            self.assertTrue(p.retry.isVisible())

            # User switches textbox to older history item -> retry hides and stale binding clears.
            with patch("voice.desktop.QInputDialog.getItem", side_effect=lambda _p, _t, _l, choices, *_: (choices[1], True)):
                p._history()
            self.assertEqual(p.transcript.toPlainText(), "更早的历史记录")
            self.assertFalse(p.retry.isVisible())

            # Starting and stopping B must NOT resurrect A's retry button or allow resending A.
            p.dictation.gesture("toggle")
            p.dictation.gesture("toggle")
            self.app.processEvents()
            self.assertFalse(p.retry.isVisible())
            p.dictation.retry()
            self.assertEqual(cli.send.call_count, 1)
            p.dictation.cancel()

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
        self.assertEqual(Path(self.panel.spec("asr")["options"]["model"]), Path(os.environ["VOICE_TEST_QWEN"]))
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
