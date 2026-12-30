"""A clean profile can dictate without installing, loading, or advertising optional features."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu

from voice import configuration, control, plugins
from voice.desktop import VoicePanel
from voice.tts_skill import MAX_SKILL_BYTES, import_document, saved_skill, skill_key
from voice.tts_skill_ui import SkillDialog


class OptionalFeaturesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "optional.ini"), QSettings.Format.IniFormat)
        self.installed = {kind: sorted(names) for kind, names in plugins.BUILTINS.items()}
        self.installed["extension"] = []
        self.enterContext(patch.object(plugins, "names", side_effect=self.installed.__getitem__))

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

    def assert_compact_tts(self, panel):
        panel.show_page("settings")
        self.assertTrue(panel.tts_card.isVisible() and panel.tts.isVisible())
        self.assertEqual(panel.tts.currentData(), "")
        self.assertTrue(all(not field.isVisible() for field in (
            *panel._picker_widgets["tts"], panel._load_labels["tts"], panel.preload_tts, panel.global_stop,
            panel.skill_button, panel.skill_hint, panel.narration_card, panel.barge, panel.nav.buttons["reader"])))

    def test_wheel_over_closed_picker_scrolls_settings_even_with_focus(self):
        self.installed["tts"].insert(0, "demo")
        panel = self.panel(tts="demo", asr="qwen3_asr")
        panel.resize(460, 530)
        panel.show_page("settings")
        self.app.processEvents()
        page = panel.pages.currentWidget()
        bar = page.verticalScrollBar()
        picker = panel.tts
        with patch.object(panel.service, "request") as request:
            for focus, delta in ((False, 120), (True, -120)):
                (picker if focus else panel.copy_guide).setFocus()
                page.ensureWidgetVisible(picker, 20, 120)
                self.app.processEvents()
                self.assertEqual(picker.hasFocus(), focus)
                pos = picker.mapTo(panel, picker.rect().center())
                self.assertIs(panel.childAt(pos), picker)
                before = bar.value()
                QTest.wheelEvent(panel.windowHandle(), pos, QPoint(0, delta))
                self.app.processEvents()
                self.assertEqual((picker.currentData(), self.settings.value("tts")), ("demo", "demo"))
                self.assertTrue(panel.nav.buttons["reader"].isVisible())
                self.assertLess((bar.value() - before) * delta, 0)
            request.assert_not_called()
        QTest.keyClick(picker, Qt.Key.Key_Down)
        self.assertEqual(self.settings.value("tts"), "breeze")

    def test_popup_scrolls_without_selecting_until_click(self):
        self.installed["tts"].extend(f"demo-{i}" for i in range(80))
        panel = self.panel(tts="windows")
        panel.show_page("settings")
        self.app.processEvents()
        picker = panel.tts
        panel.pages.currentWidget().ensureWidgetVisible(picker)
        QTest.mouseClick(picker, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        view = picker.view()
        self.assertTrue(view.isVisible())
        bar = view.verticalScrollBar()
        before = bar.value()
        viewport = view.viewport()
        pos = viewport.rect().center()
        popup = view.window()
        QTest.wheelEvent(popup.windowHandle(), viewport.mapTo(popup, pos), QPoint(0, -120))
        self.app.processEvents()
        self.assertGreater(bar.value(), before)
        self.assertEqual(self.settings.value("tts"), "windows")
        index = view.indexAt(pos)
        selected = picker.itemData(index.row())
        self.assertTrue(selected.startswith("demo-"))
        QTest.mouseMove(viewport, pos)
        # Qt suppresses a release immediately after the click that opened the popup.
        QTest.qWait(self.app.doubleClickInterval() + 50)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=pos)
        self.app.processEvents()
        self.assertFalse(view.isVisible())
        self.assertEqual(self.settings.value("tts"), selected)

    def test_installed_plugin_keeps_picker_without_enabling_or_loading_speech(self):
        self.installed["tts"].append("demo")
        panel = self.panel(tts="", preload_tts=True)
        self.assert_compact_tts(panel)
        with patch.object(panel.service, "preload") as warm:
            panel._preload()
            warm.assert_not_called()
        self.assertEqual(self.settings.value("tts"), "")
        panel.tts.setCurrentIndex(panel.tts.findData("demo"))
        panel.tts.activated.emit(panel.tts.currentIndex())
        self.assertTrue(panel.nav.buttons["reader"].isVisible() and panel.preload_tts.isVisible())
        self.assertTrue(all(button.isVisible() for button in panel._picker_widgets["tts"]))
        self.assertEqual(self.settings.value("tts"), "demo")

    def test_explicit_empty_without_prior_use_does_not_advertise_builtins(self):
        panel = self.panel(asr="qwen3_asr", tts="", preload_tts=True)
        panel.show_page("settings")
        self.assertFalse(panel.tts_card.isVisible())

    def test_offline_disable_of_legacy_selection_survives_reopen(self):
        self.settings.setValue("tts", "windows")
        self.change(None, "")
        panel = self.panel()
        self.assert_compact_tts(panel)
        self.assertEqual(self.settings.value("tts"), "")
        self.assertFalse(panel.nav.buttons["reader"].isVisible())

    def test_failed_disable_restores_selection_and_does_not_record_history(self):
        panel = self.panel(tts="windows")
        self.settings.sync()
        with patch("voice.config_store.sync", side_effect=[OSError("write failed"), None]):
            panel.tts.setCurrentIndex(panel.tts.findData(""))
            panel.tts.activated.emit(panel.tts.currentIndex())
        self.assertEqual(panel.tts.currentData(), "windows")
        self.assertEqual(panel.settings.value("tts"), "windows")
        self.assertFalse(panel.settings.contains("ui/tts_used"))
        self.assertTrue(panel.nav.buttons["reader"].isVisible())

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
        self.assertFalse(panel.skill_button.isVisible() or panel.skill_hint.isVisible())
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
        self.assert_compact_tts(panel)
        self.assertEqual(panel.asr.currentData(), "qwen3_asr")
        self.assert_compact_tts(self.panel())

    def test_missing_plugin_does_not_load_windows_or_destroy_saved_selection(self):
        panel = self.panel(asr="qwen3_asr", tts="absent", preload_tts=True)
        self.assertEqual(panel.tts.currentData(), "")
        self.assertFalse(panel.playback_card.isVisible())
        panel.show_page("settings")
        self.assertFalse(panel.tts_card.isVisible())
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

    def test_automatic_reader_needs_speech_but_no_manual_project_and_rejects_stale_offers(self):
        self.enterContext(patch("voice.background.QSystemTrayIcon.isSystemTrayAvailable", return_value=False))
        self.enterContext(patch("voice.background.Shortcuts.start"))
        self.enterContext(patch("voice.background.T3ReplyWatcher.start"))
        activity = self.enterContext(patch("voice.background.T3Activity"))
        panel = self.panel(**{"t3/reply_mode": "auto"})
        panel.show_page("settings")
        panel.enable_desktop()
        bg = panel.background
        self.assertFalse(panel.narration_card.isVisible())
        self.assertIsNone(bg.watcher)
        activity.assert_not_called()
        self.change(panel, "windows")
        watcher = bg.watcher
        self.assertTrue(panel.narration_card.isVisible())
        self.assertFalse(panel.manual_projects.isVisible())
        self.assertIs(watcher._activity, activity.return_value)
        self.assertFalse(panel.projects)
        with patch.object(panel, "_read", side_effect=lambda _: setattr(panel, "action", "read")) as read:
            bg.available = True
            from voice.t3_activity import Reply
            activity.return_value.read.side_effect = [RuntimeError(), [Reply("t", "r", "completed", ("新回复",))]]
            watcher._tick()
            self.assertTrue(panel.reply_error.isVisible())
            watcher._tick()
            self.assertFalse(panel.reply_error.isVisible())
            read.assert_called_once_with("新回复")
            panel.action = None
            panel.reply_mode.buttons["manual"].click()
            self.assertTrue(watcher._cancel.is_set())
            self.assertIsNone(bg.watcher)
            self.assertTrue(panel.manual_projects.isVisible())
            bg.available = True
            self.assertEqual(bg._offer("过期", True, "")["status"], "cleared")
            read.assert_called_once()
        panel.reply_mode.buttons["auto"].click()
        self.change(panel, "")
        self.assertFalse(panel.narration_card.isVisible())
        self.assertIsNone(bg.watcher)
        self.assertEqual(panel.settings.value("t3/reply_mode"), "auto")

    def test_dequeued_reply_cannot_cross_stop_or_scope_change(self):
        from voice.t3_replies import _Run, project_key

        self.enterContext(patch("voice.background.QSystemTrayIcon.isSystemTrayAvailable", return_value=False))
        self.enterContext(patch("voice.background.Shortcuts.start"))
        self.enterContext(patch("voice.background.T3ReplyWatcher.start"))
        self.enterContext(patch("voice.background.T3Activity"))
        panel = self.panel(tts="windows", **{"t3/projects": '{"example":true}'})
        panel.enable_desktop()
        bg = panel.background
        self.enterContext(patch.object(panel.service, "stop"))
        read = self.enterContext(patch.object(panel, "_read"))
        pool = self.enterContext(ThreadPoolExecutor(1))
        for mode, other in (("manual", "auto"), ("auto", "manual")):
            for operation in ("stop", "switch"):
                with self.subTest(mode=mode, operation=operation):
                    read.reset_mock()
                    panel.reply_mode.buttons[mode].click()
                    bg.available = True
                    watcher = bg.watcher
                    key = "" if mode == "auto" else project_key("example")
                    watcher._queue(_Run("example", key, "t", "r"), "旧回复", True)
                    dequeued, resume = Event(), Event()

                    def paused(*args, **kwargs):
                        dequeued.set()
                        if resume.wait(2):
                            return bg._offer(*args, **kwargs)

                    with patch.object(watcher, "_speak", paused):
                        future = pool.submit(watcher._drain)
                        self.assertTrue(dequeued.wait(1))
                        if operation == "stop":
                            panel.stop()
                        else:
                            panel.reply_mode.buttons[other].click()
                            panel.reply_mode.buttons[mode].click()
                        bg.available = True
                        resume.set()
                        deadline = time.monotonic() + 1
                        while not future.done() and time.monotonic() < deadline:
                            self.app.processEvents()
                            time.sleep(0.001)
                        future.result(timeout=1)
                        self.app.processEvents()
                    read.assert_not_called()
                    bg.watcher._queue(_Run("example", key, "t", "next"), "新回复", True)
                    bg.watcher._drain()
                    read.assert_called_once_with("新回复")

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
            self.assertFalse(panel.preload_tts.isVisible() or panel.global_stop.isVisible())
            self.assertEqual(panel._load_labels["tts"].text(), "卸载未确认")
            retry.click()
            panel._event(dict(id=4, event="done", text="已卸载", tts_unloaded=True))
            self.assert_compact_tts(panel)
            panel.tts.setCurrentIndex(panel.tts.findData("windows"))
            panel.tts.activated.emit(panel.tts.currentIndex())
            self.assertFalse(panel._tts_unloaded)
            self.assertEqual(panel._load_labels["tts"].text(), "按需加载")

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
        self.assertIn("VoiceCtl.exe' app status", prompt)
        self.assertIn("app restart --dry-run --instance", prompt)
        self.assertIn("VoiceCtl.exe' tts-skill", prompt)
        self.assertIn("只听写时跳过", prompt)
        self.assertNotIn("private-launcher", prompt)

    def skill_dialog(self, panel):
        dialog = SkillDialog(panel, panel.tts.currentData(), panel._ctl_command())
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertTrue(dialog.process.waitForFinished(15000), dialog.note.text())
        self.app.processEvents()
        self.assertTrue(dialog.load.isEnabled(), dialog.note.text())
        return dialog

    def test_skill_timeout_and_invalid_output_preserve_helpful_message(self):
        from PySide6.QtCore import QProcess

        panel = self.panel(tts="windows")
        with patch("voice.tts_skill_ui.QProcess.start"):
            dialog = SkillDialog(panel, "windows", "VoiceCtl")
        self.addCleanup(dialog.close)
        for payload in (b"", b"not json"):
            with patch.object(dialog.process, "readAllStandardOutput", return_value=payload):
                dialog._loaded(0, QProcess.ExitStatus.NormalExit)
                self.assertIn("检查插件", dialog.note.text())
                self.assertFalse(dialog.save.isEnabled())
        with patch.object(dialog.process, "state", return_value=QProcess.ProcessState.Running), \
                patch.object(dialog.process, "kill"):
            dialog._timeout()
            dialog._loaded(1, QProcess.ExitStatus.CrashExit)
        self.assertIn("超时", dialog.note.text())

    def test_skill_import_review_cancel_retry_live_update_reopen_switch_and_reset(self):
        panel = self.panel(tts="breeze")
        panel.show_page("settings")
        self.assertTrue(panel.skill_button.isVisible())
        self.assertIn("Breeze", panel.skill_hint.text())
        path = self.root / "说话方式.md"
        body = "# 慢一点\n[示例](file:///ignore)\n<!-- cue: [笑] -->"
        path.write_bytes(body.replace("\n", "\r\n").encode("utf-8-sig"))
        self.enterContext(patch("voice.tts_skill_ui.QFileDialog.getOpenFileName", return_value=(str(path), "")))
        dialog = self.skill_dialog(panel)
        self.assertIn("轻快", dialog.capabilities.text())
        self.assertIn("[笑]", dialog.capabilities.text())
        original = dialog.body.toPlainText()
        self.assertIn("Breeze", original)
        dialog.load.click()
        self.assertIn("breeze", dialog.target.text())
        self.assertEqual(dialog.body.toPlainText(), body)
        self.assertFalse(dialog.copy.isEnabled())
        dialog.reject()
        self.assertIsNone(saved_skill(self.settings, "breeze"))

        def review(dialog):
            dialog.show()
            dialog.process.waitForFinished(15000)
            dialog.load.click()
            path.write_text("文件后来被修改", encoding="utf-8")
            with patch("voice.desktop.write_fields", side_effect=OSError):
                dialog.save.click()
            self.assertIn("无法保存", dialog.note.text())
            self.assertIsNone(saved_skill(panel.settings, "breeze"))
            dialog.save.click()
            return dialog.result()

        with patch.object(SkillDialog, "exec", review), patch.object(panel.service, "bridge_control") as send:
            panel.skill_button.click()
            send.assert_called_once_with("tts_skill", engine="breeze", body=body)
        self.assertEqual(saved_skill(panel.settings, "breeze").body, body)
        self.assertIn("自定义", panel.skill_hint.text())
        with patch.object(panel.service, "request") as run:
            panel._request("chat", text="你好")
            self.assertEqual(run.call_args.kwargs["tts_skill"], body)
            self.assertNotIn("tts_skill", run.call_args.kwargs["tts"]["options"])
            panel._event(dict(id=1, event="done"))

        other = QSettings(str(self.root / "other.ini"), QSettings.Format.IniFormat)
        self.assertIsNone(saved_skill(other, "breeze"))
        self.assertIsNone(saved_skill(panel.settings, "Breeze"))
        panel.close()
        self.settings = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        panel = self.panel()
        panel.show_page("settings")
        self.change(panel, "windows")
        self.assertIn("Windows", panel.skill_hint.text())
        dialog = self.skill_dialog(panel)
        self.assertIn("自然文本", dialog.body.toPlainText())
        self.assertNotIn(body, dialog.body.toPlainText())
        dialog.reject()
        self.change(panel, "breeze")
        dialog = self.skill_dialog(panel)
        self.assertEqual(dialog.body.toPlainText(), body)
        with patch("voice.tts_skill_ui.QApplication.clipboard") as copy:
            dialog.copy.click()
        prompt = copy.return_value.setText.call_args.args[0]
        self.assertIn("tts-skill", prompt)
        self.assertNotIn(body, prompt)
        dialog.load.click()
        dialog.save.click()
        self.assertEqual(saved_skill(panel.settings, "breeze").body, "文件后来被修改")
        dialog = self.skill_dialog(panel)
        dialog.restore.click()
        self.assertEqual(dialog.body.toPlainText(), original)
        self.assertTrue(panel.settings.contains(skill_key("breeze")))
        dialog.save.click()
        self.assertFalse(panel.settings.contains(skill_key("breeze")))
        self.change(panel, "")
        self.assertFalse(panel.skill_button.isVisible())

    def test_skill_invalid_files_and_dialog_cancel_do_not_replace_saved_document(self):
        panel = self.panel(tts="windows")
        panel._store({skill_key("windows"): json.dumps("原规则")})
        dialog = self.skill_dialog(panel)
        path = self.root / "规则.markdown"
        with patch("voice.tts_skill_ui.QFileDialog.getOpenFileName") as choose:
            choose.return_value = ("", "")
            dialog.load.click()
            self.assertFalse(dialog.save.isEnabled())
            path.write_bytes(b"# Preview")
            choose.return_value = (str(path), "")
            dialog.load.click()
            self.assertTrue(dialog.save.isEnabled())
            for raw in (b"", b"\xff", b"a\x00b", b"  ", b"x" * (MAX_SKILL_BYTES + 1)):
                path.write_bytes(raw)
                choose.return_value = (str(path), "")
                dialog.load.click()
                self.assertIn("未导入", dialog.note.text())
                self.assertEqual(dialog.body.toPlainText(), "原规则")
                self.assertFalse(dialog.save.isEnabled())
            path.write_bytes(b"x" * MAX_SKILL_BYTES)
            self.assertEqual(len(import_document(path, "windows").body), MAX_SKILL_BYTES)
            with self.assertRaises(ValueError):
                import_document(self.root / "optional.ini", "windows")
        dialog.restore.click()
        dialog.reject()
        self.assertEqual(saved_skill(panel.settings, "windows").body, "原规则")
