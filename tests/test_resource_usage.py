"""Regression checks for streaming, startup isolation, and native wakeups."""
import asyncio
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid
import wave

import numpy as np
import sounddevice as sd

from voice import capture, environment
from voice.asr_chunks import split_pcm_chunks
from voice.audio import read_wav, wav_bytes
from voice.capture import Microphone, transcribe_file
from voice.engines import Engines
from voice.local_asr import LocalRecognizer, OmniOutputTooLong
from voice.qwen_hybrid import _read_samples
from voice.runtime import Runtime


class WorkerTests(unittest.TestCase):
    def test_only_plain_cpu_qwen_uses_the_bundled_session_config(self):
        from voice import qwen_asr

        cpu = qwen_asr._onnx_provider("CPU")
        provider, path = cpu.split(":", 1)
        self.assertEqual(provider, "cpu")
        self.assertTrue(Path(path).is_absolute())
        lines = Path(path).read_text(encoding="ascii").splitlines()
        self.assertIn("EnableMemPattern=0", lines)
        self.assertIn("SessionConfig.session.intra_op.spin_duration_us=25", lines)
        self.assertNotIn("EnableCpuMemArena=0", lines)
        for name in ("DML", "CUDA", "TensorRT"):
            self.assertEqual(qwen_asr._onnx_provider(name), name.lower())
        custom = "E:/语音 模型/MyOptions.conf"
        self.assertEqual(qwen_asr._onnx_provider("CPU:" + custom), "cpu:" + custom)
        with patch.object(qwen_asr, "__file__", str(Path(tempfile.gettempdir()) / "missing" / "adapter.py")):
            self.assertEqual(qwen_asr._onnx_provider("cpu"), "cpu")
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assertEqual(qwen_asr._onnx_provider("CPU"), "cpu")

    def test_model_schema_process_never_loads_portaudio(self):
        script = """
import runpy, sys
sys.argv = ['voice.runtime', '--describe', 'asr', 'qwen3_asr']
runpy.run_module('voice.runtime', run_name='__main__')
assert not {'sounddevice', 'numpy', 'scipy'} & sys.modules.keys()
"""
        result = subprocess.check_output([sys.executable, "-B", "-c", script], timeout=10)
        self.assertIn(b'"idle_minutes"', result)

    def test_import_keeps_device_ready_without_scientific_stack_or_global_thread_changes(self):
        subprocess.run([sys.executable, "-B", "-c", """
import asyncio, os, sys
from types import SimpleNamespace
from unittest.mock import patch
before = os.environ.get('OPENBLAS_NUM_THREADS')
from voice.runtime import Runtime
from voice.qwen_asr import QwenRecognizer
from voice.breeze import Breeze
async def text_only():
    events = []
    worker = Runtime(events.append)
    with patch('voice.plugins.load', return_value=SimpleNamespace(reply=lambda text: 'result')):
        await worker.receive(dict(id=1, action='chat', text='question', agent=dict(name='fixture'), tts=dict(name='')))
        await worker.task
        await worker.close()
    assert [e['text'] for e in events if e['event']=='reply'] == ['result']
asyncio.run(text_only())
assert 'sounddevice' in sys.modules
assert not {'numpy', 'scipy', 'sherpa_onnx', 'torch', 'voice.playback'} & sys.modules.keys()
assert os.environ.get('OPENBLAS_NUM_THREADS') == before
"""], check=True, timeout=15)

    def test_thread_default_is_local_to_audio_and_respects_existing_settings(self):
        for explicit in (None, "OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS",
                         "OMP_NUM_THREADS", "GOTO_NUM_THREADS"):
            with self.subTest(explicit=explicit), patch.dict(os.environ, clear=True), \
                    patch.object(environment, "_worker_default", False):
                os.environ[environment.CHAT_KEY] = "fixture"
                expected = {}
                if explicit:
                    expected[explicit] = os.environ[explicit] = "3"
                environment.configure_audio_worker()
                self.assertEqual(environment.audio_environment(), expected or {"OPENBLAS_NUM_THREADS": "1"})
                self.assertEqual(environment.plain_environment(), expected)

    def test_raw_pipe_uses_exact_frame_lengths_and_all_signed_samples(self):
        raw = np.arange(-32768, 32768, dtype="<i2").tobytes()
        pipe = BytesIO(raw + b'{"next":true}\n')
        actual = _read_samples(pipe, len(raw))
        np.testing.assert_array_equal(actual, np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768)
        self.assertEqual(pipe.readline(), b'{"next":true}\n')
        for size in (-2, 1, 4, "2", True):
            with self.subTest(size=size), self.assertRaises(ValueError):
                _read_samples(BytesIO(b"ab"), size)


class FileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "音频.wav"
        self.engine = SimpleNamespace(transcribe_chunk=AsyncMock(return_value=[("", "word")]))
        self.bank = Engines()

    async def test_file_and_memory_keep_the_whole_file_filter_and_quiet_boundaries(self):
        for rate, channels in ((8000, 1), (16000, 1), (16000, 2), (22050, 1),
                               (44100, 2), (48000, 1), (48000, 2), (96000, 2)):
            with self.subTest(rate=rate, channels=channels):
                samples = np.random.default_rng(rate).integers(
                    -32768, 32768, (rate * 26 + 733, channels), dtype="<i2")
                samples[rate * 23:rate * 24] = 0
                with wave.open(str(self.path), "wb") as wav:
                    wav.setparams((channels, 2, rate, 0, "NONE", ""))
                    wav.writeframes(samples.tobytes())
                source = self.path.read_bytes()
                expected = split_pcm_chunks(read_wav(source), sample_width=2)
                for data in (source, self.path):
                    self.engine.transcribe_chunk.reset_mock()
                    progress = []
                    with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
                        text = await transcribe_file(self.bank, self.engine, data, progress.append)
                    self.assertEqual(text, "word word")
                    self.assertEqual(progress, ["word"])
                    self.assertEqual([c.args for c in self.engine.transcribe_chunk.await_args_list],
                                     [(expected[0], ""), (expected[1], "word")])

    async def test_truncated_even_after_a_full_chunk_never_reaches_decoder(self):
        self.path.write_bytes(wav_bytes(bytes(30 * 32000))[:-1])
        for engine in (self.engine, SimpleNamespace(transcribe=AsyncMock())):
            with self.assertRaisesRegex(ValueError, "不完整"):
                await transcribe_file(self.bank, engine, self.path, self.fail)
        self.engine.transcribe_chunk.assert_not_awaited()
        engine.transcribe.assert_not_awaited()

    async def test_legacy_decoder_receives_the_complete_unmodified_wav(self):
        data = wav_bytes(b"ab" * 3, 22050)
        self.path.write_bytes(data)
        old = SimpleNamespace(transcribe=AsyncMock(return_value=" transcript "))
        text = await transcribe_file(self.bank, old, self.path, self.fail)
        self.assertEqual(text, "transcript")
        old.transcribe.assert_awaited_once_with(data)

    async def test_downstream_cancellation_closes_the_open_file_early(self):
        self.path.write_bytes(wav_bytes(bytes(55 * 32000)))
        entered = asyncio.Event()

        async def decode(*args):
            entered.set()
            await asyncio.Future()

        self.engine.transcribe_chunk.side_effect = decode
        task = asyncio.create_task(transcribe_file(self.bank, self.engine, self.path, self.fail))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.path.unlink()  # Windows refuses this if the reader still owns the file.

    async def test_runtime_uses_the_streaming_path_and_keeps_valid_partial_text(self):
        self.path.write_bytes(wav_bytes(bytes(52 * 32000)))
        messages = []
        runtime = Runtime(messages.append)
        self.addAsyncCleanup(runtime.close)
        self.engine.transcribe_chunk.side_effect = [[("", "start")], ValueError("failed")]
        with patch("voice.plugins.load", return_value=self.engine), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
            await runtime.receive(dict(action="transcribe", path=str(self.path), asr={"name": "fixture"}, id=5))
            await runtime.task
        self.assertEqual([m["event"] for m in messages], ["partial", "error"])
        self.assertEqual(messages[-1]["partial"], "start")

    async def test_omni_s16_route_keeps_exact_samples_through_split_retry(self):
        pcm = np.arange(16000 * 12, dtype="<i2").tobytes()
        engine = LocalRecognizer()
        request = AsyncMock(side_effect=[OmniOutputTooLong("limit"), [("", "left")], [("", "right")]])
        with patch.object(engine, "_omni_request", request), patch("voice.local_asr.floats", side_effect=AssertionError):
            self.assertEqual(await engine.transcribe_chunk(pcm, ""), [("", "left"), ("", "right")])
        whole, left, right = [read_wav(c.args[0]) for c in request.await_args_list]
        self.assertEqual(whole, pcm)
        self.assertEqual(left + right, pcm)


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_press_and_overflow_while_filter_is_still_loading(self):
        gate = threading.Event()
        real = capture._InputConverter

        def delayed(*args):
            if not gate.wait(5):
                raise TimeoutError
            return real(*args)

        mic = Microphone()
        device = Mock()
        info = dict(default_samplerate=48000, max_input_channels=1)
        raw = np.arange(1536, dtype="<i2").tobytes()
        with patch.object(sd, "RawInputStream", side_effect=[sd.PortAudioError(), device]) as new, \
                patch.object(sd, "query_devices", return_value=info), patch.object(capture, "_InputConverter", delayed):
            try:
                mic.open()
                device.start.assert_called_once()
                new.call_args.kwargs["callback"](raw, 1536, None, SimpleNamespace(input_overflow=True))
                await asyncio.sleep(0)
                mic.stop()
                self.assertTrue(mic.ended)
                device.close.assert_called_once()
                self.assertTrue(mic.packets.empty())
            finally:
                gate.set()
            packets = [p async for p in mic.frames()]
            self.assertTrue(mic.dropped)
            self.assertEqual(b"".join(packets), read_wav(wav_bytes(raw, 48000)))

    async def test_failed_conversion_stops_capture_and_does_not_emit_native_bytes(self):
        mic = Microphone()
        device = Mock()
        info = dict(default_samplerate=48000, max_input_channels=1)
        with patch.object(sd, "RawInputStream", side_effect=[sd.PortAudioError(), device]) as new, \
                patch.object(sd, "query_devices", return_value=info), \
                patch.object(capture, "_InputConverter", side_effect=ImportError("filter")):
            mic.open()
            new.call_args.kwargs["callback"](bytes(256), 128, None, None)
            with self.assertRaisesRegex(ImportError, "filter"):
                await asyncio.wait_for(anext(mic.frames()), 2)
        device.close.assert_called_once()
        self.assertTrue(mic.ended)
        self.assertEqual(mic.bytes, 0)


class WakeupTests(unittest.TestCase):
    def test_auto_reset_event_raises_once_per_signal_and_releases_the_wait(self):
        from PySide6.QtCore import QEventLoop, QObject, QTimer, Slot
        from PySide6.QtWidgets import QApplication
        from voice.desktop import _watch_raise
        from voice.win_process import SingleInstance

        class Panel(QObject):
            count = 0

            @Slot()
            def raise_panel(self):
                self.count += 1
                loop.quit()

        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            app = QApplication.instance() or QApplication([])
            panel = Panel()
            loop = QEventLoop()
            timeout = QTimer(singleShot=True, interval=2000)
            timeout.timeout.connect(loop.quit)
            key = "Local\\VoiceWake_" + uuid.uuid4().hex
            with SingleInstance(key, key + "_event") as primary, SingleInstance(key, key + "_event") as sender:
                handle = _watch_raise(panel, primary)
                try:
                    for n in (1, 2, 3):
                        self.assertTrue(sender.request_raise())
                        timeout.start()
                        loop.exec()
                        timeout.stop()
                        app.processEvents()
                        self.assertEqual(panel.count, n)
                finally:
                    handle.setEnabled(False)
                self.assertTrue(sender.request_raise())
                self.assertTrue(primary.take_raise_request())
