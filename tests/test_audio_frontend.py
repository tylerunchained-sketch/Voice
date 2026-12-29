import asyncio
import os
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from turn_fixtures import DEFAULT_PROFILES, MAX_PCM, SessionController, TurnJournal
from voice.audio_frontend import (
    BYTES_PER_MS, CPUAudioFrontend, DEFAULT_PARAFORMER_DIR, DEFAULT_SILERO_VAD, TAIL_FLUSH_PCM,
    EnergyVAD, ParaformerSherpaStreamingASR, SemanticEOU, SileroSherpaVAD, _ParaformerStream,
)
from voice.controller import OutdoorWindow
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, StreamEvent, TurnEnvelope, VoiceState


def _pcm_ms(ms: int, value: int = 1000) -> bytes:
    """Create synthetic 16 kHz mono s16le PCM of `ms` milliseconds."""
    n = ms * 16
    sample = int(value).to_bytes(2, "little", signed=True)
    return sample * n


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, ms: float) -> None:
        self.now += ms / 1000.0


class _EnergyVAD:
    def __init__(self):
        self.active = False

    def accept_pcm_s16(self, pcm_s16: bytes) -> bool:
        # Non-zero samples count as speech in deterministic unit tests.
        self.active = any(b != 0 for b in pcm_s16[:16])
        return self.active

    def reset(self) -> None:
        self.active = False


class _ScriptedASR:
    def __init__(self, text: str = ""):
        self.text = text
        self.resets = 0
        self.streams = []
        self.frames = []

    def accept_pcm_s16(self, pcm_s16: bytes) -> str:
        self.frames.append(pcm_s16)
        return self.text

    def reset(self) -> None:
        self.resets += 1

    def new_stream(self):
        stream = _ScriptedASR(self.text)
        self.streams.append(stream)
        return stream


class _DummyOutput:
    def __init__(self):
        self.events: list[str] = []

    async def wait_writable(self, turn: TurnEnvelope) -> None:
        return None

    def write_pcm(self, turn: TurnEnvelope, pcm: bytes, *, pace_long_sigh=False) -> None:
        self.events.append(f"pcm:{turn.playback_gen_id}")

    def finish_audio(self, turn: TurnEnvelope) -> None:
        self.events.append(f"finish:{turn.playback_gen_id}")

    def stop(self, turn: TurnEnvelope) -> None:
        self.events.append(f"stop:{turn.playback_gen_id}")

    def pause(self, turn: TurnEnvelope) -> None:
        self.events.append(f"pause:{turn.playback_gen_id}")

    def resume(self, turn: TurnEnvelope) -> None:
        self.events.append(f"resume:{turn.playback_gen_id}")

    def publish_text(self, turn: TurnEnvelope, delta: str, *, final: bool) -> None:
        self.events.append(f"text:{delta}:{final}")

    def publish_user_text(self, turn: TurnEnvelope, text: str) -> None:
        self.events.append(f"user:{text}")

    def error(self, turn: TurnEnvelope, message: str) -> None:
        self.events.append(f"error:{message}")


class _DummyDriver:
    def __init__(self, reply: str = "好的，我听到了。"):
        self.reply = reply
        self.prompts: list[str] = []
        self.interrupted: list[str] = []

    async def start(self) -> None:
        return None

    async def ensure_session(self, profile_id: str) -> str:
        return "sess-1"

    async def stream_turn(self, turn: TurnEnvelope, user_input: str, *, prompt: str | None = None):
        self.prompts.append(prompt or user_input)
        yield self.reply

    async def interrupt_turn(self, turn_id: str) -> bool:
        self.interrupted.append(turn_id)
        return True

    async def close(self) -> None:
        return None


class _HoldingTTS:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.retired: list[int] = []

    async def stream_turn(self, turn: TurnEnvelope, first: SpeechPiece, rest, *, direction: str | None = None):
        piece = SpeechPiece(first.text, core_point=first.core_point, index=first.index, start_byte=0, end_byte=None)
        yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=piece)
        yield StreamEvent.for_turn(turn, EventKind.PCM, pcm=b"\x01\x00" * 4800, piece=piece)
        self.started.set()
        await self.release.wait()
        yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=SpeechPiece(first.text, core_point=first.core_point, index=first.index, start_byte=0, end_byte=9600))
        async for _ in rest:
            pass
        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

    async def cancel_and_retire(self, gen_id: int) -> bool:
        self.retired.append(gen_id)
        self.release.set()
        return True

    async def close(self) -> None:
        self.release.set()


class FrontendFrameTests(unittest.TestCase):
    def test_energy_is_unchanged_at_exact_threshold_and_full_scale(self):
        rng = np.random.default_rng(2)
        self.assertFalse(EnergyVAD(0).accept_pcm_s16(b""))
        for size in (1, 320, 512, 1600, 3200):
            raw = rng.integers(-32768, 32768, size, dtype=np.int16)
            raw[0] = -32768
            samples = raw.astype(np.float32) / 32768.0
            expected = float(np.sqrt(np.mean(samples * samples)))
            pcm = raw.tobytes()
            self.assertEqual(EnergyVAD(expected).measure(pcm), (True, expected))
            self.assertFalse(EnergyVAD(expected + 1e-12).accept_pcm_s16(pcm))

    def test_silero_uses_complete_windows_across_packet_boundaries(self):
        vad = SileroSherpaVAD.__new__(SileroSherpaVAD)
        vad._buf = bytearray()
        vad._vad = Mock()
        vad._vad.empty.return_value = True
        vad._vad.is_speech_detected.return_value = False
        raw = np.arange(-512, 512, dtype="<i2")
        pcm = raw.tobytes()
        for part in (pcm[:311], pcm[311:699], pcm[699:]):
            self.assertFalse(vad.accept_pcm_s16(part))
        windows = [call.args[0] for call in vad._vad.accept_waveform.call_args_list]
        self.assertEqual([len(x) for x in windows], [512, 512])
        np.testing.assert_array_equal(np.concatenate(windows), raw.astype(np.float32) / 32768.0)
        self.assertFalse(vad._buf)

    def test_paraformer_materializes_text_only_after_decoding_and_resets_per_stream(self):
        recognizer = Mock()
        recognizer.is_ready.side_effect = [False, True, True, False, False, False]
        recognizer.get_result.return_value = "  hello  "
        stream = _ParaformerStream(recognizer)
        frame = _pcm_ms(32)
        self.assertEqual(stream.accept_pcm_s16(frame), "")
        recognizer.get_result.assert_not_called()
        self.assertEqual(stream.accept_pcm_s16(frame), "hello")
        self.assertEqual(recognizer.decode_stream.call_count, 2)
        self.assertEqual(stream.accept_pcm_s16(frame), "hello")
        self.assertEqual(stream.accept_pcm_s16(b""), "hello")
        stream.reset()
        self.assertEqual(stream.accept_pcm_s16(frame), "")
        recognizer.get_result.assert_called_once()


class SemanticEOUTests(unittest.TestCase):
    def test_complete_clause_commits_fast(self) -> None:
        eou = SemanticEOU()
        self.assertFalse(eou.evaluate("今天天气怎么样？", silence_ms=400, speech_ms=500).should_commit)
        res = eou.evaluate("今天天气怎么样？", silence_ms=560, speech_ms=500)
        self.assertTrue(res.should_commit)
        self.assertEqual(res.reason, "complete_clause")

    def test_incomplete_connector_waits_for_thinking_pause(self) -> None:
        eou = SemanticEOU()
        mid = eou.evaluate("我觉得今天天气很好，然后呢", silence_ms=1100, speech_ms=1500)
        self.assertFalse(mid.should_commit)
        self.assertEqual(mid.reason, "incomplete_connector")
        late = eou.evaluate("我觉得今天天气很好，然后呢", silence_ms=1950, speech_ms=1500)
        self.assertTrue(late.should_commit)


class TailPreviewTests(unittest.IsolatedAsyncioTestCase):
    def start(self, decode, *, text="今天天气怎么样吗", enabled=True):
        self.clock, self.driver, self.output = _FakeClock(), _DummyDriver(), _DummyOutput()
        self.token = 23
        self.ctrl = SessionController(chunk_asr=decode, preview_asr=lambda: enabled,
                                      asr_engine_token=lambda: self.token, drivers={"casual": self.driver},
                                      tts=_HoldingTTS(), output=self.output)
        self.fe = CPUAudioFrontend(self.ctrl, vad=_EnergyVAD(), streaming_asr=_ScriptedASR(text),
                                   clock=self.clock)
        self.addAsyncCleanup(self.ctrl.close)

    async def pause(self, ms):
        self.clock.advance(ms)
        await self.fe.poll_timers()
        await asyncio.sleep(0)

    async def test_decode_during_packet_gap_never_commits_before_the_original_grace(self):
        decode = AsyncMock(return_value=[("", "公园在哪里？")])
        self.start(decode)
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(219)
        decode.assert_not_called()
        await self.pause(1)
        decode.assert_awaited_once()
        await self.pause(120)
        decode.assert_awaited_once_with(_pcm_ms(320), "", self.token)
        self.assertEqual(self.ctrl.state, VoiceState.LISTENING)
        self.assertFalse(self.ctrl.capture_has_chunks(self.ctrl.active_turn))
        await self.pause(220)
        active = self.ctrl._active
        await active.asr_worker
        self.assertEqual(active.pending_transcript, "公园在哪里？")
        self.assertEqual(self.ctrl.state, VoiceState.FINALIZING_ASR)
        self.assertEqual((self.driver.prompts, self.output.events), ([], []))
        self.assertAlmostEqual(active.silence_ms, 560)
        self.assertEqual(active.eou_reason, "complete_clause")
        self.assertTrue(active.preview_used)
        await self.fe.commit_on_mute()
        self.assertIn("user:公园在哪里？", self.output.events)
        decode.assert_awaited_once()

    async def test_new_audio_invalidates_exact_snapshot_even_when_vad_calls_it_silence(self):
        decode = AsyncMock(side_effect=[[("", "旧句")], [("", "新句含尾音")]])
        self.start(decode)
        first, last = _pcm_ms(320), _pcm_ms(20, 0)
        await self.fe.feed_pcm(first)
        await self.pause(250)
        await self.fe.feed_pcm(last)
        await self.fe.commit_on_mute()
        await self.ctrl._active.asr_worker
        self.assertEqual([c.args[0] for c in decode.await_args_list], [first, first + last])
        self.assertIn("user:新句含尾音", self.output.events)
        self.assertNotIn("user:旧句", self.output.events)

    async def test_reopen_during_inflight_decode_drains_local_worker_without_losing_words(self):
        entered, release = asyncio.Event(), asyncio.Event()
        frames = []

        async def decode(pcm, hint, token):
            frames.append(pcm)
            if len(frames) == 1:
                entered.set()
                await release.wait()
                return [("", "不完整")]
            return [("", "包含后半句话")]

        self.start(decode)
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(240)
        await asyncio.wait_for(entered.wait(), 1)
        preview = self.ctrl._preview_task
        await self.pause(330)
        self.assertEqual(self.ctrl.state, VoiceState.FINALIZING_ASR)
        await self.fe.feed_pcm(_pcm_ms(140, 2000))
        self.assertEqual(self.ctrl.state, VoiceState.LISTENING)
        release.set()
        await preview
        self.assertNotIn("user:不完整", self.output.events)
        await self.fe.commit_on_mute()
        await self.ctrl._active.asr_worker
        self.assertEqual(frames, [_pcm_ms(320), _pcm_ms(320) + _pcm_ms(140, 2000)])
        self.assertIn("user:包含后半句话", self.output.events)

    async def test_preview_failure_retries_only_at_finalization(self):
        decode = AsyncMock(side_effect=[OSError("test"), [("", "最终识别")]])
        self.start(decode)
        await self.fe.feed_pcm(_pcm_ms(350))
        await self.pause(230)
        await self.pause(120)
        decode.assert_awaited_once()
        self.assertEqual(self.output.events, [])
        await self.fe.commit_on_mute()
        await self.ctrl._active.asr_worker
        self.assertEqual(decode.await_count, 2)
        self.assertIn("user:最终识别", self.output.events)

    async def test_failed_preview_cannot_retry_after_reopen_before_consumer_resumes(self):
        failure = asyncio.Event()
        calls = []

        async def decode(pcm, *_):
            calls.append(pcm)
            if len(calls) == 1:
                await failure.wait()
                raise OSError("failed preview")
            return [("", "完整句子")]

        self.start(decode)
        first, extra = _pcm_ms(320), _pcm_ms(140, 2000)
        await self.fe.feed_pcm(first)
        await self.pause(250)
        await self.pause(310)
        old = self.ctrl._active
        failure.set()
        # Resume the producer before the shielded consumer gets its next tick.
        await asyncio.sleep(0)
        self.assertTrue(old.preview.task.done())
        self.assertFalse(old.asr_worker.done())
        turn = old.envelope
        reopened = await self.ctrl.speech_onset(turn, turn.capture_source, extra)
        await asyncio.wait([old.asr_worker], timeout=1)
        self.assertTrue(old.asr_worker.done())
        self.assertEqual(calls, [first])
        self.assertTrue(await self.ctrl.end_utterance(reopened, semantic_eou=True))
        await self.ctrl._active.asr_worker
        self.assertEqual(calls, [first, first + extra])
        self.assertIn("user:完整句子", self.output.events)

    async def test_stale_stalled_preview_cannot_hold_the_recognizer_indefinitely(self):
        lock = asyncio.Lock()

        async def decode(pcm, *_):
            async with lock:
                if pcm == _pcm_ms(320):
                    await asyncio.Event().wait()
                return [("", "继续说完了")]

        self.start(decode)
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(240)
        self.assertTrue(lock.locked())
        task = self.ctrl._preview_task
        with patch("voice.controller.ASR_DRAIN_LIMIT_S", 0.01):
            await self.fe.feed_pcm(_pcm_ms(120))
        await self.fe.commit_on_mute()
        await asyncio.wait_for(self.ctrl._active.asr_worker, 1)
        self.assertTrue(task.cancelled())
        self.assertIn("user:继续说完了", self.output.events)

    async def test_discarding_on_mute_also_drains_a_stalled_preview(self):
        blocked = asyncio.Event()
        self.start(lambda *_: blocked.wait(), text="you are a helpful assistant")
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(250)
        task = self.ctrl._preview_task
        self.assertFalse(task.done())
        with patch("voice.controller.ASR_DRAIN_LIMIT_S", 0.01):
            await self.fe.commit_on_mute()
        self.assertEqual(self.ctrl.state, VoiceState.IDLE)
        await asyncio.wait([task], timeout=0.4)
        self.assertTrue(task.cancelled())
        self.assertFalse(self.driver.prompts)

    async def test_ordinary_final_read_also_drains_on_reopen_without_a_preview(self):
        read = asyncio.Event()
        self.start(lambda *_: read.wait())
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(600)
        worker = self.ctrl._active.asr_worker
        self.assertIsNone(self.ctrl._active.preview)
        await self.fe.feed_pcm(_pcm_ms(125))
        self.assertEqual(self.ctrl.state, VoiceState.LISTENING)
        read.set()
        await worker
        self.assertEqual(self.output.events, [])

    async def test_previous_engine_result_never_publishes_after_switch(self):
        decode = AsyncMock(return_value=[("", "旧引擎")])
        self.start(decode)
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(245)
        self.token += 1
        await self.fe.commit_on_mute()
        await self.ctrl._active.asr_worker
        self.assertNotIn("user:旧引擎", self.output.events)
        self.assertTrue(any("切换" in event for event in self.output.events))
        self.assertFalse(self.driver.prompts)

    async def test_switch_during_continuation_grace_also_rejects_staged_preview(self):
        self.start(AsyncMock(return_value=[("", "旧引擎")]))
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(250)
        await self.pause(310)
        await self.ctrl._active.asr_worker
        self.assertEqual(self.ctrl._active.pending_transcript, "旧引擎")
        self.token += 1
        await self.fe.commit_on_mute()
        self.assertNotIn("user:旧引擎", self.output.events)
        self.assertTrue(any("切换" in event for event in self.output.events))
        self.assertEqual(self.ctrl.state, VoiceState.IDLE)

    async def test_stop_also_cancels_a_superseded_preview_during_drain(self):
        self.start(lambda *_: asyncio.Event().wait())
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(250)
        task = self.ctrl._preview_task
        await self.fe.feed_pcm(_pcm_ms(120))
        self.assertIsNone(self.ctrl._active.preview)
        self.assertFalse(task.done())
        self.assertTrue(await self.ctrl.stop())
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled())
        self.assertFalse(self.driver.prompts)

    async def test_stop_cancels_preview_without_waiting_for_a_model_reply(self):
        block = asyncio.Event()
        self.start(lambda *_: block.wait())
        await self.fe.feed_pcm(_pcm_ms(320))
        await self.pause(250)
        task = self.ctrl._preview_task
        await asyncio.wait_for(self.ctrl.close(), 1)
        self.assertTrue(task.cancelled())
        self.assertFalse(self.driver.prompts)

    async def test_no_early_inference_for_undeclared_backend_or_continuous_packets(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                decode = AsyncMock(return_value=[("", "完整")])
                self.start(decode, enabled=enabled)
                await self.fe.feed_pcm(_pcm_ms(320))
                if enabled:
                    for _ in range(22):
                        self.clock.advance(20)
                        await self.fe.feed_pcm(_pcm_ms(20, 0))
                else:
                    await self.pause(440)
                await asyncio.sleep(0)
                decode.assert_not_called()

    async def test_incomplete_clause_remains_open_during_thinking_pause(self):
        decode = AsyncMock(return_value=[("", "我觉得这个事情然后")])
        self.start(decode, text="这个事情然后")
        await self.fe.feed_pcm(_pcm_ms(950))
        await self.pause(1100)
        decode.assert_not_called()
        await self.pause(300)
        decode.assert_awaited_once()
        self.assertEqual(self.ctrl.state, VoiceState.LISTENING)
        self.assertEqual(self.output.events, [])


class CPUAudioFrontendTests(unittest.IsolatedAsyncioTestCase):
    async def test_energy_packet_yields_to_reset_without_dispatching_a_worker(self):
        ctrl, fe, _, _, _ = await self._candidate_fixture("", initial=False)
        fe._vad = EnergyVAD()
        with patch("voice.audio_frontend.asyncio.to_thread", wraps=asyncio.to_thread) as dispatch:
            pending = asyncio.create_task(fe.feed_pcm(_pcm_ms(96)))
            await asyncio.sleep(0)
            async with ctrl.reset_session_context("casual", stop_active=False):
                await pending
            dispatch.assert_not_called()
            self.assertEqual(ctrl.state, VoiceState.IDLE)
            self.assertEqual(fe._preroll_bytes, 0)
            await fe.feed_pcm(_pcm_ms(512, 0))
            dispatch.assert_called_once()

    async def test_energy_subclasses_still_run_off_loop(self):
        class Plugin(EnergyVAD):
            def accept_pcm_s16(self, pcm):
                self.worker_id = threading.get_ident()
                return False

        ctrl, fe, _, _, _ = await self._candidate_fixture("", initial=False)
        fe._vad = Plugin()
        await fe.feed_pcm(_pcm_ms(100))
        self.assertNotEqual(fe._vad.worker_id, threading.get_ident())
        self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_timer_sleeps_through_silence_and_wakes_on_last_voice_packet(self):
        ctrl, fe, stream, clock, _ = await self._candidate_fixture("结束。", initial=False)
        fe._vad = EnergyVAD()
        fe._tick_interval_s = 0
        fe.poll_timers = AsyncMock(wraps=fe.poll_timers)
        fe.start()
        for _ in range(4):
            await fe.feed_pcm(_pcm_ms(32, 0))
        fe.poll_timers.assert_not_awaited()
        await fe.feed_pcm(_pcm_ms(96))
        clock.advance(800)
        await asyncio.wait_for(ctrl._tts.started.wait(), 2)
        ctrl._asr.assert_awaited_once_with(_pcm_ms(128, 0) + _pcm_ms(96))
        self.assertEqual(stream.frames.count(TAIL_FLUSH_PCM), 1)

    async def test_enabling_outdoor_while_idle_wakes_window_countdown_without_packets(self):
        outdoor = OutdoorWindow()
        _, fe, _, clock, _ = await self._candidate_fixture("", outdoor=outdoor, initial=False)
        fe._tick_interval_s = 0
        fe.start()
        await asyncio.sleep(0)
        outdoor.enabled = True
        fe.refresh_outdoor()
        for _ in range(3):
            await asyncio.sleep(0)
        clock.advance(26000)
        self.assertEqual(fe.outdoor_status()["phase"], "standby")

    async def test_eou_starts_asr_early_and_passes_remaining_grace_by_source_and_utterance(self):
        cases = (
            (CaptureSource.DISCORD_VOICE, "这是完整短句。", 320, 560, 140),
            (CaptureSource.DISCORD_VOICE, "这个先放在这里", 320, 710, 490),
            (CaptureSource.DISCORD_VOICE, "这是完整长句。", 15000, 560, 1340),
            (CaptureSource.DISCORD_VOICE, "还没有说完，然后呢", 320, 1910, 0),
            (CaptureSource.DESKTOP_PTT, "这是完整短句。", 320, 560, 0),
        )
        for source, partial, speech_ms, silence_ms, delay_ms in cases:
            with self.subTest(source=source, partial=partial):
                clock = _FakeClock()
                asr = AsyncMock(return_value="完整转写")
                ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()},
                                         tts=_HoldingTTS(), output=_DummyOutput())
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=_ScriptedASR(partial),
                                      source=source, clock=clock)
                submit = AsyncMock(wraps=ctrl.end_utterance)
                ctrl.end_utterance = submit
                try:
                    for frame_start in range(0, speech_ms, 1000):
                        frame_ms = min(1000, speech_ms - frame_start)
                        clock.advance(frame_ms)
                        await fe.feed_pcm(_pcm_ms(frame_ms))
                    clock.advance(silence_ms)
                    await fe.poll_timers()
                    submit.assert_awaited_once()
                    self.assertAlmostEqual(submit.await_args.kwargs["commit_delay_ms"], delay_ms)
                    await ctrl._active.asr
                    asr.assert_awaited_once()
                finally:
                    await ctrl.close()

    async def test_cached_final_transcript_is_reopened_without_publishing_or_interrupting(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                driver = _DummyDriver()
                output = _DummyOutput()
                asr = AsyncMock(side_effect=["嗯", "续说后的转写"])
                chunk_asr = AsyncMock(side_effect=[
                    [("", "嗯")], [("", "续说后的转写")],
                ]) if chunked else None
                ctrl = SessionController(asr=asr, chunk_asr=chunk_asr, drivers={"casual": driver},
                                         tts=_HoldingTTS(), output=output)
                self.addAsyncCleanup(ctrl.close)
                first_pcm = _pcm_ms(320)
                tail_pcm = _pcm_ms(120)
                old = await ctrl.begin_capture(CaptureSource.DISCORD_VOICE, first_pcm)
                await ctrl.end_utterance(old, semantic_eou=True, commit_delay_ms=60000)
                provisional = ctrl._active
                await (provisional.asr_worker if chunked else provisional.asr)
                self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
                self.assertEqual(provisional.pending_transcript, "嗯")
                self.assertEqual((driver.prompts, output.events), ([], []))

                reopened = await ctrl.speech_onset(old, CaptureSource.DISCORD_VOICE, tail_pcm)
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                self.assertEqual(reopened.turn_id, old.turn_id)
                self.assertNotEqual(reopened.playback_gen_id, old.playback_gen_id)
                await asyncio.gather(provisional.commit_task, return_exceptions=True)
                self.assertTrue(provisional.commit_task.cancelled())
                self.assertIsNone(provisional.pending_transcript)
                await ctrl.end_utterance(reopened, semantic_eou=True)
                await asyncio.wait_for(ctrl._tts.started.wait(), 2)
                self.assertEqual((driver.prompts, driver.interrupted), (["续说后的转写"], []))
                self.assertEqual([e for e in output.events if e.startswith("user:")], ["user:续说后的转写"])
                decode = chunk_asr if chunked else asr
                self.assertEqual([call.args[0] for call in decode.await_args_list], [first_pcm, first_pcm + tail_pcm])

    async def test_grace_commits_cached_result_and_late_asr_commits_directly(self):
        for late in (False, True):
            with self.subTest(late=late):
                released = asyncio.Event()

                async def asr(pcm):
                    if late:
                        await released.wait()
                    return "完整转写"

                output = _DummyOutput()
                tts = _HoldingTTS()
                driver = _DummyDriver()
                ctrl = SessionController(asr=asr, drivers={"casual": driver}, tts=tts, output=output)
                self.addAsyncCleanup(ctrl.close)
                turn = await ctrl.begin_capture(CaptureSource.DISCORD_VOICE, _pcm_ms(320))
                await ctrl.end_utterance(turn, semantic_eou=True, commit_delay_ms=150)
                active = ctrl._active
                if late:
                    await asyncio.sleep(0.17)
                    self.assertIsNone(active.commit_task)
                    released.set()
                else:
                    await active.asr
                    self.assertEqual(active.pending_transcript, "完整转写")
                self.assertEqual((ctrl.state, driver.prompts, output.events), (VoiceState.FINALIZING_ASR, [], []))
                await asyncio.wait_for(tts.started.wait(), 2)
                self.assertGreaterEqual(asyncio.get_running_loop().time(), active.commit_after)
                self.assertEqual(driver.prompts, ["完整转写"])
                self.assertIsNone(active.pending_transcript)
                self.assertIsNone(active.commit_task)

    async def test_ptt_and_capture_cap_commit_immediately(self):
        for source, capped in ((CaptureSource.DESKTOP_PTT, False), (CaptureSource.DISCORD_VOICE, True)):
            with self.subTest(source=source):
                tts = _HoldingTTS()
                ctrl = SessionController(asr=AsyncMock(return_value="完整转写"),
                                         drivers={"casual": _DummyDriver()}, tts=tts, output=_DummyOutput())
                self.addAsyncCleanup(ctrl.close)
                turn = await ctrl.begin_capture(source, bytes(MAX_PCM if capped else 2))
                if not capped:
                    await ctrl.end_utterance(turn, semantic_eou=True, commit_delay_ms=60000)
                self.assertEqual(ctrl._active.commit_after, 0)
                await asyncio.wait_for(tts.started.wait(), 2)

    async def test_tail_flush_preserves_real_short_reply_and_does_not_enter_final_pcm(self):
        class TailASR(_ScriptedASR):
            def accept_pcm_s16(self, pcm):
                if pcm == TAIL_FLUSH_PCM:
                    self.text = "好。"
                return self.text

        clock = _FakeClock()
        asr = AsyncMock(return_value="好。")
        tts = _HoldingTTS()
        ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()}, tts=tts, output=_DummyOutput())
        self.addAsyncCleanup(ctrl.close)
        streaming_asr = TailASR()
        fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=streaming_asr, clock=clock)
        for _ in range(10):
            clock.advance(20)
            await fe.feed_pcm(_pcm_ms(20, 0))
        for _ in range(10):
            clock.advance(20)
            await fe.feed_pcm(_pcm_ms(20))
        self.assertEqual(fe._utterance_speech_ms, 200)
        self.assertEqual(len(ctrl._active.audio), 400 * BYTES_PER_MS)
        clock.advance(149)
        await fe.poll_timers()
        self.assertFalse(fe.partial_text)
        clock.advance(2)
        await fe.poll_timers()
        self.assertEqual(fe.partial_text, "好。")
        clock.advance(1000)
        await fe.poll_timers()
        await asyncio.wait_for(tts.started.wait(), 2)
        asr.assert_awaited_once_with(_pcm_ms(200, 0) + _pcm_ms(200))

    async def test_flush_once_per_gap_and_drops_low_evidence_without_asr(self):
        class CountingASR(_ScriptedASR):
            flushes = 0

            def accept_pcm_s16(self, pcm):
                if pcm == TAIL_FLUSH_PCM:
                    self.flushes += 1
                return ""

        for lengths, reason in (((120,), "too_short"), ((200, 150), "no_partial_after_flush")):
            with self.subTest(lengths=lengths), TurnJournal(":memory:") as journal:
                clock = _FakeClock()
                asr = AsyncMock()
                streaming_asr = CountingASR()
                output = _DummyOutput()
                ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()}, tts=_HoldingTTS(),
                                         output=output, journal=journal)
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=streaming_asr, clock=clock)
                for index, duration in enumerate(lengths, 1):
                    clock.advance(duration)
                    await fe.feed_pcm(_pcm_ms(duration))
                    clock.advance(151)
                    await fe.poll_timers()
                    await fe.poll_timers()
                    self.assertEqual(streaming_asr.flushes, index)
                clock.advance(2400)
                await fe.poll_timers()
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                self.assertIsNone(ctrl.active_turn)
                self.assertEqual(output.events, [])
                asr.assert_not_awaited()
                row = journal._db.execute("SELECT * FROM turn_diag WHERE action='discard_capture'").fetchone()
                self.assertEqual((row["speech_ms"], row["eou_reason"], row["partial_text"]), (sum(lengths), reason, ""))
                self.assertAlmostEqual(row["rms"], 1000 / 32768)
                await ctrl.close()

    async def test_final_asr_empty_discord_is_silent_but_ptt_and_engine_errors_report(self):
        for source, chunked, failed in (
            (CaptureSource.DISCORD_VOICE, False, False),
            (CaptureSource.DISCORD_VOICE, True, False),
            (CaptureSource.DISCORD_VOICE, True, True),
            (CaptureSource.DESKTOP_PTT, False, False),
        ):
            with self.subTest(source=source, chunked=chunked, failed=failed):
                output = _DummyOutput()
                chunk_asr = AsyncMock(return_value=[("", "  ")]) if chunked else None
                if failed:
                    chunk_asr.side_effect = ConnectionError("engine unavailable")
                ctrl = SessionController(asr=AsyncMock(return_value="  "), chunk_asr=chunk_asr,
                                         drivers={"casual": _DummyDriver()}, tts=_HoldingTTS(), output=output)
                turn = await ctrl.begin_capture(source, _pcm_ms(1200))
                active = ctrl._active
                self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
                await asyncio.wait_for(active.asr_worker if chunked else active.asr, 2)
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                self.assertEqual(any(event.startswith("error:") for event in output.events),
                                 failed or source == CaptureSource.DESKTOP_PTT)
                await ctrl.close()

    async def test_long_speech_and_explicit_submit_reach_final_asr_even_without_partial(self):
        for speech_ms, explicit in ((1200, False), (120, True)):
            with self.subTest(speech_ms=speech_ms, explicit=explicit):
                clock = _FakeClock()
                asr = AsyncMock(return_value="")
                ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()}, tts=_HoldingTTS(),
                                         output=_DummyOutput())
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=_ScriptedASR(), clock=clock)
                frames = speech_ms // 20
                for _ in range(frames):
                    clock.advance(20)
                    await fe.feed_pcm(_pcm_ms(20))
                active = ctrl._active
                if explicit:
                    self.assertTrue(await ctrl.end_utterance(active.envelope, semantic_eou=True))
                else:
                    clock.advance(2400)
                    await fe.poll_timers()
                await asyncio.wait_for(active.asr, 2)
                asr.assert_awaited_once_with(_pcm_ms(speech_ms))
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                await ctrl.close()

    async def test_post_cap_latch_survives_asr_and_playback_until_quiet_frames_or_rtp_gap(self):
        for quiet_frames in (True, False):
            with self.subTest(quiet_frames=quiet_frames):
                clock = _FakeClock()
                asr_started = asyncio.Event()
                release_asr = asyncio.Event()
                tts = _HoldingTTS()
                output = _DummyOutput()
                driver = _DummyDriver()

                async def asr(pcm):
                    self.assertEqual(len(pcm), MAX_PCM)
                    asr_started.set()
                    await release_asr.wait()
                    return "五分钟的录音。"

                ctrl = SessionController(asr=asr, drivers={"casual": driver}, tts=tts, output=output)
                self.addAsyncCleanup(ctrl.close)
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), clock=clock)
                self.addAsyncCleanup(fe.close)

                async def feed(ms, value=1000):
                    clock.advance(ms)
                    await fe.feed_pcm(_pcm_ms(ms, value))

                await feed(100)
                turn = ctrl.active_turn
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                await feed(299_900)
                await asyncio.wait_for(asr_started.wait(), 5)
                self.assertTrue(ctrl.capture_sealed_by_cap(turn))
                self.assertTrue(fe._await_quiet_after_cap)
                for _ in range(4):
                    await feed(100)
                self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
                self.assertEqual(ctrl.active_turn, turn)

                release_asr.set()
                await asyncio.wait_for(tts.started.wait(), 5)
                for _ in range(4):
                    await feed(100)
                self.assertEqual(ctrl.state, VoiceState.SPEAKING)
                self.assertEqual(ctrl.active_turn, turn)
                tts_worker = ctrl._active.tts
                tts.release.set()
                await asyncio.wait_for(tts_worker, 5)
                self.assertTrue(await ctrl.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE)))
                for _ in range(4):
                    await feed(100)
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                self.assertIsNone(ctrl.active_turn)
                self.assertTrue(fe._await_quiet_after_cap)

                if quiet_frames:
                    for _ in range(5):
                        await feed(100, 0)
                    self.assertTrue(fe._await_quiet_after_cap)
                    await feed(100)  # A voiced frame resets an interrupted quiet streak.
                    for _ in range(5):
                        await feed(100, 0)
                    self.assertTrue(fe._await_quiet_after_cap)
                    await feed(100, 0)
                else:
                    clock.advance(599)
                    await fe.poll_timers()
                    self.assertTrue(fe._await_quiet_after_cap)
                    clock.advance(2)
                    await fe.poll_timers()
                self.assertFalse(fe._await_quiet_after_cap)
                await feed(100)
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                self.assertNotEqual(ctrl.active_turn.turn_id, turn.turn_id)
                self.assertEqual(ctrl._active.audio, _pcm_ms(100))

    async def test_wall_clock_eou_and_provisional_reopen_during_omni(self) -> None:
        clock = _FakeClock()
        vad = _EnergyVAD()
        asr_partial = _ScriptedASR("今天天气怎么样吗")
        asr_started = asyncio.Event()
        asr_release = asyncio.Event()
        asr_calls: list[int] = []

        async def slow_omni(audio: bytes) -> str:
            asr_calls.append(len(audio))
            asr_started.set()
            await asr_release.wait()
            return "今天天气怎么样，顺便查一下明天。"

        driver = _DummyDriver()
        tts = _HoldingTTS()
        output = _DummyOutput()
        ctrl = SessionController(asr=slow_omni, drivers={"casual": driver, "engineering": driver}, tts=tts, output=output)
        fe = CPUAudioFrontend(ctrl, vad=vad, streaming_asr=asr_partial, clock=clock)

        # Feed 320 ms speech -> claims IDLE floor
        for _ in range(10):
            await fe.feed_pcm(_pcm_ms(32, 2000))
            clock.advance(32)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)

        # Simulate RTP completely stopping for 600 ms -> wall-clock timer fires EOU!
        clock.advance(600)
        await fe.poll_timers()
        await asyncio.wait_for(asr_started.wait(), 1.0)
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        first_len = asr_calls[0]

        # User resumes speaking during Omni decode -> provisional EOU cancels and reopens!
        for _ in range(4):
            await fe.feed_pcm(_pcm_ms(32, 2000))
            clock.advance(32)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)

        # Now finish speaking cleanly
        asr_release.set()
        clock.advance(600)
        await fe.poll_timers()
        await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(asr_calls), 2)
        self.assertGreater(asr_calls[-1], first_len)
        await ctrl.close()

    async def test_reclaim_pauses_immediately_and_yields_on_sustained_speech(self) -> None:
        clock = _FakeClock()
        vad = _EnergyVAD()
        asr_partial = _ScriptedASR("等一下吧")

        async def fast_omni(audio: bytes) -> str:
            return "等一下吧"

        driver = _DummyDriver("前导句。<!-- core -->这是必须听完的核心结论。<!-- /core -->")
        tts = _HoldingTTS()
        output = _DummyOutput()
        ctrl = SessionController(asr=fast_omni, drivers={"casual": driver, "engineering": driver}, tts=tts, output=output)
        fe = CPUAudioFrontend(ctrl, vad=vad, streaming_asr=asr_partial, clock=clock)

        t1 = await ctrl.begin_capture(CaptureSource.DISCORD_VOICE, _pcm_ms(100, 1000))
        await ctrl.end_utterance(t1, semantic_eou=True)
        await asyncio.wait_for(tts.started.wait(), 1.0)
        self.assertEqual(ctrl.state, VoiceState.SPEAKING)

        # Barge in before core piece finishes (200 ms continuous speech)
        tts.release.clear()
        for _ in range(7):
            await fe.feed_pcm(_pcm_ms(32, 2500))
            clock.advance(32)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)

        # Complete user's brief interruption -> triggers Level-B RECLAIMING
        clock.advance(700)
        await fe.poll_timers()
        await ctrl._active.asr
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)
        self.assertEqual(ctrl.reclaim_attempts, 1)

        # The earlier onset threshold in RECLAIMING opens the same candidate gate.
        for _ in range(2):
            await fe.feed_pcm(_pcm_ms(32, 2500))
            clock.advance(32)
        self.assertTrue(any(e.startswith("pause:") for e in output.events))
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)

        await fe.feed_pcm(_pcm_ms(32, 2500))
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl.reclaim_attempts, 1)
        await ctrl.close()

    async def _candidate_fixture(self, partial, *, reply="这是旧回复。", outdoor=None, journal=None,
                                 driver=None, initial=True, initial_source=CaptureSource.DISCORD_VOICE):
        clock = _FakeClock()
        streaming = _ScriptedASR(partial)
        output, tts = _DummyOutput(), _HoldingTTS()
        driver = driver or _DummyDriver(reply)
        # The previous turn must be a real request, independent of the next candidate.
        asr = AsyncMock(return_value="开始")
        ctrl = SessionController(asr=asr, drivers={"casual": driver, "engineering": driver},
                                 tts=tts, output=output, journal=journal)
        self.addAsyncCleanup(ctrl.close)
        fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=streaming, clock=clock, outdoor=outdoor)
        self.addAsyncCleanup(fe.close)
        if initial:
            old = await ctrl.begin_capture(initial_source, _pcm_ms(100))
            await ctrl.end_utterance(old, semantic_eou=True)
            await asyncio.wait_for(tts.started.wait(), 1)
            asr.reset_mock()
        asr.return_value = partial or "开始"
        return ctrl, fe, streaming, clock, output

    async def test_speaking_keyword_pauses_then_stops_with_byte_exact_audio(self):
        ctrl, fe, streaming, clock, output = await self._candidate_fixture("等一下")
        old = ctrl.active_turn
        frames = [_pcm_ms(20, 0), _pcm_ms(80, 1001), _pcm_ms(80, 1002), _pcm_ms(20, 1003)]
        for frame in frames[:3]:
            await fe.feed_pcm(frame)
            clock.advance(len(frame) / BYTES_PER_MS)
        self.assertEqual(fe.candidate_phase, "paused")
        self.assertEqual(ctrl.active_turn, old)
        self.assertEqual(streaming.frames, [])
        await fe.feed_pcm(frames[3])
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(output.events[-2:], [f"pause:{old.playback_gen_id}", f"stop:{old.playback_gen_id}"])
        self.assertEqual(ctrl._active.audio, b"".join(frames))
        self.assertEqual(streaming.streams[0].frames, [b"".join(frames[:3]), frames[3]])
        await fe.commit_on_mute()
        await ctrl._active.asr
        ctrl._asr.assert_awaited_once_with(b"".join(frames))
        self.assertEqual(streaming.streams[0].frames[-1], TAIL_FLUSH_PCM)

    async def test_discord_candidate_can_interrupt_desktop_ptt_reply(self):
        ctrl, fe, _, _, output = await self._candidate_fixture("等一下", initial_source=CaptureSource.DESKTOP_PTT)
        old = ctrl.active_turn
        self.assertEqual(old.playback_sink, PlaybackSink.PC)
        await fe.feed_pcm(_pcm_ms(160))
        self.assertTrue(ctrl.is_held(old))
        await fe.feed_pcm(_pcm_ms(20))
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl.active_turn.capture_source, CaptureSource.DISCORD_VOICE)
        self.assertIn(f"stop:{old.playback_gen_id}", output.events)

    async def test_candidate_dismiss_keeps_recent_frames_for_next_onset(self):
        ctrl, fe, streaming, clock, _ = await self._candidate_fixture("嗯")
        await fe.feed_pcm(_pcm_ms(160, 1000))
        clock.advance(150)
        recent = _pcm_ms(200, 0)
        await fe.feed_pcm(recent)
        self.assertIsNone(fe.candidate_phase)
        streaming.text = "等一下"
        opener, continuation = _pcm_ms(160, 2000), _pcm_ms(20, 3000)
        await fe.feed_pcm(opener)
        await fe.feed_pcm(continuation)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertTrue(bytes(ctrl._active.audio).endswith(recent + opener + continuation))
        self.assertEqual(fe._preroll_bytes, 0)

    async def test_mute_submits_tail_question_answer_before_or_during_wait(self):
        for waiting, drained in ((False, False), (True, False), (True, True)):
            with self.subTest(waiting=waiting, drained=drained):
                ctrl, fe, streaming, clock, output = await self._candidate_fixture("对", reply="你觉得呢？")
                old = ctrl.active_turn
                ctrl._tts.release.set()
                await ctrl._active.tts
                frame = _pcm_ms(160)
                await fe.feed_pcm(frame)
                if waiting:
                    clock.advance(151)
                    await fe.poll_timers()
                    self.assertIsNotNone(fe._candidate.answer_until)
                    streaming.streams[0].text = ""
                    tail = _pcm_ms(20)
                    await fe.feed_pcm(tail)
                    frame += tail
                if drained:
                    await ctrl.handle_event(StreamEvent.for_turn(old, EventKind.PLAYBACK_DONE))
                    self.assertEqual(ctrl.state, VoiceState.IDLE)
                await fe.commit_on_mute()
                self.assertIsNone(fe.candidate_phase)
                self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
                await ctrl._active.asr
                ctrl._asr.assert_awaited_once_with(frame)
                self.assertIn("user:对", output.events)

    async def test_waiting_tail_answer_is_discarded_when_discord_text_takes_floor(self):
        class GatedDriver(_DummyDriver):
            async def stream_turn(self, turn, user_input, *, prompt=None):
                if turn.capture_source == CaptureSource.DISCORD_TEXT:
                    await asyncio.Event().wait()
                yield self.reply

        ctrl, fe, _, clock, _ = await self._candidate_fixture("对", driver=GatedDriver("你觉得呢？"))
        old = ctrl.active_turn
        ctrl._tts.release.set()
        await ctrl._active.tts
        await fe.feed_pcm(_pcm_ms(160))
        clock.advance(151)
        await fe.poll_timers()
        self.assertIsNotNone(fe._candidate.answer_until)
        text = await ctrl.submit_text(old.discord_channel_id, "新消息")
        await fe.poll_timers()
        self.assertEqual(ctrl.active_turn, text)
        self.assertIsNone(fe.candidate_phase)
        ctrl._asr.assert_not_awaited()

    async def test_idle_politeness_with_partial_survives_semantic_endpoint_or_mute(self):
        for partial, muted in (("Thanks", False), ("Bye", True)):
            with self.subTest(partial=partial, muted=muted):
                ctrl, fe, _, clock, output = await self._candidate_fixture(partial, initial=False)
                await fe.feed_pcm(_pcm_ms(350))
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                if muted:
                    await fe.commit_on_mute()
                else:
                    clock.advance(2000)
                    await fe.poll_timers()
                await ctrl._active.asr
                self.assertIn(f"user:{partial}", output.events)

    async def test_capture_limit_preserves_streaming_evidence_for_final_asr(self):
        ctrl, fe, _, _, output = await self._candidate_fixture("Bye", initial=False)
        onset = _pcm_ms(160)
        await fe.feed_pcm(onset)
        await fe.feed_pcm(b"\0" * (MAX_PCM - len(onset)))
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        await ctrl._active.asr
        self.assertIn("user:Bye", output.events)

    async def test_soft_pause_retains_shadow_audio_and_can_commit_after_960ms(self):
        ctrl, fe, streaming, clock, output = await self._candidate_fixture("那")
        old = ctrl.active_turn
        opener = _pcm_ms(160, 1001)
        tail = _pcm_ms(120, 1002)
        await fe.feed_pcm(opener)
        opened_at = clock.now
        for index in range(1, 9):
            clock.now = opened_at + 0.12 * index
            await fe.feed_pcm(tail)
            self.assertEqual(fe.candidate_phase, "paused" if index < 8 else "shadow")
        self.assertEqual(output.events.count(f"resume:{old.playback_gen_id}"), 1)
        streaming.streams[0].text = "今天几点"
        clock.advance(20)
        await fe.feed_pcm(_pcm_ms(20, 1003))
        self.assertEqual(ctrl._active.audio, opener + tail * 8 + _pcm_ms(20, 1003))
        self.assertEqual(output.events.count(f"pause:{old.playback_gen_id}"), 1)
        self.assertIn(f"stop:{old.playback_gen_id}", output.events)

    async def test_dismiss_cooldown_and_six_second_expiry(self):
        journal = TurnJournal(":memory:")
        self.addCleanup(journal.close)
        ctrl, fe, streaming, clock, output = await self._candidate_fixture("嗯", journal=journal)
        old = ctrl.active_turn
        await fe.feed_pcm(_pcm_ms(160))
        clock.advance(150)
        await fe.poll_timers()
        self.assertIsNone(fe.candidate_phase)
        self.assertEqual(streaming.streams[-1].frames.count(TAIL_FLUSH_PCM), 1)
        await fe.feed_pcm(_pcm_ms(160))
        self.assertEqual(fe.candidate_phase, "shadow")
        opened_at = clock.now
        for index in range(1, 51):
            clock.now = opened_at + index * 0.12
            await fe.feed_pcm(_pcm_ms(120))
        self.assertIsNone(fe.candidate_phase)
        reasons = journal._db.execute(
            "SELECT eou_reason FROM turn_diag WHERE action='candidate_dismiss' ORDER BY rowid",
        ).fetchall()
        self.assertEqual([row[0] for row in reasons], ["backchannel", "expired"])
        await fe.feed_pcm(_pcm_ms(160))
        self.assertEqual(fe.candidate_phase, "shadow")
        await fe.commit_on_mute()
        clock.advance(3000)
        await fe.feed_pcm(_pcm_ms(160))
        self.assertEqual(fe.candidate_phase, "paused")
        self.assertEqual(output.events.count(f"pause:{old.playback_gen_id}"), 2)

    async def test_attachment_rebinds_shadow_and_ptt_takes_floor(self):
        class GatedDriver(_DummyDriver):
            async def stream_turn(self, turn, user_input, *, prompt=None):
                if turn.capture_source == CaptureSource.DISCORD_TEXT:
                    await asyncio.Event().wait()
                yield self.reply

        ctrl, fe, _, clock, output = await self._candidate_fixture("嗯", driver=GatedDriver())
        old = ctrl.active_turn
        await fe.feed_pcm(_pcm_ms(160))
        self.assertEqual(fe.candidate_phase, "paused")
        self.assertIsNone(await ctrl.submit_text(DEFAULT_PROFILES["engineering"].discord_channel_id, "另一个频道"))
        attachment = await ctrl.submit_text(old.discord_channel_id, "看图片", has_attachments=True)
        self.assertEqual(attachment.capture_source, CaptureSource.DISCORD_TEXT)
        clock.advance(20)
        await fe.feed_pcm(_pcm_ms(20))
        self.assertEqual(fe.candidate_phase, "shadow")
        self.assertEqual(fe._candidate.old, attachment)
        self.assertIn(f"stop:{old.playback_gen_id}", output.events)
        ptt = await ctrl.begin_capture(CaptureSource.DESKTOP_PTT)
        await fe.feed_pcm(_pcm_ms(200))
        self.assertIsNone(fe.candidate_phase)
        self.assertEqual(ctrl.active_turn, ptt)
        self.assertEqual(ctrl._active.audio, b"")

    async def test_backchannel_to_synthesized_tail_question_promotes_after_drain(self):
        ctrl, fe, streaming, clock, output = await self._candidate_fixture("对", reply="你觉得呢？")
        old = ctrl.active_turn
        ctrl._tts.release.set()
        await ctrl._active.tts
        await fe.feed_pcm(_pcm_ms(160))
        clock.advance(151)
        await fe.poll_timers()
        self.assertEqual(fe.candidate_phase, "shadow")
        self.assertIsNotNone(fe._candidate.answer_until)
        self.assertIn(f"resume:{old.playback_gen_id}", output.events)
        await ctrl.handle_event(StreamEvent.for_turn(old, EventKind.PLAYBACK_DONE))
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        await fe.poll_timers()
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(fe.partial_text, "对")
        clock.advance(2400)
        await fe.poll_timers()
        await ctrl._active.asr
        self.assertIn("user:对", output.events)
        ctrl._asr.assert_awaited_once_with(_pcm_ms(160))
        self.assertEqual(streaming.streams[0].frames.count(TAIL_FLUSH_PCM), 1)

    async def test_filler_after_question_does_not_start_another_reply(self):
        ctrl, fe, _, clock, output = await self._candidate_fixture("嗯", reply="你觉得呢？")
        old = ctrl.active_turn
        ctrl._tts.release.set()
        await ctrl._active.tts
        await fe.feed_pcm(_pcm_ms(200))
        clock.advance(151)
        await fe.poll_timers()
        await ctrl.handle_event(StreamEvent.for_turn(old, EventKind.PLAYBACK_DONE))
        await fe.poll_timers()
        clock.advance(2400)
        await fe.poll_timers()
        await ctrl._active.asr
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertEqual(ctrl.interaction_seq, 1)
        self.assertNotIn("user:嗯", output.events)

    async def test_discord_automatic_filler_does_not_refresh_hot_window_or_publish(self):
        for enabled in (False, True):
            with self.subTest(outdoor=enabled):
                outdoor = OutdoorWindow(enabled=enabled)
                ctrl, fe, _, clock, output = await self._candidate_fixture(
                    "嗯", outdoor=outdoor, initial=False,
                )
                await fe.poll_timers()
                clock.advance(5000)
                await fe.feed_pcm(_pcm_ms(350))
                ctrl._asr.return_value = "[迟疑] 嗯，啊……"
                clock.advance(2400)
                await fe.poll_timers()
                await ctrl._active.asr
                await fe.poll_timers()
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                self.assertEqual(output.events, [])
                self.assertEqual(ctrl.interaction_seq, 0)
                if enabled:
                    self.assertEqual(outdoor.status(ctrl, clock(), candidate=False)["remaining_ms"], 20000)
                # A partial filler must never veto the actual request.
                ctrl._asr.return_value = "嗯，几点了？"
                await fe.feed_pcm(_pcm_ms(350))
                clock.advance(2400)
                await fe.poll_timers()
                await ctrl._active.asr
                self.assertIn("user:嗯，几点了？", output.events)

    async def test_mute_can_submit_filler_while_listening_decoding_or_waiting(self):
        for stage in ("listening", "decoding", "waiting"):
            with self.subTest(stage=stage):
                ctrl, fe, _, _, output = await self._candidate_fixture("嗯", initial=False)
                await fe.feed_pcm(_pcm_ms(350))
                active = ctrl._active
                if stage != "listening":
                    await ctrl.end_utterance(ctrl.active_turn, semantic_eou=True, commit_delay_ms=5000)
                if stage == "waiting":
                    await active.asr
                    self.assertEqual(active.pending_transcript, "嗯")
                await fe.commit_on_mute()
                await active.asr
                self.assertIn("user:嗯", output.events)
                self.assertEqual(ctrl.interaction_seq, 1)

    async def test_outdoor_standby_filters_noise_and_allows_short_question(self):
        outdoor = OutdoorWindow(enabled=True)
        journal = TurnJournal(":memory:")
        self.addCleanup(journal.close)
        ctrl, fe, streaming, clock, _ = await self._candidate_fixture(
            "嗯", outdoor=outdoor, journal=journal, initial=False,
        )
        await fe.poll_timers()
        clock.advance(outdoor.window_s * 1000)
        await fe.poll_timers()
        await fe.feed_pcm(_pcm_ms(100))
        self.assertEqual(fe.candidate_phase, "shadow")
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        clock.advance(150)
        await fe.poll_timers()
        self.assertIsNone(fe.candidate_phase)
        row = journal._db.execute("SELECT turn_id, eou_reason FROM turn_diag").fetchone()
        self.assertEqual(tuple(row), ("outdoor-standby", "backchannel"))
        ctrl._asr.assert_not_awaited()
        streaming.text = "几点了"
        await fe.feed_pcm(_pcm_ms(100, 1100))
        clock.advance(150)
        await fe.poll_timers()
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        await fe.commit_on_mute()
        await ctrl._active.asr
        ctrl._asr.assert_awaited_once_with(_pcm_ms(100) + _pcm_ms(100, 1100))

    async def test_recorded_short_answer_bypasses_live_outdoor_gate(self):
        for duration, aux in ((100, None), (200, None), (290, None), (100, _ScriptedASR())):
            with self.subTest(duration=duration, auxiliary=bool(aux)):
                outdoor = OutdoorWindow(enabled=True)
                clock, output = _FakeClock(), _DummyOutput()
                asr = AsyncMock(return_value="好")
                ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()},
                                         tts=_HoldingTTS(), output=output)
                self.addAsyncCleanup(ctrl.close)
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=aux,
                                      source=CaptureSource.CHANNEL_VOICE, outdoor=outdoor, clock=clock)
                self.addAsyncCleanup(fe.close)
                await fe.poll_timers()
                clock.advance(outdoor.window_s * 1000)
                self.assertEqual(fe.outdoor_status()["phase"], "standby")
                await fe.feed_recording([_pcm_ms(duration)])
                self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
                await ctrl._active.asr
                asr.assert_awaited_once_with(_pcm_ms(duration))
                self.assertIn("user:好", output.events)

    async def test_outdoor_mute_accepts_recognized_single_word_in_standby(self):
        outdoor = OutdoorWindow(enabled=True)
        ctrl, fe, _, clock, output = await self._candidate_fixture("好", outdoor=outdoor, initial=False)
        await fe.poll_timers()
        clock.advance(outdoor.window_s * 1000)
        await fe.poll_timers()
        await fe.feed_pcm(_pcm_ms(100))
        self.assertEqual(fe.candidate_phase, "shadow")
        await fe.commit_on_mute()
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        await ctrl._active.asr
        self.assertIn("user:好", output.events)

    async def test_outdoor_hot_time_freezes_on_capture_and_noise_does_not_renew_it(self):
        outdoor = OutdoorWindow(enabled=True, window_s=19)
        ctrl, fe, streaming, clock, output = await self._candidate_fixture("原问题", outdoor=outdoor)
        old = ctrl.active_turn
        await fe.poll_timers()
        ctrl._tts.release.set()
        await ctrl._active.tts
        await ctrl.handle_event(StreamEvent.for_turn(old, EventKind.PLAYBACK_DONE))
        await fe.poll_timers()
        self.assertEqual(outdoor.status(ctrl, clock(), candidate=False)["remaining_ms"], 20_000)
        clock.advance(5000)
        streaming.text = ""
        await fe.feed_pcm(_pcm_ms(100))
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(outdoor.status(ctrl, clock(), candidate=False)["remaining_ms"], 15_000)
        clock.advance(900)
        await fe.poll_timers()
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertEqual(outdoor.status(ctrl, clock(), candidate=False)["remaining_ms"], 15_000)
        ctrl._asr.assert_not_awaited()
        self.assertEqual(sum(event.startswith("user:") for event in output.events), 1)

    async def test_candidate_cannot_survive_reset_even_between_ticks(self):
        for retire in (True, False):
            for poll_inside in (True, False):
                with self.subTest(retire=retire, poll_inside=poll_inside):
                    ctrl, fe, _, clock, _ = await self._candidate_fixture("等等")
                    await fe.feed_pcm(_pcm_ms(200))
                    self.assertEqual(fe.candidate_phase, "paused")
                    async with ctrl.reset_session_context("casual", stop_active=retire):
                        if poll_inside:
                            await fe.poll_timers()
                    clock.advance(200)
                    await fe.poll_timers()
                    self.assertIsNone(fe.candidate_phase)
                    self.assertNotEqual(ctrl.state, VoiceState.LISTENING)
                    self.assertEqual(fe._preroll_bytes, 0)
                    ctrl._asr.assert_not_awaited()

    async def test_close_releases_active_capture_and_restarts_cleanly(self):
        ctrl, fe, _, clock, _ = await self._candidate_fixture("旧字", initial=False)
        await fe.feed_pcm(_pcm_ms(200))
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        await fe.close()
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertFalse(fe.partial_text)
        fe.start()
        await fe.feed_pcm(_pcm_ms(100, 900))
        self.assertEqual(bytes(ctrl._active.audio), _pcm_ms(100, 900))

    async def test_close_during_vad_cannot_open_capture(self):
        ctrl, fe, _, clock, _ = await self._candidate_fixture("", initial=False)
        entered, release = threading.Event(), threading.Event()

        def stalled(pcm):
            entered.set()
            release.wait(2)
            return True

        fe._vad.accept_pcm_s16 = stalled
        pending = asyncio.create_task(fe.feed_pcm(_pcm_ms(200)))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        closing = asyncio.create_task(fe.close())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(pending, closing)
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertIsNone(fe._capturing_turn)

    async def test_close_during_auxiliary_decode_never_commits(self):
        for edge in ("feed", "timer", "mute"):
            with self.subTest(edge=edge):
                ctrl, fe, stream, clock, _ = await self._candidate_fixture("说完了。", initial=False)
                await fe.feed_pcm(_pcm_ms(350))
                entered, release = threading.Event(), threading.Event()

                def blocked(pcm):
                    entered.set()
                    release.wait(2)
                    return "说完了。"

                clock.advance(3000)
                stream.accept_pcm_s16 = blocked
                if edge == "feed":
                    pending = fe.feed_pcm(_pcm_ms(100, 0))
                elif edge == "timer":
                    pending = fe.poll_timers()
                else:
                    pending = fe.commit_on_mute()
                task = asyncio.create_task(pending)
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                closing = asyncio.create_task(fe.close())
                await asyncio.sleep(0)
                release.set()
                await asyncio.gather(task, closing)
                self.assertEqual(ctrl.state, VoiceState.IDLE)
                ctrl._asr.assert_not_awaited()

    async def test_mute_never_replays_unconfirmed_preroll(self):
        _, fe, _, _, _ = await self._candidate_fixture("")
        await fe.feed_pcm(_pcm_ms(200))
        await fe.commit_on_mute()
        self.assertIsNone(fe.candidate_phase)
        self.assertEqual(fe._preroll_bytes, 0)

    @unittest.skipIf(os.environ.get("VOICE_TEST_FAKE_ONLY") == "1", "fake-only verification")
    async def test_real_cpu_silero_and_paraformer_if_downloaded(self) -> None:
        if not os.environ.get("VOICE_MODELS_DIR") or not DEFAULT_SILERO_VAD.is_file() or not (DEFAULT_PARAFORMER_DIR / "tokens.txt").is_file():
            self.skipTest("CPU ONNX models not downloaded yet")
        vad = SileroSherpaVAD(DEFAULT_SILERO_VAD)
        asr = ParaformerSherpaStreamingASR(DEFAULT_PARAFORMER_DIR)
        silence = bytes(BYTES_PER_MS * 320)
        self.assertFalse(vad.accept_pcm_s16(silence))
        self.assertEqual(asr.accept_pcm_s16(silence), "")


class FinalEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_filler_only_applies_to_discord_voice_in_both_decoders(self):
        for chunked in (False, True):
            for source in (CaptureSource.DISCORD_VOICE, CaptureSource.DESKTOP_PTT):
                with self.subTest(chunked=chunked, source=source):
                    decoder = AsyncMock(return_value=[("犹豫", "嗯"), ("轻声", "啊")] if chunked else "嗯啊")
                    driver, output = _DummyDriver(), _DummyOutput()
                    ctrl = SessionController(
                        drivers={"casual": driver}, tts=_HoldingTTS(), output=output,
                        **({"chunk_asr": decoder} if chunked else {"asr": decoder}),
                    )
                    self.addAsyncCleanup(ctrl.close)
                    turn = await ctrl.begin_capture(source, _pcm_ms(350))
                    await ctrl.end_utterance(turn, semantic_eou=True, streaming_partial="不一致的初步转写")
                    active = ctrl._active
                    await (active.asr_worker if chunked else active.asr)
                    if source == CaptureSource.DESKTOP_PTT:
                        self.assertIn("user:嗯啊", output.events)
                    else:
                        self.assertEqual((ctrl.state, driver.prompts, output.events), (VoiceState.IDLE, [], []))

    async def test_whole_and_chunked_final_filter_hallucinations_only_for_discord_voice(self):
        for chunked in (False, True):
            for source, accepted in ((CaptureSource.DISCORD_VOICE, False), (CaptureSource.DESKTOP_PTT, True)):
                with self.subTest(chunked=chunked, source=source):
                    text = "[轻声] Thank you!"
                    decoder = AsyncMock(return_value=[("轻声", "Thank you!")] if chunked else text)
                    output = _DummyOutput()
                    ctrl = SessionController(
                        drivers={"casual": _DummyDriver()}, tts=_HoldingTTS(), output=output,
                        **({"chunk_asr": decoder} if chunked else {"asr": decoder}),
                    )
                    self.addAsyncCleanup(ctrl.close)
                    turn = await ctrl.begin_capture(source, _pcm_ms(100))
                    await ctrl.end_utterance(turn, semantic_eou=True)
                    active = ctrl._active
                    await (active.asr_worker if chunked else active.asr)
                    self.assertEqual(ctrl.interaction_seq, int(accepted))
                    if accepted:
                        self.assertIn("user:Thank you!", output.events)
                    else:
                        self.assertEqual(output.events, [])
                        self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_idle_accepts_weak_single_and_backchannel_final(self):
        for text in ("那", "好", "对", "行"):
            with self.subTest(text=text):
                clock = _FakeClock()
                asr = AsyncMock(return_value=text)
                output = _DummyOutput()
                ctrl = SessionController(asr=asr, drivers={"casual": _DummyDriver()}, tts=_HoldingTTS(), output=output)
                self.addAsyncCleanup(ctrl.close)
                fe = CPUAudioFrontend(ctrl, vad=_EnergyVAD(), streaming_asr=_ScriptedASR(text), clock=clock)
                self.addAsyncCleanup(fe.close)
                await fe.feed_pcm(_pcm_ms(300))
                self.assertEqual(ctrl.state, VoiceState.LISTENING)
                clock.advance(2401)
                await fe.poll_timers()
                await ctrl._active.asr
                self.assertIn(f"user:{text}", output.events)
