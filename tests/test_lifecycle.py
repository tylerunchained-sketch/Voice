"""Failures and cancellations at shared-engine, device and process boundaries."""
import asyncio
from contextlib import aclosing
from dataclasses import replace
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from voice.breeze import Breeze
from voice.capture import Microphone
from voice.engines import Engines, Speech
from voice.local_asr import LocalRecognizer
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, TurnEnvelope
from voice.output import LocalOutput


TURN = TurnEnvelope("test", 1, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.PC)
WORD = SpeechPiece("Hello.", index=0)


async def empty():
    for piece in ():
        yield piece


async def collect(speech, turn=TURN):
    return [event async for event in speech.stream_turn(turn, WORD, empty())]


class PlaybackLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_device_failure_blocks_late_pcm_and_false_completion(self):
        output = LocalOutput(Mock(), playback=Mock())
        self.addCleanup(output.close)
        output.controller = SimpleNamespace(handle_event=AsyncMock())
        output.player.begin.side_effect = [1, 2]
        output.write_pcm(TURN, bytes(320))
        output._finished(1, OSError("device lost"))
        # The event loop hasn't delivered the failure to the controller yet.
        output.write_pcm(TURN, bytes(320))
        self.assertFalse(output.finish_audio(TURN))
        output.player.begin.assert_called_once()
        self.assertEqual(output.player.push.call_count, 1)
        await asyncio.sleep(0)
        output.controller.handle_event.assert_awaited_once()
        self.assertEqual(output.controller.handle_event.await_args.args[0].kind, EventKind.ERROR)

        other = replace(TURN, playback_gen_id=2)
        output.write_pcm(other, bytes(320))
        self.assertTrue(output.finish_audio(other))
        self.assertEqual(output.player.begin.call_count, 2)

    async def test_close_or_stop_while_waiting_for_first_pcm_unblocks_reader(self):
        for action in ("close", "stop"):
            with self.subTest(action=action):
                started = asyncio.Event()
                output = LocalOutput(Mock(), playback=Mock())
                self.addCleanup(output.close)

                async def stall(piece):
                    started.set()
                    await asyncio.Event().wait()
                    yield b""

                speech = Speech(Engines(), SimpleNamespace(stream_pcm=stall), lambda: 1)
                task = asyncio.create_task(output.read("Hello.", speech))
                await asyncio.wait_for(started.wait(), 1)
                if action == "close":
                    output.close()
                else:
                    output.stop_audio(output._pending_turn)
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                output.player.begin.assert_not_called()

    async def test_replacement_does_not_allow_late_earlier_turns_to_reclaim_device(self):
        output = LocalOutput(Mock(), playback=Mock())
        self.addCleanup(output.close)
        output.player.begin.side_effect = [1, 2, None]
        second = replace(TURN, playback_gen_id=2)
        output.write_pcm(TURN, bytes(320))
        output.write_pcm(second, bytes(320))
        output.write_pcm(TURN, bytes(320))
        with self.assertRaises(RuntimeError):
            output.write_pcm(replace(TURN, playback_gen_id=3), bytes(320))
        self.assertEqual((output._turn, output._gid), (second, 2))
        self.assertEqual(output.player.push.call_count, 2)

    async def test_stop_before_first_packet_prevents_revival_and_empty_stream(self):
        output = LocalOutput(Mock(), playback=Mock())
        self.addCleanup(output.close)
        output.controller = SimpleNamespace(handle_event=AsyncMock())
        output.stop_audio(TURN)
        output.write_pcm(TURN, bytes(320))
        self.assertFalse(output.finish_audio(TURN))
        self.assertFalse(output.finish_audio(replace(TURN, playback_gen_id=2)))
        await asyncio.sleep(0)
        output.player.begin.assert_not_called()
        output.controller.handle_event.assert_awaited_once()
        self.assertEqual(output.controller.handle_event.await_args.args[0].playback_gen_id, 2)

    async def test_external_retirement_releases_reader_even_during_network_stall(self):
        for action in ("discord", "stop", "close"):
            with self.subTest(action=action), patch("voice.playback.sd.OutputStream") as device:
                output = LocalOutput(Mock())
                self.addCleanup(output.close)
                stalled = asyncio.Event()

                async def packets(piece):
                    yield bytes(2400)
                    stalled.set()
                    await asyncio.Event().wait()

                engine = SimpleNamespace(stream_pcm=packets, cancel_and_retire=AsyncMock())
                task = asyncio.create_task(output.read("Hello.", Speech(Engines(), engine, lambda: 1)))
                await asyncio.wait_for(stalled.wait(), 2)
                self.assertIsNotNone(output._turn)
                if action == "discord":
                    output.player.set_discord_active(True)
                elif action == "stop":
                    output.stop_audio(output._turn)
                else:
                    output.close()
                with self.assertRaises((RuntimeError, asyncio.CancelledError)):
                    await asyncio.wait_for(task, 0.4)
                device.assert_not_called()
                engine.cancel_and_retire.assert_awaited_once()
                self.assertIsNone(output._pending)


class SharedEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bank = Engines()
        self.other = Engines(shared=self.bank)
        self.addAsyncCleanup(self.bank.close)
        self.addAsyncCleanup(self.other.close)
        self.calls = []

        async def packets(piece):
            self.calls.append(piece.text)
            yield bytes(2400)

        self.engine = SimpleNamespace(stream_pcm=packets, close=AsyncMock())
        self.spec = {"name": "sample"}
        self.factory = self.enterContext(patch("voice.plugins.load", return_value=self.engine))
        await self.bank.get("tts", self.spec)

    async def test_dead_shared_engine_is_skipped_until_last_owner_releases_it(self):
        self.engine.is_running = Mock(return_value=True)
        self.assertIs(await self.other.get("tts", self.spec), self.engine)
        self.engine.is_running.return_value = False
        probe = Engines(shared=self.bank)
        self.addAsyncCleanup(probe.close)
        self.assertIsNone(await probe.get("tts", self.spec, warm_only=True))
        self.factory.assert_called_once()
        replacement = self.factory.return_value = SimpleNamespace(close=AsyncMock())
        self.assertIs(await self.bank.get("tts", self.spec), replacement)
        self.engine.close.assert_not_awaited()
        self.assertIs(await self.other.get("tts", self.spec), replacement)
        self.engine.close.assert_awaited_once()
        self.assertIs(await probe.get("tts", self.spec, warm_only=True), replacement)
        self.assertEqual(self.factory.call_count, 2)

    async def test_failed_release_remains_visible_to_every_owner_until_cleanup_succeeds(self):
        await self.other.get("tts", self.spec)
        self.assertFalse(await self.bank.unload("tts"))
        self.engine.close.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await self.other.unload("tts")
        self.assertFalse(await self.bank.unload("tts"))
        self.assertFalse(await self.other.unload("tts"))
        self.engine.close.assert_awaited_once()
        # A failed instance is neither reusable nor silently forgotten when
        # another selection succeeds. Both owners share its release status.
        self.factory.return_value = healthy = SimpleNamespace(close=AsyncMock())
        self.assertIs(await self.other.get("tts", self.spec), healthy)
        self.assertFalse(await self.other.unload("tts"))
        healthy.close.assert_awaited_once()
        self.engine.close.side_effect = None
        self.assertTrue(await self.bank.unload("tts", retry_failed=True))
        self.assertEqual(self.engine.close.await_count, 2)
        self.assertTrue(await self.other.unload("tts"))

    async def test_cancelled_plugin_close_is_an_unconfirmed_release_not_a_cancelled_caller(self):
        self.engine.close.side_effect = asyncio.CancelledError()
        with self.assertRaisesRegex(RuntimeError, "取消了资源释放"):
            await self.bank.unload("tts")
        self.assertFalse(await self.other.unload("tts"))
        # A singleton factory may return the same object on reload. Retrying
        # cleanup from a different bank cannot close a currently owned engine.
        self.engine.close.side_effect = None
        self.assertIs(await self.other.get("tts", self.spec), self.engine)
        self.assertFalse(await self.bank.unload("tts", retry_failed=True))
        self.engine.close.assert_awaited_once()
        self.assertTrue(await self.other.unload("tts"))
        self.assertTrue(await self.bank.unload("tts"))
        self.assertEqual(self.engine.close.await_count, 2)

    async def test_failed_liveness_check_does_not_prevent_asr_recovery(self):
        broken = self.factory.return_value = SimpleNamespace(
            is_running=AsyncMock(side_effect=OSError("process gone")), close=AsyncMock(),
        )
        self.assertIs(await self.bank.get("asr", self.spec), broken)
        replacement = self.factory.return_value = SimpleNamespace(close=AsyncMock())
        self.assertIs(await self.bank.get("asr", self.spec), replacement)
        broken.close.assert_awaited_once()
        self.assertIs(await self.other.get("asr", self.spec), replacement)
        self.assertIs(await self.bank.get("tts", self.spec), self.engine)

    async def test_cancelled_queued_turn_never_calls_shared_engine(self):
        await self.other.get("tts", self.spec)
        speaker = Speech(self.other, self.engine, lambda: 1)
        async with self.bank.output_lock(self.engine):
            task = asyncio.create_task(collect(speaker))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            await speaker.cancel_and_retire(1)
        self.assertEqual(await asyncio.wait_for(task, 1), [])
        self.assertEqual(await collect(speaker), [])
        self.assertEqual(self.calls, [])
        events = await collect(speaker, replace(TURN, playback_gen_id=2))
        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
        self.assertEqual(self.calls, ["Hello."])

    async def test_switch_while_waiting_revalidates_owner_after_lock(self):
        await self.other.get("tts", self.spec)
        speaker = Speech(self.other, self.engine, lambda: 1)
        async with self.bank.output_lock(self.engine):
            task = asyncio.create_task(collect(speaker))
            await asyncio.sleep(0)
            await self.other.unload("tts")
        with self.assertRaisesRegex(RuntimeError, "切换"):
            await asyncio.wait_for(task, 1)
        self.assertFalse(self.calls)
        self.engine.close.assert_not_awaited()
        self.assertTrue(await collect(Speech(self.bank, self.engine, lambda: 1)))

    async def test_close_and_late_synthesis_never_overlap(self):
        speaker = Speech(self.bank, self.engine, lambda: 1)
        await collect(speaker)
        closing, release = asyncio.Event(), asyncio.Event()

        async def close():
            closing.set()
            await release.wait()

        self.engine.close.side_effect = close
        task = asyncio.create_task(self.bank.unload("tts"))
        try:
            await asyncio.wait_for(closing.wait(), 1)
            with self.assertRaisesRegex(RuntimeError, "切换"):
                await asyncio.wait_for(collect(speaker), 0.5)
        finally:
            release.set()
            await task
        self.assertEqual(self.calls, ["Hello."])
        self.assertFalse(self.bank._synthesis)
        self.assertFalse(self.bank._active)

    async def test_cancel_targets_the_engine_that_started_the_stream(self):
        self.engine.cancel_and_retire = AsyncMock(return_value=True)
        replacement = SimpleNamespace(cancel_and_retire=AsyncMock())
        speech = Speech(self.bank, self.engine, lambda: 1)
        async with aclosing(speech.stream_turn(TURN, WORD, empty())) as stream:
            self.assertEqual((await anext(stream)).kind, EventKind.SPEAKING)
            speech.engine = replacement
            self.assertTrue(await speech.cancel_and_retire(1))
        self.engine.cancel_and_retire.assert_awaited_once_with(1)
        replacement.cancel_and_retire.assert_not_awaited()

    async def test_close_waits_for_opening_engine_that_has_no_slot_yet(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def start():
            started.set()
            await release.wait()

        loading = self.factory.return_value = SimpleNamespace(start=start, close=AsyncMock())
        opening = asyncio.create_task(self.other.get("asr", self.spec))
        await asyncio.wait_for(started.wait(), 1)
        shutdown = asyncio.create_task(self.other.close())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(opening, shutdown), 1)
        loading.close.assert_awaited_once()
        self.assertFalse(self.other.slots)

    async def test_reset_does_not_rejoin_its_old_shared_instance(self):
        await self.other.get("tts", self.spec)
        replacement = self.factory.return_value = SimpleNamespace(close=AsyncMock())
        self.assertIs(await self.bank.get("tts", self.spec, reset=True), replacement)
        self.assertIs(await self.other.get("tts", self.spec), self.engine)
        self.engine.close.assert_not_awaited()
        await self.other.unload("tts")
        self.engine.close.assert_awaited_once()
        replacement.close.assert_not_awaited()


class LocalServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_timed_out_omni_exit_cannot_be_acknowledged_until_wait_succeeds(self):
        ear = LocalRecognizer()
        ear.configure({"executable": "managed"})
        job = ear._job = Mock()
        process = ear._process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [TimeoutError("still alive"), 0]
        self.assertTrue(ear.is_running())
        with self.assertRaises(TimeoutError):
            await ear.close()
        self.assertFalse(ear.is_running())
        process.close.assert_not_called()
        await ear.close()
        job.close.assert_called_once()
        self.assertEqual(process.wait.call_count, 2)
        process.close.assert_called_once()
        self.assertIsNone(ear._process)

    async def test_managed_process_releases_port_before_close_returns(self):
        order = []
        ear = LocalRecognizer()
        ear._job = SimpleNamespace(close=lambda: order.append("job"))
        ear._process = SimpleNamespace(wait=lambda timeout: order.append("wait"), close=lambda: order.append("handle"))
        await ear.close()
        await ear.close()
        self.assertEqual(order, ["job", "wait", "handle"])

    async def test_fractional_capture_and_explicit_port_bounds(self):
        with self.assertRaises(ValueError):
            LocalRecognizer().configure({"port": 0})
        mic = Microphone(limit_s=0.125)
        mic.feed(bytes(4800))
        self.assertTrue(mic.limited)
        self.assertEqual(mic.bytes, 4000)

    async def test_cancel_http_reader_joins_the_blocked_generator(self):
        started, unblock, returned = threading.Event(), threading.Event(), threading.Event()

        def generate(*args, **kwargs):
            started.set()
            unblock.wait(timeout=3)
            try:
                yield ([], 24000, {})
            finally:
                returned.set()

        client = Breeze()
        client.reference, client.seed = ("", ""), 42
        client.http = SimpleNamespace(stream_piece=generate, abort_active_request=lambda **kw: unblock.set())
        async with aclosing(client.stream_turn(TURN, WORD, empty())) as stream:
            await anext(stream)
            task = asyncio.create_task(anext(stream))
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(returned.is_set())
