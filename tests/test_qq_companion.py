"""Actual channel, SDK, Voice runtime and Companion with anonymous local fixtures."""
import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from companion_fixtures import SessionTest
from test_channel import request
from test_qq import BRIDGE, Gateway, OPTIONS, TARGET
from tools.check_codex import environment, script
from turn_fixtures import eventually
from voice.agents import CommandAgent
from voice.qq import QQ


@unittest.skipUnless(BRIDGE, "install the QQ bridge on Windows")
class QQCompanion(Gateway, SessionTest):
    async def asyncSetUp(self):
        await self.setup_gateway()
        await super().asyncSetUp()

    def _load(self, kind, name):
        if kind == "agent" and name == "cli":
            return CommandAgent()
        return super()._load(kind, name)

    async def start(self, agent=None, *, options=OPTIONS, **models):
        self.transport = QQ()
        params = request()
        if agent:
            params["agent"] = agent
        params.update(channel=dict(name="qq", options=options), channel_extensions=True,
                      extensions={"companion": dict(self.options, reminders=True)}, **models)
        await self.runtime.receive(params)
        await self.connected()
        await eventually(lambda: self.runtime.bridge and self.runtime.bridge._controllable)
        self.host = self.runtime.bridge.extensions
        self.ext = self.host.active[0]
        self.ws = self.ext.ws
        self.assertEqual(self.host.target("default"), TARGET)

    async def received(self, n):
        await eventually(lambda: len(self.messages) >= n and not self.host.waiting, timeout=20)
        return self.messages[n - 1]

    async def test_reply_receipt_quote_storage_and_proactive_reminder(self):
        await self.start(options={k: OPTIONS[k] for k in ("guild", "user", "secret_file")})
        await self.incoming("你好，我在看小船。")
        await self.received(1)
        await self.incoming("这句呢？", message_scene=dict(ext=["ref_msg_idx=ref-1"]))
        await self.received(2)
        self.assertIn("对方引用", self.calls[-1][2])
        await self.incoming("十分钟后提醒我出门")
        await self.received(3)
        item, = self.ws.reminders.pending()
        with patch.object(self.ext.reminders, "_clock", return_value=item.due_at + 1):
            await asyncio.wait_for(self.ext.reminders._tick(), 5)
            await eventually(lambda: not self.ws.reminders.pending())
        self.assertNotIn("msg_id", self.messages[-1])
        row = self.ws.journal.connection.execute("SELECT state,message_id FROM reminder_attempts").fetchone()
        self.assertEqual(tuple(row), ("confirmed", "out-4"))
        prior = self.ws.session("default")
        await self.disconnect()
        await self.start()
        self.assertEqual(self.ws.session("default"), prior)
        self.assertTrue(self.ws.memory.recent(audience=self.ws.audience, session=prior))

    @unittest.skipUnless(os.environ.get("VOICE_TEST_CODEX"), "set VOICE_TEST_CODEX for an isolated app-server")
    async def test_local_codex_with_companion_resumes_across_connections(self):
        exe = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script(["小船。", "海浪。"]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=exe, cwd=str(cwd), model="gpt-5"))
        self.options.update(workspace=str(cwd), codex_home=str(home))
        await self.start(agent)
        await self.incoming("请讲一段。")
        self.assertEqual((await self.received(1))["content"], "小船。")
        slot = self.ws.binding.slot("default")
        thread = self.ws.journal.get_session(slot, "codex")
        self.assertTrue(thread)
        await self.disconnect()
        await self.start(agent)
        await self.incoming("再讲一段。")
        self.assertEqual((await self.received(2))["content"], "海浪。")
        self.assertEqual(thread, self.ws.journal.get_session(slot, "codex"))
        self.assertEqual(len(requests), 2)

    @unittest.skipUnless(os.environ.get("VOICE_TEST_CODEX"), "set VOICE_TEST_CODEX for an isolated app-server")
    async def test_two_recordings_keep_codex_but_wake_sleeping_speech_models(self):
        import json
        from test_model_idle import Restartable
        from voice.audio import wav_bytes

        exe = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, calls = self.enterContext(script(["海边有座灯塔。", "刚才说到灯塔。"]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.options.update(workspace=str(cwd), codex_home=str(home), controlled=True)
        agent = dict(name="cli", options=dict(provider="codex", executable=exe, cwd=str(cwd), model="gpt-5"))
        mic, speaker = Restartable(), Restartable()
        mic.supports_tail_preview = True
        questions = iter(["讲讲海边。", "刚才提到了什么？"])

        async def transcribe(pcm, context):
            self.assertTrue(mic.running)
            return [("", next(questions))]

        def synthesize(text, **kwargs):
            self.assertTrue(speaker.running)
            return wav_bytes(b"\x00\x10" * 12000, 24000)

        mic.transcribe_chunk = transcribe
        speaker.synthesize = synthesize
        adapters = {"asr": mic, "tts": speaker}
        self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name:
                                adapters[kind] if kind in adapters else self._load(kind, name)))
        spec = dict(name="fixture", options=dict(idle_minutes=1))
        await self.start(agent, options=dict(OPTIONS, mode="both"), asr=spec, tts=spec)
        self.recording = wav_bytes(b"\x00\x40" * 16000)
        engine = self.host.provider("default")

        async def roundtrip(expected):
            start = len(self.messages)
            source = await self.incoming("", attachments=[dict(content_type="voice", url="fixture")])
            await eventually(lambda: len(self.messages) == start + 2 and not self.host.waiting
                             and self.runtime.bridge.controller.notice_idle_key is not None, timeout=30)
            self.assertEqual({msg["msg_type"] for msg in self.messages[start:]}, {0, 7})
            self.assertTrue(all(msg["msg_id"] == source for msg in self.messages[start:]))
            self.assertIn(expected, [msg.get("content") for msg in self.messages[start:]])

        await roundtrip("海边有座灯塔。")
        child = engine._idle.child
        for model in (mic, speaker):
            idle = self.runtime.bridge.bank._idle[id(model)]
            idle._expire()
            await asyncio.wait_for(idle._release, 3)
            self.assertFalse(model.running)
        await roundtrip("刚才说到灯塔。")
        self.assertEqual((mic.started, speaker.started, len(calls)), (2, 2, 2))
        self.assertIs(engine._idle.child, child)
        self.assertIn("海边有座灯塔", json.dumps(calls[1]["input"], ensure_ascii=False))
        await self.disconnect()
        self.assertIsNotNone(child.returncode)
