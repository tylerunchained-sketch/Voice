"""Status and completion notification tests. No devices or remote channels."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from turn_fixtures import FakeDriver, FakeTTS, RecordingOutput, SessionController, VOICE, eventually
from voice.channel_api import ChannelReady
from voice.conversation import Conversation
from voice.models import VoiceState


class ConversationStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.labels = []
        output = RecordingOutput()
        output.failure = ""
        runtime = SimpleNamespace(output=output, bank=None, emit=lambda kind, text: self.labels.append(text))
        self.session = Conversation(runtime, dict(action="chat", text="first"))
        self.driver = FakeDriver([asyncio.Event()], [asyncio.Event()])
        self.ctrl = self.session.controller = SessionController(
            asr=AsyncMock(), drivers={"casual": self.driver}, tts=FakeTTS(), output=output,
        )
        self.addAsyncCleanup(self.ctrl.close)

    async def test_turn_replacement_does_not_end_interaction_or_notify_same_status_again(self):
        conversation = asyncio.create_task(self.session.interact())
        await eventually(lambda: len(self.driver.calls) == 1)
        waiting = asyncio.create_task(self.ctrl.wait_for_state_change(VoiceState.THINKING))
        await asyncio.sleep(0)
        await self.ctrl.submit_desktop("second")
        await eventually(lambda: len(self.driver.calls) == 2)
        self.assertFalse(waiting.done() or conversation.done())
        self.assertTrue(await self.ctrl.stop())
        self.assertTrue(await asyncio.wait_for(waiting, 1))
        self.assertEqual(await asyncio.wait_for(conversation, 1), "回复完成")

    async def test_close_wakes_every_waiter_even_while_idle(self):
        waiting = [asyncio.create_task(self.ctrl.wait_for_state_change(VoiceState.IDLE)) for _ in range(2)]
        await asyncio.sleep(0)
        self.assertTrue(await self.ctrl.wait_for_state_change(VoiceState.SPEAKING))
        await self.ctrl.close()
        self.assertEqual(await asyncio.wait_for(asyncio.gather(*waiting), 1), [False, False])

    async def test_desktop_status_keeps_updating_partial_text_without_duplicate_events(self):
        self.session.frontend = SimpleNamespace(partial_text="")
        status = asyncio.create_task(self.session._status())
        await eventually(lambda: self.labels)
        await self.ctrl.begin_capture(VOICE)
        await eventually(lambda: self.labels[-1] == "正在听")
        self.session.frontend.partial_text = "first"
        await eventually(lambda: self.labels[-1] == "正在听 · first")
        await self.ctrl.stop()
        await eventually(lambda: self.labels[-1] == "等待说话")
        await self.ctrl.close()
        await asyncio.wait_for(status, 1)
        self.assertEqual(self.labels, ["等待说话", "正在听", "正在听 · first", "等待说话"])

    async def test_channel_ready_can_clear_without_a_turn_change(self):
        self.session.external = True
        self.session.channel = SimpleNamespace(ready=asyncio.Event())
        status = asyncio.create_task(self.session._status())
        try:
            await eventually(lambda: self.labels)
            self.session.channel.ready.set()
            await eventually(lambda: self.labels[-1] == "渠道已连接")
            self.session.channel.ready.clear()
            await eventually(lambda: self.labels[-1] == "渠道连接中")
            self.assertEqual(self.labels, ["渠道连接中", "渠道已连接", "渠道连接中"])
        finally:
            status.cancel()
            await asyncio.gather(status, return_exceptions=True)

    async def test_builtin_channel_waits_for_either_connection_or_voice_state(self):
        self.session.external = True
        ready = ChannelReady()
        self.session.channel = SimpleNamespace(ready=ready)
        status = asyncio.create_task(self.session._status())
        try:
            await eventually(lambda: self.labels == ["渠道连接中"])
            ready.set()
            await asyncio.wait_for(ready.wait(), 1)
            await eventually(lambda: self.labels[-1] == "渠道已连接")
            await self.ctrl.begin_capture(VOICE)
            await eventually(lambda: self.labels[-1] == "正在听")
            await self.ctrl.stop()
            await eventually(lambda: self.labels[-1] == "渠道已连接")
            ready.clear()
            await eventually(lambda: self.labels[-1] == "渠道连接中")
            await self.ctrl.close()
            await asyncio.wait_for(status, 1)
            self.assertEqual(self.labels, ["渠道连接中", "渠道已连接", "正在听", "渠道已连接", "渠道连接中"])
        finally:
            status.cancel()
            await asyncio.gather(status, return_exceptions=True)
