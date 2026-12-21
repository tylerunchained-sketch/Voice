import unittest

import numpy as np

from voice.asr_chunks import (
    CHUNK_SAMPLES, RATE, build_context_hint, format_segments, pick_chunk_end_samples, split_pcm_chunks,
    trim_context_text,
)
from voice.barge_evidence import HALLUCINATIONS, classify, is_filler_only, is_hallucination, normalize
from voice.speech_pacing import SENTENCE_PAUSE_MS, LongSighPause, SentencePause
from voice.stretch import WSOLAStreamer
from voice.voice_protocol import parse_voice_command


class CustomNameTests(unittest.TestCase):
    def test_aliases_are_local_and_literal(self):
        names = ("小音", "Echo", "A+B")
        for name in names:
            self.assertEqual(parse_voice_command(name + "，新开对话", aliases=names).settings_patch,
                             {"new_session": True})
            self.assertEqual(classify(name, ended=False, elapsed_ms=200, speech_ms=180,
                                      aliases=names).reason, "keyword")
        self.assertIsNone(parse_voice_command("小音，新开对话"))
        self.assertIsNone(parse_voice_command("AAAB，新开对话", aliases=names))
        self.assertNotEqual(classify("echoes", aliases=names, ended=False, elapsed_ms=200,
                                     speech_ms=180).reason, "keyword")


class SpeechEdgeTests(unittest.TestCase):
    def test_long_sigh_caps_only_first_gap_across_packet_boundaries(self):
        # At 1 kHz each sample is one millisecond, including a very faint intake.
        lead = np.r_[np.zeros(410), 0.4, np.zeros(7), -0.2]
        breath = np.r_[1e-7, -1e-6, np.zeros(390), 0.3, np.zeros(510)]
        for gap in (80, 140, 260, 261, 427, 695):
            raw = np.r_[lead, np.zeros(gap), breath].astype(np.float32)
            expected = np.r_[lead, np.zeros(min(gap, 260)), breath].astype(np.float32)
            for width in (13, 71, 400, len(raw)):
                pause = LongSighPause(1000)
                parts = [pause.process(raw[i:i+width]) for i in range(0, len(raw), width)]
                np.testing.assert_array_equal(np.concatenate(parts), expected)

    def test_long_sigh_preserves_trailing_silence_and_subthreshold_audio(self):
        for raw in (np.zeros(900), np.r_[0.5, np.zeros(700)], np.r_[0.5, np.full(700, 1e-8), 0.1]):
            for tail in (0, 20, len(raw)):
                pause = LongSighPause(1000)
                split = len(raw) - tail
                out = [pause.process(raw[:split]), pause.process(raw[split:], final=True)]
                np.testing.assert_array_equal(np.concatenate(out), raw)

    def test_long_sigh_limit_is_after_speed_change(self):
        raw = np.r_[np.full(4800, 0.3), np.zeros(16000), np.full(4800, 0.0001)].astype(np.float32)
        for speed in (0.9, 1.0, 1.15, 1.4):
            def render(enabled):
                st = WSOLAStreamer(24000, lambda: speed, pace_long_sigh=enabled)
                return np.concatenate([*(st.process(c) for c in np.array_split(raw, 19)), st.flush()])
            original, paced = render(False), render(True)
            np.testing.assert_array_equal(original[original != 0], paced[paced != 0])
            self.assertEqual(np.diff(np.flatnonzero(paced)).max() - 1, 260 * 24)

    def test_sentence_pause_counts_quiet_edges_across_packets(self):
        pause = SentencePause()
        # At 1 kHz each sample stands for one millisecond.
        for packet in (np.r_[1., np.zeros(15)], np.full(25, 0.001)):
            self.assertIs(pause.process(packet), packet)
        self.assertEqual(pause.between("她说：“好！”", "接下来。", 1000), SENTENCE_PAUSE_MS - 40)
        quiet = np.zeros(30)
        self.assertIs(pause.process(quiet), quiet)
        onset = np.r_[np.zeros(10), -0.5, 1.]
        np.testing.assert_array_equal(pause.process(onset), np.r_[np.zeros(SENTENCE_PAUSE_MS - 80), onset])
        self.assertIs(pause.process(onset), onset)

    def test_sentence_pause_preserves_long_breaths_and_mid_clause_joins(self):
        for text, tail, head in (("好。", 350, 0), ("好？", 150, 170), ("好，", 0, 0), ("走到", 0, 0)):
            with self.subTest(text=text, tail=tail):
                pause = SentencePause()
                pause.process(np.r_[1., np.zeros(tail)])
                pause.between(text, "接下来。", 1000)
                packet = np.r_[np.zeros(head), -1.]
                self.assertIs(pause.process(packet), packet)

    def test_event_onsets_use_short_join_and_keep_faint_breath_and_later_silence(self):
        breath = np.r_[np.full(60, -0.002), np.zeros(320), 0.5, 0.]
        for cue in ("[叹气]", "[笑]", "[清嗓子]", "(sigh)", "(chuckle)", "(laugh)", "(gasp)"):
            for head in (0, 25, 60, 620):
                pause = SentencePause()
                pause.process(np.r_[1., np.zeros(20)])
                self.assertEqual(pause.between("好了。", cue + " 再聊。", 1000), 60)
                samples = np.r_[np.zeros(head), breath]
                actual = np.concatenate([pause.process(p) for p in np.array_split(samples, 17)])
                np.testing.assert_array_equal(actual, np.r_[np.zeros(60), breath])
                self.assertEqual(pause.adjustment, 60 - head)
                self.assertEqual(pause.gap_frames, head + 20)

    def test_no_shortening_first_piece_mid_clause_whisper_or_later_cue(self):
        for previous, upcoming in (("", "[笑] 你好。"), ("等一下，", "(sigh) 好的。"),
                                   ("好。", "(whispering) Listen."), ("好。", "还好 [笑] 吧。")):
            pause = SentencePause()
            pause.between(previous, upcoming, 1000)
            packet = np.r_[np.zeros(410), 0.5]
            self.assertIs(pause.process(packet), packet)

    def test_stretch_keeps_the_last_partial_window_exactly_once_before_taper(self):
        for speed in (0.7, 1.0, 1.15, 1.3, 1.8):
            for n in (1920, 3840, 12347, 48000):
                with self.subTest(speed=speed, length=n):
                    streamer = WSOLAStreamer(get_speed=lambda: speed)
                    samples = np.zeros(n, np.float32)
                    samples[-240:] = np.linspace(0.1, 0.9, 240, dtype=np.float32)
                    parts = [streamer.process(p) for p in np.array_split(samples, 19)]
                    audio = np.concatenate([*parts, streamer.flush()])
                    expected = samples[-240:].copy()
                    expected[-144:] *= streamer.ramp[::-1]
                    np.testing.assert_allclose(audio[-240:], expected, atol=1e-6)
                    self.assertFalse(audio[:-240].any())
                    self.assertFalse(len(streamer.flush()))

    def test_abrupt_seams_are_smooth_without_fading_network_chunks(self):
        for speed in (1.0, 1.15):
            chunks = []
            for level in (0.8, -0.8):
                streamer = WSOLAStreamer(get_speed=lambda: speed)
                samples = np.full(12000, level, dtype=np.float32)
                output = [streamer.process(part) for part in np.array_split(samples, 37)]
                output.append(streamer.flush())
                audio = np.concatenate(output)
                if speed == 1.0:
                    self.assertEqual(len(audio), len(samples))
                self.assertEqual((audio[0], audio[-1]), (0.0, 0.0))
                np.testing.assert_allclose(audio[144:-144], level, atol=1e-6)
                chunks.append(audio)
            self.assertLess(np.abs(np.diff(np.concatenate(chunks))).max(), 0.01)

    def test_sub_ramp_audio_is_not_dropped(self):
        streamer = WSOLAStreamer()
        self.assertFalse(len(streamer.process(np.ones(64, dtype=np.float32))))
        output = streamer.flush()
        self.assertEqual(len(output), 64)
        self.assertGreater(output.max(), 0)
        self.assertEqual((output[0], output[-1]), (0.0, 0.0))


class ChunkTests(unittest.TestCase):
    def test_split_threshold_and_continuous_speech(self):
        for samples in (249 * RATE // 10, CHUNK_SAMPLES, CHUNK_SAMPLES + 1):
            with self.subTest(samples=samples):
                pcm = np.full(samples, 0.5, dtype="<f4").tobytes()
                chunks = split_pcm_chunks(pcm)
                expected = [samples] if samples <= CHUNK_SAMPLES else [CHUNK_SAMPLES, 1]
                self.assertEqual(pick_chunk_end_samples(pcm, sample_width=4), expected[0])
                self.assertEqual([len(chunk) // 4 for chunk in chunks], expected)
                self.assertEqual(b"".join(chunks), pcm)

    def test_latest_quiet_pause_and_exact_sample_format_parity(self):
        pcm = np.full(CHUNK_SAMPLES + 1, 10000, dtype="<i2")
        pcm[19 * RATE:20 * RATE] = 0  # Outside the search window.
        pcm[21 * RATE:22 * RATE] = 0
        pcm[23 * RATE:24 * RATE] = 0
        pcm[248 * RATE // 10:249 * RATE // 10] = 0  # One quiet frame is insufficient.
        pcm_f32 = (pcm.astype("<f4") / 32768).tobytes()
        expected = 24 * RATE - RATE // 10
        self.assertEqual(pick_chunk_end_samples(pcm.tobytes(), sample_width=2), expected)
        self.assertEqual(pick_chunk_end_samples(pcm_f32, sample_width=4), expected)
        self.assertEqual(len(split_pcm_chunks(pcm_f32)[0]) // 4, expected)

    def test_silence_splits_at_latest_quiet_midpoint(self):
        expected = CHUNK_SAMPLES - RATE // 10
        for width in (2, 4):
            with self.subTest(width=width):
                pcm = bytes((CHUNK_SAMPLES + 1) * width)
                self.assertEqual(pick_chunk_end_samples(pcm, sample_width=width), expected)

    def test_cues_deduplicate_until_neutral_and_mixed_language_spacing(self):
        segments = [("轻声", "Alpha"), ("轻声", "2"), ("轻声", "Beta"),
                    ("正常", "中文"), ("", "相连"), ("轻声", "再来")]
        self.assertEqual(format_segments(segments), "[轻声] Alpha 2 Beta中文相连 [轻声] 再来")

    def test_context_is_plain_bounded_and_prefers_clean_boundaries(self):
        self.assertEqual(trim_context_text("\n[轻声] Alpha   [笑] Beta \t"), "Alpha Beta")
        for boundary in ("。", " "):
            with self.subTest(boundary=boundary):
                tail = "乙" * 90
                text = "甲" * 25 + boundary + tail
                self.assertEqual(trim_context_text(text), tail)
                self.assertEqual(build_context_hint([("轻声", text)]), tail)
        self.assertEqual(build_context_hint([("轻声", "Alpha"), ("笑", "[喘气] Beta")]), "Alpha Beta")
        self.assertEqual(trim_context_text("甲" * 120), "甲" * 100)
        self.assertEqual(build_context_hint([("", "甲" * 120)]), "甲" * 100)


class BargeEvidenceTests(unittest.TestCase):
    def test_filler_word_boundaries(self):
        for phrase in ("uh,um", "嗯,uh...um", "UM，oh", "uh[轻声]um", "uh～um"):
            self.assertTrue(is_filler_only(phrase), phrase)
        for phrase in ("uh,yeah", "uh-huh", "um,stop", "嗯，等等", "uh...understood", "……"):
            self.assertFalse(is_filler_only(phrase), phrase)
        self.assertEqual(normalize("uh,um"), "uhum")

    def test_filler_must_cover_the_entire_utterance(self):
        for text in ("嗯", "啊？", "哦～", "唉……", "哎", "嗯哼嗯哼", "［轻声］嗯，[犹豫] 啊。",
                     "哇！", "ＵＭ, hmm...", "呃 oh"):
            self.assertTrue(is_filler_only(text), text)
        for text in ("", "……", "好", "对", "行", "嗯，对啊", "好呀", "啊，不", "停", "嗯，等等",
                     "哦，几点了？", "嗯，帮我查一下", "Voice", "yeah", "yep", "ahoy", "um stop"):
            self.assertFalse(is_filler_only(text), text)

    def test_rule_order(self):
        cases = (
            ("[轻声] ＹＯＵ are a helpful assistant!", False, 2000, "PENDING", ""),
            ("you are a helpful assis", False, 2000, "PENDING", ""),
            ("thank y", False, 1200, "PENDING", ""),
            ("[轻声] …", True, 0, "DISMISS", "noise"),
            ("", False, 5900, "PENDING", ""),
            ("嗯噢诶对 uh yeah", True, 800, "DISMISS", "backchannel"),
            ("呃对", False, 600, "PENDING", ""),
            ("嗯，ＵＭ 等一下", False, 500, "COMMIT", "keyword"),
            ("yeah, HOLD ON", False, 100, "COMMIT", "keyword"),
            ("今天几点", False, 150, "COMMIT", "content"),
            ("今早 two things", False, 150, "COMMIT", "content"),
            ("几点了", True, 200, "COMMIT", "short_content"),
            ("turn left", True, 200, "COMMIT", "short_content"),
            ("那", True, 200, "COMMIT", "lead_in"),
            ("等", True, 200, "COMMIT", "lead_in"),
            ("不", True, 200, "COMMIT", "lead_in"),
            ("喂", True, 200, "COMMIT", "lead_in"),
            ("好", True, 200, "DISMISS", "weak_single"),
            ("now", True, 200, "DISMISS", "weak_single"),
            ("那", False, 1000, "PENDING", ""),
            ("今天", False, 959, "PENDING", ""),
            ("今天", False, 960, "COMMIT", "deadline_content"),
        )
        for phrase in HALLUCINATIONS:
            self.assertEqual(classify(phrase, ended=False, elapsed_ms=1000, speech_ms=500), ("PENDING", ""))
            self.assertEqual(classify(phrase, ended=True, elapsed_ms=1000, speech_ms=500),
                             ("DISMISS", "hallucination"))
        for phrase, ended, elapsed, result, reason in cases:
            with self.subTest(phrase=phrase, ended=ended, elapsed=elapsed):
                self.assertEqual(classify(phrase, ended=ended, elapsed_ms=elapsed, speech_ms=900), (result, reason))
        self.assertEqual(normalize("[喜悦] ＹＯＵ are a helpful！"), "you are a helpful")
        self.assertFalse(is_hallucination("Thank you for waiting."))

    def test_pcm_fallback_requires_sustained_speech(self):
        for speech, ended, result in ((299, False, "PENDING"), (299, True, "DISMISS"), (300, False, "COMMIT")):
            self.assertEqual(classify("", ended=ended, elapsed_ms=960, speech_ms=speech, streaming=False).decision,
                             result)
