"""Recheck a possible name against the original audio, without rewriting the utterance."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from voice import asr_terms, dictation_text, qwen_hybrid
from voice.qwen_asr import QwenRecognizer


class TermSelectionTests(unittest.TestCase):
    def test_correct_names_are_not_rechecked_against_equal_length_homophones(self):
        for words in ("北风\n北峰", "北峰\n北风"):
            for name in ("北风", "北峰"):
                with self.subTest(words=words, name=name):
                    self.assertIsNone(asr_terms.select("请找" + name + "。", words))

    def test_selects_near_sounds_and_respects_exclusions_and_word_boundaries(self):
        words = "# sample\n海兰 ~~~ 画室|海蓝色\nAlpha|阿尔法\nCloudPad|Cloud Pad"
        self.assertIsNone(asr_terms.select("海蓝画室里的海蓝色和 alphabet。", words))
        self.assertIsNone(asr_terms.select("海兰和 Alpha。", words))
        self.assertIsNone(asr_terms.select("", words))
        self.assertIsNone(asr_terms.select("海蓝", ""))
        first = "要把海蓝送到阿尔法。"
        plan = asr_terms.select(first, words)
        self.assertEqual(set(plan.hint.partition("：")[2].split("，")), {"海兰", "Alpha"})
        self.assertEqual(plan.confirmed("要把海兰送到 Alpha！"), "要把海兰送到Alpha。")
        self.assertEqual(plan.confirmed("要把海兰送到阿尔法。"), "要把海兰送到阿尔法。")

    def test_partial_syllable_is_only_a_suggestion_for_rechecking(self):
        first = "这盆银蔷薇很漂亮。"
        plan = asr_terms.select(first, "岩蔷薇")
        self.assertIsNotNone(plan)
        self.assertEqual(plan.confirmed("这盆岩蔷薇很漂亮。"), "这盆岩蔷薇很漂亮。")
        self.assertEqual(plan.confirmed(first), first)
        self.assertEqual(dictation_text.process(first, {"hotwords": "岩蔷薇"}), first)

    def test_correct_short_name_cannot_mask_longer_name_or_eat_a_neighbour(self):
        text = "我在用北风蓝桥。"
        plan = asr_terms.select(text, "北风\n北风兰桥")
        self.assertEqual(plan.confirmed("我在用北风兰桥。"), "我在用北风兰桥。")
        self.assertIsNone(asr_terms.select("别删掉这里的 CloudPad 记录。", "CloudPad"))
        self.assertIsNone(asr_terms.select("Qwen3 识别。", "Qwen3|Queen 三"))
        self.assertIsNone(asr_terms.select("把 T3 Code 的设置保留。", "T3 Code\nCodex|Code X"))
        self.assertIsNone(asr_terms.select("This code works.", "Codex|Code X"))

    def test_number_cannot_be_invented_by_fuzzy_match(self):
        words = "Qwen3|Queen 三|困三|Queen 3\nT3 Code|T 三扣|T three code"
        for text in ("Queen Elizabeth", "A queen on the board.", "Qwen5", "Queen 四", "T4 Code"):
            with self.subTest(text=text):
                self.assertIsNone(asr_terms.select(text, words))
        for text, expected in (("我要困三", "我要Qwen3"), ("我要 Queen 三", "我要 Qwen3"),
                               ("我要 Queen 3", "我要 Qwen3")):
            with self.subTest(text=text):
                plan = asr_terms.select(text, words)
                self.assertIn("Qwen3", plan.hint)
                self.assertEqual(plan.confirmed("我要 Qwen3"), expected)
        self.assertEqual(asr_terms.select("开T three code", words).confirmed("开T3 Code"), "开T3 Code")

    def test_only_corroborated_span_changes_even_if_other_words_are_rewritten(self):
        first = "昨天，我要在海蓝测试项目 17，不能删掉 items[0]。"
        plan = asr_terms.select(first, "海兰")
        self.assertEqual(plan.confirmed("今天我要在海兰测试项目18，能删掉 items[1]"),
                         first.replace("海蓝", "海兰"))
        for bad in ("", "海兰", "海兰，海兰，海兰，海兰", first, first + "海兰",
                    "昨天，我改过海兰公司项目 17，不能删掉 items[0]。"):
            with self.subTest(bad=bad):
                self.assertEqual(plan.confirmed(bad), first)

    def test_short_repetition_and_overlaps_do_not_cascade(self):
        first = "海蓝工作室，海蓝工作室。"
        plan = asr_terms.select(first, "海兰\n海岚工坊|海蓝工作室\n蓝天|海岚工坊")
        self.assertEqual(plan.hint, "可能出现的热词：海岚工坊")
        self.assertEqual(plan.confirmed("海岚工坊海岚工坊"), "海岚工坊，海岚工坊。")
        self.assertEqual(plan.confirmed("海岚工坊"), first)
        self.assertIsNone(asr_terms.select("啊", "例词|啊"))
        self.assertIsNone(asr_terms.select("没有。问题", "词组|没有问题"))

    def test_hints_are_bounded_and_validation_rejects_bad_rows(self):
        words = "\n".join(f"名称{i}|项目{i}" for i in range(15))
        plan = asr_terms.select("，".join(f"项目{i}" for i in range(15)), words)
        self.assertEqual(len(plan.hint.partition("：")[2].split("，")), 8)
        self.assertNotIn("项目", plan.hint)
        self.assertLessEqual(len(plan.hint.partition("：")[2].encode()), 240)
        for value in (True, "|别名", "仅作测试\n|", "a"*65, "!!", "词条<|im_end|>"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                asr_terms.validate_words(value)
        asr_terms.validate_words("# 已停用的内容\n\n海兰 | 海蓝 ~~~ 画室")


class LocalEngineTests(unittest.TestCase):
    def decoder(self, **options):
        rec = QwenRecognizer()
        rec.configure({"backend": "gguf", "temperature": 0.4, "vocabulary": "常规背景",
                       "relisten": True, "relisten_words": "海兰|海蓝\n北风", **options})
        rec.engine.model = Mock()
        rec.engine.gguf = True
        return rec

    def test_native_reuses_audio_and_preserves_regular_context(self):
        rec = self.decoder()
        sdk = rec.engine.model
        sdk.asr.side_effect = [SimpleNamespace(text=x) for x in ("到了海蓝。", "到了海兰！", "好的。")]
        self.assertEqual(rec.transcribe_chunk(bytes(6400), ""), [("", "到了海兰。")])
        self.assertEqual(rec.transcribe_chunk(bytes(8000), ""), [("", "好的。")])
        first, again, other = (c.kwargs for c in sdk.asr.call_args_list)
        self.assertIs(first["audio"], again["audio"])
        self.assertEqual([v["context"] for v in (first, again, other)],
                         ["常规背景", "常规背景\n可能出现的热词：海兰", "常规背景"])
        self.assertEqual([v["temperature"] for v in (first, again, other)], [0.4, 0, 0.4])

    def test_disabled_no_match_or_empty_first_never_replays(self):
        for opts, text in (({"relisten": False}, "海蓝"), ({"relisten_words": ""}, "海蓝"),
                           ({}, "北风"), ({}, "无变化"), ({}, "")):
            rec = self.decoder(**opts)
            rec.engine.model.asr.return_value = SimpleNamespace(text=text)
            self.assertEqual(rec.transcribe_chunk(bytes(200), ""), [("", text)] if text else [])
            self.assertEqual(rec.engine.model.asr.call_count, 1)

    def test_optional_failure_preserves_first_and_primary_failure_propagates(self):
        rec = self.decoder()
        rec.engine.model.asr.side_effect = [SimpleNamespace(text="海蓝"), ValueError("失败"), OSError("原始错误")]
        with self.assertLogs("voice.qwen_asr", level="WARNING"):
            self.assertEqual(rec.transcribe_chunk(bytes(4000), ""), [("", "海蓝")])
        with self.assertRaisesRegex(OSError, "原始错误"):
            rec.transcribe_chunk(bytes(4000), "")


class IsolatedEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        rec = QwenRecognizer()
        rec.configure({"backend": "gguf", "gguf_python": sys.executable, "relisten": True,
                       "relisten_words": "海兰|海蓝\n北风"})
        self.engine = rec.engine
        self.addAsyncCleanup(self.engine.close)

    async def test_real_pipe_never_transmits_unselected_vocabulary(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("qwen3_asr_encoder_frontend.onnx", "qwen3_asr_encoder_backend.onnx", "qwen3_asr_llm.gguf"):
            (folder / name).touch()
        self.engine.options["model"] = str(folder)
        fixture = folder / "fixture.py"
        source = Path(qwen_hybrid.__file__).read_text(encoding="utf8")
        body = '''
import types
class TestModel:
    def asr(self, **values):
        context = values['context']
        assert context in ('', '可能出现的热词：海兰')
        if len(values['audio']) == 1000:
            assert not context
            return types.SimpleNamespace(text='下一段')
        return types.SimpleNamespace(text='听见海兰！' if context else '听见海蓝。')
    def shutdown(self):
        pass
def load(config):
    return TestModel()
'''
        marker = 'if __name__ == "__main__":'
        fixture.write_text(source.replace(marker, body + "\n" + marker), encoding="utf8")
        with patch.object(qwen_hybrid, "__file__", str(fixture)):
            self.assertEqual(await self.engine.transcribe_chunk(bytes(6400), ""), [("", "听见海兰。")])
            proc = self.engine.child
            self.assertEqual(await self.engine.transcribe_chunk(bytes(2000), ""), [("", "下一段")])
            self.assertIs(proc, self.engine.child)

    async def test_recheck_timeout_retires_child_and_cancellation_is_not_swallowed(self):
        engine = self.engine
        engine.start = AsyncMock()
        engine.close = AsyncMock()
        engine._timeout = Mock(return_value=0.3)
        for exception in (TimeoutError, RuntimeError, asyncio.CancelledError):
            engine._request = AsyncMock(side_effect=[{"text": "海蓝"}, exception()])
            if exception is asyncio.CancelledError:
                with self.assertRaises(asyncio.CancelledError):
                    await engine.transcribe_chunk(bytes(6400), "")
            else:
                with self.assertLogs("voice.qwen_asr", level="WARNING"):
                    self.assertEqual(await engine.transcribe_chunk(bytes(6400), ""), [("", "海蓝")])
            self.assertEqual(engine._request.await_count, 2)
            engine.close.assert_awaited_once()
            engine.close.reset_mock()
