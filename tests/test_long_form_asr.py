import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from turn_fixtures import MAX_PCM, VOICE, FakeDriver, FakeTTS, RecordingOutput, SessionController
from voice.controller import SessionController as DefaultController
from voice.asr_chunks import CHUNK_SAMPLES, PARTIAL_TRANSCRIPT_NOTICE, RATE
from voice.models import CaptureSource, EventKind, VoiceState
from voice.voice_protocol import CONTINUOUS_DELIVERY_CONTEXT


class EarUnavailable(Exception):
    def __init__(self, message, partial_segments):
        super().__init__(message)
        self.partial_segments = partial_segments


class FakeEngine:
    engine = "omni_30b"

    def asr_engine_token(self):
        return self.engine

    async def close(self):
        pass


async def wait(awaitable):
    return await asyncio.wait_for(awaitable, timeout=5)


def speech_pcm(samples, *, start=0):
    values = np.arange(start, start + samples, dtype=np.int32) % 12001 + 3000
    return values.astype("<i2").tobytes()


class StreamingControllerTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, decode, **options):
        self.output = RecordingOutput()
        self.driver = FakeDriver()
        self.command = Mock(return_value=None)
        ctrl = SessionController(chunk_asr=decode, drivers={"casual": self.driver}, tts=FakeTTS(),
                                 output=self.output, voice_command=self.command, **options)
        self.addAsyncCleanup(ctrl.close)
        return ctrl

    def assert_voice_input(self, turn, text):
        self.assertEqual(self.driver.calls, [(turn, text, f"{CONTINUOUS_DELIVERY_CONTEXT}\n\n{text}")])

    async def feed(self, ctrl, turn, pcm):
        return await ctrl.append_audio_status(turn, pcm, source=turn.capture_source)

    async def finish(self, ctrl, turn):
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
        await wait(ctrl._active.asr_worker)

    async def test_desktop_ptt_keeps_literal_brackets_but_not_vocal_cues(self):
        decode = AsyncMock(side_effect=[[("轻声", "检查 [INFO] 和 items[0] 的 Alpha")], [("叹气", "Beta。")]])
        ctrl = self.controller(decode)
        turn = await ctrl.begin_capture(CaptureSource.DESKTOP_PTT, speech_pcm(26 * RATE))
        await self.finish(ctrl, turn)
        self.command.assert_called_once_with(turn, "检查 [INFO] 和 items[0] 的 Alpha Beta")
        self.assert_voice_input(turn, "检查 [INFO] 和 items[0] 的 Alpha Beta。")

    async def test_desktop_partial_transcript_is_plain_text(self):
        decode = AsyncMock(side_effect=EarUnavailable("failed", partial_segments=[("轻笑", "检查 items[0]")]))
        ctrl = self.controller(decode)
        turn = await ctrl.begin_capture(CaptureSource.DESKTOP_PTT, speech_pcm(RATE))
        await self.finish(ctrl, turn)
        error = next(call[2] for call in self.output.calls if call[0] == "error")
        self.assertTrue(error.endswith(f"{PARTIAL_TRANSCRIPT_NOTICE}\n检查 items[0]"))
        self.assertEqual(self.driver.calls, [])

    async def test_short_utterances_only_decode_once_at_eou(self):
        decode = AsyncMock(return_value=[("", "short utterance")])
        ctrl = self.controller(decode)
        for samples in (RATE, CHUNK_SAMPLES):
            with self.subTest(samples=samples):
                decode.reset_mock()
                audio = speech_pcm(samples)
                turn = await ctrl.begin_capture(VOICE)
                self.assertEqual(await self.feed(ctrl, turn, audio), "accepted")
                self.assertIsNone(ctrl._active.asr_worker)
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                decode.assert_not_awaited()
                await self.finish(ctrl, turn)
                decode.assert_awaited_once_with(audio, "", None)

    async def test_long_capture_commits_prefix_chunks_and_only_decodes_tail_at_eou(self):
        calls = []
        entered = [asyncio.Event() for _ in range(3)]
        release = [asyncio.Event() for _ in range(3)]
        segments = [("轻声", "切到技术讨论"), ("轻声", "，然后 Alpha"), ("", "Beta 完成。")]

        async def decode(pcm, hint, token):
            index = len(calls)
            calls.append((pcm, hint))
            entered[index].set()
            await release[index].wait()
            return [segments[index]]

        ctrl = self.controller(decode)
        audio = speech_pcm(65 * RATE)
        turn = await ctrl.begin_capture(VOICE)
        offset = 26 * RATE * 2
        self.assertEqual(await self.feed(ctrl, turn, audio[:offset]), "accepted")
        await wait(entered[0].wait())
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        first_worker = ctrl._active.asr_worker
        self.assertEqual(ctrl._active.committed_samples, 0)
        release[0].set()
        await wait(first_worker)
        self.assertEqual(ctrl._active.committed_samples, CHUNK_SAMPLES)
        self.assertEqual(ctrl._active.prefix_segments, [segments[0]])
        self.assertEqual(ctrl.selected_profile, "casual")
        self.command.assert_not_called()
        self.assertEqual(self.driver.calls, [])

        self.assertEqual(await self.feed(ctrl, turn, audio[offset:]), "accepted")
        await wait(entered[1].wait())
        second_worker = ctrl._active.asr_worker
        release[1].set()
        await wait(second_worker)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl._active.committed_samples, 2 * CHUNK_SAMPLES)
        self.assertEqual(ctrl._active.prefix_segments, segments[:2])
        self.command.assert_not_called()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.driver.calls, [])

        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
        await wait(entered[2].wait())
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        self.command.assert_not_called()
        final_worker = ctrl._active.asr_worker
        release[2].set()
        await wait(final_worker)
        self.assertEqual([len(pcm) // (RATE * 2) for pcm, _ in calls], [25, 25, 15])
        self.assertEqual(b"".join(pcm for pcm, _ in calls), audio)
        self.assertEqual([hint for _, hint in calls], ["", "切到技术讨论", "切到技术讨论，然后 Alpha"])
        self.command.assert_called_once_with(turn, "切到技术讨论，然后 Alpha Beta 完成")
        self.assert_voice_input(turn, "[轻声] 切到技术讨论，然后 Alpha Beta 完成。")

    async def test_cap_seals_exact_fill_and_oversized_frame_and_refuses_reopen(self):
        decode = AsyncMock(return_value=[("", "part")])
        ctrl = self.controller(decode)
        audio = speech_pcm(MAX_PCM // 2 + RATE)
        for size in (MAX_PCM, len(audio)):
            with self.subTest(size=size):
                decode.reset_mock()
                turn = await ctrl.begin_capture(VOICE)
                self.assertEqual(await self.feed(ctrl, turn, audio[:size]), "sealed")
                self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
                self.assertTrue(ctrl.capture_sealed_by_cap(turn))
                self.assertFalse(await ctrl.end_utterance(turn, semantic_eou=True))
                self.assertIsNone(await ctrl.speech_onset(turn, VOICE, b"\x01\x00"))
                self.assertEqual(await self.feed(ctrl, turn, b"\x01\x00"), "stale")
                await wait(ctrl._active.asr_worker)
                self.assertEqual(decode.await_count, 12)
                self.assertEqual(b"".join(call.args[0] for call in decode.await_args_list), audio[:MAX_PCM])
                self.assertEqual(self.driver.calls[-1][1], " ".join(["part"] * 12))

    async def test_reopen_before_prefix_commit_drops_stale_worker_error(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        calls = []

        async def decode(pcm, hint, token):
            calls.append((pcm, hint))
            if len(calls) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise EarUnavailable("late error", partial_segments=[("", "stale text")]) from None
            return [("", "fresh")]

        ctrl = self.controller(decode)
        audio = speech_pcm(26 * RATE)
        preroll = speech_pcm(RATE, start=26 * RATE)
        turn = await ctrl.begin_capture(VOICE, audio)
        await wait(started.wait())
        stale_worker = ctrl._active.asr_worker
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
        with patch.object(ctrl, "_asr_error", wraps=ctrl._asr_error) as error:
            reopened = await ctrl.speech_onset(turn, VOICE, preroll)
            self.assert_reopened(ctrl, turn, reopened)
            self.assertEqual(ctrl._active.committed_samples, 0)
            self.assertEqual(ctrl._active.audio, audio + preroll)
            await wait(stale_worker)
            self.assertTrue(cancelled.is_set())
            error.assert_not_awaited()
            await self.finish(ctrl, reopened)
        self.assertEqual(calls[0], (audio[:CHUNK_SAMPLES * 2], ""))
        self.assertEqual(b"".join(pcm for pcm, _ in calls[1:]), audio + preroll)
        self.assert_voice_input(reopened, "fresh fresh")

    async def test_reopen_after_prefix_commit_copies_prefix_and_resumes_from_boundary(self):
        decode = AsyncMock(side_effect=[[("低声", "prefix")], [("", "tail")]])
        ctrl = self.controller(decode)
        audio = speech_pcm(26 * RATE)
        preroll = speech_pcm(RATE, start=26 * RATE)
        turn = await ctrl.begin_capture(VOICE, audio)
        retired = ctrl._active
        await wait(retired.asr_worker)
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
        pending_tail = retired.asr_worker
        reopened = await ctrl.speech_onset(turn, VOICE, preroll)
        self.assert_reopened(ctrl, turn, reopened)
        with self.assertRaises(asyncio.CancelledError):
            await wait(pending_tail)
        self.assertEqual(ctrl._active.committed_samples, CHUNK_SAMPLES)
        self.assertEqual(ctrl._active.prefix_segments, retired.prefix_segments)
        self.assertIsNot(ctrl._active.prefix_segments, retired.prefix_segments)
        self.assertEqual(ctrl._active.audio, audio + preroll)
        self.assertEqual(await self.feed(ctrl, turn, preroll), "stale")
        await self.finish(ctrl, reopened)
        self.assertEqual(b"".join(call.args[0] for call in decode.await_args_list), audio + preroll)
        self.assertEqual(decode.await_args.args[1], "prefix")
        self.assertEqual(retired.prefix_segments, [("低声", "prefix")])
        self.assert_voice_input(reopened, "[低声] prefix tail")

    async def test_reopen_while_tail_decodes_drops_stale_result_and_reuses_tail_audio(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        calls = []

        async def decode(pcm, hint, token):
            calls.append((pcm, hint))
            if len(calls) == 2:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    return [("", "stale tail")]
            return [("", "prefix" if len(calls) == 1 else "new tail")]

        ctrl = self.controller(decode)
        audio = speech_pcm(26 * RATE)
        preroll = speech_pcm(RATE, start=26 * RATE)
        turn = await ctrl.begin_capture(VOICE, audio)
        await wait(ctrl._active.asr_worker)
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
        await wait(started.wait())
        stale_worker = ctrl._active.asr_worker
        reopened = await ctrl.speech_onset(turn, VOICE, preroll)
        self.assert_reopened(ctrl, turn, reopened)
        self.assertEqual(ctrl._active.committed_samples, CHUNK_SAMPLES)
        self.assertEqual(ctrl._active.audio, audio + preroll)
        await wait(stale_worker)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.driver.calls, [])
        self.command.assert_not_called()
        await self.finish(ctrl, reopened)
        self.assertEqual(calls[1], (audio[CHUNK_SAMPLES * 2:], "prefix"))
        self.assertEqual(calls[2], (calls[1][0] + preroll, "prefix"))
        self.assertEqual(calls[0][0] + calls[2][0], audio + preroll)
        self.assert_voice_input(reopened, "prefix new tail")

    def assert_reopened(self, ctrl, original, reopened):
        self.assertIsNotNone(reopened)
        self.assertEqual(reopened.turn_id, original.turn_id)
        self.assertGreater(reopened.playback_gen_id, original.playback_gen_id)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl.active_turn, reopened)

    async def test_failure_exposes_partial_error_without_reply_or_voice_command(self):
        decode = AsyncMock(side_effect=[
            [("轻笑", "切到技术讨论")],
            EarUnavailable("unprocessable", partial_segments=[("轻笑", "Alpha"), ("", "Beta")]),
        ])
        ctrl = self.controller(decode)
        turn = await ctrl.begin_capture(VOICE, speech_pcm(26 * RATE))
        await wait(ctrl._active.asr_worker)
        with patch.object(ctrl, "handle_event", wraps=ctrl.handle_event) as dispatch:
            await self.finish(ctrl, turn)
        dispatch.assert_awaited_once()
        event = dispatch.await_args.args[0]
        self.assertEqual(event.kind, EventKind.ERROR)
        self.assertEqual(event.playback_gen_id, turn.playback_gen_id)
        self.assertTrue(event.text.endswith(f"{PARTIAL_TRANSCRIPT_NOTICE}\n切到技术讨论Alpha Beta"))
        self.assertIn(("error", turn, event.text), self.output.calls)
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertEqual(ctrl.selected_profile, "casual")
        self.assertEqual(self.driver.calls, [])
        self.command.assert_not_called()

    async def test_engine_switch_while_decoding_rejects_result_without_fallback(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        ear = FakeEngine()
        self.addAsyncCleanup(ear.close)
        token = ear.asr_engine_token()

        async def decode(pcm, hint, initial_token):
            self.assertEqual(initial_token, token)
            entered.set()
            await release.wait()
            return [("", "stale engine result")]

        decode = AsyncMock(side_effect=decode)
        ctrl = self.controller(decode, asr_engine_token=ear.asr_engine_token)
        turn = await ctrl.begin_capture(VOICE, speech_pcm(26 * RATE))
        await wait(entered.wait())
        worker = ctrl._active.asr_worker
        ear.engine = ear.active = "capswriter"
        release.set()
        await wait(worker)
        decode.assert_awaited_once()
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertEqual([call[:2] for call in self.output.calls if call[0] == "error"], [("error", turn)])
        self.assertEqual(self.driver.calls, [])
        self.command.assert_not_called()

    async def test_stop_preemption_and_close_cancel_active_worker(self):
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop_errors = []
        loop.set_exception_handler(lambda _, context: loop_errors.append(context))
        self.addCleanup(loop.set_exception_handler, previous_handler)
        for action in ("stop", "preempt", "close"):
            with self.subTest(action=action):
                entered = asyncio.Event()
                cancelled = asyncio.Event()

                async def decode(pcm, hint, token):
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

                ctrl = self.controller(decode)
                turn = await ctrl.begin_capture(VOICE, speech_pcm(26 * RATE))
                await wait(entered.wait())
                worker = ctrl._active.asr_worker
                if action == "stop":
                    self.assertTrue(await ctrl.stop(turn_id=turn.turn_id, gen_id=turn.playback_gen_id))
                elif action == "preempt":
                    new_turn = await ctrl.begin_capture(CaptureSource.DESKTOP_PTT)
                    self.assertNotEqual(new_turn.turn_id, turn.turn_id)
                    self.assertEqual(ctrl.state, VoiceState.LISTENING)
                else:
                    await wait(ctrl.close())
                    self.assertFalse(ctrl._tasks)
                with self.assertRaises(asyncio.CancelledError):
                    await wait(worker)
                self.assertTrue(cancelled.is_set())
                self.assertIn(("stop", turn), self.output.calls)
                self.assertFalse([call for call in self.output.calls if call[0] == "error"])
                self.assertEqual(self.driver.calls, [])
                self.command.assert_not_called()
        self.assertEqual(loop_errors, [])

    async def test_default_microphone_preserves_more_than_five_minutes(self):
        driver = FakeDriver()
        seen = bytearray()

        async def decode(pcm, hint, token):
            seen.extend(pcm)
            return [("", "word")]

        ctrl = DefaultController(chunk_asr=decode, drivers={"custom": driver},
                                 tts=FakeTTS(), output=RecordingOutput())
        self.addAsyncCleanup(ctrl.close)
        pcm = speech_pcm(303 * RATE)
        turn = await ctrl.begin_capture(CaptureSource.MICROPHONE, pcm)
        self.assertFalse(ctrl.capture_sealed_by_cap(turn))
        await self.finish(ctrl, turn)
        self.assertEqual(seen, pcm)
        self.assertEqual(turn.profile_id, "custom")
        self.assertEqual(turn.playback_sink, "pc")
