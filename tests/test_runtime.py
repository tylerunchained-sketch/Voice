import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from voice.audio import pcm16, read_wav, wav_bytes
from voice.dictation import Dictation
from voice.engines import Engines, Speech
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, StreamEvent, TurnEnvelope
from voice.runtime import Runtime
from voice.t3_integration import ForegroundWindow
from voice.windows import SystemVoice


class InputDevice:
    def __init__(self, **kwargs):
        self.callback = kwargs["callback"]
        self.closed = self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class QuickASR:
    def __init__(self):
        self.calls = []
        self.closed = False

    def transcribe_chunk(self, pcm, context):
        self.calls.append((pcm, context))
        return [("", "word" + str(len(self.calls)))]

    def close(self):
        self.closed = True


class InputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.host = Runtime(self.events.append)
        self.addAsyncCleanup(self.host.close)
        self.enterContext(patch("voice.capture.sd.RawInputStream", InputDevice))
        self.spec = {"name": "example"}

    async def start(self, key):
        await self.host.receive(dict(action="dictate", id=key, asr=self.spec))
        mic, task = self.host.dictations[key]
        self.assertEqual(self.events[-1]["event"], "recording")
        return mic, task

    async def finish(self, key, task):
        await self.host.receive(dict(action="finish", id=key))
        await asyncio.wait_for(task, 20)

    def transcripts(self):
        return [event for event in self.events if event["event"] == "transcript"]

    async def test_right_alt_during_chat_stops_only_speech_and_preserves_the_answer(self):
        release = asyncio.Event()

        async def answer(text):
            yield "正在回答第一句。"
            await release.wait()
            yield "这是保留下来的第二句。"

        async def speech(piece):
            yield bytes(16000)
            await asyncio.Event().wait()

        models = dict(agent=SimpleNamespace(stream_reply=answer), tts=SimpleNamespace(stream_pcm=speech),
                      asr=QuickASR())
        speaker = Mock()
        with patch("voice.plugins.load", side_effect=lambda kind, name: models[kind]), \
                patch("voice.playback.sd.OutputStream", return_value=speaker):
            await self.host.receive(dict(action="chat", id=1, text="hello", agent=self.spec, tts=self.spec))
            async with asyncio.timeout(3):
                while not speaker.start.called:
                    await asyncio.sleep(0.01)
            mic, task = await self.start("capture")
            speaker.abort.assert_called_once()
            self.assertFalse(self.host.task.done())
            mic.feed(bytes(1600))
            release.set()
            await self.finish("capture", task)
            await asyncio.wait_for(self.host.task, 2)
        self.assertEqual(self.transcripts()[0]["text"], "word1")
        self.assertEqual("".join(e["text"] for e in self.events if e["event"] == "reply"),
                         "正在回答第一句。这是保留下来的第二句。")
        self.assertFalse([e for e in self.events if e["event"] == "error"])

    async def test_two_rapid_captures_keep_order_and_reuse_model(self):
        model = QuickASR()
        with patch("voice.plugins.load", return_value=model) as factory:
            one, first = await self.start("one")
            one.feed(bytes(320))
            await self.host.receive(dict(action="finish", id="one"))
            two, second = await self.start("two")
            two.feed(bytes(640))
            await self.finish("two", second)
            await first
            factory.assert_called_once()
            self.assertEqual([len(audio) for audio, _ in model.calls], [320, 640])
        self.assertEqual([(e["id"], e["text"]) for e in self.transcripts()], [("one", "word1"), ("two", "word2")])
        self.assertIsNone(one.stream)
        self.assertIsNone(two.stream)
        await self.host.bank.unload("asr")
        self.assertTrue(model.closed)

    async def test_time_and_pcm_limits_only_seal_their_own_recording(self):
        model = QuickASR()
        with patch("voice.plugins.load", return_value=model):
            mic, pending = await self.start("first")
            mic.feed(bytes(301 * 32000))
            self.assertTrue(mic.ended)
            self.assertTrue(mic.limited)
            self.assertEqual(mic.bytes, 300 * 32000)
            await pending
            next_mic, new = await self.start("second")
            next_mic.feed(bytes(640))
            await self.host.receive(dict(action="finish", id="first", limited=True))
            self.assertFalse(next_mic.ended)
            await self.finish("second", new)
        self.assertTrue(self.transcripts()[0]["limited"])
        self.assertFalse(self.transcripts()[1]["limited"])
        self.assertEqual(sum(len(p) for p, _ in model.calls), 300 * 32000 + 640)

    async def test_failure_after_prefix_preserves_it_but_never_delivers(self):
        model = QuickASR()
        model.transcribe_chunk = Mock(side_effect=[[("", "prefix")], RuntimeError("offline")])
        with patch("voice.plugins.load", return_value=model):
            mic, task = await self.start("first")
            mic.feed(bytes(26 * 32000))
            await self.finish("first", task)
        self.assertEqual(self.events[-1]["partial"], "prefix")
        self.assertEqual(self.events[-1]["event"], "error")
        self.assertFalse(self.transcripts())

    async def test_cancel_during_capture_does_not_commit(self):
        with patch("voice.plugins.load", return_value=QuickASR()):
            mic, task = await self.start("first")
            mic.feed(bytes(1200))
            await asyncio.sleep(0.01)
            await self.host.receive(dict(action="stop", id="first"))
            await asyncio.gather(task, return_exceptions=True)
            self.assertNotIn("first", self.host.dictations)
            self.assertFalse(self.transcripts())

    @unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN"), "set VOICE_TEST_QWEN to a public Qwen3-ASR model")
    async def test_real_qwen_from_sapi_via_mic_callback_to_synthetic_t3(self):
        self.spec = {"name": "qwen3_asr", "options": {"model": os.environ["VOICE_TEST_QWEN"], "threads": 3}}
        main = ForegroundWindow(1, 2, "T3 Code.exe", "Editor", "t3code://app/#/local/example", "main", (4,))
        target = Mock()
        target.send.return_value = "started"
        model = None
        for key, sample, word in [("one", "现在是语音输入测试。", "语音输入测试"),
                                  ("two", "明天早上八点开会。", "开会")]:
            source = SystemVoice()
            tokens = source.fields()[0]["choices"]
            chinese = next((v for label, v in tokens if "Chinese" in label), None)
            if chinese is None:
                self.skipTest("requires a Chinese Windows voice")
            source.configure(dict(voice=chinese))
            pcm = read_wav(source.synthesize(sample, volume=90, rate=0))
            mic, task = await self.start(key)
            for pos in range(0, len(pcm), 1024):
                data = pcm[pos:pos + 1024]
                mic.stream.callback(data, len(data) // 2, None, None)
            await asyncio.sleep(0)
            await self.finish(key, task)
            self.assertEqual(self.events[-1]["event"], "done", self.events[-1])
            transcript = self.transcripts()[-1]["text"]
            self.assertIn(word, transcript)
            instance = self.host.bank.slots["asr"][2].model
            if model is not None:
                self.assertIs(model, instance)
            model = instance
            router = Dictation(main, direct=True, cli=target, focus=lambda hwnd: main, environment=lambda: "local")
            self.assertEqual(router.deliver(transcript, main).status, "sent")
        self.assertEqual(target.send.call_count, 2)


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_v1_and_streaming_are_equivalent_for_identical_pcm(self):
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        signal = pcm16(np.sin(np.arange(24000, dtype=np.float32) * 0.05) * 0.8)

        async def packets(piece):
            for i in range(0, len(signal), 766):
                yield signal[i:i + 766]

        async def pieces():
            yield SpeechPiece("Next!", index=1)

        rendered = []
        for engine in (SimpleNamespace(synthesize=lambda *a, **kw: wav_bytes(signal, 24000)),
                       SimpleNamespace(stream_pcm=packets)):
            speech = Speech(bank, engine, lambda: 1.0)
            turn = TurnEnvelope("chat", 1, CaptureSource.DESKTOP_TEXT, "one", "", PlaybackSink.PC)
            events = [e async for e in speech.stream_turn(turn, SpeechPiece("Hello.", index=0), pieces())]
            self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
            self.assertEqual(len([e for e in events if e.kind == EventKind.PLAYBACK_BOUNDARY]), 2)
            rendered.append(b"".join(e.pcm for e in events))
        self.assertEqual(rendered[0], rendered[1])
        self.assertGreater(len(rendered[0]), 2 * len(signal))
        self.assertEqual(rendered[0][:2], b"\x00\x00")
        self.assertEqual(rendered[0][-2:], b"\x00\x00")

    async def test_first_pcm_precedes_end_of_text_and_end_of_network_stream(self):
        bank = Engines()
        gate = asyncio.Event()

        async def packets(piece):
            yield bytes(4800)
            await gate.wait()
            yield bytes(9600)

        async def rest():
            await gate.wait()
            if False:
                yield

        speech = Speech(bank, SimpleNamespace(stream_pcm=packets), lambda: 1)
        turn = TurnEnvelope("chat", 1, CaptureSource.DESKTOP_TEXT, "a", "", PlaybackSink.PC)
        stream = speech.stream_turn(turn, SpeechPiece("Hello.", index=0), rest())
        self.assertEqual((await anext(stream)).kind, EventKind.SPEAKING)
        self.assertEqual((await asyncio.wait_for(anext(stream), 1)).kind, EventKind.PCM)
        gate.set()
        self.assertEqual([event.kind async for event in stream][-1], EventKind.TTS_DONE)
        await bank.close()


class RetirementTests(unittest.IsolatedAsyncioTestCase):
    async def test_stopping_manual_load_preserves_timeout_until_cleanup_is_confirmed(self):
        entered = asyncio.Event()
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)

        async def start():
            entered.set()
            await asyncio.Event().wait()

        engine = SimpleNamespace(start=start, close=Mock(side_effect=TimeoutError("still exiting")),
                                 requires_confirmed_close=True)
        with patch("voice.plugins.load", return_value=engine):
            await runtime.receive(dict(id=1, action="load", manual_tts=True, kind="tts", tts={"name": "test"}))
            await asyncio.wait_for(entered.wait(), 2)
            await runtime.receive(dict(id=1, action="stop"))
        self.assertTrue(runtime.bank.release_pending("tts"))
        failure = next(e for e in events if e["event"] == "error")
        self.assertTrue(failure["tts_unconfirmed"])
        self.assertTrue(failure["tts_unloaded"])
        # Esc also races the terminal receipt. Neither a retry nor selecting
        # a different local engine should forget the unconfirmed child.
        other = dict(action="load", manual_tts=True, kind="tts", tts={"name": "other"})
        with patch("voice.plugins.load", return_value=SimpleNamespace()) as load:
            await runtime.receive(dict(id=2, **other))
            await asyncio.wait_for(runtime.task, 2)
            self.assertTrue(events[-1]["tts_unconfirmed"])
            load.assert_not_called()
            engine.close.side_effect = None
            await runtime.receive(dict(id=3, **other))
            await asyncio.wait_for(runtime.task, 2)
            self.assertEqual(events[-1]["event"], "done")
            load.assert_called_once()
        self.assertFalse(runtime.bank.release_pending("tts"))

    async def test_failed_managed_close_does_not_report_the_active_channel_as_unloaded(self):
        runtime = Runtime(lambda _: None)
        self.addAsyncCleanup(runtime.close)
        old = SimpleNamespace(requires_confirmed_close=True, close=Mock(side_effect=TimeoutError()))
        with patch("voice.plugins.load", return_value=old):
            await runtime.bank.get("tts", {"name": "old"})
        with self.assertRaises(TimeoutError):
            await runtime.bank.unload("tts")
        runtime.bridge_id = 11
        runtime.bridge = SimpleNamespace(tts_unloaded=False, tts=object())
        state = runtime._model_failure_state(dict(action="load", kind="tts", manual_tts=True, channel_id=11))
        self.assertEqual(state, dict(tts_unconfirmed=True, tts_unloaded=False))
        runtime.bridge = None
        old.close.side_effect = None
        self.assertTrue(await runtime.bank.unload("tts", retry_failed=True))

    async def test_cancelled_preload_whose_cleanup_fails_cannot_acknowledge_manual_unload(self):
        entered = asyncio.Event()
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)

        async def start():
            entered.set()
            await asyncio.Event().wait()

        engine = SimpleNamespace(start=start, close=Mock(side_effect=RuntimeError("release failed")))
        with patch("voice.plugins.load", return_value=engine):
            await runtime.receive(dict(id=1, action="preload", kind="tts", tts={"name": "test"}))
            await asyncio.wait_for(entered.wait(), 2)
            await runtime.receive(dict(id=2, action="unload", kind="tts", manual_tts=True))
            await asyncio.wait_for(runtime.task, 2)
        result, = (e for e in events if e["id"] == 2)
        self.assertEqual(result["event"], "error")
        self.assertTrue(result["tts_unconfirmed"])
        self.assertTrue(result["tts_unloaded"])
        self.assertNotIn("tts", runtime.bank.slots)
        self.assertTrue(engine.close.called)
        engine.close.side_effect = None
        await runtime.receive(dict(id=3, action="unload", kind="tts", manual_tts=True))
        await asyncio.wait_for(runtime.task, 2)
        self.assertEqual(events[-1]["event"], "done")
        self.assertTrue(events[-1]["tts_unloaded"])
        self.assertFalse(runtime._tts_unconfirmed)

    async def test_secondary_worker_never_acknowledges_dropped_slot_after_close_failure(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        engine = SimpleNamespace(close=Mock(side_effect=RuntimeError("close failed")))
        with patch("voice.plugins.load", return_value=engine):
            await runtime.bank.get("tts", {"name": "test"})
        for key in (1, 2):
            await runtime.receive(dict(id=key, action="unload", kind="tts", cleanup_tts=True))
            await asyncio.wait_for(runtime.task, 2)
            self.assertEqual(events[-1]["event"], "error")
            self.assertNotIn("tts_released", events[-1])
        engine.close.side_effect = None
        await runtime.receive(dict(id=3, action="unload", kind="tts", cleanup_tts=True))
        await asyncio.wait_for(runtime.task, 2)
        self.assertTrue(events[-1]["tts_released"])
        self.assertEqual(engine.close.call_count, 3)

    async def test_manual_load_cannot_commit_to_a_replacement_channel(self):
        events = []
        runtime = Runtime(events.append)
        started, release = asyncio.Event(), asyncio.Event()

        async def start():
            started.set()
            await release.wait()

        original = SimpleNamespace(_closing=False, request={}, cancel_attachment=Mock(), set_channel_tts=Mock())
        replacement = SimpleNamespace(_closing=False, set_channel_tts=Mock())
        runtime.bridge, runtime.bridge_id = original, 1
        engine = SimpleNamespace(start=start, close=Mock())
        with patch("voice.plugins.load", return_value=engine):
            await runtime.receive(dict(id=5, action="load", kind="tts", manual_tts=True,
                                       channel_id=1, tts=dict(name="slow")))
            await asyncio.wait_for(started.wait(), 2)
            runtime.bridge, runtime.bridge_id = replacement, 2
            release.set()
            await asyncio.wait_for(runtime.task, 2)
        self.assertEqual(events[-1]["event"], "error")
        self.assertIn("频道连接已变化", events[-1]["text"])
        original.set_channel_tts.assert_not_called()
        replacement.set_channel_tts.assert_not_called()
        engine.close.assert_called_once()
        await runtime.close()

    async def test_cancel_in_first_event_loop_tick_does_not_leave_owner(self):
        runtime = Runtime(Mock())
        self.addAsyncCleanup(runtime.close)
        with patch("voice.capture.sd.RawInputStream", InputDevice), patch("voice.plugins.load", return_value=QuickASR()):
            for i in range(30):
                key = str(i)
                await runtime.receive(dict(id=key, action="dictate", asr={"name": "test"}))
                mic = runtime.dictations[key][0]
                await runtime.receive(dict(id=key, action="stop"))
                self.assertIsNone(mic.stream)
                self.assertFalse(runtime.dictations)
            await asyncio.gather(*runtime._retiring, return_exceptions=True)
            self.assertFalse(runtime._retiring)
            self.assertEqual([m.args[0]["event"] for m in runtime.send.call_args_list].count("stopped"), 30)

    async def test_cancel_ignores_late_return_and_stale_finish(self):
        runtime = Runtime(Mock())
        self.addAsyncCleanup(runtime.close)
        entered = asyncio.Event()

        async def late(*a):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return [("", "late")]

        model = SimpleNamespace(transcribe_chunk=late)
        with patch("voice.capture.sd.RawInputStream", InputDevice), patch("voice.plugins.load", return_value=model):
            await runtime.receive(dict(id="old", action="dictate", asr={"name": "test"}))
            mic, task = runtime.dictations["old"]
            mic.feed(bytes(2400))
            await runtime.receive(dict(id="old", action="finish"))
            await asyncio.wait_for(entered.wait(), 2)
            await runtime.receive(dict(id="old", action="stop"))
            await runtime.receive(dict(id="new", action="dictate", asr={"name": "test"}))
            await runtime.receive(dict(id="old", action="finish"))
            self.assertFalse(runtime.dictations["new"][0].ended)
            await asyncio.gather(task, return_exceptions=True)
            self.assertFalse([item for item in runtime.send.call_args_list
                              if item.args[0]["event"] in ("transcript", "done")])

    async def test_protocol_failures_cannot_announce_success_or_save_a_preview(self):
        from voice.output import LocalOutput

        for mode in ("partial", "empty", "lost", "early"):
            async def events(turn, first, rest, **kw):
                yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=first)
                if mode != "empty":
                    yield StreamEvent.for_turn(turn, EventKind.PCM, piece=first, pcm=bytes(4800))
                yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=first)
                if mode != "early":
                    async for _ in rest:
                        pass
                if mode != "lost":
                    yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

            engine = SimpleNamespace(stream_turn=events, cancel_and_retire=Mock())
            output = LocalOutput(Mock(), playback=Mock())
            output.player.congested.return_value = False
            with self.subTest(mode=mode), self.assertRaisesRegex((ValueError, RuntimeError), "音频|结束"):
                with patch("voice.output.plan_chat_pieces", return_value=([SpeechPiece("Hello."),
                                                                          SpeechPiece("Next.")], False)):
                    await asyncio.wait_for(output.read("example", Speech(Engines(), engine, lambda: 1)), 1)
            engine.cancel_and_retire.assert_called_once()
            output.close()

    async def test_output_lost_during_stalled_network_cancels_remote_generation(self):
        from voice.output import LocalOutput

        async def pieces(piece):
            yield bytes(9600)
            await asyncio.Event().wait()

        engine = SimpleNamespace(stream_pcm=pieces, cancel_and_retire=Mock())
        output = LocalOutput(Mock(), playback=Mock())
        output.player.congested.return_value = False
        output.player.push.side_effect = lambda gid, *_: output._on_drain(gid, OSError("disconnected"))
        with self.assertRaisesRegex(OSError, "disconnected"):
            await asyncio.wait_for(output.read("Hi.", Speech(Engines(), engine, lambda: 1)), 2)
        engine.cancel_and_retire.assert_called_once()
        output.close()


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_rate_and_stereo_fallback_uses_one_continuous_filter(self):
        from voice.capture import Microphone
        from voice.audio import floats, convert
        import sounddevice as sd

        for rate, channels in [(48000, 1), (48000, 2), (44100, 2), (16000, 2), (8000, 1)]:
            with self.subTest(rate=rate, channels=channels):
                def create(**kw):
                    if kw["samplerate"] != rate or kw["channels"] != channels:
                        raise sd.PortAudioError("native format only")
                    return InputDevice(**kw)

                info = dict(max_input_channels=channels, default_samplerate=rate)
                samples = np.random.default_rng(91).uniform(-0.9, 0.9, (rate + 733, channels)).astype("float32")
                raw = pcm16(samples)
                expected = pcm16(convert(floats(raw).reshape(-1, channels), rate, 16000))
                with patch("voice.capture.sd.RawInputStream", side_effect=create), \
                        patch("voice.capture.sd.query_devices", return_value=info):
                    mic = Microphone(device="test")
                    mic.open()
                    n = 1031 * channels * 2
                    for i in range(0, len(raw), n):
                        mic.stream.callback(raw[i:i+n], 1031, None, None)
                        if i + n < len(raw):
                            await asyncio.sleep(0)
                    mic.stop()
                    chunks = [frame async for frame in mic.frames()]
                    mic.close()
                self.assertGreater(len(chunks), 5)
                self.assertEqual(len(b"".join(chunks)), len(expected))
                self.assertLessEqual(np.max(np.abs(floats(b"".join(chunks)) - floats(expected))), 1/32768)

    async def test_stop_drains_pending_input_and_records_final_overflow(self):
        from voice.capture import Microphone
        with patch("voice.capture.sd.RawInputStream", InputDevice):
            mic = Microphone()
            mic.open()
            mic.stream.callback(b"AB" * 512, 512, None, None)
            mic.stream.callback(b"CD" * 127, 127, None, SimpleNamespace(input_overflow=True))
            mic.stop()
            self.assertIsNone(mic.stream)
            self.assertTrue(mic.dropped)
            self.assertEqual([frame async for frame in mic.frames()], [b"AB" * 512, b"CD" * 127])
            mic.close()


class SpeechPaddingTests(unittest.TestCase):
    def test_sapi_trim_preserves_whisper_samples_internal_zeros_and_last_low_byte(self):
        from voice.windows import _without_sapi_padding
        for last in (b"\x01\x00", b"\x00\x01", b"\xff\xff"):
            content = (b"\x00\x00" * 700) + b"voice!" + bytes(8800) + last
            self.assertEqual(_without_sapi_padding(content + bytes(21000)), content + bytes(1920))
            self.assertEqual(_without_sapi_padding(content + bytes(320)), content + bytes(320))
        self.assertEqual(_without_sapi_padding(bytes(160)), bytes(160))


@unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN") and os.environ.get("VOICE_MODELS_DIR"),
                     "set VOICE_TEST_QWEN and VOICE_MODELS_DIR for live CPU speech")
class LiveSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_speech_to_automatic_reply_drain_then_muted_manual_commit(self):
        from functools import partial
        from test_system_audio import _VirtualPort
        from voice import playback, plugins
        from voice.audio_frontend import DEFAULT_PARAFORMER_DIR, DEFAULT_SILERO_VAD
        from voice.output import LocalOutput

        if not (DEFAULT_PARAFORMER_DIR / "tokens.txt").is_file() or not DEFAULT_SILERO_VAD.is_file():
            self.skipTest("Silero VAD and bilingual streaming Paraformer required")
        sapi = SystemVoice()
        chinese = next((token for label, token in sapi.fields()[0]["choices"] if "Chinese" in label), None)
        if not chinese:
            self.skipTest("Chinese SAPI voice required")
        sapi.configure(dict(voice=chinese))
        port = _VirtualPort()
        events, inputs = [], []
        real_load = plugins.load

        def sink(*args, **kwargs):
            result = LocalOutput(*args, playback=partial(playback.DesktopPlayback, audio_queue=port), **kwargs)
            port.player = result.player
            return result

        async def respond(turn, user_input, **kwargs):
            inputs.append(user_input)
            yield "收到了。"
            await asyncio.sleep(0.05)
            yield "明天在公园散步。"

        def factory(kind, name):
            if kind == "agent":
                self.assertEqual(name, "local-fixture")
                return SimpleNamespace(stream_turn=respond)
            return real_load(kind, name)

        runtime = Runtime(events.append, output=sink)
        self.addAsyncCleanup(runtime.close)
        self.enterContext(patch("voice.plugins.load", factory))
        self.enterContext(patch("voice.capture.sd.RawInputStream", InputDevice))
        self.enterContext(patch.object(playback.sd, "OutputStream", new=port.open))
        await runtime.receive(dict(
            id=1, action="live", agent={"name": "local-fixture"},
            asr=dict(name="qwen3_asr", options=dict(model=os.environ["VOICE_TEST_QWEN"], threads=4)),
            tts=dict(name="windows", options=dict(voice=chinese)),
            audio=dict(vad=str(DEFAULT_SILERO_VAD), partial_asr=str(DEFAULT_PARAFORMER_DIR)),
        ))

        async def wait_until(condition):
            async with asyncio.timeout(20):
                while not condition():
                    self.assertFalse(runtime.task.done(), events)
                    self.assertFalse(any(e["event"] in ("error", "notice") for e in events), events)
                    await asyncio.sleep(0.01)

        await wait_until(lambda: runtime.live and runtime.live.mic and runtime.live.mic.stream)
        mic = runtime.live.mic
        model = runtime.live.asr.model

        async def say(text):
            data = await asyncio.to_thread(sapi.synthesize, text, volume=100, rate=0)
            pcm = bytes(12 * 1024) + read_wav(data) + bytes(10 * 1024)
            loop = asyncio.get_running_loop()
            start = loop.time()
            for pos in range(0, len(pcm), 1024):
                chunk = pcm[pos:pos+1024]
                await asyncio.sleep(max(0, start + (pos + len(chunk)) / 32000 - loop.time()))
                mic.stream.callback(chunk, len(chunk) // 2, None, None)

        await say("我们明天去公园散步。")
        # No explicit commit here. Let partial recognition and the real silence timer decide.
        await wait_until(lambda: inputs and port.drains == 1 and not runtime.live.controller.active_turn)
        self.assertEqual(len(inputs), 1)
        self.assertIn("公园散步", inputs[0])
        self.assertTrue(any(e["event"] == "state" and "正在听 ·" in e["text"] for e in events))
        self.assertTrue(port.closed)
        self.assertFalse(port.aborted)
        count = len(port.blocks)
        rendered = wav_bytes(pcm16(np.concatenate(port.blocks)), 24000)
        self.assertIn("公园散步", await runtime.bank.decode_wav(runtime.live.asr, rendered))
        await runtime.receive(dict(action="mute", id=1, muted=True))
        await say("明天早上八点开会。")
        await runtime.receive(dict(action="commit", id=1))
        await wait_until(lambda: len(inputs) == 2 and not runtime.live.controller.active_turn)
        self.assertIn("开会", inputs[-1])
        self.assertEqual(len([e for e in events if e["event"] == "reply" and e["final"]]), 2)
        self.assertEqual([e["text"] for e in events if e["event"] == "transcript"], inputs)
        self.assertEqual((port.drains, len(port.blocks)), (1, count))
        self.assertIs(runtime.live.asr.model, model)
        await runtime.receive(dict(action="stop", id=1))
        self.assertIsNone(mic.stream)
        self.assertFalse(port.player.play_thread.is_alive())
