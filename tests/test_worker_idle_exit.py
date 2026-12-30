"""No devices, accounts or network. Exercise the actual channel and private pipe boundaries."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PySide6.QtCore import QProcess

from test_channel import Echo, Transport, request
from turn_fixtures import eventually
from voice.channel_api import BridgeActivity, ChannelReady
from voice.models import VoiceState
from voice.runtime import Runtime
from voice.service import Service


class ServiceChecks(unittest.TestCase):
    def setUp(self):
        self.service = Service()
        self.replies = []
        self.timer = self.enterContext(patch("voice.service.QTimer.singleShot"))

    def connect(self):
        self.child = self.service.process = Mock()
        self.service._buffers[self.child] = bytearray()
        self.service.connect_channel(channel=dict(name="local"))
        self.assertEqual(self.service.lifecycle_state()["channel_state"], "starting")
        self.event("lifecycle", state="idle", revision=2)

    def event(self, kind, **params):
        event = dict(id=self.service.bridge, event=kind, **params)
        self.child.readAllStandardOutput.return_value = json.dumps(event).encode() + b"\n"
        self.service._read(self.child)

    def check(self):
        self.service.request_idle_exit(self.replies.append)
        return json.loads(self.child.write.call_args.args[0])["token"]

    def test_local_work_and_warm_worker(self):
        service = self.service
        service.process = Mock()
        service._tts_workers.add(service.process)
        service.request_idle_exit(self.replies.append)
        self.assertEqual(self.replies, [[]])
        service.process.write.assert_not_called()
        for field, value in (("active", 1), ("dictations", {"key"}), ("_preloads", {1: "tts"}),
                             ("_probes", {1: None}), ("_model_switch", object()), ("_stopped", {1})):
            with self.subTest(field=field), patch.object(service, field, value):
                service.request_idle_exit(self.replies.append)
                self.assertTrue(self.replies[-1])

    def test_only_the_current_owner_and_token_can_confirm(self):
        self.connect()
        original = self.child
        self.service.process = Mock()
        stale = self.check()
        self.timer.call_args.args[-1]()
        self.assertEqual(self.replies, [["worker_timeout"]])
        token = self.check()
        self.assertNotEqual(token, stale)
        self.service.process.write.assert_not_called()
        self.event("idle_result", token=stale, idle=True)
        self.assertEqual(len(self.replies), 1)
        self.event("idle_result", token=token, idle=True)
        self.assertEqual(self.replies[-1], [])
        self.assertEqual(json.loads(original.write.call_args.args[0])["action"], "idle_resume")

    def test_change_lost_worker_and_buffered_success_cannot_win(self):
        self.connect()
        token = self.check()
        self.event("lifecycle", state="busy", revision=3)
        self.event("lifecycle", state="idle", revision=4)
        self.event("idle_result", token=token, idle=True)
        self.assertEqual(len(self.replies), 1)
        self.assertTrue(self.replies[0])
        token = self.check()
        self.child.readAllStandardOutput.return_value = json.dumps(dict(
            id=self.service.bridge, event="idle_result", token=token, idle=True)).encode() + b"\n"
        self.service._lost(self.child)
        self.assertTrue(self.replies[1])
        self.assertEqual(len(self.replies), 2)
        self.assertEqual(self.service.lifecycle_state(), dict(channel_state="disconnected", blockers=[]))

    def test_queued_recording_invalidates_check_without_losing_record_command(self):
        self.connect()
        token = self.check()
        self.service.dictate("capture")
        self.assertEqual(json.loads(self.child.write.call_args.args[0])["action"], "dictate")
        self.event("idle_result", token=token, idle=True)
        self.assertEqual(len(self.replies), 1)
        self.assertTrue(self.replies[0])
        self.assertIn("capture", self.service.dictations)

    def test_second_request_cannot_release_first_and_late_result_cannot_authorize(self):
        self.connect()
        token = self.check()

        def second(blockers):
            self.assertTrue(blockers)
            self.service.finish_idle_exit(False)

        self.service.request_idle_exit(second)
        with patch("voice.service.monotonic", return_value=float("inf")):
            self.event("idle_result", token=token, idle=True)
        self.assertEqual(self.replies, [["worker_timeout"]])

    def test_async_shutdown_waits_for_every_process_without_kill_or_blocking(self):
        self.connect()
        warm = self.service.process = Mock()
        self.service._buffers[warm] = bytearray()
        for child in (warm, self.child):
            child.readAllStandardOutput.return_value = b""
        self.service.request_idle_exit(lambda blockers: self.service.finish_idle_exit(not blockers))
        token = json.loads(self.child.write.call_args.args[0])["token"]
        self.event("idle_result", token=token, idle=True)
        finished = Mock()
        self.service.when_idle_exited(finished)
        self.service.close()
        for child in (warm, self.child):
            finished.assert_not_called()
            self.assertEqual(json.loads(child.write.call_args.args[0]), dict(action="exit"))
            child.closeWriteChannel.assert_called_once()
            child.kill.assert_not_called()
            child.waitForFinished.assert_not_called()
            self.service._lost(child)
        finished.assert_called_once()

    def test_cold_and_already_exited_workers_finish_immediately(self):
        for stopped in (False, True):
            service = Service()
            if stopped:
                child = service.process = Mock()
                child.state.return_value = QProcess.ProcessState.NotRunning
                child.readAllStandardOutput.return_value = b""
                service._buffers[child] = bytearray()
            done = Mock()
            service.when_idle_exited(done)
            done.assert_called_once()
            self.assertFalse(service._buffers)


class WorkerChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.runtime = Runtime(self.events.append, microphone=Mock(side_effect=AssertionError))
        self.addAsyncCleanup(self.runtime.close)
        self.room = Transport()
        self.agent = Echo()
        self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name: {
            "channel": self.room, "agent": self.agent, "tts": self.tts, "asr": self.asr}[kind]))
        self.tts = self.asr = None

    async def connect(self, **params):
        await self.runtime.receive(dict(request(), **params))
        self.session = self.runtime.bridge
        await eventually(lambda: self.session._listening)
        return self.session

    async def check(self):
        await self.runtime.receive(dict(id=1, action="idle_check", token="once", revision=self.session._revision))
        result = next(e for e in reversed(self.events) if e["event"] == "idle_result")
        self.assertEqual(set(result), {"id", "event", "idle", "token"})
        return result["idle"]

    async def test_basic_silent_adapter_without_handshake_and_relay(self):
        async def silent():
            while True:
                yield await self.room.received.get()

        self.room.events = silent
        await self.connect(agent={})
        self.assertTrue(await self.check())
        await self.room.received.put(dict(type="text", text="relay"))
        await eventually(lambda: any(e.get("text") == "relay" for e in self.events))
        self.assertTrue(await self.check())

    async def test_receive_only_adapter_event_can_recover_without_another_message(self):
        self.room.ready = asyncio.Event()
        session = await self.connect(agent={})
        self.assertEqual(session._reported, "reconnecting")
        self.assertFalse(await self.check())
        self.room.ready.set()
        await eventually(lambda: session._reported == "idle")
        self.assertTrue(await self.check())

    async def test_advanced_channel_requires_actual_handshake(self):
        async def events():
            while True:
                yield await self.room.received.get()

        self.room.events = events
        self.room.capabilities = {"ready"}
        session = await self.connect()
        self.assertEqual(session._reported, "starting")
        self.assertFalse(await self.check())
        self.room.received.put_nowait(dict(type="ready"))
        await eventually(lambda: session._reported == "idle")
        self.assertTrue(await self.check())

    async def test_recording_asr_thinking_and_playback_drain(self):
        decoded, reply = asyncio.Event(), asyncio.Event()

        async def recognize(wav):
            await decoded.wait()
            return "sample"

        async def respond(text):
            await reply.wait()
            yield "test answer"

        async def stream(piece):
            yield bytes(4800)

        self.agent.stream_reply = respond
        self.room.voice_enabled = True
        self.asr = SimpleNamespace(transcribe=recognize)
        self.tts = SimpleNamespace(stream_pcm=stream)
        session = await self.connect(asr=dict(name="asr"), tts=dict(name="tts"))
        self.assertTrue(await self.check())
        feed = self.room.received.put_nowait
        with patch.object(session.frontend, "_clock", return_value=10) as clock:
            await session.frontend.feed_pcm(b"\x00\x40" * 512)
            self.assertFalse(await self.check())
            clock.return_value = 11
            self.assertTrue(await self.check())
        feed(dict(type="audio", pcm=bytes(2048)))
        await eventually(lambda: self.room.received.empty() and not session._receiving)
        self.assertTrue(await self.check())
        feed(dict(type="audio", pcm=b"\x00\x40" * 8000))
        await eventually(lambda: session.controller.state == VoiceState.LISTENING)
        self.assertFalse(await self.check())
        feed(dict(type="commit"))
        await eventually(lambda: session.controller.state == VoiceState.FINALIZING_ASR)
        self.assertFalse(await self.check())
        decoded.set()
        await eventually(lambda: session.controller.state == VoiceState.THINKING)
        self.assertFalse(await self.check())
        reply.set()
        async with asyncio.timeout(3):
            while (event := await self.room.sent.get())["type"] != "end":
                pass
        self.assertEqual(session.controller.state, VoiceState.SPEAKING)
        self.assertFalse(await self.check())
        feed(dict(type="drained", gen=event["gen"]))
        await eventually(lambda: session._exit_key() is not None)
        self.assertTrue(await self.check())

    async def test_post_waits_for_receipt_after_queue_drain(self):
        self.room.capabilities = {"ready", "post"}
        session = await self.connect()
        session.post("post", "sample")
        await session.output.queue.join()
        self.assertFalse(await self.check())
        self.room.received.put_nowait(dict(type="sent", id="post"))
        await eventually(lambda: not session._posts)
        self.assertTrue(await self.check())

    async def test_task_retirement_and_reset_return_to_idle(self):
        session = await self.connect()
        release = asyncio.Event()
        session.controller._task(release.wait())
        self.assertEqual(session._reported, "busy")
        self.assertFalse(await self.check())
        release.set()
        await eventually(lambda: session._exit_key() is not None)
        async with session._changes:
            self.assertEqual(session._reported, "busy")
            self.assertFalse(await self.check())
        self.assertEqual(session._reported, "idle")
        self.assertTrue(await self.check())

    async def test_inflight_writer_blocks_even_when_queue_is_empty(self):
        session = await self.connect()
        release = asyncio.Event()

        async def delayed(event):
            await release.wait()

        self.room.send_event = delayed
        session.output.enqueue(dict(type="text", text="in flight"))
        await eventually(lambda: session.output.writing)
        self.assertTrue(session.output.queue.empty())
        self.assertFalse(await self.check())
        release.set()
        await session.output.queue.join()
        self.assertTrue(await self.check())

    async def test_disconnect_reconnect_or_new_turn_during_node_check(self):
        ready = self.room.ready = ChannelReady()
        ready.set()
        self.room._activity = BridgeActivity()
        self.room._confirm_idle = AsyncMock(return_value=True)
        session = await self.connect()
        self.assertTrue(await self.check())
        ready.clear()
        self.assertFalse(await self.check())
        ready.set()
        for reconnect in (True, False):
            entered, finish = asyncio.Event(), asyncio.Event()

            async def confirm(token):
                entered.set()
                await finish.wait()
                return True

            self.room._confirm_idle = confirm
            checking = asyncio.create_task(self.check())
            await asyncio.wait_for(entered.wait(), 2)
            if reconnect:
                ready.clear()
                ready.set()
            else:
                self.room.received.put_nowait(dict(type="text", text="keep this"))
                await eventually(lambda: self.agent.texts and session._exit_key() is not None)
            finish.set()
            self.assertFalse(await checking)
        self.assertEqual(self.agent.texts, ["keep this"])
        self.room._confirm_idle = AsyncMock(return_value=True)
        self.assertTrue(await self.check())

    async def test_background_work_extensions_and_explicit_watch(self):
        from companion_fixtures import CompanionRuntime

        session = await self.connect()
        module = object.__new__(CompanionRuntime)
        module.screen = SimpleNamespace(watch=None, pending=None, messages=[], background=None, sample=None)
        module.reminders = SimpleNamespace(exit_busy=False)
        module.work = None
        module.worker = asyncio.get_running_loop().create_future()
        session.extensions = SimpleNamespace(switching=False, turns={}, waiting={}, closed=False, active=[object(), module],
                                             close=AsyncMock())
        self.assertTrue(await self.check())
        for obj, name, value in ((module.screen, "watch", object()), (module.screen, "pending", object()),
                                 (module, "work", module.worker), (module.reminders, "exit_busy", True),
                                 (session.extensions, "switching", True), (session.extensions, "waiting", {"one": 1})):
            with patch.object(obj, name, value):
                session._report_lifecycle()
                self.assertEqual(session._reported, "busy")
                self.assertFalse(await self.check(), name)
            session._report_lifecycle()
            self.assertEqual(session._reported, "idle")
        module.worker.cancel()
        async with session._changes:
            self.assertFalse(await self.check())
        self.assertTrue(await self.check())

    async def test_unresponsive_bridge_does_not_disconnect_or_consume_late_confirmation(self):
        activity = self.room._activity = BridgeActivity()
        self.room._confirm_idle = lambda token: activity.confirm(None, token)
        await self.connect()
        with patch("voice.agents.write_message", new=AsyncMock()):
            self.assertFalse(await self.check())
            self.assertTrue(activity.receive(dict(type="_activity", token="once", online=True, busy=False)))
            self.assertIs(self.runtime.bridge, self.session)
            self.assertFalse([event for event in self.events if event["event"] == "error"])
            self.room.received.put_nowait(dict(type="text", text="still here"))
            await eventually(lambda: self.agent.texts)
