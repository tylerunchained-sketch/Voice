"""Real SAPI → Speech → LocalOutput → DesktopPlayback → offline Qwen3-ASR.

Only the PortAudio stream is replaced. Advance a virtual DAC between worker messages
so the final callback, including its real payload and padding, is observable without
using a sound device or waiting for wall-clock playback.
"""
import asyncio
from contextlib import aclosing
from dataclasses import dataclass
from functools import lru_cache, partial
import os
from pathlib import Path
import queue
import re
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from voice import playback
from voice.audio import PLAY_RATE, floats, pcm16, wav_bytes
from voice.engines import Engines, Speech
from voice.models import EventKind
from voice.output import LocalOutput
from voice.qwen_asr import QwenRecognizer
from voice.speech_pacing import SENTENCE_PAUSE_MS
from voice.windows import SystemVoice


SCRIPTS = {
    "English": ("The weather is sunny today.", "We will meet at the train station."),
    "Chinese": ("今天天气很好。", "我们明天去公园散步。"),
}
SPEEDS = (1.0, 0.8, 1.6)
BLOCK = PLAY_RATE // 100  # A 10 ms callback.


class _VirtualPort(queue.Queue):
    """The normal playback queue also clocks the memory device after each worker step."""

    def __init__(self):
        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.onset = asyncio.Event()
        self.active = self.aborted = self.closed = False
        self.time = 1.0
        self.blocks = []
        self.volume_change = None
        self.drains = 0

    def open(self, *, samplerate, channels, dtype, callback, finished_callback, **kwargs):
        if (samplerate, channels, dtype) != (PLAY_RATE, 1, "float32"):
            raise ValueError("Unexpected desktop device format")
        self.callback = callback
        self.finished_callback = finished_callback
        return self

    def start(self):
        self.active = True

    def abort(self):
        self.active = False
        self.aborted = True

    def close(self):
        self.active = False
        self.closed = True

    def get(self, block=True, timeout=None):
        # DesktopPlayback alone appends and ends this buffer. Never consume or edit it
        # here. Ask the real callback to render each full block and the final partial one.
        while self.active:
            buffer = self.player._buffer
            if buffer is None or (not buffer.ended and round(buffer.seconds * PLAY_RATE) <= BLOCK):
                break
            data = np.full((BLOCK, 1), np.nan, dtype=np.float32)
            times = SimpleNamespace(outputBufferDacTime=self.time)
            try:
                self.callback(data, BLOCK, times, None)
            except playback.sd.CallbackAbort:
                self.aborted = True
                self.active = False
                break
            except playback.sd.CallbackStop:
                self.active = False
            self.blocks.append(data[:, 0])
            self.time += BLOCK / PLAY_RATE
            if self.volume_change is None and np.max(np.abs(data)) > 0.005:
                self.volume_change = len(self.blocks) * BLOCK
                self.player.volume = 1.0
                self.loop.call_soon_threadsafe(self.onset.set)
            if not self.active:
                self.drains += 1
                self.finished_callback()
        return super().get(block, timeout)


class _ObservedSpeech(Speech):
    """Record the PCM contract while the real synthesis and pacing adapters run."""

    def __init__(self, bank, voice, speed, port):
        super().__init__(bank, voice, lambda: speed)
        self.port = port
        self.pcm = bytearray()
        self.ends = []

    async def stream_turn(self, *args, **kwargs):
        async with aclosing(super().stream_turn(*args, **kwargs)) as events:
            async for event in events:
                if event.kind == EventKind.SPEAKING and event.piece.index == 1:
                    # Hold back the second SAPI invocation. The first sentence alone
                    # must reach a non-silent DAC callback without waiting for TTS_DONE.
                    await asyncio.wait_for(self.port.onset.wait(), 5)
                elif event.kind == EventKind.PCM:
                    self.pcm.extend(event.pcm)
                elif event.kind == EventKind.PLAYBACK_BOUNDARY:
                    self.ends.append(round(event.end_ms * PLAY_RATE / 1000))
                yield event


@dataclass
class _Take:
    spoken: list
    ends: list
    source: np.ndarray
    played: np.ndarray
    volume_change: int

    def wav(self):
        return wav_bytes(pcm16(self.played), PLAY_RATE)

    def timing(self):
        audible = np.flatnonzero(np.abs(self.played) > 0.005)
        first = audible[audible < self.ends[0]]
        second = audible[audible >= self.ends[0]]
        spans = [phrase[-1] - phrase[0] + 1 for phrase in (first, second)]
        return spans, second[0] - first[-1] - 1


async def _render(voice, sentences, speed):
    port = _VirtualPort()
    bank = Engines()
    speech = _ObservedSpeech(bank, voice, speed, port)
    spoken = []

    def emit(kind, **event):
        if kind == "speaking":
            spoken.append((event["index"], event["count"], event["text"]))

    # A core marker requests a real piece boundary even for short samples.
    script = f"{sentences[0]} <!--core-->{sentences[1]}<!--/core-->"
    with patch.object(playback.sd, "OutputStream", new=port.open):
        output = LocalOutput(emit, playback=partial(playback.DesktopPlayback, audio_queue=port))
        port.player = output.player
        output.player.volume = 0.5
        try:
            await asyncio.wait_for(output.read(script, speech), 20)
        finally:
            output.close()
            await speech.close()
            await bank.close()
    if port.aborted or not port.closed or port.drains != 1 or output.player.play_thread.is_alive():
        raise AssertionError("Desktop playback did not drain and close exactly once")
    return _Take(spoken, speech.ends, floats(speech.pcm), np.concatenate(port.blocks), port.volume_change)


@lru_cache(maxsize=2)
def _takes(language):
    choices = SystemVoice.fields()[0]["choices"]
    token = next((value for label, value in choices if language.casefold() in label.casefold()), None)
    if token is None:
        raise unittest.SkipTest(f"No {language} SAPI voice installed")
    voice = SystemVoice()
    voice.configure({"voice": token})
    return {speed: asyncio.run(_render(voice, SCRIPTS[language], speed)) for speed in SPEEDS}


@unittest.skipUnless(sys.platform == "win32", "Windows SAPI required")
class SystemAudioTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        _takes.cache_clear()

    def test_callback_waveform_speed_pause_and_tail(self):
        for language, sentences in SCRIPTS.items():
            with self.subTest(language=language):
                takes = _takes(language)
                native = len(takes[1.0].source)
                natural_spans, natural_gap = takes[1.0].timing()
                minimum_gap = round(PLAY_RATE * SENTENCE_PAUSE_MS / 1000)
                for speed, take in takes.items():
                    with self.subTest(speed=speed):
                        self.assertEqual(take.spoken, [(i, 2, text) for i, text in enumerate(sentences)])
                        self.assertEqual(len(take.ends), 2)
                        size = len(take.source)
                        self.assertEqual(take.ends[-1], size)
                        self.assertLess(take.volume_change, take.ends[0])
                        self.assertTrue(np.isfinite(take.played).all())
                        self.assertTrue(0 <= len(take.played) - size < BLOCK)
                        expected = take.source.copy()
                        expected[:take.volume_change] *= 0.5
                        np.testing.assert_array_equal(take.played[:size], expected)
                        self.assertFalse(np.any(take.played[size:]))
                        spans, gap = take.timing()
                        self.assertGreaterEqual(gap, minimum_gap - 1)
                        # Speech speed scales the two phrases. The minimum gap is applied
                        # afterwards and stays at 270 ms even when the speed is 1.6x.
                        for actual, reference in zip(spans, natural_spans):
                            self.assertAlmostEqual(actual * speed / reference, 1, delta=0.06)
                        expected_size = (native - natural_gap) / speed + max(minimum_gap, natural_gap / speed)
                        self.assertAlmostEqual(size / expected_size, 1, delta=0.06)
                        if speed == 1:
                            # Native SAPI padding is capped at 60 ms before resampling.
                            for end in take.ends:
                                last_sample = np.flatnonzero(take.played[:end])[-1]
                                self.assertLessEqual(end - last_sample - 1, round(PLAY_RATE * 0.061))

    @unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN"), "Set VOICE_TEST_QWEN to a local Qwen3-ASR model")
    def test_offline_recognition_of_actual_callback_audio(self):
        folder = Path(os.environ["VOICE_TEST_QWEN"])
        if not folder.is_dir():
            self.skipTest("Qwen3-ASR test folder unavailable")
        decoder = QwenRecognizer()
        self.addCleanup(decoder.close)
        decoder.configure(dict(model=str(folder), provider="cpu", threads=4))
        for language in SCRIPTS:
            with self.subTest(language=language):
                for speed, take in _takes(language).items():
                    with self.subTest(speed=speed):
                        words = re.sub(r"\W+", "", decoder.transcribe(take.wav())).casefold()
                        if language == "English":
                            self.assertIn("weather", words)
                            self.assertTrue(words.endswith("station"), words)
                        else:
                            self.assertIn("天气", words)
                            self.assertTrue(words.endswith("散步"), words)
