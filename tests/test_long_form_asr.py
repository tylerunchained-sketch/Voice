import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from turn_fixtures import MAX_PCM, VOICE, FakeDriver, FakeTTS, RecordingOutput, SessionController
from voice.controller import SessionController as DefaultController
from voice.asr_chunks import CHUNK_SAMPLES, PARTIAL_TRANSCRIPT_NOTICE, RATE, split_pcm_chunks
from voice.asr_skill import ASRProtocol
from voice.models import CaptureSource, EventKind, VoiceState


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
        self.assertEqual(self.driver.calls, [(turn, text, None)])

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

    async def test_preview_uses_absolute_bounds_but_only_decodes_retained_pcm_at_chunk_edges(self):
        for samples in (RATE - 1, RATE, RATE + 1, 2 * RATE, 2 * RATE + 1):
            with self.subTest(samples=samples):
                decode = AsyncMock(return_value=[("", "word")])
                ctrl = self.controller(decode, preview_asr=lambda: True,
                                       asr_protocol=lambda: ASRProtocol(chunk_seconds=1))
                pcm = speech_pcm(samples)
                turn = await ctrl.begin_capture(VOICE, pcm)
                if ctrl._active.asr_worker:
                    await wait(ctrl._active.asr_worker)
                chunks = split_pcm_chunks(pcm, sample_width=2, max_samples=RATE)
                tail = chunks[-1]
                self.assertEqual(ctrl._active.audio, tail)
                await asyncio.gather(ctrl.preview_tail(turn), ctrl.preview_tail(turn))
                preview = ctrl._active.preview
                self.assertIsNotNone(preview)
                await wait(preview.task)
                self.assertEqual((preview.start, preview.end), (samples - len(tail) // 2, samples))
                self.assertEqual(decode.await_args.args[:2], (tail, " ".join(["word"] * (len(chunks) - 1))))
                self.assertFalse(self.driver.calls)
                await self.finish(ctrl, turn)
                self.assertEqual([call.args[0] for call in decode.await_args_list], chunks)
                self.assertEqual([args[:2] for args in self.driver.calls], [(turn, " ".join(["word"] * len(chunks)))])

    async def test_late_preview_cannot_replace_equal_length_tail_after_prefix_release(self):
        started, release = asyncio.Event(), asyncio.Event()
        first, last = speech_pcm(RATE), speech_pcm(RATE, start=RATE)
        calls = []

        async def decode(pcm, hint, token):
            calls.append((pcm, hint))
            if len(calls) == 1:
                started.set()
                await release.wait()
                return [("", "stale")]
            return [("", "first" if pcm == first else "last")]

        ctrl = self.controller(decode, preview_asr=lambda: True,
                               asr_protocol=lambda: ASRProtocol(chunk_seconds=1))
        turn = await ctrl.begin_capture(VOICE, first)
        await ctrl.preview_tail(turn)
        await wait(started.wait())
        old = ctrl._active.preview
        await self.feed(ctrl, turn, last)
        await wait(ctrl._active.asr_worker)
        self.assertEqual(ctrl._active.audio, last)
        await ctrl.preview_tail(turn)
        self.assertIsNone(ctrl._active.preview)
        release.set()
        await wait(old.task)
        await ctrl.preview_tail(turn)
        await self.finish(ctrl, turn)
        self.assertEqual(calls, [(first, ""), (first, ""), (last, "first")])
        self.assertEqual(self.driver.calls[0][:2], (turn, "first last"))

    async def test_qwen_preview_wakes_idle_model_but_reuse_after_release_does_not_reload(self):
        from voice import qwen_hybrid
        from voice.engines import Engines
        from voice.qwen_asr import QwenRecognizer

        bank = Engines()
        self.addAsyncCleanup(bank.close)
        self.enterContext(patch("voice.plugins.load", return_value=QwenRecognizer()))
        self.enterContext(patch.object(qwen_hybrid, "configuration", return_value={}))
        load = self.enterContext(patch.object(qwen_hybrid, "load"))
        load.return_value.asr.return_value.text = "已识别"
        spec = dict(name="qwen3_asr", options=dict(model=".", backend="gguf", idle_minutes=1))
        engine = await bank.get("asr", spec)
        idle = bank._idle[id(engine)]
        ctrl = self.controller(lambda pcm, hint, token: bank.decode(engine, pcm, hint),
                               preview_asr=lambda: engine.supports_tail_preview,
                               asr_engine_token=lambda: id(engine))
        turn = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        idle._expire()
        await wait(idle._release)
        self.assertFalse(engine.is_running())
        await ctrl.preview_tail(turn)
        await wait(ctrl._active.preview.task)
        self.assertTrue(engine.is_running())
        idle._expire()
        await wait(idle._release)
        await self.finish(ctrl, turn)
        self.assert_voice_input(turn, "已识别")
        self.assertFalse(engine.is_running())
        self.assertEqual(load.call_count, 2)
        load.return_value.asr.assert_called_once()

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

    async def test_quiet_splits_and_capture_limit_survive_releasing_prefixes_and_reopening(self):
        for preview in (False, True):
            with self.subTest(preview=preview):
                await self.check_quiet_splits_and_reopen(preview)

    async def check_quiet_splits_and_reopen(self, preview):
        decode = AsyncMock(side_effect=[[("", word)] for word in ("one", "provisional", "two", "three")])
        ctrl = self.controller(decode, capture_limit_s=55, preview_asr=lambda: preview)
        audio = bytearray(speech_pcm(56 * RATE))
        for second in (23, 46):
            start = second * 2 * RATE
            audio[start:start + RATE] = bytes(RATE)
        expected = split_pcm_chunks(bytes(audio[:55 * RATE * 2]), sample_width=2)
        self.assertEqual(len(expected), 3)
        self.assertTrue(all(len(pcm) < 2 * CHUNK_SAMPLES for pcm in expected))

        offset = 27 * RATE * 2
        turn = await ctrl.begin_capture(VOICE, audio[:offset])
        await wait(ctrl._active.asr_worker)
        self.assertEqual(ctrl._active.audio, audio[len(expected[0]):offset])
        if preview:
            await ctrl.preview_tail(turn)
            await wait(ctrl._active.preview.task)
            self.assertEqual(decode.await_args.args[:2], (audio[len(expected[0]):offset], "one"))
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True, commit_delay_ms=60000))
        await wait(ctrl._active.asr_worker)
        self.assertEqual(ctrl._active.preview_used, preview)
        self.assertEqual(ctrl._active.pending_transcript, "one provisional")

        resumed = 51 * RATE * 2
        reopened = await ctrl.speech_onset(turn, VOICE, audio[offset:resumed])
        self.assert_reopened(ctrl, turn, reopened)
        await wait(ctrl._active.asr_worker)
        prefix_bytes = len(expected[0]) + len(expected[1])
        self.assertEqual(ctrl._active.committed_samples * 2, prefix_bytes)
        self.assertEqual(ctrl._active.audio, audio[prefix_bytes:resumed])
        self.assertEqual(await self.feed(ctrl, reopened, audio[resumed:]), "sealed")
        await wait(ctrl._active.asr_worker)
        calls = decode.await_args_list
        self.assertEqual([calls[index].args[0] for index in (0, 2, 3)], expected)
        self.assertEqual(calls[3].args[1], "one two")
        self.assert_voice_input(reopened, "one two three")

    async def test_recorded_message_commits_every_byte_exactly_once_across_chunks(self):
        from voice.audio_frontend import CPUAudioFrontend, EnergyVAD

        decode = AsyncMock(return_value=[("", "word")])
        ctrl = self.controller(decode, asr_protocol=lambda: ASRProtocol(chunk_seconds=1))
        frontend = CPUAudioFrontend(ctrl, vad=EnergyVAD())
        self.addAsyncCleanup(frontend.close)
        frames = [(1000 + index).to_bytes(2, "little") * 512 for index in range(75)]
        await frontend.feed_recording(frames)
        turn = ctrl.active_turn
        await wait(ctrl._active.asr_worker)
        self.assertEqual(b"".join(call.args[0] for call in decode.await_args_list), b"".join(frames))
        self.assertEqual(len(self.driver.calls), 1)
        reply_turn, text, prompt = self.driver.calls[0]
        self.assertEqual((reply_turn, text), (turn, "word word word"))
        self.assertTrue(prompt.endswith(text))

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
        self.assertEqual(ctrl._active.audio, audio[CHUNK_SAMPLES * 2:] + preroll)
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
        self.assertEqual(ctrl._active.audio, audio[CHUNK_SAMPLES * 2:] + preroll)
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
            [("", "recovered")],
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

        fresh = speech_pcm(RATE)
        retry = await ctrl.begin_capture(VOICE, fresh)
        await self.finish(ctrl, retry)
        self.assertEqual(decode.await_args.args[:2], (fresh, ""))
        self.assert_voice_input(retry, "recovered")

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
