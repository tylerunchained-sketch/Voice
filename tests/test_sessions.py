"""In-session switches. No account, keyboard hook, sound device or network access."""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox

from test_channel import Echo, Transport, request
from voice.desktop import VoicePanel
from voice.models import ProfileConfig
from voice.runtime import Runtime


def state(number=1, profile="one", **updates):
    data = dict(id=31, event="controls", scope=dict(profile=profile, provider="codex", revision=number),
                profiles=["one", "two"], agent="cli", model="small", models=["small", "large"], effort="medium",
                asr_engine="qwen3_asr", asr_choices=["qwen3_asr", "omni_30b"], voice=True, listening=True,
                tts=True, outdoor_enabled=False, barge=True, applied="")
    return {**data, **updates}


class SessionPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.panel = VoicePanel(QSettings(str(root / "ui.ini"), QSettings.Format.IniFormat))
        self.addCleanup(self.panel.shutdown)
        self.addCleanup(self.panel.close)
        self.panel.show_page("settings")
        self.panel.show()
        self.panel.service.bridge = 31
        self.panel.service.active = 32
        self.panel.action = "live"
        self.desktop = self.enterContext(patch.object(self.panel.service, "control"))
        self.channel = self.enterContext(patch.object(self.panel.service, "bridge_control"))
        self.card = self.panel.agent_choices
        self.panel._channel_event(state())
        self.app.processEvents()

    def choose(self, combo, value):
        index = combo.findData(value)
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)

    def enter_model(self, model):
        self.start_model(model)
        QTest.keyClick(self.card.model.lineEdit(), Qt.Key.Key_Return)

    def start_model(self, model):
        edit = self.card.model.lineEdit()
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, model)

    def finish_typing(self):
        # Route through the window so keys follow the actual focus after the event.
        self.app.processEvents()
        for key in (Qt.Key.Key_I, Qt.Key.Key_D, Qt.Key.Key_Return):
            QTest.keyClick(self.panel.windowHandle(), key)

    def defaults(self):
        from voice.preferences import save_cli

        self.panel.action = None
        self.panel.service.active = None
        self.panel.agent.setCurrentIndex(self.panel.agent.findData("cli"))
        self.panel.settings.setValue("agent", "cli")
        save_cli(self.panel.settings, dict(provider="codex", model="saved", effort="low", cwd="project"),
                 {"agy": dict(model="other", effort="high")})
        self.panel._refresh_choices()
        self.panel._refresh()
        self.card.scope.buttons[None].click()

    def test_disconnect_while_typing_cannot_redirect_keys_to_defaults(self):
        self.defaults()
        c, p = self.card, self.panel
        c.scope.buttons[c.channel].click()
        self.start_model("draft-")
        p.service.bridge = None
        p._channel_event(dict(id=31, event="stopped"))
        self.finish_typing()
        self.assertEqual(p.spec("agent")["options"]["model"], "saved")
        self.assertEqual(c.model.currentText(), "saved")
        self.assertFalse(c.model.hasFocus())
        self.assertIn("未提交", p.notice.text())
        self.channel.assert_not_called()

    def test_disconnect_while_typing_cannot_redirect_keys_to_desktop(self):
        c, p = self.card, self.panel
        p._event(state(id=32))
        self.start_model("draft-")
        p.service.bridge = None
        p._channel_event(dict(id=31, event="stopped"))
        self.finish_typing()
        self.desktop.assert_not_called()
        self.assertIs(c.current, c.desktop)
        self.assertFalse(c.model.hasFocus())

    def test_stopped_desktop_cannot_finish_a_parked_default_draft(self):
        self.defaults()
        c, p = self.card, self.panel
        p.service.bridge = None
        p._channel_event(dict(id=31, event="stopped"))
        p.action, p.service.active = "live", 32
        p._event(state(id=32))
        c.scope.buttons[None].click()
        self.start_model("default-")
        c.scope.buttons[c.desktop].click()
        self.start_model("temporary-")
        p.service.active = None
        p._event(dict(id=32, event="stopped"))
        self.finish_typing()
        self.assertEqual(p.spec("agent")["options"]["model"], "saved")
        self.assertEqual(c.model.currentText(), "default-")
        self.assertIn("未提交", p.notice.text())
        self.desktop.assert_not_called()

    def test_default_draft_does_not_follow_a_spoken_provider_change(self):
        self.defaults()
        c, p = self.card, self.panel
        p.action, p.service.active = "live", 32
        p._event(state(id=32))
        self.start_model("future-")
        p._event(dict(id=32, event="settings", options=dict(agent=dict(
            name="cli", options=dict(provider="agy", model="later")))))
        self.finish_typing()
        self.assertEqual(p.spec("agent")["options"], dict(provider="agy", model="later"))
        self.assertEqual(c.model.currentText(), "later")
        self.assertFalse(c.model.hasFocus())
        self.choose(c.provider, "codex")
        self.assertEqual(c.model.currentText(), "future-")
        self.assertEqual(p.spec("agent")["options"]["model"], "saved")
        c.model.setFocus()
        self.finish_typing()
        self.assertEqual(p.spec("agent")["options"]["model"], "future-id")
        self.assertIn("已保存", p.notice.text())

    def test_default_draft_merges_an_effort_refresh_without_reverting_it(self):
        self.defaults()
        c, p = self.card, self.panel
        self.start_model("future-")
        newer = dict(provider="codex", model="saved", effort="high", cwd="updated")
        p._apply_spoken(dict(options=dict(agent=dict(name="cli", options=newer))))
        self.assertTrue(c.effort.buttons["high"].isChecked())
        self.finish_typing()
        self.assertEqual(p.spec("agent")["options"], dict(newer, model="future-id"))
        self.channel.assert_not_called()

    def test_external_save_during_default_edit_survives_cancel_and_late_desktop_echo(self):
        from voice.control import dispatch

        self.defaults()
        c, p = self.card, self.panel
        p.action, p.service.active = "live", 32
        p._event(state(id=32))
        self.start_model("draft-")
        dispatch(p.settings, dict(action="apply", expected=None, dry_run=False,
                                  patch={"agent.cli": {"model": "external", "effort": "high"}}), p)
        self.finish_typing()
        p._apply_spoken(dict(options=dict(agent=dict(name="cli", options=dict(provider="agy", model="late")))))
        self.assertEqual(c.model.currentText(), "draft-")
        c.model.setFocus()
        QTest.keyClick(p.windowHandle(), Qt.Key.Key_Escape)
        self.assertEqual(c.model.currentText(), "external")
        self.assertTrue(c.effort.buttons["high"].isChecked())
        self.assertEqual(p.spec("agent")["options"]["model"], "external")
        self.desktop.assert_not_called()
        self.channel.assert_not_called()

    def test_refresh_keeps_the_cursor_and_submits_only_to_the_latest_scope(self):
        c, p = self.card, self.panel
        self.start_model("draft--end")
        c.model.lineEdit().setCursorPosition(6)
        p._channel_event(state(2, effort="high", models=["small", "new"]))
        self.assertEqual(c.model.currentText(), "draft--end")
        self.finish_typing()
        self.channel.assert_called_once_with("adjust", scope=state(2)["scope"], field="model", value="draft-id-end")
        p._channel_event(state(3))
        self.assertEqual(c.model.currentText(), "small")
        self.assertFalse(c.draft_hint.isVisible())

    def test_changed_model_keeps_draft_but_requires_refocus_and_escape_restores_latest(self):
        self.defaults()
        c, p = self.card, self.panel
        self.start_model("next-")
        p._apply_spoken(dict(options=dict(agent=dict(name="cli", options=dict(provider="codex", model="new")))))
        self.finish_typing()
        self.assertEqual(c.model.currentText(), "next-")
        self.assertEqual(p.spec("agent")["options"]["model"], "new")
        self.assertIn("new", c.draft_hint.text())
        c.model.setFocus()
        QTest.keyClick(p.windowHandle(), Qt.Key.Key_Escape)
        self.assertEqual(c.model.currentText(), "new")
        self.assertFalse(c.draft_hint.isVisible())
        self.channel.assert_not_called()
        QTest.keyClick(p.windowHandle(), Qt.Key.Key_Escape)
        self.channel.assert_called_once_with("interrupt")

    def test_manual_switch_restores_drafts_and_disconnect_expires_channel_edits(self):
        self.defaults()
        c, p = self.card, self.panel
        self.start_model("default-")
        QTest.mouseClick(c.scope.buttons[c.channel], Qt.MouseButton.LeftButton)
        self.assertEqual(c.model.currentText(), "small")
        self.start_model("first-")
        p._channel_event(state(2, profile="two"))
        self.finish_typing()
        self.assertEqual(c.model.currentText(), "small")
        self.start_model("second-")
        p._channel_event(state(3, profile="one"))
        self.assertEqual(c.model.currentText(), "first-")
        c.scope.buttons[None].click()
        self.assertEqual(c.model.currentText(), "default-")
        p._channel_event(dict(id=31, event="stopped"))
        p._channel_event(state())
        c.scope.buttons[c.channel].click()
        self.assertEqual(c.model.currentText(), "small")
        self.assertFalse(c.draft_hint.isVisible())
        self.assertEqual(p.spec("agent")["options"]["model"], "saved")
        self.channel.assert_not_called()

    def test_manual_switch_does_not_commit_an_exact_match_on_focus_loss(self):
        self.defaults()
        c = self.card
        c.scope.buttons[c.channel].click()
        self.start_model("large")
        QTest.mouseClick(c.scope.buttons[None], Qt.MouseButton.LeftButton)
        self.channel.assert_not_called()
        c.scope.buttons[c.channel].click()
        self.assertEqual(c.model.currentText(), "large")
        self.assertTrue(c.draft_hint.isVisible())

    def test_explicit_popup_pick_commits_once_instead_of_the_draft(self):
        c = self.card
        self.start_model("incomplete-")
        c.model.showPopup()
        self.app.processEvents()
        view = c.model.view()
        row = c.model.model().index(c.model.findData("large"), 0)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(row).center())
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="model", value="large")
        self.panel._channel_event(state(2, model="large"))
        self.assertEqual(c.model.currentText(), "large")
        self.assertFalse(c.draft_hint.isVisible())

    def test_one_editor_switches_scope_and_restores_backend_defaults_after_restart(self):
        c, p = self.card, self.panel
        self.defaults()
        self.assertTrue(p.agent.isVisible() and c.provider.isVisible())
        self.assertFalse(c.profile.isVisible() or c.voice_row.isVisible() or c.reset.isVisible())
        self.assertEqual(c.model.currentText(), "saved")
        self.choose(c.provider, "agy")
        self.assertEqual(c.model.currentText(), "other")
        self.assertTrue(c.effort.buttons["high"].isChecked())
        self.enter_model("next-model")
        c.effort.buttons["xhigh"].click()
        self.assertEqual(p.spec("agent")["options"]["cwd"], "project")
        c.scope.buttons[c.channel].click()
        self.assertFalse(p.agent.isVisible())
        self.assertIn("next-model", c.summary.text())
        self.assertIn("断开", c.hint.text())
        self.assertEqual(c.model.currentText(), "small")
        self.assertEqual([w for w in p.findChildren(QComboBox) if w.accessibleName() == "模型"], [c.model])
        self.channel.assert_not_called()
        self.choose(c.profile, "two")
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="profile_id", value="two")
        p._channel_event(state(2, profile="two", model="large", profile_labels={"two": "阅读"}))
        self.assertEqual((c.profile.currentText(), c.model.currentText()), ("阅读", "large"))
        self.choose(c.provider, "claude")
        self.channel.assert_called_with("adjust", scope=state(2, profile="two")["scope"],
                                        field="provider", value="claude")
        p.service.bridge = None
        p._channel_event(dict(id=31, event="stopped"))
        self.assertFalse(c.scope.widget.isVisible() or c.channel.waiting)
        self.assertTrue(c.model.isEnabled() and p.agent.isVisible())
        self.assertEqual(c.model.currentText(), "next-model")
        p.settings.sync()
        reopened = VoicePanel(QSettings(p.settings.fileName(), QSettings.Format.IniFormat))
        self.addCleanup(reopened.shutdown)
        self.addCleanup(reopened.close)
        editor = reopened.agent_choices
        self.assertTrue(editor.scope.widget.isHidden())
        self.assertEqual((editor.provider.currentData(), editor.model.currentText()), ("agy", "next-model"))
        self.assertTrue(editor.effort.buttons["xhigh"].isChecked())
        self.choose(editor.provider, "codex")
        self.assertEqual(editor.model.currentText(), "saved")
        self.assertTrue(editor.effort.buttons["low"].isChecked())

    def test_remote_changes_while_editing_defaults_do_not_steal_the_edit_or_send_it(self):
        from voice.control import dispatch

        self.defaults()
        c, p = self.card, self.panel
        c.model.setEditText("draft")
        p._bridge_discord = dict(shared_models=True)
        p._channel_event(state(2, profile="two", model="large"))
        session = dispatch(p.settings, {"action": "status"}, p)["sessions"]["channel"]
        result = dispatch(p.settings, dict(action="session", session="channel", instance=p.control_id,
                          id=31, scope=session["scope"], field="effort", value="high"), p)
        self.assertTrue(result["queued"])
        self.assertTrue(c.model.isEnabled())
        self.assertEqual(c.model.currentText(), "draft")
        c.model.lineEdit().returnPressed.emit()
        self.assertEqual(p.spec("agent")["options"]["model"], "draft")
        self.channel.assert_called_once_with("adjust", scope=session["scope"], field="effort", value="high")
        c.scope.buttons[c.channel].click()
        self.assertFalse(c.effort.widget.isEnabled())
        self.assertIn("共用", c.hint.text())
        p._channel_event(state(3, profile="two", model="large", effort="high"))
        self.assertTrue(c.effort.buttons["high"].isChecked())
        self.assertIn("draft", c.summary.text())
        self.assertEqual(c.model.currentText(), "large")

    def test_live_desktop_saves_unless_defaults_are_edited_separately(self):
        self.defaults()
        c, p = self.card, self.panel
        p.action, p.service.active = "live", 32
        p._event(state(id=32, profiles=["one"]))
        c.scope.buttons[c.desktop].click()
        self.assertFalse(c.profile.isVisible())
        self.enter_model("desktop-model")
        self.desktop.assert_called_once_with("adjust", scope=state()["scope"], field="model", value="desktop-model")

        def update(model, revision):
            p._event(dict(id=32, event="settings", options=dict(agent=dict(
                name="cli", options=dict(provider="codex", model=model, effort="medium")))))
            p._event(state(revision, id=32, profiles=["one"], model=model))

        update("desktop-model", 2)
        self.assertIn("相同", c.summary.text())
        self.assertEqual(p.spec("agent")["options"]["model"], "desktop-model")
        c.scope.buttons[None].click()
        self.enter_model("future")
        update("later", 3)
        self.assertEqual(c.model.currentText(), "future")
        c.scope.buttons[c.desktop].click()
        self.assertIn("只影响", c.hint.text())
        self.assertEqual(c.model.currentText(), "later")
        self.assertIn("future", c.summary.text())
        self.channel.assert_not_called()

    def test_first_connection_waits_for_the_default_popup_to_close(self):
        self.defaults()
        c, p = self.card, self.panel
        page = p.pages.currentWidget()
        p.resize(400, 520)
        for combo in (p.agent, c.model, c.provider):
            with self.subTest(combo=combo.accessibleName()):
                p.service.bridge = None
                p._channel_event(dict(id=31, event="stopped"))
                self.app.processEvents()
                if combo is not p.agent:
                    self.start_model("draft-")
                page.ensureWidgetVisible(combo)
                combo.showPopup()
                self.app.processEvents()
                view = combo.view()
                self.assertTrue(view.isVisible())
                before = combo.mapToGlobal(combo.rect().center())
                p.service.bridge = 31
                p._channel_event(state())
                p._channel_event(state(2, model="large"))
                self.app.processEvents()
                self.assertEqual(combo.mapToGlobal(combo.rect().center()), before)
                self.assertTrue(view.isVisible())
                if combo is c.provider:
                    row = view.model().index(combo.findData("agy"), 0)
                    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(row).center())
                else:
                    QTest.keyClick(view, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.assertFalse(view.isVisible())
                self.assertTrue(c.scope.buttons[None].isChecked())
                self.assertEqual(page.widget().layout().indexOf(c), 0)
                if combo is c.provider:
                    self.assertEqual(p.spec("agent")["options"]["provider"], "agy")
                    self.choose(c.provider, "codex")
                self.assertEqual(c.model.currentText(), "saved" if combo is p.agent else "draft-")
                self.assertEqual(c.channel.state["model"], "large")
                self.assertEqual(p.spec("agent")["options"]["model"], "saved")
                self.channel.assert_not_called()

    def test_first_connection_keeps_a_default_edit_visible_and_bound_to_defaults(self):
        self.defaults()
        c, p = self.card, self.panel
        p.resize(400, 520)
        p.service.bridge = None
        p._channel_event(dict(id=31, event="stopped"))
        self.app.processEvents()
        page = p.pages.currentWidget()
        page.ensureWidgetVisible(c.model)
        self.assertFalse(c.model.visibleRegion().isEmpty())
        self.choose(c.model, "")
        self.assertEqual(c.model.currentText(), "")
        edit = c.model.lineEdit()
        edit.setFocus()
        QTest.keyClicks(edit, "saved-later")
        p.service.bridge = 31
        p._channel_event(state())
        self.app.processEvents()
        self.assertFalse(c.model.visibleRegion().isEmpty())
        self.assertTrue(c.scope.buttons[None].isChecked())
        QTest.keyClick(edit, Qt.Key.Key_Return)
        self.assertEqual(p.spec("agent")["options"]["model"], "saved-later")
        self.enter_model("W" * 80)
        c.scope.buttons[c.channel].click()
        self.app.processEvents()
        self.assertEqual(page.horizontalScrollBar().maximum(), 0)
        self.assertIn("W" * 80, c.summary.toolTip())
        self.assertEqual(c.model.currentText(), "small")
        self.channel.assert_not_called()

    def test_api_and_cli_do_not_share_provider_or_empty_model_semantics(self):
        self.defaults()
        c, p = self.card, self.panel
        self.choose(p.agent, "chat_api")
        self.assertFalse(c.provider.isVisible())
        self.enter_model("api-model")
        c.model.clearEditText()
        QTest.keyClick(c.model.lineEdit(), Qt.Key.Key_Return)
        self.assertEqual(c.model.currentText(), "api-model")
        self.assertIn("模型 ID", p.notice.text())
        c.scope.buttons[c.channel].click()
        self.assertTrue(c.provider.isVisible())
        self.choose(c.model, "")
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="model", value="")
        p._channel_event(state(2, model=""))
        self.assertEqual(c.model.currentText(), "")
        self.assertEqual(p.spec("agent")["options"]["model"], "api-model")

    def test_voice_controls_and_reset_target_the_visible_session_at_minimum_width(self):
        c, p = self.card, self.panel
        p.resize(400, 520)
        p._event(state(id=32, model="desktop"))
        self.app.processEvents()
        self.assertEqual(p.pages.currentWidget().horizontalScrollBar().maximum(), 0)
        for widget in (c.profile, c.model, c.effort.widget, c.asr, c.outdoor, c.barge):
            self.assertTrue(widget.isVisible())
            self.assertTrue(c.rect().contains(widget.mapTo(c, widget.rect().bottomRight())))
        c.outdoor.click()
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="outdoor_enabled", value=True)
        c.scope.buttons[c.desktop].click()
        c.barge.click()
        self.desktop.assert_called_once_with("adjust", scope=state()["scope"], field="barge", value=False)
        p._channel_event(state(2, outdoor_enabled=True))
        self.assertTrue(c.desktop.waiting)
        c.scope.buttons[c.channel].click()
        self.assertTrue(c.outdoor.isChecked() and c.barge.isChecked())
        self.choose(c.asr, "omni_30b")
        self.channel.assert_called_with("adjust", scope=state(2)["scope"], field="asr_engine", value="omni_30b")
        p._channel_event(state(3, asr_engine="omni_30b"))
        c.reset.click()
        self.channel.assert_called_with("adjust", scope=state(3)["scope"], field="new_session", value=True)

    def test_a_pressed_effort_cannot_cross_scopes_on_disconnect(self):
        self.defaults()
        c = self.card
        c.scope.buttons[c.channel].click()
        c.effort.group.buttonPressed.emit(c.effort.buttons["high"])
        self.panel._channel_event(dict(id=31, event="stopped"))
        c.change("effort", "high")
        self.assertEqual(self.panel.spec("agent")["options"]["effort"], "low")
        self.assertTrue(c.effort.buttons["low"].isChecked())
        self.channel.assert_not_called()

    def test_snapshots_are_quiet_and_actions_target_only_the_selected_session(self):
        self.assertTrue(self.card.isVisible())
        self.assertTrue(self.card.provider.isVisible())
        self.assertEqual(self.card.model.currentText(), "small")
        self.assertEqual(self.card.effort.buttons["medium"].isChecked(), True)
        self.channel.assert_not_called()
        self.card.effort.buttons["high"].click()
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="effort", value="high")
        self.assertFalse(self.card.model.isEnabled())
        self.panel._channel_event(state(2, effort="high"))
        self.assertTrue(self.card.model.isEnabled())
        self.card.model.setEditText("other-model")
        self.card.model.lineEdit().returnPressed.emit()
        self.channel.assert_called_with("adjust", scope=state(2)["scope"], field="model", value="other-model")
        self.desktop.assert_not_called()
        self.panel._event(state(id=32))
        self.panel._new_chat()
        self.desktop.assert_called_once_with("adjust", scope=state()["scope"], field="new_session", value=True)
        self.assertEqual(self.channel.call_count, 2)
        self.panel._channel_event(dict(id=31, event="stopped"))
        self.assertTrue(self.card.scope.buttons[self.card.channel].isHidden())
        self.assertIs(self.card.current, self.panel.desktop_controls)
        self.assertTrue(self.card.isVisible())

    def test_linked_channel_choices_are_scoped_and_never_overwrite_later_local_edits(self):
        key = "options/channel/discord"
        options = dict(guild="1", user="2", channel="3", profiles="second=4", shared_models=True)
        self.panel.settings.setValue(key, json.dumps(options))
        self.panel._bridge_discord = options
        event = dict(event="channel_settings", fields={"panel_provider": "agy", "profile_efforts": "second.agy=low"})
        self.panel._channel_event(event)
        current = json.loads(self.panel.settings.value(key))
        self.assertEqual(current, {**options, **event["fields"]})
        self.assertFalse(self.panel.settings.contains("options/agent/cli"))
        edited = dict(current, user="99")
        self.panel.settings.setValue(key, json.dumps(edited))
        self.panel._channel_event(dict(event="channel_settings", fields={"panel_provider": "codex"}))
        self.assertEqual(json.loads(self.panel.settings.value(key)), edited)
        self.panel._channel_event(dict(event="channel_settings", fields={"user": "1"}))
        self.assertEqual(json.loads(self.panel.settings.value(key)), edited)

    def test_pressed_effort_cannot_change_a_profile_selected_during_the_click(self):
        self.card.effort.group.buttonPressed.emit(self.card.effort.buttons["low"])
        self.panel._channel_event(state(2, profile="two", effort="xhigh"))
        self.card.change("effort", "low")
        self.channel.assert_not_called()
        self.assertTrue(self.card.effort.buttons["xhigh"].isChecked())
        self.assertIn("会话已更换", self.panel.notice.text())

    def test_declined_model_change_restores_the_accepted_value_and_hint(self):
        self.card.model.setCurrentIndex(1)
        self.card.model.setEditText("rejected draft")
        self.panel._channel_event(state(2))
        self.assertEqual(self.card.model.currentText(), "small")
        self.assertIn("回车", self.card.model.toolTip())

    def test_key_driven_new_chat_is_not_blocked_by_an_abandoned_effort_click(self):
        self.panel._event(state(id=32))
        self.card.scope.buttons[self.card.desktop].click()
        self.card.effort.group.buttonPressed.emit(self.card.effort.buttons["low"])
        self.panel._event(state(2, id=32))
        self.panel._new_chat()
        self.desktop.assert_called_once_with("adjust", scope=state(2)["scope"], field="new_session", value=True)

    def test_cli_presets_survive_switch_and_relaunch_without_moving_the_working_directory(self):
        from voice.agents import CommandAgent
        from voice.preferences import OptionsDialog, cli_presets, option_key, save_cli, specification

        settings = self.panel.settings
        original = dict(provider="custom", model="original", executable="example.exe", args='["--example"]',
                        cwd="example-folder", models="original\nsecond", effort="high")
        settings.setValue("agent", "cli")
        settings.setValue(option_key("agent", "cli"), json.dumps(original))
        self.panel._apply_spoken(dict(options=dict(agent=dict(name="cli", options=dict(
            provider="codex", model="changed", cwd="example-folder")))))
        settings.sync()
        reopened = QSettings(settings.fileName(), QSettings.Format.IniFormat)
        active = specification(reopened, "agent", "cli")["options"]
        self.assertEqual(active["provider"], "codex")
        stored = cli_presets(reopened)
        self.assertEqual(stored["custom"]["executable"], "example.exe")
        self.assertNotIn("cwd", stored["custom"])
        dialog = OptionsDialog(self.panel, "agent", "cli", active,
                               schema=CommandAgent.fields(), presets=stored)
        self.addCleanup(dialog.deleteLater)
        picker = dialog.fields["provider"]

        def select(name):
            picker.setCurrentIndex(picker.findData(name))
            picker.activated.emit(picker.currentIndex())

        select("custom")
        self.assertEqual({k: dialog.options()[k] for k in original}, original)
        dialog.fields["cwd"].setText("new-project")
        dialog.fields["executable"].setText("unsaved.exe")
        select("agy")
        self.assertEqual(dialog.options()["executable"], "")
        self.assertEqual(dialog.options()["args"], "[]")
        self.assertEqual(dialog.options()["cwd"], "new-project")
        select("custom")
        self.assertEqual(dialog.options()["executable"], "unsaved.exe")
        dialog.reject()
        self.assertEqual(cli_presets(reopened)["custom"]["executable"], "example.exe")
        save_cli(reopened, dialog.options(), dialog.presets)
        self.assertEqual(cli_presets(reopened)["custom"]["executable"], "unsaved.exe")
        self.assertEqual(cli_presets(reopened)["codex"]["model"], "changed")

    def test_unused_cli_launch_options_only_go_to_desktop_live_session(self):
        from voice.preferences import save_cli

        self.panel.agent.setCurrentIndex(self.panel.agent.findData("cli"))
        save_cli(self.panel.settings, dict(provider="codex", cwd="project"), {
            "custom": {"executable": "unused.exe", "args": '["private-fixture"]', "cwd": "another"}
        })
        self.panel.action = None
        with patch.object(self.panel.service, "request") as local:
            self.panel._request("live")
        presets = local.call_args.kwargs["cli_presets"]
        self.assertEqual(presets["custom"]["executable"], "unused.exe")
        self.assertNotIn("cwd", presets["custom"])
        with patch.object(self.panel.service, "connect_channel") as remote:
            self.panel._request("connect")
        self.assertNotIn("cli_presets", remote.call_args.kwargs)
        self.assertNotIn("unused.exe", json.dumps(remote.call_args.kwargs))
        self.assertEqual(remote.call_args.kwargs["agent"]["options"]["cwd"], "project")

    def test_codex_number_edits_only_window_and_survives_provider_switch(self):
        from voice.agents import CommandAgent
        from voice.preferences import OptionsDialog

        def editor(**options):
            dialog = OptionsDialog(self.panel, "agent", "cli", options, schema=CommandAgent.fields())
            self.addCleanup(dialog.deleteLater)
            return dialog

        fresh = editor()
        fresh.show()
        self.app.processEvents()
        self.assertTrue(fresh.codex_window.edit.isVisible())
        self.assertEqual(fresh.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(fresh.codex_window.edit.text(), "")
        fresh.codex_window.edit.setText("700000")
        fresh.accept()
        self.assertTrue(fresh.result())
        self.assertEqual(json.loads(fresh.options()["args"]), ["-c", "model_context_window=700000"])
        other = ["--profile", "local", "-c", "model_auto_compact_token_limit=123"]
        raw = json.dumps(["-cmodel_context_window=300000", *other, "--config=model_context_window=600_000"])
        dialog = editor(args=raw)
        self.assertEqual(dialog.codex_window.edit.text(), "600000")
        self.assertEqual(json.loads(dialog.fields["args"].text()), other)
        self.assertEqual(dialog.options()["args"], raw)
        dialog.codex_window.edit.setText("0")
        dialog.accept()
        self.assertFalse(dialog.result())
        dialog.codex_window.edit.setText("500000")
        dialog.fields["args"].setText('["-c","model_context_window=600000"]')
        dialog.accept()
        self.assertIn("冲突", dialog.hint.text())
        dialog.fields["args"].setText(json.dumps(other))
        self.choose(dialog.fields["provider"], "claude")
        self.assertTrue(dialog.codex_window.isHidden())
        self.assertEqual(dialog.options()["args"], "[]")
        self.choose(dialog.fields["provider"], "codex")
        self.assertEqual(dialog.codex_window.edit.text(), "500000")
        self.assertEqual(json.loads(dialog.options()["args"]), ["-c", "model_context_window=500000", *other])
        dialog.codex_window.edit.clear()
        dialog.accept()
        self.assertTrue(dialog.result())
        self.assertEqual(json.loads(dialog.options()["args"]), other)

    def test_legacy_window_can_be_cleared_in_place_without_promoting_it_to_other_models(self):
        from voice.agents import CommandAgent
        from voice.preferences import OptionsDialog, option_key

        key = option_key("extension", "companion")
        self.panel.settings.setValue(key, '{"daily_astra_544k":true,"reading":true}')
        self.panel.agent.setCurrentIndex(self.panel.agent.findData("cli"))
        dialog = OptionsDialog(self.panel, "agent", "cli", {}, schema=CommandAgent.fields(), legacy_window=True)
        self.assertEqual(dialog.codex_window.edit.text(), "544000")
        self.assertEqual(dialog.options()["args"], "[]")
        dialog.codex_window.edit.clear()
        self.choose(dialog.fields["provider"], "agy")
        self.choose(dialog.fields["provider"], "codex")
        self.assertEqual(dialog.codex_window.edit.text(), "")
        dialog.accept()
        with patch("voice.desktop.OptionsDialog", return_value=dialog) as factory, patch.object(dialog, "exec", return_value=1):
            self.panel._options("agent")
        self.assertTrue(factory.call_args.kwargs["legacy_window"])
        self.assertEqual(json.loads(self.panel.settings.value(key)), {"reading": True})

    def test_codex_window_from_inactive_preset_is_numeric_only_and_companion_edits_preserve_legacy(self):
        from voice.agents import CommandAgent
        from voice.preferences import OptionsDialog, option_key, save_cli

        settings = self.panel.settings
        self.panel.agent.setCurrentIndex(self.panel.agent.findData("cli"))
        self.panel.channel.setCurrentIndex(self.panel.channel.findData("discord"))
        key = option_key("extension", "companion")
        settings.setValue(key, '{"daily_astra_544k":true}')
        with patch("voice.desktop.OptionsDialog") as editor:
            editor.return_value.options.return_value = {"reading": True}
            self.panel._extension_settings("companion")
        self.assertTrue(json.loads(settings.value(key))["daily_astra_544k"])

        dialog = OptionsDialog(self.panel, "agent", "cli", {"provider": "codex"}, schema=CommandAgent.fields(),
                               legacy_window=True)
        self.addCleanup(dialog.deleteLater)
        self.assertIn("model_context_window", dialog.specs["args"]["hint"])
        dialog.fields["args"].setText('["-c","model_context_window=-1"]')
        dialog.accept()
        self.assertIn("正整数", dialog.hint.text())
        dialog.fields["args"].setText('["--other-private-option","--config=model_context_window=600_000"]')
        self.choose(dialog.fields["provider"], "agy")
        dialog.fields["args"].setText('["-c","model_context_window=123"]')
        dialog.accept()
        self.assertTrue(dialog.result())
        save_cli(settings, dialog.options(), dialog.presets)
        self.assertEqual(json.loads(settings.value(key)), {"reading": True})
        with patch.object(self.panel.service, "connect_channel") as remote:
            self.panel._request("connect")
        self.assertEqual(remote.call_args.kwargs["codex_window"], 600000)
        self.assertNotIn("--other-private-option", json.dumps(remote.call_args.kwargs))
        self.assertNotIn("cli_presets", remote.call_args.kwargs)

    def test_channel_arguments_are_local_and_opt_in_per_builtin_backend(self):
        from voice.preferences import option_key, save_cli

        self.panel.agent.setCurrentIndex(self.panel.agent.findData("cli"))
        self.panel.channel.setCurrentIndex(self.panel.channel.findData("discord"))
        self.panel.settings.setValue(option_key("channel", "discord"), '{"use_presets":true}')
        save_cli(self.panel.settings, dict(provider="codex", cwd="project"), {
            "custom": {"executable": "not-shared.exe"},
            "agy": {"executable": "local.exe", "model": "second", "args": '["private"]'}
        })
        with patch.object(self.panel.service, "connect_channel") as remote:
            self.panel._request("connect")
        values = remote.call_args.kwargs["cli_presets"]
        self.assertNotIn("custom", values)
        self.assertEqual(values["agy"], {"executable": "local.exe", "model": "second"})
        self.assertNotIn("cwd", values["codex"])

    def test_browsing_an_unconfigured_backend_does_not_create_a_custom_program(self):
        from voice.agents import CommandAgent
        from voice.preferences import OptionsDialog, cli_presets, save_cli

        original = dict(provider="codex", effort="high", cwd="project")
        dialog = OptionsDialog(self.panel, "agent", "cli", original, schema=CommandAgent.fields())
        self.addCleanup(dialog.deleteLater)
        picker = dialog.fields["provider"]
        effort = dialog.fields["effort"]
        for name in ("custom", "codex"):
            picker.setCurrentIndex(picker.findData(name))
            picker.activated.emit(picker.currentIndex())
            self.assertEqual(effort.currentText(), effort.toolTip())
        save_cli(self.panel.settings, dialog.options(), dialog.presets)
        self.assertNotIn("custom", cli_presets(self.panel.settings))
        self.assertEqual(cli_presets(self.panel.settings)["codex"]["effort"], "high")

    def test_text_only_plugin_hides_voice_and_builtin_controls(self):
        self.panel._channel_event(state(2, agent="fixture", models=[], profiles=["one"], voice=False))
        self.assertFalse(self.card.provider.isVisible())
        self.assertFalse(self.card.profile.isVisible())
        self.assertFalse(self.card.model.isVisible())
        self.assertFalse(self.card.barge.isVisible())
        self.assertTrue(self.card.reset.isVisible())
        self.channel.assert_not_called()

    def test_voice_messages_keep_asr_without_live_toggles_or_default_writeback(self):
        p, c = self.panel, self.card
        p._channel_event(state(2, realtime=False))
        self.assertTrue(c.asr.isVisible())
        self.assertFalse(c.outdoor.isVisible() or c.barge.isVisible() or c.barge_label.isVisible())
        c.barge.click()
        c.outdoor.click()
        self.channel.assert_not_called()
        self.choose(c.asr, "omni_30b")
        self.channel.assert_called_once_with("adjust", scope=state(2)["scope"], field="asr_engine", value="omni_30b")
        p._event(state(id=32, realtime=True))
        c.scope.buttons[c.desktop].click()
        self.assertTrue(c.outdoor.isVisible() and c.barge.isVisible())
        p._channel_event(dict(event="settings", options=dict(barge=False)))
        self.assertTrue(p.barge.isChecked())
        self.assertFalse(p.settings.contains("barge"))
        p._channel_event(state(3))
        c.scope.buttons[c.channel].click()
        self.assertTrue(c.outdoor.isVisible() and c.barge.isVisible())
        p._channel_event(dict(event="settings", options=dict(barge=False)))
        self.assertFalse(p.barge.isChecked())

    def test_recognition_without_speech_has_no_playback_settings(self):
        self.panel._channel_event(state(2, tts=False))
        self.assertTrue(self.card.asr.isVisible() and self.card.outdoor.isVisible())
        self.assertFalse(self.card.barge.isVisible() or self.card.barge_label.isVisible())
        self.assertNotIn("播报", self.card.status.text())
        self.panel._channel_event(state(3, tts=True))
        self.assertTrue(self.card.barge.isVisible() and self.card.barge_label.isVisible())


class LivePanelControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.runtime = Runtime(self.events.append)
        self.addAsyncCleanup(self.runtime.close)
        self.bridge = Transport()
        self.bridge.profiles = {"one": ProfileConfig("one", "101"), "two": ProfileConfig("two", "202")}
        self.factory = self.enterContext(patch("voice.plugins.load", side_effect=self.load))
        self.params = request(key=31, agent="cli")
        self.params["channel"]["name"] = "discord"
        self.params["agent"]["options"] = dict(provider="codex", model="small", models="small\nlarge",
                                              executable="custom-fixture", args='["fixture-private"]')
        await self.runtime.receive(self.params)
        async with asyncio.timeout(2):
            while not any(e["event"] == "ready_channel" for e in self.events):
                await asyncio.sleep(0.01)
        self.session = self.runtime.bridge
        self.group = self.session.agents["one"]
        self.alternate = self.session.agents["two"].slots["agent"][2]

    def load(self, kind, name):
        if kind == "channel":
            return self.bridge
        return Echo() if kind == "agent" else SimpleNamespace(transcribe=Mock(return_value="fixture"))

    def latest(self):
        return next(e for e in reversed(self.events) if e["event"] == "controls")

    async def change(self, field, value, scope=None):
        await self.runtime.receive(dict(id=31, action="adjust", scope=scope or self.latest()["scope"],
                                        field=field, value=value))

    async def test_stale_controls_cannot_change_new_channel_or_provider(self):
        first = self.latest()
        self.assertNotIn("fixture-private", json.dumps(first))
        self.assertNotIn("custom-fixture", json.dumps(first))
        await self.change("profile_id", "two")
        self.assertEqual(self.latest()["scope"]["profile"], "two")
        await self.change("effort", "high", scope=first["scope"])
        self.assertEqual(self.latest()["effort"], "")
        self.assertTrue(any("已变化" in e.get("text", "") for e in self.events))
        await self.change("effort", "high")
        self.assertEqual(self.latest()["effort"], "high")
        self.assertIs(self.session.agents["two"].slots["agent"][2], self.alternate)
        await self.change("profile_id", "one")
        self.assertEqual(self.latest()["effort"], "")
        await self.change("model", "large")
        self.assertEqual(self.latest()["model"], "large")
        await self.change("provider", "agy")
        self.assertEqual(self.latest()["scope"]["provider"], "agy")
        self.assertNotIn("executable", self.group.slots["agent"][1])
        self.assertEqual(self.latest()["models"], [])
        self.assertEqual(self.latest()["effort"], "")
        await self.change("provider", "codex")
        self.assertEqual(self.latest()["model"], "large")
        self.assertEqual(self.group.slots["agent"][1]["executable"], "custom-fixture")
        self.assertEqual(self.params["agent"]["options"]["model"], "small")
        self.assertTrue(self.bridge.sent.empty())

    async def test_new_session_affects_only_the_selected_profile(self):
        old = self.group.slots["agent"][2]
        await self.change("new_session", True)
        self.assertEqual(self.latest()["applied"], "new_session")
        self.assertIsNot(old, self.group.slots["agent"][2])
        self.assertIs(self.session.agents["two"].slots["agent"][2], self.alternate)
        self.assertTrue(self.bridge.sent.empty())

    async def test_changes_from_other_surfaces_refresh_desktop_controls(self):
        await self.bridge.received.put(dict(channel="101", type="text", text="!model large"))
        await asyncio.wait_for(self.bridge.sent.get(), 2)
        self.assertEqual(self.latest()["model"], "large")
        self.assertEqual(self.session.agent_specs["two"]["options"]["model"], "small")
        await self.change("effort", "invalid")
        self.assertEqual(self.latest()["effort"], "")
        self.assertTrue(any(e["event"] == "notice" for e in self.events))
        self.assertTrue(self.bridge.sent.empty())

    async def test_desktop_switch_restores_launch_options_in_the_selected_project(self):
        from test_runtime import InputDevice

        self.enterContext(patch("voice.capture.sd.RawInputStream", InputDevice))
        desktop = request(key=32, action="live", agent="cli")
        desktop["asr"] = {"name": "fixture"}
        original = dict(provider="codex", cwd="chosen", executable="original.exe", model="small")
        desktop["agent"]["options"] = dict(original)
        alternate = dict(executable="fixture.exe", args='["--fixture"]', model="other", effort="high")
        desktop["cli_presets"] = {"custom": dict(alternate, cwd="not-selected")}
        await self.runtime.receive(desktop)

        def controls():
            return [e for e in self.events if e["event"] == "controls" and e["id"] == 32]

        async with asyncio.timeout(2):
            while not controls():
                await asyncio.sleep(0.01)
        self.assertTrue(controls()[-1]["has_custom"])
        for name, expected in (("custom", dict(alternate, cwd="chosen", provider="custom")), ("codex", original)):
            await self.runtime.receive(dict(id=32, action="adjust", scope=controls()[-1]["scope"],
                                            field="provider", value=name))
            self.assertEqual(self.runtime.bank.slots["agent"][1], expected)
            self.assertEqual(controls()[-1]["scope"]["provider"], name)
            self.assertNotIn(".exe", json.dumps(controls()[-1]))
        self.assertTrue(self.bridge.sent.empty())
        self.assertEqual(self.group.slots["agent"][1]["executable"], "custom-fixture")

    async def test_third_party_channel_without_ready_activates_controls_on_first_event(self):
        await self.runtime.receive(dict(id=31, action="stop"))
        self.events.clear()
        transport = self.bridge = Transport()

        async def no_handshake():
            while True:
                yield await transport.received.get()

        transport.events = no_handshake
        await self.runtime.receive(request(key=31, agent="cli"))
        await transport.received.put(dict(type="text", text="hello"))
        self.assertEqual((await asyncio.wait_for(transport.sent.get(), 2))["text"], "hello")
        self.assertEqual(self.latest()["scope"]["profile"], "channel")
        await self.change("model", "another")
        self.assertEqual(self.latest()["model"], "another")
        self.assertTrue(transport.sent.empty())

    async def test_message_arriving_during_new_session_is_delivered_once_to_new_agent(self):
        await self.check_message_during_reset("new_session", True)

    async def test_message_arriving_during_provider_change_is_delivered_once_to_new_agent(self):
        await self.check_message_during_reset("provider", "agy")

    async def check_message_during_reset(self, field, value):
        started, release = asyncio.Event(), asyncio.Event()
        replacement = Echo()
        previous = self.group.slots["agent"][2]

        async def start():
            started.set()
            await release.wait()

        replacement.start = start
        self.factory.side_effect = lambda *_: replacement
        reset = asyncio.create_task(self.change(field, value))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.bridge.received.put(dict(channel="101", type="text", text="after reset"))
            await asyncio.sleep(0.05)
            self.assertFalse(self.runtime.channel_task.done())
            self.assertTrue(self.bridge.sent.empty())
        finally:
            release.set()
            await asyncio.wait_for(reset, 2)
        reply = await asyncio.wait_for(self.bridge.sent.get(), 2)
        self.assertEqual(reply["text"], "after reset")
        self.assertEqual(replacement.texts, ["after reset"])
        self.assertEqual(previous.texts, [])
        self.assertFalse(self.runtime.channel_task.done())
        self.assertEqual(sum(e["event"] == "transcript" and e["text"] == "after reset" for e in self.events), 1)

    async def test_interrupted_message_during_reset_is_not_replayed(self):
        started, release = asyncio.Event(), asyncio.Event()
        agent = Echo()

        async def start():
            started.set()
            await release.wait()

        agent.start = start
        self.factory.side_effect = lambda *_: agent
        reset = asyncio.create_task(self.change("new_session", True))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.bridge.received.put(dict(channel="101", type="text", text="skip"))
            await asyncio.sleep(0.03)
            await self.bridge.received.put(dict(type="interrupt"))
            async with asyncio.timeout(1):
                while not self.session._epoch:
                    await asyncio.sleep(0.005)
        finally:
            release.set()
            await asyncio.wait_for(reset, 2)
        await self.bridge.received.put(dict(channel="101", type="text", text="new"))
        self.assertEqual((await asyncio.wait_for(self.bridge.sent.get(), 2))["text"], "new")
        self.assertEqual(agent.texts, ["new"])

    async def test_barge_control_does_not_write_before_transport_ready(self):
        await self.runtime.receive(dict(id=31, action="stop"))
        self.events.clear()
        transport = self.bridge = Transport()
        transport.voice_enabled = True
        transport.barge = True
        transport.ready = asyncio.Event()
        connecting = asyncio.Event()

        async def delayed():
            connecting.set()
            await transport.ready.wait()
            yield dict(type="ready")
            while True:
                yield await transport.received.get()

        transport.events = delayed
        await self.runtime.receive(self.params)
        await asyncio.wait_for(connecting.wait(), 2)
        self.assertFalse([e for e in self.events if e["event"] in ("controls", "ready_channel")])
        session = self.runtime.bridge
        await self.change("barge", False, scope=session._selection())
        self.assertTrue(transport.barge)
        self.assertTrue(transport.sent.empty())
        transport.ready.set()
        async with asyncio.timeout(2):
            while not any(e["event"] == "ready_channel" for e in self.events):
                await asyncio.sleep(0.005)
        await self.change("barge", False)
        self.assertFalse(transport.barge)
        self.assertEqual(await asyncio.wait_for(transport.sent.get(), 1), dict(type="barge", enabled=False))
        barge_saved = [e for e in self.events if e["event"] == "settings"]
        self.assertTrue(barge_saved)
        self.assertEqual(barge_saved[-1]["options"], {"barge": False})
        transport.ready.clear()
        await self.change("barge", True)
        self.assertTrue(transport.barge)
        self.assertEqual([e for e in self.events if e["event"] == "settings"][-1]["options"], {"barge": True})
        await asyncio.sleep(0)
        self.assertTrue(transport.sent.empty())
        self.assertFalse(self.runtime.channel_task.done())
