"""Audio resource checks use generated samples, without opening a device."""
from pathlib import Path
import subprocess
import sys
import unittest

import numpy as np
from scipy.signal import correlate, resample_poly

from voice import audio
from voice.stretch import WSOLAStreamer


class AudioResourceTests(unittest.TestCase):
    def test_import_and_native_audio_avoid_unused_dependencies(self):
        code = """
import sys
from voice import audio, stretch
audio.prepare_conversion(16000, 16000)
pcm = bytes(4096)
assert audio.read_wav(audio.wav_bytes(pcm)) == pcm
assert 'numpy' not in sys.modules
for speed in (1.0, 1.15):
    stream = stretch.WSOLAStreamer(get_speed=lambda: speed)
    stream.process(audio.floats(b'\\x00\\x10' * 2400))
    stream.flush()
assert 'scipy' not in sys.modules
"""
        subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parents[1],
                       check=True, timeout=30)

    def test_pcm_full_range_and_large_clips_preserve_rounding_and_input(self):
        raw = np.arange(-32768, 32768, dtype="<i2")
        expected = raw.astype(np.float32) / 32768
        np.testing.assert_array_equal(audio.floats(raw.tobytes()), expected)
        self.assertEqual(audio.pcm16(expected), raw.tobytes())
        for dtype in (np.float32, np.float64):
            samples = np.array([-2, -1, -2.5/32768, -1.5/32768, 0, 1.5/32768, 2.5/32768, 1, 2], dtype)
            for chunk in (samples, np.tile(samples, 10000)):
                chunk.flags.writeable = False
                original = np.clip(np.rint(chunk * 32768), -32768, 32767).astype("<i2")
                self.assertEqual(audio.pcm16(chunk), original.tobytes())

    def test_stereo_mix_includes_extremes_without_overflow(self):
        raw = np.array([[-32768, -32768], [32767, 32767], [-32768, 32767], [1234, -1234]], "<i2")
        stereo = raw.astype(np.float32) / 32768
        expected = stereo.mean(axis=1)
        np.testing.assert_array_equal(audio.floats(raw.tobytes(), 2), expected)
        np.testing.assert_array_equal(audio.convert(stereo, 16000, 16000), expected)
        with self.assertRaises(ValueError):
            audio.floats(raw.tobytes()[:-2], 2)

    def test_prepared_filter_matches_scipy_on_short_and_uneven_blocks(self):
        rng = np.random.default_rng(283)
        for source, target in ((48000, 16000), (44100, 16000), (22050, 24000), (16000, 24000), (1027, 1024)):
            audio.prepare_conversion(source, target)
            for dtype in (np.float32, np.float64):
                for size in (1, 97, 1507):
                    samples = rng.normal(size=size).astype(dtype)
                    expected = resample_poly(samples, target, source)
                    result = audio.convert(samples, source, target)
                    self.assertEqual(result.dtype, expected.dtype)
                    np.testing.assert_array_equal(result, expected)

    def test_warm_callbacks_reuse_design_and_limit_cache_size(self):
        audio._resampler.cache_clear()
        self.addCleanup(audio._resampler.cache_clear)
        audio.prepare_conversion(44100, 16000)
        for size in (19, 1229, 935):
            audio.convert(np.zeros(size, np.float32), 44100, 16000)
        info = audio._resampler.cache_info()
        self.assertEqual((info.hits, info.misses), (3, 1))
        for rate in range(8100, 12100, 100):
            audio.prepare_conversion(rate, 16000)
        self.assertLessEqual(audio._resampler.cache_info().currsize, 12)

    def test_stretch_alignment_matches_scipy_without_retaining_large_inputs(self):
        samples = np.random.default_rng(5).normal(size=24000).astype(np.float32)
        samples.flags.writeable = False
        speed = 1.25
        stream = WSOLAStreamer(get_speed=lambda: speed)
        rendered = stream.process(samples)
        hs, tol = stream.hs, stream.tol
        start = round(hs * speed) - tol
        reference = samples[hs:2 * hs]
        candidates = samples[start:start + 2 * tol + hs]
        best = start + int(np.argmax(correlate(candidates, reference, mode="valid")))
        left, right = np.split(np.hanning(2 * hs).astype(np.float32), 2)
        expected = (reference * right + samples[best:best + hs] * left) / (right + left)
        np.testing.assert_array_equal(rendered[hs:2 * hs], expected)
        self.assertLess(stream.in_buf.size, 4096)
        self.assertIsNone(stream.in_buf.base)
