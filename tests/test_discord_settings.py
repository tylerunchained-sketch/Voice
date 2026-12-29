"""Native panel routing exercised in memory. No Discord client, account or hardware."""
import asyncio
import json
import unittest
from unittest.mock import patch

from test_channel import Echo, Transport, request
from voice.discord import Discord
from voice.discord_settings import asr_name, provider_name
from voice.runtime import Runtime
from voice.voice_protocol import parse_voice_command


def example(**updates):
    return {**dict(guild="1", user="2", channel="3", default_profile="main", profiles="work=4\nread=5",
                   labels="main=聊天\nwork=技术讨论\nread=读书", commands="hello=main\ntech=work",
                   profile_efforts="work.codex=high\nread=medium\nwork.agy=medium\nmain.agy=high",
                   presets="base=codex,first,medium,Baseline\nfast=agy,second,low\nfast-high=agy,second,high",
                   use_presets=True), **updates}


class PanelDefinitionTests(unittest.TestCase):
    def test_settings_validate_local_references_and_names(self):
        discord = Discord()
        discord.configure(example())
        self.assertEqual(list(discord.profiles), ["main", "work", "read"])
        self.assertEqual(discord.profiles["work"].command, "!tech")
        self.assertEqual(discord.profiles["work"].label, "技术讨论")
        self.assertEqual(discord.panel.titles["base"], "Baseline")
        for invalid in (dict(commands="same=missing"), dict(commands="stop=main"), dict(commands="read=work"),
                        dict(labels="wrong=absent"), dict(profiles="read=3"), dict(profiles="main=4"),
                        dict(profile_efforts="work.unknown=high"), dict(profile_efforts="work.codex=invalid"),
                        dict(profile_efforts="other=high"), dict(presets="go=custom,test,low"),
                        dict(presets="tech=agy,,medium"), dict(presets="foo=codex,model,medium\nFOO=agy,,low")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                discord.configure(example(**invalid))
        discord.configure(example(mode="voice", channel="", voice="6"))
        self.assertEqual(discord.channels, [])

    def test_embedded_recognition_keeps_the_familiar_shortcut_when_no_client_is_configured(self):
        self.assertEqual(asr_name("cw", ["omni_30b", "qwen3_asr"]), "qwen3_asr")
        self.assertEqual(asr_name("CW", ["capswriter", "qwen3_asr"]), "capswriter")
        self.assertEqual(asr_name("omni-30b", ["omni_30b"]), "omni_30b")
        self.assertEqual(provider_name("Antigravity"), "agy")
        self.assertEqual(provider_name("claude-code"), "claude")


class PanelSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.runtime = Runtime(self.events.append)
        self.addAsyncCleanup(self.runtime.close)
        self.transport = Transport()
        config = Discord()
        config.configure(example())
        self.transport.profiles = config.profiles
        self.transport.panel = config.panel
        self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name:
                                self.transport if kind == "channel" else Echo()))
        params = request(agent="cli")
        params["channel"]["name"] = "discord"
        params["agent"]["options"] = dict(provider="codex", model="first", models="first\nthird", effort="low",
                                         cwd="fixture-project", executable="local-only.exe")
        params["cli_presets"] = {"agy": dict(executable="other-private.exe", model="second",
                                             models="second\nfourth", effort="low", cwd="do-not-share",
                                             args='["do-not-share"]'),
                                 "custom": dict(executable="absent.exe")}
        await self.runtime.receive(params)
        async with asyncio.timeout(3):
            while not any(e["event"] == "ready_channel" for e in self.events):
                await asyncio.sleep(.005)
        self.session = self.runtime.bridge

    def options(self, key):
        return self.session.agent_specs[key]["options"]

    async def command(self, text, scope=None, channel="3"):
        await self.transport.received.put(dict(type="text", channel=channel, text=text, scope=scope))
        panel = await asyncio.wait_for(self.transport.sent.get(), 2)
        self.assertEqual(panel["type"], "panel")
        self.assertEqual(panel["channel"], channel)
        self.assertNotIn(".exe", json.dumps(panel))
        self.assertNotIn("fixture-project", json.dumps(panel))
        return panel

    async def test_selected_channel_not_origin_gets_panel_actions_and_stale_cards_only_refresh(self):
        first = await self.command("!panel")
        self.assertEqual(first["selected"]["efforts"], "low")
        self.assertEqual(first["labels"]["work"], "技术讨论")
        self.assertEqual(first["presetLabels"]["base"], "Baseline")
        work = await self.command("!channel work", first["scope"])
        self.assertEqual(work["selected"]["efforts"], "high")
        self.assertEqual(work["scope"]["profile"], "work")
        changed = await self.command("!model third", work["scope"])
        self.assertEqual(self.options("main")["model"], "first")
        self.assertEqual(self.options("work")["model"], "third")
        stale = await self.command("!effort low", work["scope"])
        self.assertEqual(stale["scope"], changed["scope"])
        self.assertEqual(self.options("work")["effort"], "high")
        recent = await self.command("!effort medium", stale["scope"])
        self.assertEqual(self.options("work")["effort"], "medium")
        await self.command("!effort high")
        self.assertEqual(self.options("main")["effort"], "high")
        self.assertEqual(recent["scope"]["profile"], "work")
        self.assertEqual(self.options("read")["effort"], "medium")
        self.assertEqual(self.options("work")["effort"], "medium")
        self.assertEqual(self.session.request["agent"]["options"]["effort"], "low")
        await self.command("!hello")
        self.assertEqual(self.session.controller.selected_profile, "main")

    async def test_scoped_efforts_and_launch_options_survive_switch_and_preset_variants(self):
        self.assertEqual(parse_voice_command("切换到技术讨论频道", targets=self.session._targets("main")).settings_patch,
                         {"profile_id": "work"})
        await self.command("！tech")
        self.assertEqual(self.session.controller.selected_profile, "work")
        panel = await self.command("!provider antigravity", channel="4")
        self.assertEqual(panel["scope"]["provider"], "agy")
        self.assertEqual(panel["models"], ["second", "fourth"])
        original = self.options("work")
        self.assertEqual(original["executable"], "other-private.exe")
        self.assertEqual(original["cwd"], "fixture-project")
        self.assertNotIn("args", original)
        self.assertEqual(original["effort"], "medium")
        await self.command("!fast high", channel="4")
        self.assertEqual(self.options("work")["effort"], "high")
        await self.command("!model fourth", channel="4")
        self.assertEqual(self.options("work")["model"], "fourth")
        await self.command("!fast", channel="4")
        self.assertEqual(self.options("work")["model"], "second")
        self.assertEqual(self.options("work")["effort"], "low")
        panel = await self.command("!panel")
        await self.command("!preset base", panel["scope"])
        self.assertEqual(self.options("work")["model"], "first")
        self.assertEqual(self.options("work")["effort"], "medium")
        self.assertEqual(self.options("work")["executable"], "local-only.exe")
        await self.command("!provider agy", channel="4")
        self.assertEqual(self.options("work")["effort"], "low")
        self.assertEqual(self.options("main")["provider"], "codex")
        await self.command("!model 默认", channel="4")
        self.assertEqual(self.options("work")["model"], "")
        self.assertNotIn(("work", "custom"), self.session._presets)

    async def test_linked_provider_and_model_with_separate_efforts_and_no_history_mix(self):
        self.session.discord_panel.shared = True
        agents = {name: obj.engine for name, obj in self.session.drivers.items()}
        for name, obj in agents.items():
            obj.texts.append(name)
        work = await self.command("!channel work")
        selected = await self.command("!model third", work["scope"])
        await self.command("!effort xhigh", selected["scope"])
        for name, engine in agents.items():
            self.assertEqual(self.options(name)["model"], "third")
            self.assertIs(self.session.drivers[name].engine, engine)
            self.assertEqual(engine.texts, [name])
        self.assertEqual([self.options(k)["effort"] for k in agents], ["low", "xhigh", "medium"])
        await self.command("!fast", channel="4")
        self.assertTrue(all(self.options(k)["provider"] == "agy" for k in agents))
        self.assertTrue(all(self.options(k)["model"] == "second" for k in agents))
        self.assertEqual([self.options(k)["effort"] for k in agents], ["high", "low", "medium"])
        await self.command("!provider codex", channel="4")
        self.assertTrue(all(self.options(k)["model"] == "third" for k in agents))
        self.assertEqual([self.options(k)["effort"] for k in agents], ["low", "xhigh", "medium"])
        await self.command("!provider agy")
        stored = example(shared_models=True)
        for event in self.events:
            if event["event"] == "channel_settings":
                self.assertNotIn(".exe", str(event))
                stored.update(event["fields"])
        self.assertEqual(stored["panel_provider"], "agy")
        self.assertIn("work.codex=xhigh", stored["profile_efforts"])
        self.assertIn("codex=third", stored["panel_models"])
        restarted = Discord()
        restarted.configure(stored)
        self.session.discord_panel = restarted.panel
        self.session._presets.clear()
        restored = [self.session._initial_agent(k)["options"] for k in agents]
        self.assertEqual([item["effort"] for item in restored], ["high", "low", "medium"])
        for item in restored:
            self.assertEqual((item["provider"], item["model"]), ("agy", "second"))
            self.assertEqual(item["executable"], "other-private.exe")
            self.assertEqual(item["cwd"], "fixture-project")

    async def test_codex_window_follows_provider_without_other_launch_arguments(self):
        session = self.session
        session.request.update(codex_window=600000, agent=dict(name="cli", options=dict(provider="agy")))
        session.request["cli_presets"]["codex"] = dict(args='["--private"]')
        session.channel_panel.provider = "codex"
        for shared in (False, True):
            session.channel_panel.use_presets = shared
            for name in session.profiles:
                options = session._initial_agent(name)["options"]
                self.assertEqual(json.loads(options["args"]), ["-c", "model_context_window=600000"])
        session.channel_panel = None
        session._presets.clear()
        session._initial_agent("read")
        self.assertEqual(json.loads(session._presets["read", "codex"]["args"]), ["-c", "model_context_window=600000"])
        session.channel_panel = self.transport.panel
        session.request["codex_window"] = "1 --private"
        self.assertNotIn("args", session._initial_agent("read")["options"])

    async def test_linked_switch_prepares_every_engine_before_retiring_any(self):
        self.session.discord_panel.shared = True
        agents = dict(self.session.drivers)
        closed = []

        class First(Echo):
            async def close(self):
                closed.append(True)

        with patch("voice.plugins.load", side_effect=[First(), ValueError("缺少后端")]):
            await self.transport.received.put(dict(type="text", channel="3", text="!provider agy"))
            response = await asyncio.wait_for(self.transport.sent.get(), 2)
            self.assertIn("设置未完成", response["text"])
        self.assertEqual(self.session.drivers, agents)
        self.assertEqual(closed, [True])
        self.assertFalse(any(e["event"] == "channel_settings" for e in self.events))
        self.assertTrue(all(self.options(k)["provider"] == "codex" for k in agents))
        panel = await self.command("!model third")
        self.assertEqual(panel["selected"]["models"], "third")
