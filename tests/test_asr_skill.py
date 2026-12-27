"""Regression tests for modular ASR protocols, optional Skills, delta announcements and VoiceCtl."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PySide6.QtCore import QSettings
from zoneinfo import ZoneInfoNotFoundError

from tests.test_long_form_asr import speech_pcm
from tests.turn_fixtures import (
    CASUAL,
    ENGINEERING,
    FakeDriver,
    FakeTTS,
    RecordingOutput,
    SessionController,
    TurnJournal,
    VOICE,
    eventually,
)
from tools import check_plugin
from voice import plugins
from voice.agents import ChatAPI, CommandAgent
from voice.asr_chunks import RATE, build_context_hint, format_segments, tagged_remainder
from voice.asr_skill import (
    ASRProtocol,
    ASRSessionTracker,
    ASRSkill,
    ASR_SKILL_PREFIX,
    handle_recall_topic,
    protocol_for,
    protocol_from_dict,
    skill_for,
    skill_tool_response,
    validate_protocol,
)
from voice.controller import MAX_THINKING_CHARS, _ThinkingContext
from voice.discord_settings import asr_command_targets, asr_name, unique_asr_aliases
from voice.engines import Driver
from voice.extension_host import ExtensionHost, Incoming, Interaction
from voice.local_asr import CAPSWRITER_PROTOCOL, LocalRecognizer, OMNI_PROTOCOL
from voice.models import CaptureSource, EventKind, PlaybackSink, ProfileConfig, StreamEvent, TurnEnvelope, VoiceState
from voice.onnx_models import Transducer
from voice.qwen_asr import QwenRecognizer
from voice.settings_cli import execute as cli_execute, _parser as cli_parser
from voice.voice_protocol import VoiceControlResult, parse_voice_command


class SenseVoiceLikeASR:
    """Example third-party ASR with non-bracket native cues and custom chunk length."""

    @staticmethod
    def asr_protocol():
        return {
            "id": "sense-voice",
            "label": "SenseVoice Small",
            "produces_cues": True,
            "cue_format": "<|EMOTION|>",
            "cue_template": "<|{cue}|> ",
            "cue_pattern": r"<\|[^|>\r\n]+\|>",
            "neutral_cues": ["NEUTRAL", "neutral"],
            "chunk_seconds": 15,
            "aliases": ["sensevoice", "森斯语音"],
            "context_note": "语音由 SenseVoice 转译，句首 <|EMOTION|> 为模型识别出的情绪标签，并非用户输入。",
        }

    @staticmethod
    def asr_skill():
        return "# SenseVoice ASR Skill\n\n- `<|HAPPY|>` 表示开心\n- `<|SAD|>` 表示低落\n"

    def transcribe_chunk(self, pcm, context):
        return [("HAPPY", "今天挺顺利的")]


class LegacyPlainASR:
    """Legacy v1 ASR plugin implementing neither asr_protocol() nor asr_skill()."""

    def transcribe_chunk(self, pcm, context):
        return [("", "普通转写文字")]


class LegacyCueASR:
    """Legacy v1 ASR plugin returning cues without declaring asr_protocol()."""

    def transcribe_chunk(self, pcm, context):
        return [("低声", "悄悄说一句")]


class ASRProtocolUnitTests(unittest.TestCase):
    def test_builtin_engines_declare_expected_protocols_and_skills(self):
        omni = LocalRecognizer("omni_30b")
        omni_proto = protocol_for(omni, name="omni_30b", label="Qwen3-Omni-30B")
        omni_skill = skill_for(omni, name="omni_30b", label="Qwen3-Omni-30B", strict=True)
        self.assertTrue(omni_proto.produces_cues)
        self.assertTrue(omni_proto.declared)
        self.assertEqual(omni_proto.engine, "omni_30b")
        self.assertIn("并非用户亲手输入", omni_proto.context_note)
        self.assertIsNotNone(omni_skill)
        self.assertEqual(len(omni_skill.revision), 12)
        self.assertIn("Qwen3-Omni-30B", omni_skill.body)
        omni_dict = omni_proto.to_dict()
        self.assertIn("cue_pattern", omni_dict)
        self.assertIn("neutral_cues", omni_dict)

        for engine, name, expected_label in (
            (LocalRecognizer("capswriter"), "capswriter", "CapsWriter"),
            (QwenRecognizer(), "qwen3_asr", "Qwen3-ASR · 本地"),
            (Transducer(), "transducer", "Zipformer · Transducer"),
        ):
            with self.subTest(engine=name):
                proto = protocol_for(engine, name=name, label=expected_label)
                self.assertFalse(proto.produces_cues)
                self.assertTrue(proto.declared)
                self.assertEqual(proto.engine, name)
                self.assertIn("纯文本", proto.context_note)
                self.assertIsNone(skill_for(engine, name=name, label=expected_label, strict=True))

    def test_plain_protocol_preserves_literal_brackets_in_context_hint(self):
        # Declared plain-text protocols must never strip literal "[笑]" via Omni's whitelist.
        self.assertEqual(build_context_hint([("", "A[笑]B")], protocol=CAPSWRITER_PROTOCOL), "A[笑]B")
        qwen_proto = protocol_for(QwenRecognizer(), name="qwen3_asr")
        self.assertEqual(build_context_hint([("", "检查 [轻声] 和 [INFO]")], protocol=qwen_proto), "检查 [轻声] 和 [INFO]")
        # Omni protocol still strips its own cue pattern.
        self.assertEqual(build_context_hint([("轻声", "[轻声] Alpha [笑] Beta")], protocol=OMNI_PROTOCOL), "Alpha Beta")

    def test_custom_template_derives_cue_format_and_serializes_full_protocol(self):
        minimal = protocol_from_dict(
            {
                "id": "angle-asr",
                "label": "Angle ASR",
                "produces_cues": True,
                "cue_template": "<|{cue}|> ",
                "cue_pattern": r"<\|[^|>\r\n]+\|>",
                "neutral_cues": ["NONE"],
            }
        )
        self.assertEqual(minimal.effective_cue_format(), "<|...|>")
        self.assertIn("<|...|>", minimal.session_guidance())
        self.assertNotIn("[...]", minimal.session_guidance())
        self.assertIn("<|...|>", minimal.session_guidance(switched=True))
        serialized = minimal.to_dict()
        self.assertEqual(serialized["cue_format"], "<|...|>")
        self.assertEqual(serialized["cue_template"], "<|{cue}|> ")
        self.assertEqual(serialized["cue_pattern"], r"<\|[^|>\r\n]+\|>")
        self.assertEqual(serialized["neutral_cues"], ["NONE"])

    def test_legacy_and_custom_protocols_and_validation(self):
        legacy = protocol_for(LegacyPlainASR(), name="legacy-asr", label="Legacy ASR")
        self.assertFalse(legacy.declared)
        self.assertFalse(legacy.produces_cues)
        self.assertIn("未单独声明标注协议", legacy.session_guidance())
        self.assertIsNone(skill_for(LegacyPlainASR(), name="legacy-asr", strict=True))

        custom = protocol_for(SenseVoiceLikeASR(), name="sense-voice")
        custom_skill = skill_for(SenseVoiceLikeASR(), name="sense-voice", strict=True)
        self.assertTrue(custom.produces_cues)
        self.assertEqual(custom.chunk_seconds, 15)
        self.assertEqual(custom.chunk_samples(), 15 * RATE)
        self.assertEqual(
            format_segments([("NEUTRAL", "开头，"), ("HAPPY", "太好了")], protocol=custom),
            "开头， <|HAPPY|> 太好了",
        )
        self.assertEqual(
            build_context_hint([("HAPPY", "<|SAD|> 前文内容")], protocol=custom),
            "前文内容",
        )
        self.assertEqual(
            tagged_remainder([("HAPPY", "切到高思考，"), ("SAD", "帮我看一下")], "帮我看一下", protocol=custom),
            "<|SAD|> 帮我看一下",
        )
        self.assertIsNotNone(custom_skill)
        self.assertIn("SenseVoice", custom_skill.body)

        # Plain declared protocol suppresses any accidental non-empty cue.
        plain = protocol_for(QwenRecognizer(), name="qwen3_asr")
        self.assertEqual(format_segments([("轻笑", "只保留正文")], protocol=plain), "只保留正文")
        # Legacy undeclared protocol preserves cues for backward compatibility.
        self.assertEqual(format_segments([("低声", "保留旧插件语气")], protocol=legacy), "[低声] 保留旧插件语气")

        for bad in (
            {"produces_cues": "yes"},
            {"cue_template": "no-placeholder"},
            {"cue_template": "[{cue}]\n"},
            {"cue_pattern": "[unclosed"},
            {"chunk_seconds": 1},
            {"chunk_seconds": 500},
            {"max_cue_chars": 0},
            {"aliases": [""]},
            {"context_note": "x" * 2001},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                protocol_from_dict(bad)

        class AsyncProtocolASR:
            async def asr_protocol(self):
                return {}

        with self.assertRaises(TypeError):
            protocol_for(AsyncProtocolASR())

    def test_recall_topic_and_known_dedup(self):
        proto = OMNI_PROTOCOL
        skill = skill_for(LocalRecognizer("omni_30b"), name="omni_30b", strict=True)
        first = handle_recall_topic(ASR_SKILL_PREFIX + '{"action":"skill"}', proto, skill)
        self.assertTrue(first["ok"])
        self.assertEqual(first["engine"], "omni_30b")
        self.assertIn("skill", first)
        self.assertEqual(first["revision"], skill.revision)
        self.assertNotIn("next_engine", first)

        switched = handle_recall_topic(
            ASR_SKILL_PREFIX + '{"action":"skill"}',
            proto,
            skill,
            next_protocol=CAPSWRITER_PROTOCOL,
        )
        self.assertEqual(switched["engine"], "omni_30b")
        self.assertEqual(switched["next_engine"], "capswriter")

        same = handle_recall_topic(
            ASR_SKILL_PREFIX + f'{{"action":"skill","known":"{skill.revision}"}}',
            proto,
            skill,
        )
        self.assertTrue(same["ok"])
        self.assertTrue(same["unchanged"])
        self.assertNotIn("skill", same)

        bad = handle_recall_topic(ASR_SKILL_PREFIX + '{"action":"other"}', proto, skill)
        self.assertFalse(bad["ok"])

        plain_resp = skill_tool_response(CAPSWRITER_PROTOCOL, None)
        self.assertTrue(plain_resp["ok"])
        self.assertFalse(plain_resp["has_skill"])
        self.assertIn("CapsWriter", plain_resp["guidance"])

    def test_discord_asr_name_matches_third_party_aliases_and_rejects_ambiguity(self):
        choices = {"acme-recognizer": {}, "sense-voice": {}, "omni_30b": {}}
        aliases = {"sense-voice": ("sensevoice", "森斯语音", "shared"), "acme-recognizer": ("acme", "shared")}
        self.assertEqual(asr_name("AcmeRecognizer", choices, aliases=aliases), "acme-recognizer")
        self.assertEqual(asr_name("acme_recognizer", choices, aliases=aliases), "acme-recognizer")
        self.assertEqual(asr_name("森斯语音", choices, aliases=aliases), "sense-voice")
        self.assertEqual(asr_name("sensevoice", choices, aliases=aliases), "sense-voice")
        self.assertEqual(asr_name("omni", choices, aliases=aliases), "omni_30b")
        # Ambiguous alias across multiple choices must not silently pick one.
        self.assertEqual(asr_name("shared", choices, aliases=aliases), "shared")

    def test_spoken_command_rejects_ambiguous_asr_aliases_regardless_of_order(self):
        aliases = {"aa": ("星河", "甲引擎"), "bb": ("星河", "乙引擎")}
        for order in (("aa", "bb"), ("bb", "aa")):
            with self.subTest(order=order):
                choices = {name: {} for name in order}
                targets = asr_command_targets(choices, aliases)
                self.assertIsNone(parse_voice_command("切换到星河", targets=targets))
                self.assertIsNone(parse_voice_command("语音识别切换到星河", targets=targets))
                self.assertEqual(parse_voice_command("切换到甲引擎", targets=targets).settings_patch, {"asr_engine": "aa"})
                self.assertEqual(parse_voice_command("切换到乙引擎", targets=targets).settings_patch, {"asr_engine": "bb"})

        # Built-in _ENGINE regex must not bypass disambiguation when a third-party ASR also declares "omni".
        builtin_conflict = {"omni_30b": OMNI_PROTOCOL.aliases, "custom-omni": ("omni", "自定义欧米")}
        for order in (("omni_30b", "custom-omni"), ("custom-omni", "omni_30b")):
            with self.subTest(builtin_order=order):
                choices = {name: {} for name in order}
                targets = asr_command_targets(choices, builtin_conflict)
                self.assertEqual(asr_name("omni", choices, aliases=builtin_conflict), "omni")
                self.assertIsNone(parse_voice_command("切换到omni", targets=targets))
                self.assertIsNone(parse_voice_command("语音识别切换到omni", targets=targets))
                # Unambiguous aliases for both engines still work!
                self.assertEqual(parse_voice_command("切换到omni30b", targets=targets).settings_patch, {"asr_engine": "omni_30b"})
                self.assertEqual(parse_voice_command("语音识别切换到自定义欧米", targets=targets).settings_patch, {"asr_engine": "custom-omni"})

    def test_thinking_context_drops_evicted_voice_asr_protocol_after_truncation(self):
        ctx = _ThinkingContext().append("v1", "[低声] 短语音", "", asr_protocol=OMNI_PROTOCOL)
        self.assertEqual(ctx.asr_protocol, OMNI_PROTOCOL)
        # Short text addition keeps v1 retained -> protocol stays.
        still_kept = ctx.append("t1", "短文字补充", "")
        self.assertEqual(still_kept.asr_protocol, OMNI_PROTOCOL)
        # 4000-char text evicts v1 completely -> stale voice ASR protocol must be dropped!
        evicted = ctx.append("t2", "字" * MAX_THINKING_CHARS, "")
        self.assertIsNone(evicted.asr_protocol)
        self.assertIsNone(evicted.asr_skill)

    def test_check_plugin_and_voicectl_asr_skill_including_third_party_subprocess(self):
        omni_report = check_plugin.check_contract("asr", "omni_30b")
        self.assertTrue(omni_report["asr_protocol"]["produces_cues"])
        self.assertEqual(len(omni_report["asr_skill_revision"]), 12)

        qwen_report = check_plugin.check_contract("asr", "qwen3_asr")
        self.assertFalse(qwen_report["asr_protocol"]["produces_cues"])
        self.assertNotIn("asr_skill_revision", qwen_report)

        with patch("voice.plugins.load", return_value=SenseVoiceLikeASR()):
            custom_report = check_plugin.check_contract("asr", "sense-voice")
            self.assertTrue(custom_report["asr_protocol"]["produces_cues"])
            self.assertEqual(custom_report["asr_protocol"]["cue_template"], "<|{cue}|> ")
            self.assertEqual(len(custom_report["asr_skill_revision"]), 12)

        # Verify built-in VoiceCtl asr-skill plus real subprocess --describe asr_skill for a third-party plugin.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings = QSettings(str(root / "panel.ini"), QSettings.Format.IniFormat)
            settings.setValue("asr", "omni_30b")
            settings.sync()
            parsed = cli_parser().parse_args(["asr-skill"])
            result = cli_execute(settings, parsed)
            self.assertEqual(result["engine"], "omni_30b")
            self.assertTrue(result["has_skill"])
            rev = result["revision"]

            same = cli_execute(settings, cli_parser().parse_args(["asr-skill", "--known", rev]))
            self.assertTrue(same["unchanged"])
            self.assertNotIn("skill", same)

            explicit = cli_execute(settings, cli_parser().parse_args(["asr-skill", "qwen3_asr"]))
            self.assertEqual(explicit["engine"], "qwen3_asr")
            self.assertFalse(explicit["protocol"]["produces_cues"])

            # Stage a real third-party ASR package with sibling SKILL.md and inspect via voice.runtime --describe.
            site = root / "site"
            pkg = site / "acme_asr_pkg"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text(
                "class AcmeASR:\n"
                "    @staticmethod\n"
                "    def asr_protocol():\n"
                "        return {\n"
                "            'id': 'acme-asr',\n"
                "            'label': 'Acme ASR',\n"
                "            'produces_cues': True,\n"
                "            'cue_template': '<|{cue}|> ',\n"
                "            'cue_pattern': r'<\\|[^|>\\r\\n]+\\|>',\n"
                "            'neutral_cues': ['NEUTRAL'],\n"
                "        }\n"
                "    def transcribe_chunk(self, pcm, context):\n"
                "        return [('HAPPY', 'hi')]\n",
                encoding="utf-8",
            )
            (pkg / "SKILL.md").write_text("# Acme ASR Skill\n\nAuto-discovered sibling skill.\n", encoding="utf-8")
            dist = site / "acme_asr_pkg-1.0.dist-info"
            dist.mkdir()
            (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-asr-pkg\nVersion: 1.0\n", encoding="utf-8")
            (dist / "entry_points.txt").write_text("[voice.v1.asr]\nacme-asr = acme_asr_pkg:AcmeASR\n", encoding="utf-8")

            env = dict(os.environ, PYTHONPATH=str(site) + os.pathsep + str(Path(__file__).resolve().parents[1]))
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "voice.runtime", "--describe", "asr_skill", "acme-asr"],
                capture_output=True, text=True, env=env, timeout=20, check=True,
            )
            info = json.loads(proc.stdout)
            self.assertTrue(info["ok"])
            self.assertEqual(info["engine"], "acme-asr")
            self.assertEqual(info["protocol"]["cue_format"], "<|...|>")
            self.assertEqual(info["protocol"]["neutral_cues"], ["NEUTRAL"])
            self.assertTrue(info["has_skill"])
            self.assertEqual(info["source"], "file")
            self.assertIn("Auto-discovered sibling skill", info["skill"])

            # Error path for missing third-party plugin.
            err_proc = subprocess.run(
                [sys.executable, "-B", "-m", "voice.runtime", "--describe", "asr_skill", "missing-asr"],
                capture_output=True, text=True, env=env, timeout=20, check=True,
            )
            err_info = json.loads(err_proc.stdout)
            self.assertIn("error", err_info)


class ASRSessionAnnouncementTests(unittest.IsolatedAsyncioTestCase):
    async def wait_drain(self, ctrl, output, turn):
        await eventually(lambda: ("drain", turn) in output.calls or ctrl.state == VoiceState.IDLE)
        if ctrl.state != VoiceState.IDLE:
            await ctrl.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE))
            await eventually(lambda: ctrl.state == VoiceState.IDLE)

    async def test_announces_once_per_session_switches_cleanly_and_real_new_session_resets(self):
        active_proto = [OMNI_PROTOCOL]
        active_skill = [skill_for(LocalRecognizer("omni_30b"), name="omni_30b")]
        qwen_proto = protocol_for(QwenRecognizer(), name="qwen3_asr")
        sense_proto = protocol_for(SenseVoiceLikeASR(), name="sense-voice")

        driver = FakeDriver(
            ["第一句答复。"],
            ["第二句答复。"],
            ["切换后答复。"],
            ["切换后第二句。"],
            ["新会话答复。"],
        )
        output = RecordingOutput()
        segments = [
            [("轻笑", "你好呀")],
            [("轻声", "继续聊")],
            [("", "现在换引擎了")],
            [("", "再说一句")],
            [("", "新开对话，全新开始")],
        ]

        async def decode(pcm, hint, token):
            return segments.pop(0)

        async def control(turn, command):
            return VoiceControlResult("已新开对话。", turn.profile_id, reset_context=bool(command.settings_patch.get("new_session")))

        ctrl = SessionController(
            chunk_asr=decode,
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            voice_control=control,
            asr_protocol=lambda: active_proto[0],
            asr_skill=lambda: active_skill[0],
        )
        self.addAsyncCleanup(ctrl.close)

        async def speak():
            turn = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
            await self.wait_drain(ctrl, output, turn)
            return turn

        # Turn 1 (Omni30B): announces once.
        await speak()
        self.assertEqual(driver.calls[0][1], "[轻笑] 你好呀")
        self.assertIn("语音输入上下文（Qwen3-Omni-30B（omni_30b））", driver.calls[0][2])
        self.assertIn("并非用户亲手输入", driver.calls[0][2])
        self.assertTrue(driver.calls[0][2].endswith("\n\n[轻笑] 你好呀"))

        # Turn 2 (still Omni30B): 0 repeated ASR prompt.
        await speak()
        self.assertEqual(driver.calls[1][1], "[轻声] 继续聊")
        self.assertIsNone(driver.calls[1][2])

        # Turn 3 (switched to Qwen3-ASR): announces switch once, no cue prompt.
        active_proto[0] = qwen_proto
        active_skill[0] = None
        await speak()
        self.assertEqual(driver.calls[2][1], "现在换引擎了")
        self.assertIn("语音识别已切换为 Qwen3-ASR", driver.calls[2][2])
        self.assertIn("纯文本", driver.calls[2][2])
        self.assertNotIn("Qwen3-Omni-30B", driver.calls[2][2])

        # Turn 4 (still Qwen3-ASR): 0 repeated ASR prompt.
        await speak()
        self.assertEqual(driver.calls[3][1], "再说一句")
        self.assertIsNone(driver.calls[3][2])

        # Turn 5: real voice command "新开对话，全新开始" resets session history and re-announces once!
        active_proto[0] = sense_proto
        await speak()
        self.assertEqual(driver.calls[4][1], "全新开始")
        self.assertIn("语音输入上下文（SenseVoice Small（sense-voice））", driver.calls[4][2])
        self.assertIn("<|EMOTION|>", driver.calls[4][2])

    async def test_mid_turn_compaction_reset_is_not_overwritten_by_delayed_commit(self):
        """Regression for P1 #1: compaction during stream_turn must force re-announcement next turn."""
        ctrl_ref = []

        class CompactingDriver:
            def __init__(self):
                self.calls = []

            async def stream_turn(self, turn, user_input, *, prompt=None):
                self.calls.append((turn, user_input, prompt))
                yield "前半段。"
                if len(self.calls) == 1:
                    # Simulate Codex thread/compacted mid-response.
                    ctrl_ref[0].reset_asr_context(turn.profile_id)
                yield "后半段。"

            async def interrupt_turn(self, turn_id):
                return True

            async def close(self):
                pass

        driver = CompactingDriver()
        output = RecordingOutput()
        ctrl = SessionController(
            chunk_asr=AsyncMock(return_value=[("认真", "测试压缩")]),
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: OMNI_PROTOCOL,
        )
        ctrl_ref.append(ctrl)
        self.addAsyncCleanup(ctrl.close)

        async def speak():
            t = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            await ctrl.end_utterance(t, semantic_eou=True)
            await self.wait_drain(ctrl, output, t)

        await speak()  # Turn 1: injected, then compacted mid-turn -> delayed commit rejected!
        await speak()  # Turn 2: MUST re-announce after compaction!
        await speak()  # Turn 3: stable, 0 repeat!

        self.assertIn("语音输入上下文（Qwen3-Omni-30B", driver.calls[0][2])
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", driver.calls[1][2])
        self.assertIsNone(driver.calls[2][2])

    async def test_undeclared_legacy_plugin_does_not_flip_flop_across_cued_and_plain_utterances(self):
        """Regression for P1 #2: legacy v1 plugin alternating cue/no-cue must announce only once."""
        legacy_proto = protocol_for(LegacyCueASR(), name="old-plugin", label="Old Plugin")
        driver = FakeDriver(["一。"], ["二。"], ["三。"])
        output = RecordingOutput()
        utterances = [[("HAPPY", "hello world")], [("", "hello world")], [("HAPPY", "hello world")]]

        async def decode(pcm, hint, token):
            return utterances.pop(0)

        ctrl = SessionController(
            chunk_asr=decode,
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: legacy_proto,
        )
        self.addAsyncCleanup(ctrl.close)

        for _ in range(3):
            t = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            await ctrl.end_utterance(t, semantic_eou=True)
            await self.wait_drain(ctrl, output, t)

        self.assertEqual(driver.calls[0][1], "[HAPPY] hello world")
        self.assertIn("语音输入上下文（Old Plugin（old-plugin））", driver.calls[0][2])
        self.assertEqual(driver.calls[1][1], "hello world")
        self.assertIsNone(driver.calls[1][2])
        self.assertEqual(driver.calls[2][1], "[HAPPY] hello world")
        self.assertIsNone(driver.calls[2][2])

    async def test_multi_profile_isolation_reclaim_and_failed_turn_retry(self):
        casual_driver = FakeDriver(["<!-- core -->重要第一点。<!-- /core -->补充。", "收到打断。"])
        eng_driver = FakeDriver(["工程回复一。", "工程回复二。"])
        output = RecordingOutput()

        class FlakyOnceDriver:
            def __init__(self, inner):
                self.inner = inner
                self.failed = False
                self.calls = inner.calls

            async def stream_turn(self, turn, user_input, *, prompt=None):
                if not self.failed:
                    self.failed = True
                    self.calls.append((turn, user_input, prompt))
                    raise RuntimeError("transient network error")
                async for delta in self.inner.stream_turn(turn, user_input, prompt=prompt):
                    yield delta

            async def interrupt_turn(self, turn_id):
                return True

            async def close(self):
                pass

        flaky_eng = FlakyOnceDriver(eng_driver)
        ctrl = SessionController(
            chunk_asr=AsyncMock(return_value=[("认真", "先说一句")]),
            drivers={"casual": casual_driver, "engineering": flaky_eng},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: OMNI_PROTOCOL,
        )
        self.addAsyncCleanup(ctrl.close)

        # Casual turn 1: start speaking, then barge in while core point is unheard -> triggers RECLAIMING!
        t1 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(t1, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.SPEAKING)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", casual_driver.calls[0][2])

        t2 = await ctrl.commit_barge_in(t1, VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(t2, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.RECLAIMING)
        reclaim_turn = ctrl.active_turn
        await eventually(lambda: ("drain", reclaim_turn) in output.calls)
        await ctrl.handle_event(StreamEvent.for_turn(reclaim_turn, EventKind.PLAYBACK_DONE))
        await eventually(lambda: len(casual_driver.calls) == 2)
        await self.wait_drain(ctrl, output, ctrl.active_turn)
        # Casual turn 1 was interrupted before LLM finished? No, FakeDriver finished yielding before barge-in,
        # so casual already committed; barge-in reply has barge-in prompt without repeating ASR context.
        self.assertNotIn("语音输入上下文", casual_driver.calls[1][2] or "")

        # Switch to engineering profile: completely isolated from casual!
        await ctrl.select_profile("engineering")
        # First engineering turn fails mid-stream -> must NOT commit ASR announcement!
        e1 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(e1, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", flaky_eng.calls[0][2])

        # Second engineering turn retries -> MUST still announce because first turn failed!
        e2 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(e2, semantic_eou=True)
        await self.wait_drain(ctrl, output, e2)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", flaky_eng.calls[1][2])

        # Third engineering turn succeeds -> 0 repeat!
        e3 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(e3, semantic_eou=True)
        await self.wait_drain(ctrl, output, e3)
        self.assertIsNone(flaky_eng.calls[2][2])

    async def test_voice_coalesced_with_followup_text_preserves_asr_context(self):
        gate = asyncio.Event()

        class BlockingFirstDriver:
            def __init__(self):
                self.calls = []

            async def stream_turn(self, turn, user_input, *, prompt=None):
                self.calls.append((turn, user_input, prompt))
                if len(self.calls) == 1:
                    await gate.wait()
                yield "合并后的回复。"

            async def interrupt_turn(self, turn_id):
                return True

            async def close(self):
                pass

        driver = BlockingFirstDriver()
        output = RecordingOutput()
        ctrl = SessionController(
            chunk_asr=AsyncMock(return_value=[("低声", "我刚说一半")]),
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: OMNI_PROTOCOL,
        )
        self.addAsyncCleanup(ctrl.close)

        # Voice turn starts thinking (not yet committed).
        t1 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(t1, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 1)

        # User sends a Discord text follow-up while still thinking -> coalesced into a DISCORD_TEXT turn!
        t2 = await ctrl.submit_text(CASUAL, "补充一句文字")
        await self.wait_drain(ctrl, output, t2)
        self.assertEqual(len(driver.calls), 2)
        merged_prompt = driver.calls[1][2]
        self.assertIn("[低声] 我刚说一半", merged_prompt)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", merged_prompt)

    async def test_pure_text_turns_never_inject_asr_context_and_interrupted_turn_does_not_commit(self):
        gate = asyncio.Event()

        class BlockingDriver:
            def __init__(self):
                self.calls = []

            async def stream_turn(self, turn, user_input, *, prompt=None):
                self.calls.append((turn, user_input, prompt))
                if len(self.calls) == 2:
                    await gate.wait()
                yield "好的。"

            async def interrupt_turn(self, turn_id):
                return True

            async def close(self):
                pass

        driver = BlockingDriver()
        output = RecordingOutput()
        ctrl = SessionController(
            chunk_asr=AsyncMock(return_value=[("认真", "先说一句")]),
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: OMNI_PROTOCOL,
        )
        self.addAsyncCleanup(ctrl.close)

        # Turn 1: pure text -> no ASR context injected.
        t1 = await ctrl.submit_text(CASUAL, "打字测试")
        await self.wait_drain(ctrl, output, t1)
        self.assertIsNone(driver.calls[0][2])

        # Turn 2: first voice turn gets interrupted before LLM finishes -> should NOT commit!
        t2 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(t2, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 2)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", driver.calls[1][2])
        await ctrl.stop(turn_id=t2.turn_id, gen_id=t2.playback_gen_id)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)

        # Turn 3: next voice turn STILL receives the announcement because turn 2 didn't complete.
        t3 = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
        await ctrl.end_utterance(t3, semantic_eou=True)
        await self.wait_drain(ctrl, output, t3)
        self.assertEqual(len(driver.calls), 3)
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", driver.calls[2][2])

    async def test_custom_non_bracket_cue_filler_and_hallucination_filtering_and_diag_engine(self):
        sense_proto = protocol_for(SenseVoiceLikeASR(), name="sense-voice")
        driver = FakeDriver(["收到。"])
        output = RecordingOutput()
        responses = [
            [("LAUGH", "嗯")],           # filler only despite non-bracket <|LAUGH|> tag
            [("NEUTRAL", "Thanks")],     # short hallucination despite tag
            [("HAPPY", "帮我看一下")],    # real utterance
        ]

        async def decode(pcm, hint, token):
            return responses.pop(0)

        journal = TurnJournal(":memory:")
        self.addCleanup(journal.close)
        recorded = []
        orig_record = journal.record_diag

        def spy(**details):
            recorded.append(details)
            orig_record(**details)

        journal.record_diag = spy
        ctrl = SessionController(
            chunk_asr=decode,
            drivers={"casual": driver},
            tts=FakeTTS(),
            output=output,
            journal=journal,
            asr_protocol=lambda: sense_proto,
        )
        self.addAsyncCleanup(ctrl.close)

        for _ in range(3):
            t = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            await ctrl.end_utterance(t, semantic_eou=True)
            await self.wait_drain(ctrl, output, t)

        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(driver.calls[0][1], "<|HAPPY|> 帮我看一下")
        self.assertTrue(any(d.get("asr_engine") == "sense-voice" for d in recorded))

    async def test_extension_reconfigure_resets_asr_context(self):
        ctrl = Mock()
        ctrl.reset_asr_context = Mock()
        session = Mock(controller=ctrl, profiles={"casual": ProfileConfig("casual", "100")},
                       channel=Mock(grants={}, options={}),
                       request={"profile_name": "test", "channel": {"options": {}}},
                       output=Mock(enqueue=Mock()))
        host = ExtensionHost(session)
        await host.reconfigure({})
        ctrl.reset_asr_context.assert_called_once_with()

    async def test_chat_api_retains_asr_context_across_turns_and_updates_on_switch(self):
        """Regression for Round-2 P1: stateless ChatAPI must retain ASR context on turn 2+ and refresh on switch."""
        requests = []

        def respond(req):
            body = json.loads(req.content)
            requests.append(body["messages"])
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"choices": [{"finish_reason": "stop", "message": {"content": "收到。"}}]},
            )

        api = ChatAPI()
        api.configure({"url": "http://127.0.0.1:8080/v1/chat/completions", "model": "demo", "stream": False, "system": "基础人设"})
        api.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(api.close)

        qwen_proto = protocol_for(QwenRecognizer(), name="qwen3_asr")
        active_proto = [OMNI_PROTOCOL]
        utterances = [[("低声", "hello")], [("轻笑", "again")], [("", "switch now")], [("", "still plain")]]

        async def decode(pcm, hint, token):
            return utterances.pop(0)

        output = RecordingOutput()
        ctrl = SessionController(
            chunk_asr=decode,
            drivers={"casual": Driver(api)},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: active_proto[0],
        )
        self.addAsyncCleanup(ctrl.close)

        async def speak():
            t = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            await ctrl.end_utterance(t, semantic_eou=True)
            await self.wait_drain(ctrl, output, t)

        # Turn 1 (Omni): announced in prompt; system has only user's base system.
        await speak()
        self.assertEqual(requests[0][0], {"role": "system", "content": "基础人设"})
        self.assertIn("Qwen3-Omni-30B", requests[0][-1]["content"])
        self.assertIn("[低声] hello", requests[0][-1]["content"])

        # Turn 2 (still Omni): user messages stay clean, AND system retains Omni ASR context!
        await speak()
        self.assertEqual(requests[1][0]["role"], "system")
        self.assertIn("基础人设", requests[1][0]["content"])
        self.assertIn("Qwen3-Omni-30B", requests[1][0]["content"])
        self.assertIn("并非用户亲手输入", requests[1][0]["content"])
        self.assertEqual(requests[1][1], {"role": "user", "content": "[低声] hello"})
        self.assertEqual(requests[1][-1], {"role": "user", "content": "[轻笑] again"})

        # Turn 3 (switched to Qwen3-ASR): stale Omni note suppressed from system; switch notice sent in prompt.
        active_proto[0] = qwen_proto
        await speak()
        self.assertEqual(requests[2][0], {"role": "system", "content": "基础人设"})
        self.assertNotIn("Qwen3-Omni-30B", requests[2][0]["content"])
        self.assertIn("语音识别已切换为 Qwen3-ASR", requests[2][-1]["content"])

        # Turn 4 (still Qwen3-ASR): system carries steady Qwen3-ASR note, zero Omni residue!
        await speak()
        self.assertIn("Qwen3-ASR", requests[3][0]["content"])
        self.assertIn("纯文本", requests[3][0]["content"])
        self.assertNotIn("Qwen3-Omni-30B", requests[3][0]["content"])
        self.assertEqual(requests[3][-1], {"role": "user", "content": "still plain"})

    async def test_standalone_codex_compaction_resets_asr_tracker_without_companion(self):
        """Regression for Round-2 P1: standalone Codex (no Companion) compaction must reset ASR tracker."""
        sent_prompts = []
        turn_no = [0]

        class FakeCodex(CommandAgent):
            async def stream_context(self, turn, user_input, *, prompt=None, interaction=None):
                sent_prompts.append(prompt)
                turn_no[0] += 1
                events = [
                    dict(id=1, result={}),
                    dict(id=2, result=dict(thread=dict(id="thr-1"))),
                    dict(id=3, result=dict(turn=dict(id=f"turn-{turn_no[0]}"))),
                    dict(method="item/agentMessage/delta", params=dict(turnId=f"turn-{turn_no[0]}", delta="好的。")),
                ]
                if turn_no[0] == 1:
                    events.append(dict(method="thread/compacted", params=dict(threadId="thr-1")))
                events.append(
                    dict(
                        method="turn/completed",
                        params=dict(threadId="thr-1", turn=dict(id=f"turn-{turn_no[0]}", status="completed")),
                    )
                )
                with patch("voice.agents.write_message"), patch("voice.agents.read_message", side_effect=events):
                    async for delta in self._codex(None, turn.profile_id, self.sessions.get(turn.profile_id), prompt or user_input, interaction):
                        yield delta

        agent = FakeCodex()
        agent.configure({"provider": "codex", "executable": sys.executable})
        output = RecordingOutput()
        ctrl = SessionController(
            chunk_asr=AsyncMock(return_value=[("认真", "独立会话测试")]),
            drivers={"casual": Driver(agent)},
            tts=FakeTTS(),
            output=output,
            asr_protocol=lambda: OMNI_PROTOCOL,
        )
        self.addAsyncCleanup(ctrl.close)

        async def speak():
            t = await ctrl.begin_capture(VOICE, speech_pcm(RATE))
            await ctrl.end_utterance(t, semantic_eou=True)
            await self.wait_drain(ctrl, output, t)

        await speak()  # Turn 1: announced, then compacted mid-turn without Companion!
        await speak()  # Turn 2: MUST re-announce!
        await speak()  # Turn 3: stable, no repeat!

        self.assertIn("语音输入上下文（Qwen3-Omni-30B", sent_prompts[0])
        self.assertIn("语音输入上下文（Qwen3-Omni-30B", sent_prompts[1])
        self.assertIsNone(sent_prompts[2])


class ASRCompanionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        companion_root = str(Path(__file__).resolve().parents[1] / "extensions" / "companion")
        if companion_root not in sys.path:
            sys.path.insert(0, companion_root)
        try:
            import voice_companion.runtime  # noqa: F401
        except ZoneInfoNotFoundError as error:
            raise unittest.SkipTest("Install the companion extension timezone data") from error

    async def test_companion_recollections_hint_is_neutral_and_never_guesses_brackets(self):
        from voice_companion.memory.recollections import dialogue
        from voice_companion.memory.storage import digest

        def row(text):
            return {
                "id": 1,
                "hidden": 0,
                "source": "discord_voice",
                "occurred": 1782864000,
                "captured_at": None,
                "attachment": 0,
                "user": text,
                "input_hash": digest(text),
                "delivered": 0,
                "assistant": "",
                "output_hash": "",
            }

        plain = dialogue(row("今天天气不错"))
        todo = dialogue(row("请解释 [TODO] 的含义"))
        cued = dialogue(row("[轻笑] 今天天气不错"))
        self.assertEqual(plain["转写提示"], todo["转写提示"])
        self.assertEqual(todo["转写提示"], cued["转写提示"])
        self.assertIn("语音转写可能有误", plain["转写提示"])

    async def test_companion_recall_uses_turn_snapshot_on_asr_switch_and_tech_compaction_resets(self):
        from voice_companion.runtime import CompanionRuntime

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            omni_skill = skill_for(LocalRecognizer("omni_30b"), name="omni_30b")
            qwen_proto = protocol_for(QwenRecognizer(), name="qwen3_asr")
            active_proto = [OMNI_PROTOCOL]
            active_skill = [omni_skill]

            controller = Mock()
            controller.aliases = ()
            controller.selected_profile = "casual"
            controller.reset_asr_context = Mock()
            controller.active_asr_protocol = Mock(side_effect=lambda: active_proto[0])
            controller.active_asr_skill = Mock(side_effect=lambda: active_skill[0])
            # Simulate ASR switched to qwen3_asr mid-turn while this turn's audio was decoded by omni_30b!
            controller.turn_asr_context = Mock(side_effect=lambda turn: (OMNI_PROTOCOL, omni_skill, active_proto[0]))

            class FakeHost:
                def __init__(self):
                    self.controller = controller
                    self.profiles = {
                        "casual": ProfileConfig("casual", "100"),
                        "tech": ProfileConfig("tech", "101"),
                    }
                    self.channel = Mock(guild="1", user="2", voice_active=True, attachment_mode="summary")
                    self.connected = True
                    self.closed = False
                    self.switching = False
                    self.voice_epoch = 1
                    self.turns = {}
                    self.session = Mock(request={"channel": {"name": "discord"}})
                    self._engine = Mock(provider="codex", stream_context=lambda *a, **k: None)

                def target(self, key):
                    return dict(guild_id="1", user_id="2", channel_id=self.profiles[key].discord_channel_id)

                def grant(self, *args):
                    pass

                def provider(self, key):
                    return self._engine

                def tts_context(self):
                    from voice.tts_skill import PLAIN_PROTOCOL
                    return PLAIN_PROTOCOL, None

                def asr_context(self, turn=None):
                    return controller.turn_asr_context(turn)

                def speech_available(self):
                    return True

            host = FakeHost()
            options = {
                "enabled": True,
                "directory": str(base),
                "daily_profile": "casual",
                "reading_profile": "",
                "reminders": False,
                "view": False,
                "review": False,
                "worker_enabled": False,
                "delivery_enabled": False,
            }
            identity = {
                "profile": "test",
                "discord": {
                    "guild": "1",
                    "user": "2",
                    "channel": "100",
                    "default_profile": "casual",
                    "profiles": "tech=101",
                    "mode": "both",
                    "voice": "200",
                },
            }
            runtime = CompanionRuntime(host, options, identity)
            try:
                # Switch global ASR to qwen3_asr, representing "切到 Qwen3-ASR，顺便解释一下"
                active_proto[0] = qwen_proto
                active_skill[0] = None

                turn = TurnEnvelope("t1", 1, CaptureSource.DISCORD_VOICE, "casual", "100", PlaybackSink.DISCORD)
                ctx = Interaction()
                host.turns[turn.turn_id] = object()
                await runtime.before(turn, Incoming(text="顺便解释一下", occurred=1782864000, direct=True), ctx)

                # Recall tool must return the TURN's actual ASR (omni_30b) AND indicate next_engine=qwen3_asr!
                resp = await ctx.tool("recall_context", {"topic": ASR_SKILL_PREFIX + '{"action":"skill"}'})
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["engine"], "omni_30b")
                self.assertEqual(resp["next_engine"], "qwen3_asr")
                self.assertIn("skill", resp)
                rev = resp["revision"]

                resp2 = await ctx.tool(
                    "recall_context",
                    {"topic": ASR_SKILL_PREFIX + json.dumps({"action": "skill", "known": rev})},
                )
                self.assertTrue(resp2["ok"])
                self.assertTrue(resp2["unchanged"])
                self.assertNotIn("skill", resp2)

                # Daily compaction resets casual ASR context.
                ctx.observe(compacted=True)
                controller.reset_asr_context.assert_called_once_with("casual")

                # Technical channel also registers compaction observer!
                tech_turn = TurnEnvelope("t2", 2, CaptureSource.DISCORD_VOICE, "tech", "101", PlaybackSink.DISCORD)
                tech_ctx = Interaction()
                host.turns[tech_turn.turn_id] = object()
                await runtime.before(tech_turn, Incoming(text="看看报错", occurred=1782864010, direct=True), tech_ctx)
                self.assertIsNotNone(tech_ctx.observe)
                tech_ctx.observe(compacted=True)
                self.assertEqual(controller.reset_asr_context.call_args_list[-1].args, ("tech",))
            finally:
                await runtime.close()


if __name__ == "__main__":
    unittest.main()
