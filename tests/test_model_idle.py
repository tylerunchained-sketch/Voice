"""Idle release must not change a channel's adapter identity or race another owner."""
import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, patch

from turn_fixtures import FakeDriver, FakeTTS, RecordingOutput, SessionController, VOICE
from voice import plugins
from voice.engines import Engines
from voice.models import VoiceState
from voice.runtime import Runtime


class Restartable:
    supports_idle_release = True

    def __init__(self):
        self.started = self.closed = 0
        self.running = False
        self.options = None
        self.failed_close = self.failed_start = False
        self.opening = asyncio.Event()
        self.closing = asyncio.Event()
        self.reading = asyncio.Event()
        self.go_open = asyncio.Event()
        self.go_close = asyncio.Event()
        self.go_read = asyncio.Event()
        for event in (self.go_open, self.go_close, self.go_read):
            event.set()

    def configure(self, options):
        if self.running:
            raise AssertionError("reconfiguring an active model")
        self.options = options

    async def start(self):
        if self.running:
            raise AssertionError("double load")
        self.started += 1
        self.running = True
        self.opening.set()
        await self.go_open.wait()
        if self.failed_start:
            raise RuntimeError("load failed")

    async def is_running(self):
        return self.running

    async def close(self):
        self.closing.set()
        self.closed += 1
        await self.go_close.wait()
        if self.failed_close:
            raise RuntimeError("release failed")
        self.running = False
        self.options = None

    async def transcribe_chunk(self, pcm, context):
        self.reading.set()
        await self.go_read.wait()
        if not self.running:
            raise AssertionError("closed during decode")
        return [("", "decoded")]


class IdleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.runtime = Runtime(self.events.append)
        self.bank = self.runtime.bank
        self.peer = Engines(shared=self.bank)
        self.addAsyncCleanup(self.runtime.close)
        self.addAsyncCleanup(self.peer.close)
        self.spec = dict(name="fixture", options=dict(model="a", idle_minutes=1))
        self.engine = Restartable()
        self.factory = self.enterContext(patch("voice.plugins.load", return_value=self.engine))
        self.addCleanup(self.engine.go_open.set)
        self.addCleanup(self.engine.go_read.set)
        self.addCleanup(self.engine.go_close.set)

    @property
    def idle(self):
        return self.bank._idle[id(self.engine)]

    async def expire(self):
        self.idle._expire()
        await asyncio.wait_for(self.idle._release, 2)

    def states(self):
        return [e["state"] for e in self.events if e["event"] == "model_status"]

    def controller(self, *, previews=True):
        self.driver = FakeDriver()
        ctrl = SessionController(chunk_asr=lambda pcm, hint, _: self.bank.decode(self.engine, pcm, hint),
                                 preview_asr=lambda: previews, drivers={"casual": self.driver},
                                 tts=FakeTTS(), output=RecordingOutput())
        self.addAsyncCleanup(ctrl.close)
        return ctrl

    async def check_reopen_during_wake(self, *, preview, native, enabled=True):
        model = await self.bank.get("asr", self.spec)
        await self.expire()
        model.opening.clear()
        model.go_open.clear()
        gate = model.go_open
        if native:
            loop = asyncio.get_running_loop()
            gate = threading.Event()

            def start():
                model.started += 1
                model.running = True
                loop.call_soon_threadsafe(model.opening.set)
                if not gate.wait(3):
                    raise TimeoutError("native start not released")

            model.start = start
        model.transcribe_chunk = AsyncMock(wraps=model.transcribe_chunk)
        ctrl = self.controller(previews=enabled)
        first, extra = b"aa" * 1600, b"bb" * 700
        turn = await ctrl.begin_capture(VOICE, first)
        try:
            if preview:
                await ctrl.preview_tail(turn)
            else:
                await ctrl.end_utterance(turn, semantic_eou=True)
            await asyncio.wait_for(model.opening.wait(), 1)
            with patch("voice.controller.ASR_DRAIN_LIMIT_S", 0):
                if preview:
                    await ctrl.append_audio(turn, extra, source=VOICE)
                else:
                    turn = await ctrl.speech_onset(turn, VOICE, extra)
                await ctrl.end_utterance(turn, semantic_eou=True)
            # Let the zero-length drain deadline pass before completing the cold start.
            tick = asyncio.Event()
            asyncio.get_running_loop().call_later(0, tick.set)
            await tick.wait()
        finally:
            gate.set()
        await asyncio.wait_for(ctrl._active.asr_worker, 2)
        self.assertEqual((model.started, model.closed), (2, 1))
        self.assertEqual(self.states(), ["sleeping", "waking", "ready"])
        model.transcribe_chunk.assert_awaited_once_with(first + extra, "")
        self.assertEqual(self.driver.calls, [(turn, "decoded", None)])

    async def test_continuation_preserves_async_preview_wake(self):
        await self.check_reopen_during_wake(preview=True, native=False)

    async def test_continuation_preserves_native_preview_wake(self):
        await self.check_reopen_during_wake(preview=True, native=True)

    async def test_continuation_preserves_async_final_wake(self):
        await self.check_reopen_during_wake(preview=False, native=False)

    async def test_continuation_preserves_native_final_wake(self):
        await self.check_reopen_during_wake(preview=False, native=True)

    async def test_continuation_preserves_final_wake_without_preview_support(self):
        await self.check_reopen_during_wake(preview=False, native=False, enabled=False)

    async def start_slow_preview(self):
        model = await self.bank.get("asr", self.spec)
        await self.expire()
        model.opening.clear()
        model.go_open.clear()
        ctrl = self.controller()
        turn = await ctrl.begin_capture(VOICE, b"aa" * 1600)
        await ctrl.preview_tail(turn)
        await asyncio.wait_for(model.opening.wait(), 1)
        return ctrl, turn

    async def test_stop_cancels_superseded_preview_wake(self):
        ctrl, turn = await self.start_slow_preview()
        await ctrl.append_audio(turn, b"bb", source=VOICE)
        await ctrl.stop()
        await asyncio.wait([ctrl._preview_task], timeout=1)
        self.assertTrue(ctrl._preview_task.cancelled())
        self.assertFalse(self.engine.running or self.engine.reading.is_set())
        self.assertEqual(self.states(), ["sleeping", "waking", "sleeping"])

    async def test_close_cancels_superseded_final_wake(self):
        model = await self.bank.get("asr", self.spec)
        await self.expire()
        model.opening.clear()
        model.go_open.clear()
        ctrl = self.controller()
        turn = await ctrl.begin_capture(VOICE, b"aa" * 1600)
        await ctrl.end_utterance(turn, semantic_eou=True)
        await asyncio.wait_for(model.opening.wait(), 1)
        await ctrl.speech_onset(turn, VOICE, b"bb")
        await asyncio.wait_for(ctrl.close(), 1)
        self.assertFalse(model.running or model.reading.is_set())
        self.assertEqual((model.started, model.closed), (2, 2))

    async def test_last_owner_can_unload_superseded_wake(self):
        ctrl, turn = await self.start_slow_preview()
        await ctrl.append_audio(turn, b"bb", source=VOICE)
        self.assertTrue(await asyncio.wait_for(self.bank.unload("asr"), 1))
        self.assertFalse(self.engine.running or self.engine.reading.is_set())
        self.assertEqual((self.engine.started, self.engine.closed), (2, 2))

    async def test_other_owner_unloading_does_not_cancel_a_preview_wake(self):
        await self.peer.get("asr", self.spec)
        ctrl, turn = await self.start_slow_preview()
        releasing = asyncio.create_task(self.peer.unload("asr"))
        await asyncio.sleep(0)
        self.assertFalse(ctrl._preview_task.cancelling())
        self.engine.go_open.set()
        self.assertFalse(await asyncio.wait_for(releasing, 1))
        await ctrl.end_utterance(turn, semantic_eou=True)
        await asyncio.wait_for(ctrl._active.asr_worker, 1)
        self.assertEqual(self.driver.calls, [(turn, "decoded", None)])
        self.assertEqual((self.engine.started, self.engine.closed), (2, 1))

    async def test_unload_during_preview_wait_does_not_strand_the_consumer(self):
        ctrl, turn = await self.start_slow_preview()
        await ctrl.end_utterance(turn, semantic_eou=True)
        consumer = ctrl._active.asr_worker
        await asyncio.sleep(0)
        await asyncio.wait_for(self.bank.replace_asr(None), 1)
        await asyncio.wait([consumer], timeout=1)
        self.assertTrue(consumer.done())
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertFalse(self.engine.running or self.engine.reading.is_set() or self.driver.calls)

    async def test_queued_preview_cannot_decode_after_its_peer_wakes_the_model(self):
        model = await self.peer.get("asr", self.spec)
        await self.bank.get("asr", self.spec)
        await self.expire()
        model.opening.clear()
        model.go_open.clear()
        model.transcribe_chunk = AsyncMock(wraps=model.transcribe_chunk)
        peer = asyncio.create_task(self.peer.decode(model, b"peer"))
        await asyncio.wait_for(model.opening.wait(), 1)
        ctrl = self.controller()
        turn = await ctrl.begin_capture(VOICE, b"aa" * 1600)
        await ctrl.preview_tail(turn)
        await asyncio.sleep(0)
        await ctrl.append_audio(turn, b"bb", source=VOICE)
        await ctrl.end_utterance(turn, semantic_eou=True)
        model.go_open.set()
        self.assertEqual(await asyncio.wait_for(peer, 1), [("", "decoded")])
        await asyncio.wait_for(ctrl._active.asr_worker, 1)
        self.assertEqual([c.args[0] for c in model.transcribe_chunk.await_args_list], [b"peer", b"aa" * 1600 + b"bb"])
        self.assertEqual(self.driver.calls, [(turn, "decoded", None)])

    async def test_hot_stalled_read_still_has_a_deadline(self):
        model = await self.bank.get("asr", self.spec)
        model.go_read.clear()
        ctrl = self.controller()
        turn = await ctrl.begin_capture(VOICE, b"aa" * 1600)
        await ctrl.preview_tail(turn)
        await asyncio.wait_for(model.reading.wait(), 1)
        with patch("voice.controller.ASR_DRAIN_LIMIT_S", 0.01):
            await ctrl.append_audio(turn, b"bb", source=VOICE)
        task = ctrl._preview_task
        await asyncio.wait([task], timeout=1)
        self.assertTrue(task.cancelled())
        model.go_read.set()
        await ctrl.end_utterance(turn, semantic_eou=True)
        await asyncio.wait_for(ctrl._active.asr_worker, 1)
        self.assertEqual((model.started, model.closed), (1, 0))
        self.assertEqual(self.driver.calls, [(turn, "decoded", None)])

    async def test_explicit_bank_close_cancels_its_hot_preview_read(self):
        model = await self.bank.get("asr", self.spec)
        model.go_read.clear()
        ctrl = self.controller()
        turn = await ctrl.begin_capture(VOICE, b"aa" * 1600)
        await ctrl.preview_tail(turn)
        await asyncio.wait_for(model.reading.wait(), 1)
        await asyncio.wait_for(self.bank.close(), 1)
        self.assertTrue(ctrl._preview_task.done())
        self.assertFalse(model.running or self.driver.calls)

    async def test_real_timer_releases_shared_model_then_one_decode_wakes_both_owners(self):
        first = await self.bank.get("asr", self.spec)
        self.assertIs(first, await self.peer.get("asr", self.spec))
        self.assertEqual(self.idle.seconds, 60)
        self.idle.set_timeout(0.01)
        await asyncio.wait_for(first.closing.wait(), 2)
        self.idle.set_timeout(60)
        self.assertFalse(first.running)
        self.assertTrue(self.bank.holds_asr())
        self.assertEqual(self.states(), ["sleeping"])
        probe = Engines(shared=self.bank)
        self.assertIsNone(await probe.get("asr", self.spec, warm_only=True))
        self.assertEqual(first.started, 1)
        results = await asyncio.gather(self.peer.decode(first, bytes(40)), self.bank.get("asr", self.spec))
        self.assertEqual(results, [[("", "decoded")], first])
        self.assertEqual(first.options, self.spec["options"])
        self.assertEqual(self.states(), ["sleeping", "waking", "ready"])
        self.assertEqual(first.started, 2)
        self.factory.assert_called_once()
        self.assertFalse(await self.bank.unload("asr"))
        self.assertTrue(first.running)
        self.assertTrue(await self.peer.unload("asr"))
        self.assertFalse(first.running)
        self.assertFalse(self.bank._idle)

    async def test_default_off_live_changes_and_new_channels_use_one_timeout(self):
        spec = dict(name="fixture", options=dict(model="a"))
        await self.bank.get("tts", spec)
        self.assertIsNone(self.idle._timer)
        await self.runtime.receive(dict(action="idle_policy", kind="tts", engine="fixture", minutes=2))
        self.assertIsNotNone(self.idle._timer)
        self.assertIs(self.engine, await self.peer.get("tts", self.spec))
        self.assertEqual(self.idle.seconds, 120)
        async with self.peer.output_lock(self.engine):
            self.assertIsNone(self.idle._timer)
            await self.bank.get("tts", spec)
            self.assertIsNone(self.idle._timer)
            self.bank.set_idle_minutes("tts", "fixture", 10)
            self.assertIsNone(self.idle._timer)
        self.assertIsNotNone(self.idle._timer)
        self.bank.set_idle_minutes("tts", "fixture", 0)
        self.assertIsNone(self.idle._timer)
        self.assertEqual(self.engine.started, 1)
        for invalid in (True, -1, 0.5, "1", 1441):
            with self.assertRaises(ValueError):
                self.bank.set_idle_minutes("tts", "fixture", invalid)

    async def test_timer_does_not_expire_while_speech_or_recognition_owns_the_model(self):
        model = await self.bank.get("asr", self.spec)
        model.go_read.clear()
        task = asyncio.create_task(self.bank.decode(model, bytes(48)))
        await asyncio.wait_for(model.reading.wait(), 2)
        self.idle._expire()
        self.assertIsNone(self.idle._timer)
        self.assertIsNone(self.idle._release)
        model.go_read.set()
        self.assertEqual(await task, [("", "decoded")])
        self.assertIsNotNone(self.idle._timer)
        self.assertTrue(await self.bank.unload("asr"))
        model = await self.bank.get("tts", self.spec)
        async with self.bank.output_lock(model):
            self.idle._expire()
            self.assertIsNone(self.idle._release)
            self.assertTrue(model.running)
        await self.expire()
        async with self.bank.output_lock(model):
            self.assertTrue(model.running)
            self.assertEqual(model.started, 3)

    async def test_arrival_and_cancel_during_release_never_opens_two_models(self):
        model = await self.bank.get("asr", self.spec)
        model.go_close.clear()
        self.idle._expire()
        await asyncio.wait_for(model.closing.wait(), 2)
        pending = asyncio.create_task(self.bank.decode(model, bytes(32)))
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        again = asyncio.create_task(self.bank.decode(model, bytes(32)))
        await asyncio.sleep(0)
        self.assertEqual(model.started, 1)
        model.go_close.set()
        self.assertEqual(await asyncio.wait_for(again, 2), [("", "decoded")])
        self.assertEqual((model.started, model.closed), (2, 1))

    async def test_cancelled_or_failed_wakeup_retires_partial_load_and_allows_retry(self):
        model = await self.bank.get("asr", self.spec)
        await self.expire()
        model.opening.clear()
        model.go_open.clear()
        waking = asyncio.create_task(self.bank.get("asr", self.spec))
        await asyncio.wait_for(model.opening.wait(), 2)
        waking.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waking
        self.assertFalse(model.running)
        self.assertEqual(model.closed, 2)
        model.go_open.set()
        model.failed_start = True
        with self.assertRaisesRegex(RuntimeError, "load failed"):
            await self.bank.decode(model, b"ab")
        self.assertFalse(model.running)
        self.assertEqual(model.closed, 3)
        model.failed_start = False
        self.assertIs(await self.bank.replace_asr(self.spec), model)
        self.assertTrue(model.running)

    async def test_failed_release_never_restarts_over_an_unconfirmed_child(self):
        model = await self.bank.get("tts", self.spec)
        model.failed_close = True
        await self.expire()
        self.assertEqual(self.states(), ["release_failed"])
        with self.assertRaisesRegex(RuntimeError, "释放未确认"):
            async with self.bank.output_lock(model):
                self.fail("must not use this instance")
        self.assertEqual(model.started, 1)
        model.failed_close = False
        self.assertTrue(await self.bank.unload("tts"))
        self.assertEqual(model.closed, 2)
        self.assertFalse(model.running)

    async def test_unload_during_idle_release_waits_for_exit_without_second_close(self):
        model = await self.bank.get("tts", self.spec)
        model.go_close.clear()
        self.idle._expire()
        await asyncio.wait_for(model.closing.wait(), 2)
        task = asyncio.create_task(self.bank.unload("tts"))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        model.go_close.set()
        self.assertTrue(await asyncio.wait_for(task, 2))
        self.assertEqual(model.closed, 1)
        self.assertFalse(self.bank._active or self.bank._idle)
        self.assertFalse(self.events)

    async def test_no_idle_management_for_an_external_server_or_undeclared_plugin(self):
        for kind, name, options in (("tts", "fixture", dict(external=True)), ("asr", "omni_30b", {}),
                                    ("asr", "capswriter", {"executable": ""})):
            with self.subTest(name=name):
                await self.bank.get(kind, dict(name=name, options=dict(options, idle_minutes=1)))
                self.assertFalse(self.bank._idle)
                await self.bank.unload(kind)
        self.engine.supports_idle_release = False
        await self.bank.get("asr", self.spec)
        self.assertFalse(self.bank._idle)
        self.assertNotIn("idle_minutes", [f["key"] for f in plugins.describe("asr", "fixture")])

    async def test_disabling_the_timer_does_not_wake_a_parked_engine(self):
        model = await self.bank.get("tts", self.spec)
        await self.expire()
        self.bank.set_idle_minutes("tts", "fixture", 0)
        self.assertFalse(model.running)
        async with self.bank.output_lock(model):
            self.assertTrue(model.running)
        self.assertIsNone(self.idle._timer)

    async def test_external_server_remains_shared_across_a_timer_edit(self):
        spec = dict(name="fixture", options=dict(external=True, port=12400))
        model = await self.bank.get("tts", spec)
        changed = dict(name="fixture", options=dict(spec["options"], idle_minutes=5))
        self.assertIs(model, await self.peer.get("tts", changed))
        self.assertIs(model, await self.bank.get("tts", changed))
        self.assertEqual(model.closed, 0)
        self.factory.assert_called_once()
        self.assertFalse(self.bank._idle)

    async def test_reselecting_with_a_different_timeout_rearms_without_reloading(self):
        model = await self.bank.get("asr", self.spec)
        self.assertEqual(self.idle.seconds, 60)
        for minutes in (4, 0, 2):
            spec = dict(self.spec, options=dict(self.spec["options"], idle_minutes=minutes))
            self.assertIs(model, await self.bank.get("asr", spec))
            self.assertEqual(self.idle.seconds, minutes * 60)
            self.assertEqual(self.idle._timer is not None, bool(minutes))
        self.assertEqual((model.started, model.closed), (1, 0))

    async def test_manual_retry_reports_a_failed_idle_release_until_successful_unload(self):
        for kind in ("asr", "tts"):
            model = await self.bank.get(kind, self.spec)
            model.failed_close = True
            await self.expire()
            model.failed_close = False
            await self.runtime.receive(dict(id=9, kind=kind, action="load", **{kind: self.spec, "manual_" + kind: True}))
            await self.runtime.task
            self.assertEqual(self.events[-1]["event"], "error")
            self.assertTrue(self.events[-1].get("idle_release_failed"))
            self.assertTrue(await self.bank.unload(kind))
            self.assertFalse(model.running)
