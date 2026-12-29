import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from voice import playback


SR = 24000


class PlaybackQueue(queue.Queue):
    """Signal when the real playback worker has processed its queued work."""

    def __init__(self):
        super().__init__()
        self.idle = threading.Condition()
        self.idle_count = 0

    def get(self, block=True, timeout=None):
        if block and self.empty():
            with self.idle:
                self.idle_count += 1
                self.idle.notify_all()
        return super().get(block, timeout)

    def wait_for_idle_after(self, count):
        with self.idle:
            if not self.idle.wait_for(lambda: self.idle_count > count, timeout=2):
                raise AssertionError("Playback worker did not return to its queue")


class FakeOutput:
    def __init__(self, samplerate, callback, finished_callback, **kwargs):
        self.rate = samplerate
        self.callback = callback
        self.finished_callback = finished_callback
        self.blocks = []
        self.draining = self.aborted = self.closed = False

    def start(self):
        pass

    def render(self, ms):
        out = np.empty((self.rate * ms // 1000, 1), dtype=np.float32)
        try:
            self.callback(out, len(out), None, None)
        except playback.sd.CallbackStop:
            self.draining = True
        self.blocks.append(out[:, 0])

    def abort(self):
        self.aborted = True

    def close(self):
        self.closed = True

    def samples(self):
        if not self.blocks:
            return np.empty(0, dtype=np.float32)
        samples = np.concatenate(self.blocks)
        return samples[samples != 0]  # Remove only padding added by the fake device callbacks.


class PlaybackClockTests(unittest.TestCase):
    def test_continuous_callbacks_retain_only_unheard_audio_without_position_queries(self):
        audio = playback._PCPlaybackBuffer(1, lambda: 1.0, lambda: True)
        packet = np.full(240, 0.3, np.float32)
        out = np.empty((240, 1), np.float32)
        for index in range(2000):
            now = 1 + index / 100
            audio.append(packet, SR, now)
            audio.fill(out, 240, SR, SimpleNamespace(currentTime=now, outputBufferDacTime=now + 0.025))
        self.assertLessEqual(len(audio.scheduled), 4)
        self.assertAlmostEqual(audio.position(now), 19965.0, places=5)
        self.assertAlmostEqual(audio.position(now + 0.03), 19995.0, places=5)
        self.assertAlmostEqual(audio.position(float("inf")), 20000.0, places=5)
        self.assertFalse(audio.scheduled)


class PlaybackBufferTests(unittest.TestCase):
    def setUp(self):
        self.now_ms = 0
        self.streams = []
        self.opens = []
        self.enqueued = []
        self.enterContext(patch.object(playback, "time", SimpleNamespace(monotonic=lambda: self.now_ms / 1000)))
        self.enterContext(patch.object(playback.sd, "OutputStream", side_effect=self.open_output))
        self.audio = PlaybackQueue()
        self.done = []
        self.rt = playback.DesktopPlayback(lambda gid, error: self.done.append((gid, error)), audio_queue=self.audio)
        self.addCleanup(self.rt.shutdown)
        self.audio.wait_for_idle_after(0)
        self.enqueue()

    def step(self, action):
        count = self.audio.idle_count
        result = action()
        self.audio.wait_for_idle_after(count)
        return result

    def enqueue(self):
        result = self.step(lambda: self.rt.begin())
        self.assertEqual(result, self.rt.generation_id)

    def open_output(self, **options):
        stream = FakeOutput(**options)
        self.opens.append(self.now_ms)
        self.streams.append(stream)
        return stream

    def advance(self, ms):
        for elapsed in range(0, ms, 10):
            tick = min(10, ms - elapsed)
            self.now_ms += tick
            if self.streams and not self.streams[-1].closed:
                stream = self.streams[-1]
                stream.render(tick)
                if stream.draining:
                    self.step(stream.finished_callback)

    def chunk(self, ms=50, *, sr=SR):
        samples = np.full(sr * ms // 1000, (len(self.enqueued) + 1) / 1000, dtype=np.float32)
        self.enqueued.append(samples)
        self.step(lambda: self.rt.push(self.rt.generation_id, samples, sr))
        return samples

    def end(self):
        self.step(lambda: self.rt.push(self.rt.generation_id, None, 0))

    def assert_played_every_sample(self):
        self.assertFalse(self.rt.is_speaking)
        self.assertTrue(all(stream.closed and not stream.aborted for stream in self.streams))
        np.testing.assert_array_equal(
            np.concatenate([stream.samples() for stream in self.streams]),
            np.concatenate(self.enqueued),
        )

    def test_fast_stream_starts_at_150ms_margin_and_opens_once(self):
        for i in range(12):
            self.chunk()
            if i < 2:
                self.assertFalse(self.streams)
            self.advance(10)
        self.assertEqual(self.opens, [20])  # 5x realtime arrival rate.
        self.end()
        self.assertTrue(self.rt.is_speaking)
        self.advance(600)
        self.assertEqual(len(self.streams), 1)
        self.assert_played_every_sample()

    def test_short_stream_flushes_on_sentinel(self):
        self.chunk(40)
        self.assertFalse(self.streams)
        self.end()
        self.assertEqual(self.opens, [0])
        self.advance(40)
        self.assert_played_every_sample()

    def test_brief_hiccup_keeps_the_stream_open(self):
        for _ in range(3):
            self.chunk()
        self.advance(210)  # 150 ms speech, then a 60 ms gap.
        self.assertFalse(self.streams[0].closed)
        self.chunk(100)
        self.end()
        self.advance(100)
        self.assertEqual(len(self.streams), 1)
        self.assert_played_every_sample()

    def test_slow_stream_starts_buffered_and_escalates_after_underruns(self):
        for i in range(64):
            duration = 50 if i % 2 == 0 else 100
            self.chunk(duration)
            self.advance(round(duration / 0.3))
            if i < 15:
                self.assertFalse(self.streams)
        self.end()
        self.advance(2700)
        self.assertEqual(len(self.streams), 3)
        self.assertGreater(self.opens[0], 3500)
        lengths = [len(stream.samples()) / SR for stream in self.streams]
        self.assertGreaterEqual(lengths[0], 1.2)
        self.assertGreaterEqual(lengths[1], 1.8)
        self.assertGreater(lengths[1], lengths[0])
        self.assertGreater(lengths[2], 0)
        self.assert_played_every_sample()

    def test_fast_start_rebuffers_after_generation_slowdown(self):
        for _ in range(3):
            self.chunk()
        self.advance(250)
        self.assertTrue(self.streams[0].closed)
        for _ in range(10):
            self.chunk(100)
            self.advance(333)
            self.assertEqual(len(self.streams), 1)
        self.end()
        self.advance(1000)
        self.assertEqual(len(self.streams), 2)
        self.assert_played_every_sample()

    def test_sample_rate_change_preserves_pcm_and_order(self):
        self.chunk(100, sr=24000)
        self.chunk(100, sr=16000)
        self.end()
        self.advance(220)
        self.assertEqual([stream.rate for stream in self.streams], [24000, 16000])
        self.assert_played_every_sample()

    def test_stop_retire_preempt_and_discord_discard_buffered_audio(self):
        actions = (
            lambda: self.rt.retire_desktop_speech(expected_generation=self.rt.generation_id),
            self.rt.retire_desktop_speech,
            self.enqueue,
            lambda: self.rt.set_discord_active(True),
        )
        for playing in (False, True):
            for action in actions:
                with self.subTest(playing=playing, action=action):
                    stale_gid = self.rt.generation_id
                    count = len(self.streams)
                    self.chunk()
                    if playing:
                        self.chunk()
                        self.chunk()
                        old_stream = self.streams[-1]
                        self.advance(20)

                    if action == self.enqueue:
                        action()
                    else:
                        self.step(action)
                    self.assertNotEqual(self.rt.generation_id, stale_gid)
                    if playing:
                        self.assertTrue(old_stream.aborted)
                        self.assertTrue(old_stream.closed)
                        out = np.ones((240, 1), dtype=np.float32)
                        with self.assertRaises(playback.sd.CallbackAbort):
                            old_stream.callback(out, len(out), None, None)
                        self.assertFalse(out.any())
                    self.rt.push(stale_gid, np.full(SR, 0.75, dtype=np.float32), SR)
                    self.rt.push(stale_gid, None, 0)
                    self.assertEqual(len(self.streams), count + playing)

                    if self.rt.discord_voice_active:
                        self.step(lambda: self.rt.set_discord_active(False))
                    if action != self.enqueue:
                        self.enqueue()
                    new_samples = self.chunk(40)
                    self.end()
                    if playing:
                        self.step(old_stream.finished_callback)  # Ignore a late notification from the retired stream.
                    self.advance(40)
                    np.testing.assert_array_equal(self.streams[-1].samples(), new_samples)
                    self.enqueue()

    def test_stop_aborts_a_stream_whose_final_pcm_is_draining(self):
        self.chunk()
        self.end()
        stream = self.streams[-1]
        stream.render(50)
        self.assertTrue(stream.draining)
        self.assertFalse(stream.closed)
        self.step(self.rt.retire_desktop_speech)
        self.assertTrue(stream.aborted)
        self.assertTrue(stream.closed)

    def test_discord_voice_refuses_desktop_speech_instead_of_routing_it(self):
        self.step(lambda: self.rt.set_discord_active(True))
        self.assertIsNone(self.rt.begin())
        self.assertFalse(self.rt.is_speaking)
        self.rt.push(self.rt.generation_id, np.full(SR, 0.5, dtype=np.float32), SR)
        self.rt.push(self.rt.generation_id, None, 0)
        self.assertFalse(self.streams)
        self.assertFalse(self.rt.is_speaking)

    def test_shutdown_wakes_worker_during_prebuffer(self):
        self.chunk()
        self.assertTrue(self.rt.play_thread.is_alive())
        self.rt.shutdown()
        self.assertFalse(self.rt.play_thread.is_alive())
        self.assertFalse(self.streams)

    def test_pause_keeps_audio_and_volume_tracks_live_control(self):
        samples = self.chunk(200)
        self.end()
        gid = self.rt.generation_id
        self.rt.pause(gid, True)
        self.advance(200)
        self.assertFalse(self.streams[-1].samples().size)
        self.rt.volume = 1.5
        self.rt.pause(gid, False)
        self.advance(100)
        self.rt.volume = 0.25
        self.advance(100)
        np.testing.assert_allclose(self.streams[-1].samples(), np.concatenate((
            samples[:SR // 10] * 1.5, samples[SR // 10:] * 0.25,
        )))
        self.assertEqual(self.done, [(gid, None)])

    def test_device_error_retires_generation_and_next_play_succeeds(self):
        gid = self.rt.generation_id
        with patch.object(playback.sd, "OutputStream", side_effect=OSError("unplugged")):
            self.chunk(200)
        self.assertEqual(self.done[0][0], gid)
        self.assertIsInstance(self.done[0][1], OSError)
        self.assertFalse(self.rt.is_speaking)
        self.enqueue()
        expected = self.chunk(100)
        self.end()
        self.advance(120)
        np.testing.assert_array_equal(self.streams[-1].samples(), expected)
        self.assertIsNone(self.done[-1][1])

    def test_cursor_uses_dac_and_excludes_channel_padding(self):
        self.chunk(150)
        self.end()
        stream = self.streams[-1]
        stream.time = 4.0
        out = np.empty((SR // 5, 1), dtype=np.float32)
        with self.assertRaises(playback.sd.CallbackStop):
            stream.callback(out, len(out), SimpleNamespace(outputBufferDacTime=4.1), None)
        gid = self.rt.generation_id
        self.assertEqual(self.rt.position(gid), 0)
        stream.time = 4.15
        self.assertAlmostEqual(self.rt.position(gid), 50)
        stream.time = 4.35
        self.assertAlmostEqual(self.rt.position(gid), 150)
        self.step(stream.finished_callback)
        self.assertEqual(self.done, [(gid, None)])

    def test_stream_start_error_closes_handle(self):
        with patch.object(FakeOutput, "start", side_effect=OSError("device removed")):
            self.chunk(200)
        self.assertTrue(self.streams[0].closed)
        self.assertTrue(self.streams[0].aborted)
        self.assertIsInstance(self.done[0][1], OSError)

    def test_device_lost_midstream_and_unavailable_on_reopen(self):
        self.chunk(250)
        self.advance(40)
        with patch.object(playback.sd, "OutputStream", side_effect=OSError("removed")):
            self.step(self.streams[0].finished_callback)
        self.assertTrue(self.streams[0].closed)
        self.assertFalse(self.rt.is_speaking)
        self.assertIsInstance(self.done[0][1], OSError)

    def test_discord_stereo_rate_and_clipping(self):
        audio = np.array([-1.0, 0, 1.0], dtype=np.float32)
        out = np.frombuffer(playback.to_discord_pcm_48k_stereo(audio, SR, 1.5), "<i2").reshape(-1, 2)
        self.assertEqual(len(out), 6)
        np.testing.assert_array_equal(out[:, 0], out[:, 1])
        np.testing.assert_array_equal(out[::2, 0], [-32767, 0, 32767])

    def test_discord_filter_matches_one_clip_at_arbitrary_packet_edges(self):
        audio = np.random.default_rng(42).uniform(-1, 1, SR).astype(np.float32)
        reference = playback.to_discord_pcm_48k_stereo(audio, SR, 0.7)
        converter = playback.DiscordResampler()
        packets = [converter.push(part, 0.7) for part in
                   np.split(audio, [1, 2, 16, 17, 61, 1000, 1500, 1501, SR - 1])]
        tail = converter.push(audio[:0], 0.7, final=True)
        self.assertLess(len(tail), 192)
        self.assertEqual(b"".join(packets) + tail, reference)
        self.assertEqual(converter.push(audio[:0], 0.7, final=True), b"")
        self.assertEqual(len(reference), SR * 8)

    def test_discord_preserves_treble_and_rejects_spectral_images(self):
        for frequency in (6000, 8000, 10000):
            audio = 0.5 * np.sin(2 * np.pi * frequency * np.arange(SR + 96) / SR)
            pcm = playback.to_discord_pcm_48k_stereo(audio, SR, 1)
            samples = np.frombuffer(pcm, "<i2")[::2][96:-96]
            spectrum = np.abs(np.fft.rfft(samples)) / (len(samples) * 32767 / 4)
            self.assertAlmostEqual(spectrum[frequency], 1, delta=0.002)
            self.assertLess(spectrum[SR - frequency], 0.001)
