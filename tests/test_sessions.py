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

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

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
        self.card = self.panel.channel_controls
        self.panel._channel_event(state())
        self.app.processEvents()

    def test_snapshots_are_quiet_and_actions_target_only_the_selected_session(self):
        self.assertTrue(self.card.isVisible())
        self.assertTrue(self.card.provider.isVisible())
        self.assertEqual(self.card.model.currentText(), "small")
        self.assertEqual(self.card.effort.buttons["medium"].isChecked(), True)
        self.channel.assert_not_called()
        self.card.effort.buttons["high"].click()
        self.channel.assert_called_once_with("adjust", scope=state()["scope"], field="effort", value="high")
        self.assertFalse(self.card.isEnabled())
        self.panel._channel_event(state(2, effort="high"))
        self.assertTrue(self.card.isEnabled())
        self.card.model.setEditText("other-model")
        self.card.model.lineEdit().returnPressed.emit()
        self.channel.assert_called_with("adjust", scope=state(2)["scope"], field="model", value="other-model")
        self.desktop.assert_not_called()
        self.panel._event(state(id=32))
        self.panel._new_chat()
        self.desktop.assert_called_once_with("adjust", scope=state()["scope"], field="new_session", value=True)
        self.assertEqual(self.channel.call_count, 2)
        self.panel._channel_event(dict(id=31, event="stopped"))
        self.assertTrue(self.card.isHidden())
        self.assertTrue(self.panel.desktop_controls.isVisible())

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
        self.panel.desktop_controls.effort.group.buttonPressed.emit(self.panel.desktop_controls.effort.buttons["low"])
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
