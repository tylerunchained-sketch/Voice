"""A clean profile can dictate without installing, loading, or advertising optional features."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLabel, QMenu

from voice import configuration, control, plugins
from voice.desktop import VoicePanel


class OptionalFeaturesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "optional.ini"), QSettings.Format.IniFormat)
        names = plugins.names
        self.enterContext(patch.object(plugins, "names", side_effect=lambda kind:
                                         [] if kind == "extension" else names(kind)))

    def panel(self, **settings):
        for key, value in settings.items():
            self.settings.setValue(key, value)
        panel = VoicePanel(self.settings)
        self.addCleanup(panel.close)
        self.addCleanup(panel.shutdown)
        panel.show()
        self.app.processEvents()
        return panel

    def change(self, panel, tts):
        return control.dispatch(self.settings, dict(action="apply", expected=None, dry_run=False,
                                patch={"engines": {"tts": tts}}), panel)

    def test_fresh_profile_and_asr_only_have_no_speech_or_companion_placeholders(self):
        with patch("voice.addons.bundle", return_value=self.root / "legacy.whl"):
            panel = self.panel(muted=True, preload_tts=True)
        self.assertEqual(configuration.schema("engines")["tts"]["default"], "")
        self.assertTrue(panel.quick_asr.isVisible() and panel.quick_agent.isVisible())
        self.assertFalse(panel.nav.buttons["reader"].isVisible())
        self.assertFalse(panel.playback_card.isVisible())
        self.assertFalse(panel.cancel_task.isVisible())
        self.assertEqual(panel.pill.text(), "就绪")
        panel.show_page("reader")
        self.assertEqual(panel.pages.currentIndex(), panel._page_keys.index("home"))
        panel.show_page("settings")
        self.assertTrue(panel.asr.isVisible() and panel.add_features.isVisible() and panel.copy_guide.isVisible())
        self.assertTrue(panel.t3_launcher.isVisible())
        self.assertTrue(all(not field.isVisible() for field in (
            panel.tts, panel.narration, panel.barge, panel.global_stop, panel.preload_tts)))
        self.assertFalse(hasattr(panel, "film_link"))
        for label in panel.findChildren(QLabel):
            if label.isVisible():
                self.assertNotRegex(label.text(), "陪伴|朗读|播报|语音合成|插话|音量|语速")
        panel.asr.setCurrentIndex(panel.asr.findData("qwen3_asr"))
        panel.asr.activated.emit(panel.asr.currentIndex())
        panel.show_page("home")
        self.assertFalse(panel.quick_agent.isVisible())
        self.assertTrue(panel.record.isEnabled() and panel.open_file.isEnabled())
        self.assertIn("右 Alt", panel.hint.text())
        with patch.object(panel.service, "preload") as warm, patch.object(panel.service, "request") as request:
            panel._preload()
            warm.assert_not_called()
            panel.record.click()
            self.assertEqual(request.call_args.args, ("record",))
            self.assertNotIn("tts", request.call_args.kwargs)
            self.assertTrue(panel.cancel_task.isVisible())
            panel._event(dict(id=1, event="done", text="转录完成"))
        self.assertFalse(panel.cancel_task.isVisible())

    def test_agent_enable_and_undo_change_navigation_without_erasing_drafts(self):
        panel = self.panel(asr="qwen3_asr")
        result = self.change(panel, "windows")
        self.assertTrue(panel.nav.buttons["reader"].isVisible() and panel.volume.isVisible())
        panel.show_page("reader")
        panel.text.setPlainText("sample draft")
        self.assertTrue(panel.read.isEnabled())
        control.dispatch(self.settings, dict(action="undo", undo_id=result["undo_id"],
                                             expected=result["revision"], dry_run=False), panel)
        self.assertFalse(panel.nav.buttons["reader"].isVisible())
        self.assertTrue(panel.record.isVisible() and panel.record.isEnabled())
        panel.show_page("settings")
        self.assertFalse(panel.tts_card.isVisible())
        self.assertTrue(panel.add_features.isVisible())
        panel.add_features.click()
        menu = panel.findChild(QMenu)
        action = next(a for a in menu.actions() if a.text() == plugins.label("tts", "windows"))
        action.trigger()
        menu.hide()
        self.app.processEvents()
        self.assertTrue(panel.tts_card.isVisible() and panel.narration_card.isVisible())
        self.assertEqual(self.settings.value("tts"), "windows")
        self.assertEqual(panel.text.toPlainText(), "sample draft")
        panel.tts.setCurrentIndex(panel.tts.findData(""))
        panel.tts.activated.emit(panel.tts.currentIndex())
        self.assertFalse(panel.tts_card.isVisible())
        self.assertEqual(panel.asr.currentData(), "qwen3_asr")

    def test_missing_plugin_does_not_load_windows_or_destroy_saved_selection(self):
        panel = self.panel(asr="qwen3_asr", tts="absent", preload_tts=True)
        self.assertEqual(panel.tts.currentData(), "")
        self.assertFalse(panel.playback_card.isVisible())
        with patch.object(panel.service, "preload") as preload:
            panel._preload()
            preload.assert_not_called()
        panel.shutdown()
        self.assertEqual(self.settings.value("tts"), "absent")

    def test_hidden_output_device_survives_a_microphone_edit(self):
        panel = self.panel(audio=json.dumps({"output": "saved device", "input": "old"}))
        with patch("voice.desktop.OptionsDialog") as dialog:
            dialog.return_value.exec.return_value = True
            dialog.return_value.options.return_value = {"input": "new"}
            panel._advanced()
        self.assertNotIn("output", {item["key"] for item in dialog.call_args.kwargs["schema"]})
        self.assertEqual(json.loads(self.settings.value("audio")), {"output": "saved device", "input": "new"})

    def test_no_speech_hotkey_tray_actions_or_project_reader_until_enabled(self):
        self.enterContext(patch("voice.background.QSystemTrayIcon.isSystemTrayAvailable", return_value=False))
        start = self.enterContext(patch("voice.background.Shortcuts.start"))
        watch = self.enterContext(patch("voice.background.T3ReplyWatcher"))
        panel = self.panel(asr="qwen3_asr", **{"t3/projects": '{"example":true}'})
        with patch.object(panel.service, "start"):
            panel.enable_desktop()
            bg = panel.background
            start.assert_called_once_with(dictation=True, hold=False, stop=False)
            self.assertFalse(bg.stop_action.isVisible() or bg.mute_action.isVisible())
            self.assertEqual(bg.tray.toolTip(), "Voice")
            watch.assert_not_called()
            self.change(panel, "windows")
            start.assert_called_with(dictation=True, hold=False, stop=True)
            self.assertTrue(bg.stop_action.isVisible() and bg.mute_action.isVisible())
            watch.return_value.start.assert_called_once()
            self.change(panel, "")
            start.assert_called_with(dictation=True, hold=False, stop=False)
            watch.return_value.close.assert_called_once()

    def test_running_agent_disable_keeps_stop_until_idle_and_allows_release_retry(self):
        panel = self.panel(tts="windows", asr="qwen3_asr")
        panel.service.bridge = 17
        panel.action = "live"
        with patch.object(panel.service, "request") as request:
            result = self.change(panel, "")
            self.assertEqual(result["applied"], "next_use")
            self.assertTrue(panel.stop_button.isVisible())
            request.assert_not_called()
            panel._event(dict(id=2, event="done", text="done"))
            self.assertEqual(request.call_args.args, ("unload",))
            self.assertTrue(request.call_args.kwargs["manual_tts"])
            self.assertEqual(request.call_args.kwargs["channel_id"], 17)
            panel._event(dict(id=3, event="error", text="test", tts_unloaded=True, tts_unconfirmed=True))
            panel.show_page("settings")
            retry = panel._picker_widgets["tts"][-1]
            self.assertTrue(retry.isVisible() and retry.isEnabled())
            retry.click()
            panel._event(dict(id=4, event="done", text="已卸载", tts_unloaded=True))
            self.assertFalse(panel.tts_card.isVisible())
            self.change(panel, "windows")
            self.assertFalse(panel._tts_unloaded)

    def test_disabling_during_chat_does_not_speak_queued_replies(self):
        panel = self.panel(tts="windows", agent="cli")
        panel.action = "chat"
        panel._outbox.append("next turn")
        with patch.object(panel.service, "request") as request:
            self.change(panel, "")
            panel._event(dict(id=2, event="done"))
            self.assertEqual(request.call_args.args, ("chat",))
            self.assertEqual(request.call_args.kwargs["tts"]["name"], "")
            self.assertEqual(request.call_args.kwargs["text"], "next turn")
            panel._event(dict(id=3, event="done"))
        self.assertFalse(panel.nav.buttons["reader"].isVisible())

    def test_copy_uses_exact_quoted_portable_path_without_private_settings(self):
        path = self.root / "含空格 ' Voice"
        path.mkdir()
        (path / "VoiceCtl.exe").touch()
        panel = self.panel(**{"t3/launcher": "private-launcher"})
        with patch("voice.desktop.sys.executable", str(path / "runtime/python.exe")), \
                patch("voice.desktop.QApplication.clipboard") as clipboard:
            panel.copy_guide.click()
        prompt = clipboard.return_value.setText.call_args.args[0]
        self.assertIn("含空格 '' Voice", prompt)
        self.assertIn("VoiceCtl.exe' guide", prompt)
        self.assertNotIn("private-launcher", prompt)
