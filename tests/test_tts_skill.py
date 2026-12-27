"""Regression tests for modular TTS protocols, native Skills, Companion routing and VoiceCtl."""
import asyncio
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QSettings

from turn_fixtures import FakeDriver, FakeTTS, RecordingOutput, SessionController, VOICE, eventually
from tools import check_plugin
from voice import plugins
from voice.breeze import Breeze
from voice.breeze_protocol import BREEZE_CHAT_DELIVERY, BREEZE_CHAT_TONES, BREEZE_PROTOCOL, BREEZE_SKILL_PATH
from voice.engines import Engines, Speech
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, StreamEvent, TurnEnvelope
from voice.onnx_models import Vits
from voice.settings_cli import main as cli_main
from voice.speech_pacing import SentencePause
from voice.tts_skill import (
    CueReaction,
    PLAIN_PROTOCOL,
    TTS_SKILL_PREFIX,
    TTSProtocol,
    TTSSkill,
    custom_skill,
    handle_recall_topic,
    inline_guidance,
    protocol_for,
    skill_for,
    skill_key,
    tool_guidance,
)
from voice.voice_protocol import CONTINUOUS_DELIVERY_CONTEXT, VoiceProtocolParser, plan_chat_pieces
from voice.windows import SystemVoice

try:
    from companion_fixtures import DISCORD, READING, TECH, VOICE as VOICE_CHANNEL, SessionTest
    from voice_companion.daily_output import Dialogue, daily_opening, daily_reply
except unittest.SkipTest as error:
    # The standalone parser, plugin and CLI checks do not need Companion.
    COMPANION_SKIP = str(error)
    SessionTest = unittest.IsolatedAsyncioTestCase
else:
    COMPANION_SKIP = ""

MING_CUES = (
    "[Breathing]", "[Cough]", "[Sigh]", "[Laughter]", "[Uhm]",
    "[Surprise-ah]", "[Surprise-oh]", "[Dissatisfaction-hnn]",
    "[Confirmation-en]", "[Question-ei]", "[Question-ah]",
    "[Question-en]", "[Question-oh]", "[Question-huh]",
)

MING_SKILL_BODY = (
    "# Ming-3.0-tts-tiny 原生语音表达 Skill\n\n"
    "使用 `<!-- tone: 风格描述 -->` 或 `<!-- tone: 风格描述 | 2 -->` 控制语气，"
    "使用 `<!-- cue: [Sigh] -->`、`<!-- cue: [Laughter] -->` 等 14 种原生标签。\n"
)

MING_COMPACT = (
    "[语音合成：Ming-3.0-tts-tiny。明显语气变化加 <!-- tone: 简短描述 -->，"
    "副语言用 <!-- cue: [Sigh] --> / <!-- cue: [Laughter] --> 等 14 种原生标签。]"
)


class FakeMingTTS:
    """Synthetic Ming-3.0-tts-tiny plugin declaring native protocol and Skill."""

    def __init__(self):
        self.received = []

    @staticmethod
    def tts_protocol():
        return {
            "id": "ming-tiny",
            "label": "Ming-3.0-tts-tiny",
            "direction_mode": "free",
            "max_direction_chars": 160,
            "max_tone_sentences": 2,
            "cues": list(MING_CUES),
            "cue_modifiers": ["[Whisper]"],
            "inline_cues": True,
            "compact_prompt": MING_COMPACT,
        }

    @staticmethod
    def tts_skill():
        return MING_SKILL_BODY

    async def stream_turn(self, turn, first, rest, *, direction=None):
        offset = 0
        index = 0
        piece = first
        while piece is not None:
            self.received.append((piece.text, piece.direction, piece.cue_seed, piece.pace_long_sigh))
            started = SpeechPiece(piece.text, core_point=piece.core_point, index=index,
                                  start_byte=offset, direction=piece.direction)
            yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=started)
            pcm = b"\x00\x20" * 2400
            offset += len(pcm)
            yield StreamEvent.for_turn(turn, EventKind.PCM, piece=started, pcm=pcm)
            yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE,
                                       piece=SpeechPiece(piece.text, index=index, start_byte=started.start_byte,
                                                         end_byte=offset, direction=piece.direction))
            index += 1
            piece = await anext(rest, None)
        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

    async def cancel_and_retire(self, gen_id):
        return True

    async def close(self):
        pass


class LegacyPlainTTS:
    """Legacy v1 TTS plugin with no tts_protocol() or tts_skill()."""

    def synthesize(self, text, *, volume=100, rate=0):
        return b""


class ProtocolNeutralityTests(unittest.TestCase):
    def test_plain_protocol_strips_expressive_markup_without_breeze_defaults(self):
        parser = VoiceProtocolParser()
        raw = (
            "<!-- tone: 低落 2 -->第一句。<!-- cue: [调侃笑] --><!-- cue: [Sigh] -->"
            "<!-- direction: 温柔一点 -->保留 [INFO] 和 items[0]。"
        )
        chunks = [parser.feed(c) for c in raw] + [parser.finish()]
        visible = "".join(c.visible for c in chunks)
        pieces = [p for c in chunks for p in c.pieces]
        self.assertEqual(visible, "第一句。保留 [INFO] 和 items[0]。")
        self.assertEqual(pieces, [SpeechPiece("第一句。保留 [INFO] 和 items[0]。", direction=None)])
        self.assertIsNone(pieces[0].cue_seed)
        self.assertFalse(pieces[0].pace_long_sigh)
        self.assertEqual(inline_guidance(PLAIN_PROTOCOL, None), "")

    def test_builtin_engines_declare_expected_protocols_and_skills(self):
        breeze_proto = protocol_for(Breeze(), name="breeze", label="Breeze TTS 2")
        breeze_skill = skill_for(Breeze(), name="breeze", label="Breeze TTS 2", strict=True)
        self.assertEqual(breeze_proto, BREEZE_PROTOCOL)
        self.assertIsNotNone(breeze_skill)
        self.assertTrue(BREEZE_SKILL_PATH.is_file())
        self.assertIn("Breeze TTS 2", breeze_skill.body)
        self.assertEqual(len(breeze_skill.revision), 12)

        for cls, name in ((SystemVoice, "windows"), (Vits, "vits"), (LegacyPlainTTS, "legacy")):
            proto = protocol_for(cls(), name=name, label=name)
            self.assertEqual(proto.direction_mode, "none")
            self.assertFalse(proto.has_expressive_controls())
            self.assertIsNone(skill_for(cls(), name=name, label=name, strict=True))
            self.assertEqual(inline_guidance(proto, None), "")

    def test_ming_native_protocol_passes_all_14_cues_and_free_directions_without_translation(self):
        proto = protocol_for(FakeMingTTS(), name="ming-tiny", label="Ming-3.0-tts-tiny")
        self.assertEqual(proto.direction_mode, "free")
        self.assertIsNone(proto.default_direction)
        self.assertEqual(len(proto.cues), 14)

        for tag in MING_CUES:
            with self.subTest(tag=tag):
                parser = VoiceProtocolParser(protocol=proto)
                raw = f"先说一句，<!-- cue: {tag} -->继续聊。"
                out = [parser.feed(c) for c in raw] + [parser.finish()]
                self.assertEqual("".join(d.visible for d in out), "先说一句，继续聊。")
                spoken = [p for d in out for p in d.pieces]
                self.assertEqual(spoken, [SpeechPiece(f"先说一句， {tag} 继续聊。", direction=None)])
                self.assertIsNone(spoken[0].cue_seed)
                self.assertFalse(spoken[0].pace_long_sigh)

        # Case normalization to canonical Ming spelling, and rejection of Breeze-only aliases.
        raw = (
            "<!-- tone: 温柔、舒缓地安慰对方 -->没关系的。"
            "<!-- direction: 先认真一点，后半句带笑 | 2 -->我刚才真担心你。<!-- cue: [sigh] -->不过现在没事了。"
            "<!-- cue: [调侃笑] --><!-- cue: [笑] --><!-- tone: 2 | 轻快地接话 -->走吧！我们出发。正常聊。"
        )
        for chunks in ([raw], list(raw)):
            parser = VoiceProtocolParser(protocol=proto)
            out = [parser.feed(c) for c in chunks] + [parser.finish()]
            self.assertEqual(
                "".join(d.visible for d in out),
                "没关系的。我刚才真担心你。不过现在没事了。走吧！我们出发。正常聊。",
            )
            pieces = [p for d in out for p in d.pieces]
            self.assertEqual(
                pieces,
                [
                    SpeechPiece("没关系的。", direction="温柔、舒缓地安慰对方"),
                    SpeechPiece("我刚才真担心你。 [Sigh] 不过现在没事了。", direction="先认真一点，后半句带笑"),
                    SpeechPiece("走吧！我们出发。", direction="轻快地接话"),
                    SpeechPiece("正常聊。", direction=None),
                ],
            )
            self.assertFalse(any("……" in p.text for p in pieces))

    def test_free_direction_validation_rejects_malformed_or_oversized_tones(self):
        proto = protocol_for(FakeMingTTS(), name="ming-tiny")
        for bad in (
            "<!-- tone:  -->",
            "<!-- tone: 第一行\n第二行 -->",
            "<!-- tone: 含<tag> -->",
            "<!-- tone: 超出句数 | 9 -->",
            "<!-- tone: 无效分隔 | 不是数字 -->",
            "<!-- tone: 温柔 | ² -->",
            "<!-- tone: ² | 温柔 -->",
            f"<!-- tone: 温柔 | {'1' * 5000} -->",
            f"<!-- tone: {'1' * 5000} | 温柔 -->",
            "<!-- tone: " + "长" * 161 + " -->",
        ):
            with self.subTest(bad=bad):
                pieces, muted = plan_chat_pieces(bad + "正常回复。", protocol=proto)
                self.assertFalse(muted)
                self.assertEqual(pieces, [SpeechPiece("正常回复。", direction=None)])
                if not COMPANION_SKIP:
                    self.assertEqual(daily_reply(bad + "正常回复。", None, protocol=proto), bad + "正常回复。")

    def test_breeze_presets_accept_direction_alias(self):
        raw = "<!-- direction: 低落 -->有点累。恢复正常。<!-- direction: 自然 2 | 尾音放轻 -->好吧。明天见。"
        pieces, muted = plan_chat_pieces(raw, protocol=BREEZE_PROTOCOL)
        self.assertFalse(muted)
        self.assertEqual(pieces, [
            SpeechPiece("有点累。", direction=BREEZE_CHAT_TONES["低落"]),
            SpeechPiece("恢复正常。", direction=BREEZE_CHAT_DELIVERY),
            SpeechPiece("好吧。明天见。", direction=BREEZE_CHAT_DELIVERY + "尾音放轻。"),
        ])

    def test_undeclared_cue_does_not_alter_streaming_segmentation(self):
        first = "今天天气真的特别好啊。"
        second = "我们待会儿一起出去散散步吧。"
        base = VoiceProtocolParser(protocol=PLAIN_PROTOCOL)
        base_pieces = [p.text for p in (*base.feed(first + second, stream_target=30).pieces, *base.finish().pieces)]
        with_cue = VoiceProtocolParser(protocol=PLAIN_PROTOCOL)
        cue_pieces = [
            p.text for p in (*with_cue.feed(first + "<!-- cue: [Sigh] -->" + second, stream_target=30).pieces,
                             *with_cue.finish().pieces)
        ]
        self.assertEqual(len(base_pieces), 2)
        self.assertEqual(cue_pieces, base_pieces)

        # Unsupported cue under Breeze also must not hold the previous sentence, even across split deltas.
        breeze_parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
        breeze_pieces = [
            p.text for p in (*breeze_parser.feed(first + "<!-- cue: [Sigh] -->" + second, stream_target=30).pieces,
                             *breeze_parser.finish().pieces)
        ]
        self.assertEqual(breeze_pieces, base_pieces)

        split_parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
        split_out = [
            *split_parser.feed(first + "<!-- cue: ", stream_target=30).pieces,
            *split_parser.feed("[bad] -->" + second, stream_target=30).pieces,
            *split_parser.finish().pieces,
        ]
        self.assertEqual([p.text for p in split_out], base_pieces)

        # Valid cue split across deltas still pairs identically to single-chunk input.
        valid_single = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
        valid_expected = [
            p.text for p in (*valid_single.feed(first + "<!-- cue: [笑] -->" + second, stream_target=30).pieces,
                             *valid_single.finish().pieces)
        ]
        valid_split = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
        valid_actual = [
            p.text for p in (
                *valid_split.feed(first + "<!-- cue: ", stream_target=30).pieces,
                *valid_split.feed("[笑] -->" + second, stream_target=30).pieces,
                *valid_split.finish().pieces,
            )
        ]
        # Valid and invalid cues with spaces/tabs are chunk-invariant across EVERY split position.
        for raw, expected in (
            (first + " <!-- cue: [笑] -->" + second, valid_expected),
            (first + "\t<!-- cue: [笑] -->" + second, valid_expected),
            (first + " <!-- cue: [bad] -->" + second, base_pieces),
            (first + "\t<!-- cue: [bad] -->" + second, base_pieces),
        ):
            for split_at in range(len(raw) + 1):
                with self.subTest(raw=raw, split_at=split_at):
                    p = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
                    got = [
                        item.text for item in (
                            *p.feed(raw[:split_at], stream_target=30).pieces,
                            *p.feed(raw[split_at:], stream_target=30).pieces,
                            *p.finish().pieces,
                        )
                    ]
                    self.assertEqual(got, expected)

    def test_sentence_pause_respects_engine_declared_cues_and_modifiers(self):
        ming_proto = protocol_for(FakeMingTTS(), name="ming-tiny")
        for cue in ("[Sigh]", "[Laughter]", "[Breathing]", "[Uhm]", "[Question-huh]"):
            pause = SentencePause(protocol=ming_proto)
            pause.process(np.r_[1., np.zeros(20)])
            self.assertEqual(pause.between("好了。", f"{cue} 再聊。", 1000), 60, cue)
        # Breeze cue should NOT trigger event join under Ming protocol.
        pause = SentencePause(protocol=ming_proto)
        pause.process(np.r_[1., np.zeros(20)])
        self.assertEqual(pause.between("好了。", "[笑] 再聊。", 1000), 250)
        # Plain protocol never shortens pauses for any bracketed text.
        plain_pause = SentencePause(protocol=PLAIN_PROTOCOL)
        plain_pause.process(np.r_[1., np.zeros(20)])
        self.assertEqual(plain_pause.between("好了。", "[Sigh] 再聊。", 1000), 250)

    @unittest.skipIf(COMPANION_SKIP, COMPANION_SKIP)
    def test_daily_output_streams_ming_markup_and_blocks_split_receipts(self):
        proto = protocol_for(FakeMingTTS(), name="ming-tiny")
        raw = "<!-- tone: 轻柔带笑 | 2 -->你看那边。<!-- cue: [Laughter] -->真好看。海面起风了。船"
        for size in (1, 5, len(raw)):
            dialogue = Dialogue(spoken=True, protocol=proto)
            parser = VoiceProtocolParser(protocol=proto)
            pieces = []
            for i in range(0, len(raw), size):
                delta = dialogue.feed(raw[i:i + size])
                if delta:
                    pieces.extend(parser.feed(delta, stream_target=30, reviewed=True).pieces)
            self.assertEqual(pieces, [
                SpeechPiece("你看那边。 [Laughter] 真好看。", direction="轻柔带笑"),
                SpeechPiece("海面起风了。", direction=None),
            ])
            self.assertEqual(dialogue.pending(), "船")
            self.assertEqual(dialogue.finish(), "船")

        # Forbidden claims split by Ming comments stay blocked, including hidden-comment fragments.
        self.assertFalse(daily_opening("游戏模<!-- tone: 轻柔一点 -->式已关闭。", protocol=proto))
        self.assertIn("没有确认", daily_reply("游戏模<!-- cue: [Sigh] -->式已关闭。", None, protocol=proto))
        self.assertEqual(
            daily_reply("我已保存，<!-- tone: 轻柔一点 -->店里五点关门。", None, protocol=proto),
            "<!-- tone: 轻柔一点 -->店里五点关门。",
        )
        for sample in (
            "我已经<!-- direction: 温柔 -->。保存好了。",
            "我已经<!-- tone: 温柔 -->。保存好了。",
            "我已经<!-- cue: [Sigh] -->。保存好了。",
        ):
            for size in (1, 5, len(sample)):
                with self.subTest(sample=sample, size=size):
                    dialogue = Dialogue(spoken=True, protocol=proto)
                    released = []
                    for i in range(0, len(sample), size):
                        part = dialogue.feed(sample[i:i + size])
                        if part:
                            released.append(part)
                        self.assertNotIn("我已经", dialogue.pending())
                    self.assertEqual(released, [])
                    self.assertIn("没有确认", dialogue.finish())
            self.assertEqual(daily_opening(sample, protocol=proto), "")
            self.assertIn("没有确认", daily_reply(sample, None, protocol=proto))
        self.assertEqual(daily_opening("<!-- direction: 温柔 -->。", protocol=proto), "")

        # Multi-sentence salvage drops orphaned fragment before a dropped claim sentence.
        multi = "我已经<!-- direction: 温柔 -->。保存好了。今天好。"
        for size in (1, 5, len(multi)):
            with self.subTest(multi=multi, size=size):
                dialogue = Dialogue(spoken=True, protocol=proto)
                out = "".join(dialogue.feed(multi[i:i + size]) for i in range(0, len(multi), size)) + dialogue.finish()
                self.assertEqual(out, "今天好。")
        self.assertEqual(daily_reply(multi, None, protocol=proto), "今天好。")


class PluginContractAndAutoDiscoveryTests(unittest.TestCase):
    def test_checker_accepts_breeze_windows_legacy_and_custom_tts_skill(self):
        breeze_report = check_plugin.check_contract("tts", "breeze")
        self.assertEqual(breeze_report["tts_protocol"]["direction_mode"], "presets")
        self.assertEqual(len(breeze_report["tts_skill_revision"]), 12)

        windows_report = check_plugin.check_contract("tts", "windows")
        self.assertEqual(windows_report["tts_protocol"]["direction_mode"], "none")
        self.assertNotIn("tts_skill_revision", windows_report)

        with patch.object(plugins, "load", return_value=LegacyPlainTTS()):
            legacy_report = check_plugin.check_contract("tts", "legacy-tts")
            self.assertEqual(legacy_report["tts_protocol"]["direction_mode"], "none")
            self.assertNotIn("tts_skill_revision", legacy_report)

        with patch.object(plugins, "load", return_value=FakeMingTTS()):
            ming_report = check_plugin.check_contract("tts", "ming-tiny")
            self.assertEqual(ming_report["tts_protocol"]["direction_mode"], "free")
            self.assertEqual(len(ming_report["tts_protocol"]["cues"]), 14)
            self.assertEqual(len(ming_report["tts_skill_revision"]), 12)

    def test_auto_discovers_sibling_skill_md_for_third_party_plugin(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "SKILL.md").write_text("# 第三方插件 Skill\n\n使用原生标签。\n", encoding="utf-8")
            (root / "synthetic_tts_pkg.py").write_text(
                "class CustomSpeaker:\n"
                "    @staticmethod\n"
                "    def tts_protocol():\n"
                "        return {'label': 'Synthetic', 'direction_mode': 'free', 'cues': ['[Hum]']}\n"
                "    def synthesize(self, text, *, volume=100, rate=0):\n"
                "        return b''\n",
                encoding="utf-8",
            )
            with patch.object(sys, "path", [str(root), *sys.path]):
                mod = importlib.import_module("synthetic_tts_pkg")
                self.addCleanup(sys.modules.pop, "synthetic_tts_pkg", None)
                speaker = mod.CustomSpeaker()
                skill = skill_for(speaker, name="synthetic", label="Synthetic", strict=True)
                self.assertIsNotNone(skill)
                self.assertEqual(skill.source, "file")
                self.assertIn("第三方插件 Skill", skill.body)

    def test_checker_rejects_invalid_protocol_or_oversized_skill(self):
        class BadMode(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return {"direction_mode": "invalid"}

        class BadProtocolObject(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return TTSProtocol(direction_mode="invalid")

        class BadCuePatternGlobalFlag(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return {"cue_pattern": r"(?i)\[sigh\]", "inline_cues": True}

        class BadCuePatternObjectGlobalFlag(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return TTSProtocol(cue_pattern=r"(?i)\[sigh\]", inline_cues=True)

        class BadInflectionGlobalFlag(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return {
                    "direction_mode": "presets",
                    "tone_presets": {"低落": "低落"},
                    "tone_inflection_pattern": r"(?i)[a-z]+",
                }

        class BadTonePresetsList(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return {"direction_mode": "presets", "tone_presets": []}

        class BadTightLeadingCue(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return TTSProtocol(tight_leading_cue=r"foo=>\2")

        class BadCueReaction(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return TTSProtocol(cue_reactions=(("[笑]", CueReaction(42)),))

        class NoneWithDefaultDirection(LegacyPlainTTS):
            @staticmethod
            def tts_protocol():
                return {"direction_mode": "none", "default_direction": "oops"}

        class OversizedSkill(LegacyPlainTTS):
            @staticmethod
            def tts_skill():
                return "x" * 70_000

        class ForgedOversizedSkillObject(LegacyPlainTTS):
            @staticmethod
            def tts_skill():
                return TTSSkill(engine="forged", label="Forged", revision="bogus", body="x" * 70_000, source="plugin")

        class ForgedRevisionSkillObject(LegacyPlainTTS):
            @staticmethod
            def tts_skill():
                return TTSSkill(engine="forged", label="Forged", revision="bogus", body="# Valid Skill\n", source="plugin")

        class AsyncProtocol(LegacyPlainTTS):
            @staticmethod
            async def tts_protocol():
                return {}

        for bad_cls, err in (
            (BadMode, ValueError),
            (BadProtocolObject, ValueError),
            (BadCuePatternGlobalFlag, Exception),
            (BadCuePatternObjectGlobalFlag, Exception),
            (BadInflectionGlobalFlag, Exception),
            (BadTonePresetsList, ValueError),
            (BadTightLeadingCue, Exception),
            (BadCueReaction, ValueError),
            (NoneWithDefaultDirection, ValueError),
            (OversizedSkill, ValueError),
            (ForgedOversizedSkillObject, ValueError),
            (AsyncProtocol, TypeError),
        ):
            with self.subTest(cls=bad_cls.__name__), patch.object(plugins, "load", return_value=bad_cls()):
                with self.assertRaises(err):
                    check_plugin.check_contract("tts", "bad-tts")

        # Valid TTSSkill objects always recompute revision from content hash rather than trusting caller input.
        recomputed = skill_for(ForgedRevisionSkillObject(), name="forged", label="Forged", strict=True)
        self.assertIsNotNone(recomputed)
        self.assertNotEqual(recomputed.revision, "bogus")
        self.assertEqual(len(recomputed.revision), 12)


class ControllerDynamicRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_document_overrides_compact_prompt_only_for_its_spoken_engine(self):
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        speech = Speech(bank, FakeMingTTS(), lambda: 1., name="ming-tiny")
        body = "# 自定义\n" + "一" * 2500 + "结尾也要生效"
        speech.set_skill("ming-tiny", body)
        driver = FakeDriver(["答复。"], ["仅文字。"])
        output = RecordingOutput()
        sink = PlaybackSink.DISCORD
        controller = SessionController(asr=lambda _: asyncio.sleep(0, result=""), drivers={"casual": driver},
                                       tts=speech, output=output,
                                       text_sink=lambda: sink)
        self.addAsyncCleanup(controller.close)
        turn = await controller.submit_text("casual", "你好")
        await eventually(lambda: any(c[0] == "drain" for c in output.calls))
        self.assertIn(body, driver.calls[0][2])
        self.assertNotIn(MING_COMPACT, driver.calls[0][2])
        await controller.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE))
        await eventually(lambda: controller.active_turn is None)
        sink = PlaybackSink.NONE
        await controller.submit_text("casual", "不读")
        await eventually(lambda: len(driver.calls) == 2)
        self.assertNotIn(body, driver.calls[1][2] or "")
        speech.engine, speech.engine_name = SystemVoice(), "windows"
        self.assertIsNone(speech.skill)
        speech.set_skill("windows", "使用短句")
        self.assertIn("只用自然文本", inline_guidance(speech.protocol, speech.skill))
        self.assertFalse(speech.protocol.has_expressive_controls())

    async def test_controller_injects_only_active_engine_prompt_and_routes_native_ming(self):
        # 1. Plain engine (no tts_protocol): zero Breeze prompt injected.
        plain_driver = FakeDriver(["普通回复。"])
        plain_ctrl = SessionController(
            asr=lambda _: asyncio.sleep(0, result="你好"),
            drivers={"casual": plain_driver},
            tts=FakeTTS(),
            output=RecordingOutput(),
            text_sink=lambda: PlaybackSink.DISCORD,
        )
        self.addAsyncCleanup(plain_ctrl.close)
        turn = await plain_ctrl.submit_text("casual", "你好")
        await eventually(lambda: bool(plain_driver.calls))
        self.assertEqual(plain_driver.calls[0][2], None)  # no Breeze prompt!
        await plain_ctrl.stop(turn_id=turn.turn_id, gen_id=turn.playback_gen_id)

        # 2. Ming engine: injects Ming compact prompt and passes native tags & direction untouched.
        ming_engine = FakeMingTTS()
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        speech = Speech(bank, ming_engine, lambda: 1.0, name="ming-tiny")
        ming_driver = FakeDriver([
            "<!-- tone: 轻柔带笑 | 2 -->好吧。<!-- cue: [Sigh] -->明天再说。",
            "<!-- cue: [Laughter] -->走吧！",
        ])
        out = RecordingOutput()
        ming_ctrl = SessionController(
            asr=lambda _: asyncio.sleep(0, result="试一下"),
            drivers={"casual": ming_driver},
            tts=speech,
            output=out,
            text_sink=lambda: PlaybackSink.DISCORD,
        )
        self.addAsyncCleanup(ming_ctrl.close)
        turn = await ming_ctrl.submit_text("casual", "试一下")
        await eventually(lambda: any(call[0] == "drain" for call in out.calls))
        await ming_ctrl.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE))
        await eventually(lambda: ming_ctrl.active_turn is None)

        prompt = ming_driver.calls[0][2]
        self.assertIn("Ming-3.0-tts-tiny", prompt)
        self.assertNotIn("调侃笑", prompt)
        self.assertNotIn(CONTINUOUS_DELIVERY_CONTEXT, prompt)
        visible = "".join(c[2] for c in out.calls if c[0] == "text")
        self.assertEqual(visible, "好吧。明天再说。走吧！")
        self.assertEqual(ming_engine.received, [
            ("好吧。 [Sigh] 明天再说。", "轻柔带笑", None, False),
            ("[Laughter] 走吧！", None, None, False),
        ])

    async def test_plain_engine_drops_speak_notice_direction_and_recovers_after_cancel(self):
        plain_tts = FakeTTS()
        out = RecordingOutput()
        ctrl = SessionController(
            asr=lambda _: asyncio.sleep(0, result="你好"),
            drivers={"casual": FakeDriver(["收到。"])},
            tts=plain_tts,
            output=out,
            text_sink=lambda: PlaybackSink.DISCORD,
        )
        self.addAsyncCleanup(ctrl.close)
        notice = await ctrl.speak_notice("喝点水吧。", "轻柔地提醒。")
        self.assertIsNotNone(notice)
        await eventually(lambda: any(c[0] == "drain" for c in out.calls))
        self.assertIsNone(plain_tts.streams[0][2])
        await ctrl.handle_event(StreamEvent.for_turn(notice, EventKind.PLAYBACK_DONE))
        await eventually(lambda: ctrl.active_turn is None)

        # Cancel an in-flight Ming turn, switch to Breeze, and verify clean recovery with new protocol.
        gate = asyncio.Event()
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        ming = FakeMingTTS()
        breeze = FakeBreezeTTS()
        speech = Speech(bank, ming, lambda: 1.0, name="ming-tiny")
        driver = FakeDriver(
            ["<!-- tone: 轻柔带笑 -->第一句。", gate],
            ["<!-- tone: 轻快 -->切回来了。"],
        )
        out2 = RecordingOutput()
        ctrl2 = SessionController(
            asr=lambda _: asyncio.sleep(0, result="你好"),
            drivers={"casual": driver},
            tts=speech,
            output=out2,
            text_sink=lambda: PlaybackSink.DISCORD,
        )
        self.addAsyncCleanup(ctrl2.close)
        first_turn = await ctrl2.submit_text("casual", "先用 Ming")
        await eventually(lambda: bool(ming.received))
        self.assertTrue(await ctrl2.stop(turn_id=first_turn.turn_id, gen_id=first_turn.playback_gen_id))
        speech.engine = breeze
        speech.engine_name = "breeze"
        second_turn = await ctrl2.submit_text("casual", "现在换 Breeze")
        await eventually(lambda: any(c[0] == "drain" and c[1] == second_turn for c in out2.calls))
        await ctrl2.handle_event(StreamEvent.for_turn(second_turn, EventKind.PLAYBACK_DONE))
        await eventually(lambda: ctrl2.active_turn is None)
        self.assertIn("<!-- tone: 低落 2 -->", driver.calls[-1][2])
        self.assertNotIn("Ming-3.0-tts-tiny", driver.calls[-1][2])


class FakeBreezeTTS(Breeze):
    async def stream_turn(self, turn, first, rest, *, direction=None):
        items = [first]
        async for item in rest:
            items.append(item)
        offset = 0
        for index, piece in enumerate(items):
            started = SpeechPiece(piece.text, index=index, start_byte=offset, direction=piece.direction)
            yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=started)
            pcm = b"\x00\x20" * 2400
            offset += len(pcm)
            yield StreamEvent.for_turn(turn, EventKind.PCM, piece=started, pcm=pcm)
            yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE,
                                       piece=SpeechPiece(piece.text, index=index, start_byte=started.start_byte,
                                                         end_byte=offset, direction=piece.direction))
        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

    async def cancel_and_retire(self, gen_id):
        return True

    async def close(self):
        pass


class FakePlainTTS(SystemVoice):
    async def stream_turn(self, turn, first, rest, *, direction=None):
        items = [first]
        async for item in rest:
            items.append(item)
        offset = 0
        for index, piece in enumerate(items):
            started = SpeechPiece(piece.text, index=index, start_byte=offset, direction=piece.direction)
            yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=started)
            pcm = b"\x00\x20" * 2400
            offset += len(pcm)
            yield StreamEvent.for_turn(turn, EventKind.PCM, piece=started, pcm=pcm)
            yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE,
                                       piece=SpeechPiece(piece.text, index=index, start_byte=started.start_byte,
                                                         end_byte=offset, direction=piece.direction))
        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

    async def cancel_and_retire(self, gen_id):
        return True

    async def close(self):
        pass


@unittest.skipIf(COMPANION_SKIP, COMPANION_SKIP)
class CompanionDynamicSkillTests(SessionTest):
    async def test_profile_skill_updates_next_turn_without_changing_inflight_tool_results(self):
        await self.connect(discord=dict(DISCORD, mode="both", voice=VOICE_CHANNEL))
        self.transport.voice_enabled = self.transport.voice_active = self.bridge.can_play = True
        self.bridge.tts = self.bridge.speech.engine = FakeBreezeTTS()
        self.bridge.speech.engine_name = self.bridge.request["tts"]["name"] = "breeze"
        seen = []

        async def update(body, name="breeze"):
            await self.runtime.receive(dict(id=1, action="tts_skill", engine=name, body=body))

        async def step(turn, text, prompt, ctx):
            if not seen:
                await update("第二版")
                await update("无关", "other")
            seen.append(await ctx.tool("recall_context", {"topic": '语音：{"action":"skill"}'}))
            return "好。"

        self.step = step
        await update("第一版")
        for expected in ("第一版", "第二版"):
            await self.respond("本轮规则。")
            await self._finish_audio()
            self.assertEqual(seen[-1]["skill"], expected)
            self.assertEqual(seen[-1]["source"], "custom")
            self.assertIn(seen[-1]["revision"], self.calls[-1][2])
            self.assertNotIn(expected, self.calls[-1][2])
        await update(None)
        self.assertEqual(self.bridge.controller.active_tts_skill(), skill_for(self.bridge.tts, name="breeze",
                                                                              label="Breeze TTS 2"))

    async def _finish_audio(self):
        turn = self.bridge.controller.active_turn
        if turn is None:
            return
        async with asyncio.timeout(5):
            while self.bridge.controller.active_turn is not None:
                if not self.transport.sent.empty():
                    event = self.transport.sent.get_nowait()
                    if event["type"] == "end":
                        await self.transport.received.put(dict(type="drained", gen=event["gen"], ms=200))
                else:
                    if self.bridge.controller._active and self.bridge.controller._active.finished_audio:
                        await self.transport.received.put(
                            dict(type="drained", gen=turn.playback_gen_id, ms=200))
                    await asyncio.sleep(0.01)

    async def test_companion_uses_dynamic_index_and_on_demand_recall_context_across_engine_switches(self):
        await self.connect(discord=dict(DISCORD, mode="both", voice=VOICE_CHANNEL))
        self.transport.voice_enabled = self.transport.voice_active = True
        self.bridge.can_play = True
        breeze = FakeBreezeTTS()
        ming = FakeMingTTS()
        win = FakePlainTTS()
        self.bridge.tts = breeze
        self.bridge.speech.engine = breeze
        self.bridge.speech.engine_name = "breeze"

        seen = []

        async def step(turn, text, prompt, ctx):
            if ctx.tool:
                seen.append(await ctx.tool("recall_context", {"topic": TTS_SKILL_PREFIX + '{"action":"skill"}'}))
                rev = seen[-1].get("revision", "")
                if rev:
                    seen.append(await ctx.tool("recall_context", {
                        "topic": TTS_SKILL_PREFIX + json.dumps({"action": "skill", "known": rev}),
                    }))
            if self.bridge.speech.engine is ming:
                return "<!-- tone: 温柔放松地聊 | 2 -->没关系的。<!-- cue: [Sigh] -->明天再说。"
            return "<!-- tone: 轻快 -->收到了。"

        self.step = step
        # Turn 1: Breeze active -> prompt has compact index with revision, NOT full Breeze Skill body or legacy prompt.
        await self.respond("第一轮聊聊。")
        await self._finish_audio()
        first_prompt = self.calls[-1][2]
        breeze_rev = seen[0]["revision"]
        self.assertIn(breeze_rev, first_prompt)
        self.assertIn('recall_context(topic=\'语音：{"action":"skill"}\')', first_prompt)
        self.assertNotIn(CONTINUOUS_DELIVERY_CONTEXT, first_prompt)
        self.assertNotIn("## 2. 副语言声音", first_prompt)
        self.assertTrue(seen[0]["ok"] and seen[0]["has_skill"])
        self.assertIn("Breeze TTS 2", seen[0]["skill"])
        self.assertTrue(seen[1]["unchanged"])
        self.assertNotIn("skill", seen[1])

        # Turn 2: Switch TTS to Ming in the same session (no !new).
        sid = self.ws.journal.get_session(self.ext.binding.slot(self.ext.daily), "codex")
        self.assertTrue(sid)
        self.bridge.tts = ming
        self.bridge.speech.engine = ming
        self.bridge.speech.engine_name = "ming-tiny"
        out = await self.respond("现在换成 Ming 试试。")
        await self._finish_audio()
        second_prompt = self.calls[-1][2]
        self.assertEqual(self.calls[-1][3].prior, sid)  # same session preserved!
        ming_rev = seen[2]["revision"]
        self.assertNotEqual(ming_rev, breeze_rev)
        self.assertIn("Ming-3.0-tts-tiny", second_prompt)
        self.assertIn(ming_rev, second_prompt)
        self.assertNotIn("Breeze TTS 2", second_prompt)
        self.assertIn("[Laughter]", seen[2]["skill"])
        self.assertTrue(seen[3]["unchanged"])
        self.assertEqual(out["text"], "没关系的。明天再说。")
        self.assertEqual(ming.received, [("没关系的。 [Sigh] 明天再说。", "温柔放松地聊", None, False)])

        # Stale Breeze revision passed as known -> returns Ming Skill body!
        stale = handle_recall_topic(
            TTS_SKILL_PREFIX + json.dumps({"action": "skill", "known": breeze_rev}),
            protocol_for(ming, name="ming-tiny", label="Ming-3.0-tts-tiny"),
            skill_for(ming, name="ming-tiny", label="Ming-3.0-tts-tiny"),
        )
        self.assertNotIn("unchanged", stale)
        self.assertIn("skill", stale)

        # Turn 3: Switch to Windows SAPI -> zero extra TTS prompt tokens in Companion too.
        self.bridge.tts = win
        self.bridge.speech.engine = win
        self.bridge.speech.engine_name = "windows"
        await self.respond("换成系统语音。", READING)
        await self._finish_audio()
        third_prompt = self.calls[-1][2]
        self.assertNotIn("语音合成：", third_prompt)
        self.assertNotIn('语音：{"action":"skill"}', third_prompt)
        self.assertFalse(seen[-1]["has_skill"])
        self.assertIn("fallback", seen[-1])

        # Technical channel has no recall_context tool -> falls back to inline guidance for expressive TTS.
        self.bridge.tts = ming
        self.bridge.speech.engine = ming
        self.bridge.speech.engine_name = "ming-tiny"
        await self.respond("技术问题。", TECH)
        await self._finish_audio()
        tech_prompt = self.calls[-1][2]
        self.assertIn(MING_COMPACT, tech_prompt)
        self.assertNotIn("recall_context", tech_prompt)

    async def test_companion_falls_back_to_inline_guidance_for_toolless_agents_and_legacy_toolsets(self):
        class NonCodexCLI:
            def __init__(self, provider, calls):
                self.provider = provider
                self.calls = calls

            async def stream_context(self, turn, user_input, *, prompt=None, interaction=None):
                self.calls.append(prompt)
                yield "好的。"

        class LegacyReplyOnlyAgent:
            def __init__(self, calls):
                self.calls = calls

            async def reply(self, prompt):
                self.calls.append(prompt)
                return "收到。"

        await self.connect(discord=dict(DISCORD, mode="both", voice=VOICE_CHANNEL))
        self.transport.voice_enabled = self.transport.voice_active = True
        self.bridge.can_play = True
        ming = FakeMingTTS()
        self.bridge.tts = ming
        self.bridge.speech.engine = ming
        self.bridge.speech.engine_name = "ming-tiny"

        # 1. Non-Codex CLI providers (agy / claude / custom) do not execute dynamic tools -> inline fallback.
        for cli_provider in ("agy", "claude", "custom"):
            with self.subTest(provider=cli_provider):
                captured = []
                self.bridge.drivers[self.ext.daily].engine = NonCodexCLI(cli_provider, captured)
                await self.respond(f"测试 {cli_provider}")
                await self._finish_audio()
                self.assertEqual(len(captured), 1)
                self.assertIn(MING_COMPACT, captured[0])
                self.assertNotIn('语音：{"action":"skill"}', captured[0])

        # 2. Legacy v1 agent implementing only reply() -> inline fallback.
        legacy_captured = []
        self.bridge.drivers[self.ext.daily].engine = LegacyReplyOnlyAgent(legacy_captured)
        await self.respond("测试旧 Agent")
        await self._finish_audio()
        self.assertEqual(len(legacy_captured), 1)
        self.assertIn(MING_COMPACT, legacy_captured[0])
        self.assertNotIn('语音：{"action":"skill"}', legacy_captured[0])

        # 3. Resumed Codex session whose frozen tool_set omits recall_context -> inline fallback.
        await self.connect(discord=dict(DISCORD, mode="both", voice=VOICE_CHANNEL))
        self.transport.voice_enabled = self.transport.voice_active = True
        self.bridge.can_play = True
        self.bridge.tts = ming
        self.bridge.speech.engine = ming
        self.bridge.speech.engine_name = "ming-tiny"
        await self.respond("先建立会话。")
        await self._finish_audio()
        sid = self.ws.journal.get_session(self.ext.binding.slot(self.ext.daily), "codex")
        with self.ws.journal.connection as db:
            db.execute("UPDATE tool_sets SET names=? WHERE provider='codex' AND session_id=?",
                       (json.dumps(["life_memory"]), sid))
        await self.respond("旧工具集续聊。")
        await self._finish_audio()
        resumed_prompt = self.calls[-1][2]
        self.assertIn(MING_COMPACT, resumed_prompt)
        self.assertNotIn('语音：{"action":"skill"}', resumed_prompt)


class SkillQueryTests(unittest.TestCase):
    def test_invalid_tts_recall_topics_are_rejected(self):
        for bad in ("语音：{", '语音：[]', '语音：{"action":"read"}', '语音：{"action":"skill","path":"x"}',
                    '语音：{"action":"skill","known":123}'):
            with self.subTest(bad=bad):
                res = handle_recall_topic(bad, PLAIN_PROTOCOL, None)
                self.assertFalse(res["ok"])


class VoiceCtlTTSSkillTests(unittest.TestCase):
    def test_known_is_compared_after_profile_override_including_external_plugins(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = QSettings(str(Path(folder) / "test.ini"), QSettings.Format.IniFormat)
            settings.setValue("tts", "breeze")
            _, original = self._run_cli(settings, "tts-skill")
            for name in ("breeze", "example"):
                with patch("voice.settings_cli._inspect", return_value=original):
                    settings.setValue(skill_key(name), json.dumps("一个新规则"))
                    code, updated = self._run_cli(settings, "tts-skill", name, "--known", original["revision"])
                    self.assertEqual(code, 0)
                    self.assertEqual(updated["source"], "custom")
                    self.assertEqual(updated["skill"], "一个新规则")
                    self.assertEqual(updated["revision"], custom_skill(name, "一个新规则").revision)
                    _, unchanged = self._run_cli(settings, "tts-skill", name, "--known", updated["revision"])
                    self.assertTrue(unchanged["unchanged"])
                    self.assertNotIn("skill", unchanged)
                    settings.setValue(skill_key(name), "bad-json")
                    _, fallback = self._run_cli(settings, "tts-skill", name, "--known", updated["revision"])
                    self.assertIn("warning", fallback)
                    self.assertEqual(fallback["skill"], original["skill"])

    def _run_cli(self, settings, *argv):
        buf = bytearray()

        class _Out:
            def write(self, data):
                buf.extend(data)

            def flush(self):
                pass

        with patch.object(sys, "stdout", type("S", (), {"buffer": _Out()})()):
            code = cli_main(list(argv), settings=settings)
        return code, json.loads(buf.decode("utf-8"))

    def test_voicectl_tts_skill_reads_selected_and_explicit_engines(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = QSettings(str(Path(folder) / "voice.ini"), QSettings.Format.IniFormat)
            settings.setValue("tts", "breeze")

            code, data = self._run_cli(settings, "tts-skill")
            self.assertEqual(code, 0)
            self.assertTrue(data["ok"])
            self.assertEqual(data["engine"], "breeze")
            self.assertTrue(data["has_skill"])
            self.assertIn("Breeze TTS 2", data["skill"])
            rev = data["revision"]

            code, dedup = self._run_cli(settings, "tts-skill", "breeze", "--known", rev)
            self.assertEqual(code, 0)
            self.assertTrue(dedup["unchanged"])
            self.assertNotIn("skill", dedup)

            code, win = self._run_cli(settings, "tts-skill", "windows")
            self.assertEqual(code, 0)
            self.assertFalse(win["has_skill"])
            self.assertEqual(win["protocol"]["direction_mode"], "none")
