import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from turn_fixtures import FakeDriver
from voice.channel import ChannelOutput
from voice.discord import Discord
from voice.engines import Engines
from voice.models import CaptureSource, EventKind, PlaybackSink, TurnEnvelope
from voice.runtime import Runtime


class Transport:
    text_enabled = True
    voice_enabled = False

    def __init__(self):
        self.received = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.closed = False

    async def events(self):
        yield dict(type="ready")
        while True:
            yield await self.received.get()

    async def send_event(self, event):
        self.sent.put_nowait(event)

    async def close(self):
        self.closed = True


class Echo:
    def __init__(self):
        self.texts = []

    def reply(self, text):
        self.texts.append(text)
        return " / ".join(self.texts)


def request(key=1, action="connect", *, agent="test"):
    return dict(id=key, action=action, agent={"name": agent}, asr={"name": ""}, tts={"name": ""},
                channel={"name": "local"}, text="desktop")


class ModelSwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events, self.trace = [], []
        self.host = Runtime(self.events.append)
        self.addAsyncCleanup(self.host.close)
        self.transport = Transport()
        self.transport.voice_enabled = True
        self.starting, self.finish = asyncio.Event(), asyncio.Event()
        self.addCleanup(self.finish.set)
        self.enterContext(patch("voice.plugins.load", side_effect=self.load))

    def load(self, kind, name):
        if kind == "channel":
            return self.transport
        if kind == "agent":
            return Echo()

        async def start():
            self.trace.append(("start", name))
            if name == "slow":
                self.starting.set()
                await self.finish.wait()
            if name == "broken":
                raise RuntimeError("model failed")

        async def close():
            self.trace.append(("close", name))

        return SimpleNamespace(name=name, start=start, close=close, transcribe=lambda _: "听到语音")

    async def ready(self):
        async with asyncio.timeout(3):
            while not any(e["event"] == "ready_channel" for e in self.events):
                await asyncio.sleep(.005)

    async def change(self, kind, name=None, *, channel_id=1):
        key = 20 + len(self.events)
        await self.host.receive(dict(id=key, action="load" if name else "unload", kind=kind,
                                     channel_id=channel_id, **{"manual_" + kind: True, kind: dict(name=name)}))
        # A shielded unload must complete even if the model never finishes starting.
        done, _ = await asyncio.wait([self.host.task], timeout=2)
        self.assertTrue(done, self.trace)
        return next(e for e in self.events if e["id"] == key and e["event"] in ("done", "error"))

    async def cold_unload(self, kind, preload):
        spec = dict(name="slow")
        if preload:
            await self.host.receive(dict(id=2, action="preload", kind=kind, **{kind: spec}))
            await asyncio.wait_for(self.starting.wait(), 2)
        await self.host.receive(dict(request(), **{kind: spec}))
        await asyncio.wait_for(self.starting.wait(), 2)
        async with asyncio.timeout(2):
            while not self.host.bridge.bank._opening[kind]:
                await asyncio.sleep(.005)
        self.assertEqual((await self.change(kind))["event"], "done")
        await self.ready()
        self.assertEqual(self.trace, [("start", "slow"), ("close", "slow")])
        self.assertNotIn(kind, self.host.bank.slots)
        self.assertNotIn(kind, self.host.bridge.bank.slots)
        self.assertFalse(self.host.bank._active)
        await self.host.bridge.mute(True)
        await self.host.bridge.mute(False)
        self.assertEqual((await self.change(kind, "quick"))["event"], "done")
        self.assertIs(self.host.bank.slots[kind][2], getattr(self.host.bridge, kind))
        self.assertEqual(self.trace[2:], [("start", "quick")])

    async def test_unload_during_channel_tts_start(self):
        await self.cold_unload("tts", False)

    async def test_unload_while_channel_is_queued_behind_tts_preload(self):
        await self.cold_unload("tts", True)

    async def test_unload_during_channel_asr_start(self):
        await self.cold_unload("asr", False)

    async def test_unload_while_channel_is_queued_behind_asr_preload(self):
        await self.cold_unload("asr", True)

    async def connected(self):
        spec = dict(name="large")
        await self.host.bank.get("asr", spec)
        await self.host.receive(dict(request(), asr=spec, asr_choices={"large": spec, "small": dict(name="small")}))
        await self.ready()
        return self.host.bridge

    async def test_shared_asr_switch_releases_old_model_before_start_and_resumes_channel(self):
        session = await self.connected()
        for name in ("small", "small", "large"):
            result = await self.change("asr", name)
            self.assertEqual(result["event"], "done")
            self.assertIs(session.asr, self.host.bank.slots["asr"][2])
            self.assertEqual(session.asr.name, name)
            self.assertIsNotNone(session.frontend)
            self.assertEqual(len(self.host.bank._active), 1)
        self.assertEqual(self.trace, [("start", "large"), ("close", "large"), ("start", "small"),
                                      ("close", "small"), ("start", "large")])
        for _ in range(2):
            result = await self.change("asr")
            self.assertEqual(result["text"], "已卸载")
            self.assertTrue(result["asr_unloaded"])
        self.assertIsNone(session.frontend)
        self.assertIsNone(session.asr)
        self.assertFalse(self.host.bank._active)
        self.assertEqual(self.trace.count(("close", "large")), 2)
        await self.transport.received.put(dict(type="voice", active=True))
        await self.transport.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
        await self.transport.received.put(dict(type="text", text="hello"))
        self.assertEqual((await asyncio.wait_for(self.transport.sent.get(), 2))["text"], "hello")
        self.assertIsNone(session.frontend)
        self.assertEqual((await self.change("asr", "small"))["event"], "done")
        await self.transport.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
        await self.transport.received.put(dict(type="commit"))
        self.assertIn("听到语音", (await asyncio.wait_for(self.transport.sent.get(), 3))["text"])

    async def test_real_channel_capture_is_protected_but_idle_listener_can_be_released(self):
        session = await self.connected()
        await session.frontend.feed_pcm(b"\x00\x40" * 8000)
        self.assertIsNotNone(session.controller.active_turn)
        result = await self.change("asr")
        self.assertEqual(result["event"], "error")
        self.assertIn("频道", result["text"])
        self.assertIs(session.asr, self.host.bank.slots["asr"][2])
        self.assertEqual(self.trace, [("start", "large")])
        await session.commit()
        self.assertIn("听到语音", (await asyncio.wait_for(self.transport.sent.get(), 3))["text"])
        self.assertEqual((await self.change("asr"))["text"], "已卸载")

    async def test_failed_asr_replacement_keeps_text_and_allows_retry(self):
        session = await self.connected()
        failed = await self.change("asr", "broken")
        self.assertEqual(failed["event"], "error")
        self.assertTrue(failed["asr_unloaded"])
        self.assertIsNone(session.asr)
        self.assertIsNone(session.frontend)
        self.assertFalse(self.host.bank._active)
        self.assertEqual((await self.change("asr", "small"))["event"], "done")
        self.assertEqual(session.asr.name, "small")
        self.assertFalse(self.transport.closed)

    async def test_stale_channel_id_cannot_change_another_session(self):
        session = await self.connected()
        self.assertEqual((await self.change("asr", "small", channel_id=2))["event"], "error")
        self.assertIs(session.asr, self.host.bank.slots["asr"][2])
        self.assertEqual(self.trace, [("start", "large")])

    async def test_session_only_asr_change_evicts_idle_desktop_copy_of_old_model(self):
        session = await self.connected()
        await session.adjust(session._selection(), "asr_engine", "small")
        self.assertEqual(self.trace, [("start", "large"), ("close", "large"), ("start", "small")])
        self.assertEqual(session.asr.name, "small")
        self.assertEqual(len(self.host.bank._active), 1)

    async def test_live_probe_blocks_switch_without_losing_the_previous_listener(self):
        session = await self.connected()
        probe = Engines(shared=self.host.bank)
        self.addAsyncCleanup(probe.close)
        await probe.get("asr", dict(name="large"), warm_only=True)
        result = await self.change("asr", "small")
        self.assertEqual(result["event"], "error")
        self.assertIn("试运行", result["text"])
        self.assertFalse(result["asr_unloaded"])
        self.assertIs(session.asr, self.host.bank.slots["asr"][2])
        self.assertEqual(self.trace, [("start", "large")])
        await session.frontend.feed_pcm(b"\x00\x40" * 8000)
        await session.commit()
        self.assertIn("听到语音", (await asyncio.wait_for(self.transport.sent.get(), 3))["text"])
        await probe.close()
        self.assertEqual((await self.change("asr", "small"))["event"], "done")

    async def test_text_only_channel_cannot_hide_a_desktop_model_borrowed_by_a_probe(self):
        self.transport.voice_enabled = False
        session = await self.connected()
        probe = Engines(shared=self.host.bank)
        self.addAsyncCleanup(probe.close)
        await probe.get("asr", dict(name="large"), warm_only=True)
        result = await self.change("asr", "small")
        self.assertEqual(result["event"], "error")
        self.assertFalse(result["asr_unloaded"])
        self.assertEqual(self.host.bank.slots["asr"][0], "large")
        self.assertIsNone(session.frontend)
        await probe.close()
        self.assertEqual((await self.change("asr", "small"))["event"], "done")
        self.assertNotIn("asr", session.bank.slots)
        self.assertEqual(self.host.bank.slots["asr"][0], "small")

    async def test_disconnect_during_frontend_start_drops_new_desktop_decoder(self):
        session = await self.connected()
        await self.change("asr")
        entered, release = asyncio.Event(), asyncio.Event()
        self.addCleanup(release.set)

        async def opening():
            entered.set()
            await release.wait()

        with patch.object(session, "_start_frontend", opening):
            task = asyncio.create_task(self.change("asr", "small"))
            await asyncio.wait_for(entered.wait(), 2)
            stop = asyncio.create_task(self.host.close_bridge())
            async with asyncio.timeout(2):
                while not session._closing:
                    await asyncio.sleep(.005)
            release.set()
            self.assertEqual((await task)["event"], "error")
            await stop
        self.assertFalse(self.host.bank._active)
        self.assertEqual(self.trace[-1], ("close", "small"))

    async def test_session_picker_cannot_retire_a_real_utterance(self):
        session = await self.connected()
        frontend = session.frontend
        await frontend.feed_pcm(b"\x00\x40" * 8000)
        await session.adjust(session._selection(), "asr_engine", "small")
        self.assertEqual(self.trace, [("start", "large")])
        self.assertIs(frontend, session.frontend)
        self.assertTrue(any("正在收音" in e.get("text", "") for e in self.events))
        await session.commit()
        self.assertIn("听到语音", (await asyncio.wait_for(self.transport.sent.get(), 3))["text"])

    async def test_session_picker_reclaims_idle_dictation_after_panel_suspension(self):
        session = await self.connected()
        await self.change("asr")
        await self.host.bank.get("asr", dict(name="large"))
        await session.adjust(session._selection(), "asr_engine", "small")
        self.assertEqual(self.trace[-2:], [("close", "large"), ("start", "small")])
        self.assertIsNotNone(session.frontend)
        self.assertEqual(session.asr.name, "small")
        self.assertFalse(self.host.bank.holds_asr())

    async def test_session_failure_and_failed_rollback_leave_no_stale_decoder(self):
        session = await self.connected()
        with patch("voice.plugins.load", side_effect=RuntimeError("start failed")):
            await session.adjust(session._selection(), "asr_engine", "small")
        self.assertIsNone(session.frontend)
        self.assertIsNone(session.asr)
        self.assertTrue(session.asr_unloaded)
        self.assertFalse(self.host.bank._active)
        self.assertEqual((await self.change("asr", "large"))["event"], "done")

    async def test_changing_tts_while_the_channel_starts_does_not_wait_for_the_old_model(self):
        await self.host.receive(dict(request(), tts=dict(name="slow")))
        await asyncio.wait_for(self.starting.wait(), 2)
        self.assertEqual((await self.change("tts", "quick"))["event"], "done")
        await self.ready()
        self.assertEqual(self.trace, [("start", "slow"), ("close", "slow"), ("start", "quick")])
        self.assertIs(self.host.bank.slots["tts"][2], self.host.bridge.tts)

    async def test_channel_uses_only_the_loaded_engine_expression_document(self):
        await self.host.receive(dict(request(), tts=dict(name="first"), tts_skill="甲规则"))
        await self.ready()
        session = self.host.bridge
        self.assertEqual(session.speech.skill.body, "甲规则")
        await self.host.receive(dict(id=1, action="tts_skill", engine="second", body="乙规则"))
        self.assertEqual(session.speech.skill.body, "甲规则")
        await self.host.receive(dict(id=2, action="load", manual_tts=True, kind="tts", channel_id=1,
                                     tts=dict(name="second"), tts_skill="乙规则"))
        await asyncio.wait_for(self.host.task, 2)
        self.assertEqual(session.speech.skill.body, "乙规则")
        self.assertEqual((await self.change("tts", "third"))["event"], "done")
        self.assertIsNone(session.speech.skill)

    async def test_failed_asr_release_prevents_overlap_and_is_retried(self):
        session = await self.connected()
        close = session.asr.close = AsyncMock(side_effect=RuntimeError("still exiting"))
        for name in ("small", None):
            failed = await self.change("asr", name)
            self.assertEqual(failed["event"], "error")
            self.assertTrue(failed["asr_unconfirmed"])
            self.assertIsNone(session.frontend)
            self.assertEqual(self.trace, [("start", "large")])
        close.side_effect = None
        self.assertEqual((await self.change("asr", "small"))["event"], "done")
        self.assertEqual(close.await_count, 3)
        self.assertEqual(self.trace[-1], ("start", "small"))

    async def test_asr_unload_while_tts_starts_is_respected_after_connect_and_reconnect(self):
        params = dict(request(), tts=dict(name="slow"), asr=dict(name="large"))
        await self.host.receive(params)
        await asyncio.wait_for(self.starting.wait(), 2)
        self.assertTrue((await self.change("asr"))["asr_unloaded"])
        self.finish.set()
        await self.ready()
        self.assertIsNone(self.host.bridge.frontend)
        self.assertIsNotNone(self.host.bridge.tts)
        await self.host.receive(dict(id=1, action="stop"))
        self.events.clear()
        await self.host.receive(dict(request(), asr=dict(name="large"), asr_unloaded=True))
        await self.ready()
        self.assertIsNone(self.host.bridge.asr)
        self.assertNotIn(("start", "large"), self.trace)
        self.assertEqual((await self.change("asr", "small"))["event"], "done")
        self.assertIsNotNone(self.host.bridge.frontend)

    async def test_cancelled_asr_swap_does_not_leave_a_closed_decoder_attached(self):
        session = await self.connected()
        await self.host.receive(dict(id=17, action="load", kind="asr", asr=dict(name="slow"),
                                     manual_asr=True, channel_id=1))
        await asyncio.wait_for(self.starting.wait(), 2)
        await self.host.receive(dict(id=17, action="stop"))
        result, = [e for e in self.events if e["id"] == 17]
        self.assertTrue(result["asr_unloaded"])
        self.assertFalse(self.host.bank._active)
        self.assertIsNone(session.frontend)
        self.assertIsNone(session.asr)
        self.assertEqual(self.trace[-1], ("close", "slow"))
        self.assertEqual((await self.change("asr", "small"))["event"], "done")

    async def test_unload_during_unmute_cancels_only_the_pending_attachment(self):
        await self.host.receive(dict(request(), tts=dict(name="slow"), muted=True))
        await self.ready()
        change = asyncio.create_task(self.host.bridge.mute(False))
        await asyncio.wait_for(self.starting.wait(), 2)
        self.assertTrue((await self.change("tts"))["tts_unloaded"])
        await change
        self.assertTrue(self.host.bridge.tts_unloaded)
        self.assertFalse(self.host.bridge.muted)
        self.assertFalse(self.host.bank._active)
        self.assertEqual(self.trace, [("start", "slow"), ("close", "slow")])

    async def test_manual_unload_preserves_receive_only_channel_and_can_resume_without_agent(self):
        await self.host.receive(dict(request(agent=""), asr=dict(name="large")))
        await self.ready()
        self.assertTrue((await self.change("asr"))["asr_unloaded"])
        self.assertFalse((await self.change("asr", "small"))["asr_unloaded"])
        self.assertIsNotNone(self.host.bridge.frontend)
        self.assertFalse(self.transport.closed)
        self.assertTrue(self.transport.sent.empty())


class ChannelTests(unittest.IsolatedAsyncioTestCase):
    async def start_voice(self, tts, *, muted=False):
        events, models = [], []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        transport = Transport()
        transport.voice_enabled = True
        asr = SimpleNamespace(close=AsyncMock())

        def load(kind, name):
            if kind == "tts":
                models.append(SimpleNamespace(name=name, close=AsyncMock()))
                return models[-1]
            return dict(channel=transport, agent=Echo(), asr=asr)[kind]

        self.enterContext(patch("voice.plugins.load", side_effect=load))
        await runtime.receive(dict(request(), tts=dict(name=tts), asr=dict(name="asr"), muted=muted))
        async with asyncio.timeout(3):
            while not any(e["event"] == "ready_channel" for e in events):
                await asyncio.sleep(.01)

        async def change(name=None):
            await runtime.receive(dict(id=20, action="load" if name else "unload", kind="tts",
                                       manual_tts=True, channel_id=1, tts=dict(name=name)))
            await asyncio.wait_for(runtime.task, 3)
            return events[-1]

        return runtime, models, events, change

    async def test_failed_channel_reattachment_reports_suspension_and_can_retry(self):
        runtime, models, events, change = await self.start_voice("old")
        channel = runtime.bridge
        recognizer = channel.asr
        with patch("voice.plugins.load", side_effect=RuntimeError("selection failed")):
            early = await change("unavailable")
        self.assertEqual(early["event"], "error")
        self.assertNotIn("tts_unloaded", early)
        self.assertIs(channel.tts, models[0])
        self.assertFalse(channel.tts_unloaded)
        # The process can exit between the foreground load and the channel's
        # liveness check. A fresh start also fails after the old voice retired.
        flaky = SimpleNamespace(is_running=Mock(return_value=False), close=AsyncMock())
        with patch("voice.plugins.load", side_effect=[flaky, RuntimeError("attach failed")]):
            failed = await change("replacement")
        self.assertEqual(failed["event"], "error")
        self.assertIn("attach failed", failed["text"])
        self.assertTrue(failed.get("tts_unloaded"))
        self.assertFalse(failed.get("tts_unconfirmed"))
        self.assertTrue(channel.tts_unloaded)
        self.assertFalse([e for e in events if e["event"] == "controls"][-1]["tts"])
        self.assertIsNone(channel.speech.engine)
        self.assertIs(channel.asr, recognizer)
        models[0].close.assert_awaited_once()
        flaky.close.assert_awaited_once()
        self.assertEqual((await change("restored"))["event"], "done")
        self.assertIs(channel.tts, runtime.bank.slots["tts"][2])
        self.assertFalse(channel.tts_unloaded)

    async def test_cancel_after_old_voice_retired_reports_actual_channel_state(self):
        runtime, models, events, change = await self.start_voice("old")
        entered = asyncio.Event()

        async def check_running():
            entered.set()
            await asyncio.Event().wait()

        engine = SimpleNamespace(is_running=check_running, close=AsyncMock())
        with patch("voice.plugins.load", return_value=engine):
            await runtime.receive(dict(id=23, action="load", kind="tts", manual_tts=True,
                                       channel_id=1, tts=dict(name="replacement")))
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(runtime.receive(dict(id=23, action="stop")), 2)
        terminal, = (e for e in events if e["id"] == 23)
        self.assertEqual(terminal["event"], "stopped")
        self.assertTrue(terminal.get("tts_unloaded"))
        self.assertTrue(runtime.bridge.tts_unloaded)
        self.assertFalse([e for e in events if e["event"] == "controls"][-1]["tts"])
        self.assertIsNone(runtime.bridge.speech.engine)
        engine.close.assert_awaited_once()
        self.assertEqual((await change("restored"))["event"], "done")

    async def test_failed_second_start_with_incomplete_cleanup_requires_confirmed_retry(self):
        runtime, _, _, change = await self.start_voice("original")
        first = SimpleNamespace(is_running=Mock(return_value=False), close=AsyncMock())
        second = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("start failed")),
                                 close=AsyncMock(side_effect=RuntimeError("cleanup failed")))
        with patch("voice.plugins.load", side_effect=[first, second]):
            result = await change("replacement")
        self.assertEqual(result["event"], "error")
        self.assertTrue(result.get("tts_unconfirmed"))
        self.assertTrue(runtime.bridge.tts_unconfirmed and runtime.bridge.tts_unloaded)
        self.assertIsNone(runtime.bridge.speech.engine)
        second.close.side_effect = None
        self.assertEqual((await change())["event"], "done")
        self.assertEqual(second.close.await_count, 2)
        self.assertFalse(runtime.bridge.tts_unconfirmed)
        self.assertTrue(runtime.bridge.tts_unloaded)

    async def test_close_failure_suspends_both_owners_until_explicit_retry(self):
        for shared in (True, False):
            runtime, models, events, change = await self.start_voice("sample")
            channel = runtime.bridge
            asr = channel.asr
            if shared:
                await change("sample")
            models[0].close.side_effect = RuntimeError("close failed")
            result = await change()
            self.assertEqual(result["event"], "error")
            self.assertTrue(result["tts_unconfirmed"] and result["tts_unloaded"])
            self.assertIn("卸载未确认", result["text"])
            self.assertTrue(any(e["id"] == 1 and "卸载未确认" in e.get("text", "") for e in events))
            self.assertTrue(channel.tts_unconfirmed and channel.tts_unloaded)
            await channel.mute(True)
            await channel.mute(False)
            self.assertIsNone(channel.speech.engine)
            self.assertEqual((await change())["event"], "error")
            self.assertEqual(len(models), 1)
            self.assertEqual((await change("sample"))["event"], "done")
            self.assertFalse(channel.tts_unloaded or channel.tts_unconfirmed)
            self.assertIs(channel.tts, models[1])
            self.assertIs(channel.asr, asr)
            asr.close.assert_not_awaited()
            await runtime.close()

    async def test_load_after_disabled_connection_and_switch_active_voice_preserves_mute(self):
        for muted in (False, True):
            runtime, models, _, change = await self.start_voice("", muted=muted)
            channel = runtime.bridge
            self.assertEqual((await change("first"))["event"], "done")
            self.assertEqual(channel.muted, muted)
            self.assertEqual(channel.request["tts"]["name"], "first")
            if muted:
                self.assertIsNone(channel.tts)
                await channel.mute(False)
            self.assertIs(channel.speech.engine, models[0])
            await runtime.bank.unload("tts")  # Picker change releases only the desktop reference.
            self.assertEqual((await change("second"))["event"], "done")
            models[0].close.assert_awaited_once()
            self.assertIs(channel.tts, runtime.bank.slots["tts"][2])
            self.assertIs(channel.speech.engine, models[1])
            self.assertEqual(channel.speech.engine_name, "second")
            with patch.object(channel.controller, "stop_session_output") as stop:
                await change("second")
                stop.assert_not_called()
            self.assertEqual(len(models), 2)
            await runtime.close()

    async def test_stop_during_release_waits_for_close_and_reports_committed_state(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        closing, finish = asyncio.Event(), asyncio.Event()

        async def close():
            closing.set()
            await finish.wait()

        with patch("voice.plugins.load", return_value=SimpleNamespace(close=close)):
            await runtime.bank.get("tts", dict(name="sample"))
        await runtime.receive(dict(id=5, action="unload", kind="tts", manual_tts=True))
        await asyncio.wait_for(closing.wait(), 2)
        stop = asyncio.create_task(runtime.receive(dict(id=5, action="stop")))
        await asyncio.sleep(0)
        self.assertFalse(events)
        finish.set()
        await asyncio.wait_for(stop, 2)
        self.assertTrue(events[0]["tts_unloaded"])
        self.assertNotIn("tts", runtime.bank.slots)

    async def test_panel_unload_stops_shared_voice_until_explicit_load(self):
        events, models = [], []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        transport = Transport()
        transport.voice_enabled = True
        asr = SimpleNamespace(close=AsyncMock())
        spec = dict(name="sample")

        async def stream(piece):
            yield bytes(2400)

        def load(kind, name):
            if kind == "tts":
                if name == "broken":
                    raise ValueError("broken")
                models.append(SimpleNamespace(stream_pcm=stream, close=AsyncMock()))
                return models[-1]
            return dict(channel=transport, agent=Echo(), asr=asr)[kind]

        async def change(action, **options):
            await runtime.receive(dict(id=20, action=action, kind="tts", **options))
            await asyncio.wait_for(runtime.task, 3)
            return next(event for event in reversed(events) if event["id"] == 20)

        async def sent(kind):
            async with asyncio.timeout(3):
                while True:
                    event = await transport.sent.get()
                    if event["type"] == kind:
                        return event

        self.enterContext(patch("voice.plugins.load", side_effect=load))
        await runtime.bank.get("tts", spec)
        await runtime.receive(dict(request(), tts=spec, asr=dict(name="asr")))
        async with asyncio.timeout(3):
            while not any(e["event"] == "ready_channel" for e in events):
                await asyncio.sleep(0.01)
        channel = runtime.bridge
        self.assertIs(channel.tts, models[0])
        self.assertEqual((await change("unload"))["text"], "仍有会话使用中")
        models[0].close.assert_not_awaited()
        await change("load", tts=spec)
        await transport.received.put(dict(type="text", text="one"))
        await sent("pcm")
        manual = dict(manual_tts=True, channel_id=1)
        for _ in range(2):
            self.assertEqual((await change("unload", **manual))["text"], "已卸载")
        await sent("stop")
        models[0].close.assert_awaited_once()
        self.assertIsNone(channel.speech.engine)
        self.assertIsNone(channel.tts)
        self.assertIs(channel.asr, asr)
        self.assertIsNotNone(channel.frontend)
        asr.close.assert_not_awaited()
        await channel.mute(True)
        await channel.mute(False)
        self.assertEqual((await change("load", tts=dict(name="broken"), **manual))["event"], "error")
        self.assertTrue(channel.tts_unloaded)
        await transport.received.put(dict(type="text", text="two"))
        self.assertEqual((await sent("text"))["text"], "one / two")
        self.assertEqual(len(models), 1)
        self.assertEqual((await change("load", tts=spec, **manual))["event"], "done")
        self.assertIs(channel.speech.engine, runtime.bank.slots["tts"][2])
        self.assertEqual(len(models), 2)
        await transport.received.put(dict(type="text", text="three"))
        await sent("pcm")
        self.assertFalse(transport.closed)
        asr.close.assert_not_awaited()

    async def test_unload_releases_suspended_synthesis_before_asr_resolves(self):
        await self.check_suspended_synthesis(unload=True)

    async def test_mute_releases_suspended_synthesis_before_asr_resolves(self):
        await self.check_suspended_synthesis(unload=False)

    async def check_suspended_synthesis(self, unload):
        events, models = [], []
        runtime = Runtime(events.append)
        transport = Transport()
        transport.voice_enabled = True
        agent = FakeDriver(["原来的回答。"], ["新的回答。"])
        asr = SimpleNamespace(transcribe=AsyncMock(side_effect=["原来的问题。", "新的问题。"]))
        started, released = asyncio.Event(), asyncio.Event()
        allow_retirement = asyncio.Event()

        async def retire(generation):
            await allow_retirement.wait()

        async def stream(piece):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    released.set()
            yield bytes(2400)

        def load(kind, name):
            if kind == "tts":
                models.append(SimpleNamespace(stream_pcm=stream, cancel_and_retire=retire, close=AsyncMock()))
                return models[-1]
            return dict(channel=transport, agent=agent, asr=asr)[kind]

        spec = dict(name="sample")
        source = CaptureSource.DISCORD_VOICE
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=load):
            await runtime.receive(dict(request(), tts=spec, asr=dict(name="asr")))
            async with asyncio.timeout(3):
                while not any(e["event"] == "ready_channel" for e in events):
                    await asyncio.sleep(0.005)
            channel = runtime.bridge
            ctrl = channel.controller
            old = await ctrl.begin_capture(source, bytes(640))
            await ctrl.end_utterance(old, semantic_eou=True)
            await asyncio.wait_for(started.wait(), 3)
            self.assertTrue(await ctrl.hold_turn(old))
            noise = await ctrl.commit_barge_in(old, source, bytes(640))
            change = asyncio.create_task(channel.set_channel_tts(None) if unload else channel.mute(True))
            try:
                await asyncio.wait_for(released.wait(), 2)
                if unload:
                    # The stream is gone, but the plugin is still cancelling it.
                    await asyncio.wait([change], timeout=0.05)
                    models[0].close.assert_not_awaited()
                    self.assertTrue(await asyncio.wait_for(ctrl.append_audio(noise, bytes(640), source=source), 2))
                allow_retirement.set()
                done, _ = await asyncio.wait([change], timeout=2)
                self.assertIn(change, done, "停播不应等待误收音判定")
                await change
            finally:
                allow_retirement.set()
                if not change.done():
                    await ctrl.stop()
                    await change
            self.assertEqual(ctrl.active_turn, noise)
            self.assertIs(channel.asr, asr)
            if unload:
                models[0].close.assert_awaited_once()
                await channel.set_channel_tts(spec)
            else:
                models[0].close.assert_not_awaited()
                await channel.mute(False)
            self.assertTrue(await ctrl.discard_capture(noise, "too_short"))
            self.assertIsNone(ctrl.active_turn)
            new = await ctrl.begin_capture(source, bytes(640))
            await ctrl.end_utterance(new, semantic_eou=True)
            async with asyncio.timeout(3):
                while (event := await transport.sent.get())["type"] != "pcm":
                    pass
            self.assertEqual(event["gen"], new.playback_gen_id)
            self.assertEqual([e["text"] for e in events if e["event"] == "transcript"],
                             ["原来的问题。", "新的问题。"])
            self.assertEqual([call[1] for call in agent.calls], ["原来的问题。", "新的问题。"])
            self.assertEqual([e["turn"] for e in events if e["event"] == "reply" and e["final"]],
                             [old.turn_id, new.turn_id])

    async def test_live_connection_does_not_occupy_desktop_or_exchange_history(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        with patch("voice.plugins.load", side_effect=lambda kind, name: bridge if kind == "channel" else Echo()):
            await runtime.receive(request())
            await bridge.received.put(dict(type="text", text="external"))
            first = await asyncio.wait_for(bridge.sent.get(), 3)
            self.assertEqual(first["text"], "external")
            await runtime.receive(request(2, "chat"))
            await asyncio.wait_for(runtime.task, 3)
            self.assertFalse(runtime.channel_task.done())
            self.assertEqual("".join(e["text"] for e in events if e["event"] == "reply" and e["id"] == 2), "desktop")
            await bridge.received.put(dict(type="text", text="next"))
            self.assertEqual((await asyncio.wait_for(bridge.sent.get(), 3))["text"], "external / next")
            await runtime.receive(dict(action="stop", id=1))
            self.assertTrue(bridge.closed)
            self.assertIsNone(runtime.bridge)
            self.assertEqual(runtime.bank.slots["agent"][2].texts, ["desktop"])

    async def test_relay_transcribes_voice_without_agent_and_never_replies(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        bridge.voice_enabled = True
        bridge.echo = True
        recog = SimpleNamespace(transcribe=lambda wav: "这是接收的语音")
        with patch("voice.plugins.load", side_effect=lambda kind, name: bridge if kind == "channel" else recog):
            params = request(agent="")
            params["asr"] = dict(name="fake")
            await runtime.receive(params)
            await bridge.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
            await bridge.received.put(dict(type="commit"))
            async with asyncio.timeout(3):
                while not any(e.get("text") == "这是接收的语音" for e in events):
                    await asyncio.sleep(0.01)
            await runtime.receive(dict(action="stop", id=1))
            self.assertTrue(bridge.sent.empty())
            self.assertFalse(bridge.echo)

    async def test_shared_model_outlives_one_client_and_is_closed_once(self):
        root = Engines()
        other = Engines(shared=root)
        model = SimpleNamespace(start=Mock(), close=Mock())
        with patch("voice.plugins.load", return_value=model) as factory:
            a, b = await asyncio.gather(root.get("asr", {"name": "shared"}), other.get("asr", {"name": "shared"}))
            self.assertIs(a, b)
            factory.assert_called_once()
            await root.close()
            model.close.assert_not_called()
            await other.close()
            model.close.assert_called_once()
            self.assertFalse(root._active)

    async def test_separate_notification_retires_progress_before_sending(self):
        transport = Transport()
        transport.partial_replies = True
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        turn = TurnEnvelope("first", 3, CaptureSource.DISCORD_TEXT, "one", "one", PlaybackSink.NONE)

        def notify(turn, event):
            event.pop("gen")
            event.pop("final")
            event["confirm"] = {"purpose": "screen"}

        sink.extensions = SimpleNamespace(expect_reply=notify)
        sink.publish_progress(turn, "waiting")
        sink.publish_text(turn, "陪看已开启。", final=True)
        self.assertTrue(sink.queue.get_nowait()["progress"])
        self.assertEqual(sink.queue.get_nowait(), dict(type="cancel_text", gen=3, completed=True))
        message = sink.queue.get_nowait()
        self.assertNotIn("gen", message)
        self.assertEqual(message["text"], "陪看已开启。")
        self.assertFalse(sink._progress)

    async def test_channel_playback_cursor_discard_and_failure(self):
        transport = Transport()
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        sink.controller = SimpleNamespace(handle_event=AsyncMock(), stop_discord_audio=AsyncMock(return_value=False))
        sink.start()
        self.addAsyncCleanup(sink.close)
        turn = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(turn, bytes(4800))
        self.assertTrue(sink.finish_audio(turn))
        await asyncio.wait_for(sink.queue.join(), 1)
        sample = transport.sent.get_nowait()
        tail = transport.sent.get_nowait()
        self.assertEqual(len(sample["pcm"]) + len(tail["pcm"]), 19200)
        self.assertLess(len(tail["pcm"]), 192)
        self.assertEqual(transport.sent.get_nowait(), {"type": "end", "gen": 1})
        await sink.feedback(dict(type="cursor", gen=1, ms=50, uncertain=True))
        self.assertEqual(sink.position(turn), 50)
        self.assertTrue(sink.controller.handle_event.await_args.args[0].uncertain)
        sink.stop(turn)
        await sink.feedback(dict(type="drained", gen=1, ms=100))
        self.assertEqual(sink.controller.handle_event.await_count, 1)
        later = TurnEnvelope("next", 2, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(later, bytes(960))
        await sink.feedback(dict(type="drained", gen=2, failed=True))
        self.assertEqual(sink.controller.handle_event.await_args.args[0].kind, EventKind.ERROR)

    async def test_stopped_filter_tail_never_reaches_next_turn_and_tiny_clip_flushes(self):
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), Transport())
        first = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        later = TurnEnvelope("next", 2, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(first, b"\xff\x7f" * 12)
        sink.stop_audio(first)
        self.assertEqual(sink.queue.get_nowait(), dict(type="stop", gen=1))
        sink.write_pcm(later, bytes(6))
        self.assertTrue(sink.finish_audio(later))
        self.assertEqual(sink.queue.get_nowait(), dict(type="pcm", gen=2, pcm=bytes(24)))
        self.assertEqual(sink.queue.get_nowait(), dict(type="end", gen=2))
        self.assertEqual(sink._sent, 3 / 24)

    async def test_queued_snapshots_and_cancel_only_refer_to_current_generation(self):
        transport = Transport()
        transport.partial_replies = True
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        turn = TurnEnvelope("first", 8, CaptureSource.DISCORD_TEXT, "one", "one", PlaybackSink.NONE)
        sink.publish_text(turn, "Hi,", final=False)
        sink.publish_text(turn, " there", final=False)
        sink.publish_text(turn, ".", final=True)
        sink.stop(turn)
        self.assertEqual(sink.queue.get_nowait()["text"], "Hi,")
        self.assertEqual(sink.queue.get_nowait(), dict(type="text", text="Hi, there.", channel="one", gen=8, final=True))
        self.assertTrue(sink.queue.empty())
        sink.publish_text(turn, "partial", final=False)
        sink.stop(turn)
        self.assertEqual(sink.queue.get_nowait()["gen"], 8)
        self.assertEqual(sink.queue.get_nowait(), dict(type="cancel_text", gen=8))

    async def test_discord_uses_validated_destination_and_receipt_without_login(self):
        discord = Discord()
        with self.assertRaises(ValueError):
            discord.configure(dict(guild="", user="", channel=""))
        discord.configure(dict(guild="100", user="200", channel="300", mode="text", profiles="reading=400"))
        self.assertEqual(discord.channels, ["300", "400"])
        self.assertFalse(discord.voice_enabled)

        @asynccontextmanager
        async def simulate(**params):
            self.assertTrue(params["send_only"])
            yield

        receipts = []
        async def fake_send(message):
            receipts.append(dict(type="sent", id="stale"))
            receipts.append(dict(type="sent", id=message["id"]))

        async def fake_read():
            return receipts.pop(0)

        with patch.object(discord, "_open", simulate), patch.object(discord, "send_event", fake_send), \
                patch.object(discord, "_read", fake_read):
            await discord.deliver("test")
        self.assertFalse(receipts)
        with self.assertRaises(ValueError):
            discord.configure(dict(guild="100", user="200", channel="300", profiles="other=300"))


    async def test_discord_remote_switches_apply_to_only_the_selected_profile(self):
        from voice.models import ProfileConfig
        from voice.voice_protocol import parse_voice_command

        events, transport = [], Transport()
        transport.profiles = {"default": ProfileConfig("default", "1"), "音频": ProfileConfig("音频", "2")}
        transport.ready = asyncio.Event()
        transport.ready.set()
        transport.channels = ["1", "2"]
        transport.receive_only = False
        transport.can_speak = True
        params = request(agent="chat_api")
        params["channel"]["name"] = "discord"
        params["agent"]["options"] = {"model": "one", "model_aliases": "小模型=two"}
        params["asr_choices"] = {"test": {"name": "test"}}
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=lambda k, _: transport if k == "channel" else Echo()):
            await runtime.receive(params)
            async with asyncio.timeout(3):
                while not any(e["event"] == "ready_channel" for e in events):
                    await asyncio.sleep(0.005)
            session = runtime.bridge
            self.assertEqual(parse_voice_command("切换到小模型", targets=session._targets("default")).settings_patch,
                             {"model": "two"})
            self.assertEqual(parse_voice_command("切换到音频频道", targets=session._targets("default")).settings_patch,
                             {"profile_id": "音频"})
            self.assertEqual(parse_voice_command("把识别引擎切换到 test", targets=session._targets("default")).settings_patch,
                             {"asr_engine": "test"})
            self.assertEqual(parse_voice_command("把语音识别切换到千问三 ASR").settings_patch, {"asr_engine": "qwen3_asr"})
            for channel, text in (("2", "!model two"), ("1", "!panel"), ("1", "！音频")):
                await transport.received.put(dict(type="text", channel=channel, text=text))
                reply = await asyncio.wait_for(transport.sent.get(), 2)
                self.assertEqual(reply["type"], "panel")
                self.assertIn("two" if channel == "2" else "one", reply["text"])
            self.assertEqual(session.controller.selected_profile, "音频")
            self.assertEqual(params["agent"]["options"]["model"], "one")
            await runtime.receive(dict(id=1, action="post", post_id="test", text="manual"))
            outbound = await asyncio.wait_for(transport.sent.get(), 2)
            self.assertEqual(outbound, dict(type="text", channel="1", id="test", text="manual"))
            await transport.received.put(dict(type="sent", id="other"))
            await asyncio.sleep(0)
            self.assertFalse(any(e["event"] == "post" for e in events))
            await transport.received.put(dict(type="sent", id="test"))
            async with asyncio.timeout(2):
                while not any(e["event"] == "post" and e["delivered"] for e in events):
                    await asyncio.sleep(0.005)
            await runtime.receive(dict(id=1, action="stop"))

    async def test_transcript_echo_prefix_and_dropped_channel(self):
        transport = Transport()
        transport.echo = True
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        turn = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.publish_user_text(turn, "hello")
        self.assertEqual(sink.queue.get_nowait()["text"], "🎙️ hello")

    async def test_attachment_download_does_not_hold_stop_or_replay_after_a_new_message(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        started = asyncio.Event()

        async def prepare(event, *_):
            if event.get("attachments"):
                started.set()
                await asyncio.Event().wait()
            return event["text"], (), []

        with patch("voice.plugins.load", side_effect=lambda k, _: bridge if k == "channel" else Echo()), \
                patch("voice.conversation.prepare_attachments", side_effect=prepare):
            await runtime.receive(request())
            await bridge.received.put(dict(type="text", text="wait", attachments=[{"name": "example"}]))
            await asyncio.wait_for(started.wait(), 2)
            await bridge.received.put(dict(type="interrupt"))
            await bridge.received.put(dict(type="text", text="fresh"))
            self.assertEqual((await asyncio.wait_for(bridge.sent.get(), 2))["text"], "fresh")
            self.assertFalse([e for e in events if e.get("text") == "wait"])

    async def test_enable_asr_after_channel_connection_starts_voice_capture(self):
        bridge = Transport()
        bridge.voice_enabled = True
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        params = request()
        params["channel"]["name"] = "discord"
        params["asr_choices"] = {"fixture": {"name": "fixture"}}
        asr = SimpleNamespace(transcribe=lambda data: "启用之后听到的语音")
        with patch("voice.plugins.load", side_effect=lambda kind, _: {
            "channel": bridge, "agent": Echo(), "asr": asr}[kind]):
            await runtime.receive(params)
            await bridge.received.put(dict(type="text", channel="channel", text="!asr fixture"))
            panel = await asyncio.wait_for(bridge.sent.get(), 2)
            self.assertIn("fixture", panel["text"])
            self.assertIsNotNone(runtime.bridge.frontend)
            await bridge.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
            await bridge.received.put(dict(type="commit"))
            reply = await asyncio.wait_for(bridge.sent.get(), 3)
            self.assertIn("启用之后听到的语音", reply["text"])
            await runtime.receive(dict(id=1, action="stop"))

    async def test_discord_disconnect_serializes_close_and_rejects_pending_audio(self):
        discord = Discord()
        discord.configure(dict(guild="100", user="200", channel="300", node="fixture.exe"))
        discord._token = "fixture"
        child = SimpleNamespace(wait=AsyncMock())
        blocked, release = asyncio.Event(), asyncio.Event()
        writes = []

        @asynccontextmanager
        async def process(*args, **kwargs):
            yield child

        async def write(owner, event):
            self.assertIs(owner, child)
            writes.append(event["type"])
            if event["type"] == "pcm":
                blocked.set()
                await release.wait()
                writes.append("flushed")

        with patch("voice.discord.pipe_process", process), patch("voice.discord.write_message", write), \
                patch("voice.discord.Path.is_file", return_value=True), \
                patch("voice.discord.Path.is_dir", return_value=True), \
                patch.object(discord, "_read", return_value={"type": "ready"}):
            ctx = discord._open()
            await ctx.__aenter__()
            first = asyncio.create_task(discord.send_event({"type": "pcm", "pcm": bytes(960)}))
            await asyncio.wait_for(blocked.wait(), 1)
            queued = asyncio.create_task(discord.send_event({"type": "pcm", "pcm": bytes(960)}))
            await asyncio.sleep(0)
            closing = asyncio.create_task(ctx.__aexit__(None, None, None))
            async with asyncio.timeout(1):
                while discord.ready.is_set():
                    await asyncio.sleep(0)
            self.assertEqual(writes, ["connect", "pcm"])
            release.set()
            await asyncio.wait_for(first, 1)
            with self.assertRaisesRegex(RuntimeError, "尚未连接"):
                await queued
            await asyncio.wait_for(closing, 1)
        child.wait.assert_awaited_once()
        self.assertEqual(writes, ["connect", "pcm", "flushed", "close"])

    async def test_one_agent_close_failure_cannot_skip_other_profiles_or_channel_cleanup(self):
        from voice.models import ProfileConfig
        bridge = Transport()
        bridge.profiles = {"a": ProfileConfig("a", "100"), "b": ProfileConfig("b", "200")}
        first = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("fixture close failed")))
        second = SimpleNamespace(close=AsyncMock())
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=[bridge, first, second]):
            await runtime.receive(request())
            async with asyncio.timeout(2):
                while not any(e["event"] == "ready_channel" for e in events):
                    await asyncio.sleep(0.01)
            await runtime.receive(dict(id=1, action="stop"))
        first.close.assert_awaited_once()
        second.close.assert_awaited_once()
        self.assertTrue(bridge.closed)
        self.assertTrue(any("fixture close failed" in e.get("text", "") for e in events))

    async def test_repeated_or_inapplicable_provider_command_does_not_end_the_turn(self):
        from voice.voice_protocol import VoiceCommand
        for name, options in (("cli", {}), ("cli", {"provider": ""}), ("chat_api", {})):
            with self.subTest(name=name, options=options):
                events = []
                runtime = Runtime(events.append)
                self.addAsyncCleanup(runtime.close)
                bridge = Transport()
                params = request(agent=name)
                params["agent"]["options"] = options
                params["channel"]["name"] = "discord"
                started = asyncio.Event()

                async def reply(text):
                    started.set()
                    await asyncio.Event().wait()
                    yield "late"

                agent = SimpleNamespace(stream_reply=reply)
                with patch("voice.plugins.load", side_effect=[bridge, agent]) as factory:
                    await runtime.receive(params)
                    for body in (None, "question"):
                        await bridge.received.put(dict(type="text", text=body))
                    await asyncio.wait_for(started.wait(), 2)
                    session = runtime.bridge
                    active = session.controller.active_turn
                    self.assertIsNotNone(active)
                    await bridge.received.put(dict(type="text", text="!provider codex"))
                    await asyncio.wait_for(bridge.sent.get(), 1)
                    self.assertIs(session.controller.active_turn, active)
                    if name == "cli":
                        result = await session._command(active, VoiceCommand({"provider": "codex"}))
                        self.assertFalse(result.reset_context)
                    self.assertEqual(factory.call_count, 2)
                    await runtime.receive(dict(id=1, action="stop"))
