"""All samples are synthetic. No keyboard, clipboard, model or microphone is used."""
from concurrent.futures import Future
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from voice.dictation_text import fields, process, validate


class DictationDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.cli = self.enterContext(patch("voice.dictation_ui.CLI")).return_value
        self.clipboard = self.enterContext(patch("voice.dictation.paste_text"))
        self.insert = self.enterContext(patch("voice.dictation.type_unicode"))
        self.focus = self.enterContext(patch("voice.dictation_ui.read_foreground_window"))
        self.enterContext(patch("voice.dictation_ui.local_environment_id", return_value="local"))
        self.receiver = Mock()

    def session(self, *, direct=False, **options):
        from voice.dictation_ui import Session
        from voice.t3_integration import ForegroundWindow

        window = ForegroundWindow(8, 7, "T3 Code.exe" if direct else "Editor.exe", "Demo",
                                  "t3code://app/#/local/demo" if direct else "", "main", (1,))
        snapshot = Future()
        snapshot.set_result(window)
        self.focus.return_value = window
        return Session("test", snapshot, direct, threading.Event(), end=snapshot, text="海蓝。", options=options)

    def deliver(self, item, retry=False):
        from voice.dictation_ui import DictationUI

        DictationUI._deliver(self.receiver, item, "", retry=retry)
        return self.receiver.finished.emit.call_args.args[1]

    def test_original_application_selects_punctuation_and_receives_corrected_text(self):
        item = self.session(hotwords="海兰", max_units=1, strip_apps="Editor.exe", punctuation="。")
        self.assertEqual(self.deliver(item).status, "inserted")
        self.insert.assert_called_once_with("海兰", 8)
        self.cli.send.assert_not_called()
        self.clipboard.assert_not_called()

    def test_retry_uses_same_corrected_draft_without_applying_rules_again(self):
        from voice.t3_integration import BeforeSend, Target

        self.cli.send.side_effect = [BeforeSend("offline"), "started"]
        item = self.session(direct=True, hotwords="海兰", punctuation="。", rules="$ = !")
        self.assertTrue(self.deliver(item).retryable)
        self.assertEqual(self.deliver(item, retry=True).status, "sent")
        self.assertEqual(self.cli.send.call_count, 2)
        for call in self.cli.send.call_args_list:
            self.assertEqual(call.args, (Target(None, "demo"), "海兰!"))
        self.insert.assert_not_called()
        self.clipboard.assert_not_called()

    def test_empty_or_invalid_rule_keeps_original_and_never_delivers(self):
        for rule in ("海蓝。 =", "( = invalid"):
            item = self.session(direct=True, rules=rule)
            self.assertEqual(self.deliver(item).status, "held")
            self.assertEqual(item.text, "海蓝。")
        self.cli.send.assert_not_called()
        self.insert.assert_not_called()
        self.clipboard.assert_not_called()

    def test_five_minute_limit_keeps_corrected_text_without_an_end_snapshot_or_delivery(self):
        item = self.session(direct=True, hotwords="海兰", punctuation="。",
                            strip_apps="T3 Code.exe", max_units=1, rules="海兰$ = 海兰工作室")
        item.end = None
        item.limited = True
        self.assertEqual(self.deliver(item).status, "limit")
        self.assertEqual(item.text, "海兰工作室")
        self.cli.send.assert_not_called()
        self.clipboard.assert_not_called()
        self.insert.assert_not_called()


class DictationTextTests(unittest.TestCase):
    def test_weighted_matches_preserve_all_eligible_ends_and_exact_costs(self):
        from voice.dictation_text import _distance, _matches, _sounds

        sounds = [s for _, s in _sounds("长江银行航行市场诗词知识资助文闻文字服务abc123")]
        rng = random.Random(19)
        for _ in range(240):
            word = rng.choices(sounds, k=rng.randint(1, 18))
            source = rng.choices(sounds, k=rng.randint(0, 6)) + word + rng.choices(sounds, k=2)
            for _ in range(3):
                source[rng.randrange(len(source))] = rng.choice(sounds)
            start = rng.randrange(min(len(source), 5))
            partial = rng.choice((False, True))
            length = len(word)
            budget = rng.choice((0, 60, 99.99, 100, 101, 200, 0.2 * length * 100, length * 100))
            # Full matrix recurrence, independent of the optimized band's boundaries.
            previous = [j * 100 for j in range(len(source) - start + 1)]
            for wanted in word:
                row = [previous[0] + 100]
                for j, heard in enumerate(source[start:]):
                    row.append(min(previous[j + 1] + 100, row[-1] + 100,
                                   previous[j] + _distance(wanted, heard, partial)))
                previous = row
            expected = [(start + k, cost) for k, cost in enumerate(previous)
                        if k and cost <= budget and cost < length * 100]
            self.assertEqual(list(_matches(word, source, start, budget, partial)), expected)

    def test_empty_and_panel_defaults_preserve_every_character(self):
        schema = json.loads(json.dumps(fields()))
        options = {item["key"]: item.get("default", "") for item in schema}
        self.assertEqual(len(options), len(schema))
        self.assertIsNone(validate(options))
        text = "  這是 Voice 2！\r\n \t"
        with patch.dict(sys.modules, {"opencc": None, "pypinyin": None}):
            for settings in ({}, options, {"hotwords": " # comment", "rules": "\n"}):
                self.assertEqual(process(text, settings), text)
            self.assertEqual(process("", {"rules": "^ = hello"}), "")

    def test_real_options_dialog_round_trip(self):
        from PySide6.QtWidgets import QApplication
        from voice.preferences import OptionsDialog

        saved = {"conversion": "s2tw", "hotwords": "海兰|海蓝\nAlpha", "hot_threshold": 0.92,
                 "punctuation": "。!", "max_units": 4, "strip_apps": "Editor.exe", "rules": r"(\d+)秒 = \1s"}
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            app = QApplication.instance() or QApplication([])
            form = OptionsDialog(None, "asr", "听写文字和输入方式", saved, schema=fields())
            try:
                self.assertEqual(form.options(), saved)
                validate(form.options())
            finally:
                form.close()
                app.processEvents()

    def test_conversion_hotword_length_then_regex(self):
        options = dict(conversion="s2t", hotwords="独立|簡體程序", punctuation="。",
                       max_units=2, rules="独立$ = 最终文本。")
        self.assertEqual(process("简体程序。", options), "最终文本。")

    def test_all_locales_and_regional_words(self):
        locales = next(field for field in fields() if field["key"] == "conversion")
        for _, mode in locales["choices"]:
            with self.subTest(mode=mode):
                self.assertTrue(process("中文", dict(conversion=mode)))
        self.assertEqual(process("软件信息", dict(conversion="s2twp")), "軟體資訊")
        self.assertEqual(process("軟體資訊", dict(conversion="tw2sp")), "软件信息")
        self.assertEqual(process("語音測試", dict(conversion="t2s")), "语音测试")

    def test_contextual_chinese_polyphones_and_repeated_matches(self):
        settings = dict(hotwords="# 注释\n海兰\n银航\nA,B", hot_threshold=1)
        self.assertEqual(process("海蓝，海 蓝，海，蓝。银行", settings), "海兰，海兰，海兰。银航")
        self.assertEqual(process("行走", settings), "行走")

    def test_tone_and_near_pronunciation_thresholds(self):
        self.assertEqual(process("机米", dict(hotwords="机密", hot_threshold=1)), "机米")
        self.assertEqual(process("机米", dict(hotwords="机密", hot_threshold=0.95)), "机密")
        self.assertEqual(process("陈静", dict(hotwords="程静", hot_threshold=0.90)), "程静")
        self.assertEqual(process("陈静", dict(hotwords="程静", hot_threshold=0.91)), "陈静")

    def test_longer_terms_can_recover_one_extra_or_missing_syllable(self):
        settings = dict(hotwords="语音听写工作室")
        self.assertEqual(process("语音听写工作。", settings), "语音听写工作室。")
        self.assertEqual(process("语音听听写工作室。", settings), "语音听写工作室。")
        self.assertEqual(process("语音听写工作室🚲", settings), "语音听写工作室🚲")
        self.assertEqual(process("语音听写工作。", dict(settings, hot_threshold=1)), "语音听写工作。")

    def test_aliases_ascii_word_boundaries_and_symbols(self):
        settings = dict(hotwords="Voice|沃伊斯|语音助手\nAlt\nT3 Code\nC++\nC#", hot_threshold=1)
        original = "语音助手、沃伊斯、VOICE、invoice、A L T、alternative、ｔ３ code、C++、C#。"
        expected = "Voice、Voice、Voice、invoice、Alt、alternative、T3 Code、C++、C#。"
        self.assertEqual(process(original, settings), expected)

    def test_exclusion_uses_five_semantic_units_on_both_sides(self):
        opts = dict(hotwords="海兰|海篮 ~~~ abc | 画室")
        self.assertEqual(process("ABC 12 一二三海蓝", opts), "ABC 12 一二三海蓝")
        self.assertEqual(process("ABC 12 一二三四海蓝", opts), "ABC 12 一二三四海兰")
        self.assertEqual(process("海篮画室，然后今天我们又见了海蓝。", opts), "海篮画室，然后今天我们又见了海兰。")

    def test_overlaps_prefer_score_then_length_and_never_chain(self):
        self.assertEqual(process("海蓝画室", dict(hotwords="海兰\n蓝屋|海蓝画室")), "蓝屋")
        self.assertEqual(process("海蓝画室", dict(hotwords="海兰\n蓝屋|海蓝画石")), "海兰画室")
        self.assertEqual(process("甲", dict(hotwords="乙|甲\n丙|乙")), "乙")
        self.assertEqual(process("甲", dict(hotwords="甲\n乙|甲")), "甲")

    def test_only_one_literal_punctuation_and_inclusive_length(self):
        opts = dict(punctuation="。！？]-^", max_units=3)
        self.assertEqual(process("中Voice123。", opts), "中Voice123")
        self.assertEqual(process("中文Voice123。", opts), "中文Voice123。")
        self.assertEqual(process("你好！？", opts), "你好！")
        self.assertEqual(process("好]\r\n", opts), "好\r\n")
        self.assertEqual(process("好^", opts), "好")
        self.assertEqual(process("。", opts), "。")
        self.assertEqual(process("一\n。", opts), "一\n。")
        self.assertEqual(process("好。 ", opts), "好。 ")
        self.assertEqual(process("好.", opts), "好.")
        self.assertEqual(process("这是一个长句。", dict(opts, max_units=0)), "这是一个长句")

    def test_forced_app_names_do_not_match_other_processes(self):
        options = dict(punctuation="。", max_units=1, strip_apps="Editor.exe\nTest Tool，Another")
        for name in ("eDitor.EXE", "Editor", r"C:\Apps\Test Tool.exe", "Another"):
            self.assertEqual(process("长句。", options, name), "长句")
        for name in ("", "MyEditor.exe", "Editor.exe.bak"):
            self.assertEqual(process("长句。", options, name), "长句。")
        self.assertEqual(process("长句？", options, "Editor"), "长句？")

    def test_rule_order_group_references_and_empty_result(self):
        rules = "\n".join(["# 说明", r"(\d+)\s*毫秒 = \1\sms", r"(\d+) ms = [$1 ms]",
                           r"(?P<key>字母) = \g<key>$$1", r"忽略 = "])
        self.assertEqual(process("30 毫秒，字母忽略", dict(rules=rules)), "[30 ms]，字母$1")
        self.assertEqual(process("忽略", dict(rules=rules)), "")
        self.assertEqual(process("123秒", dict(rules=r"(?<=\d)秒 = s")), "123s")

    def test_validate_reports_line_numbers_before_replacing_anything(self):
        for rule in ("缺分隔符", "[ = x", r"(a) = \2", r"x = $4", r"x = \g<absent>"):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, "第 3 行"):
                validate(dict(rules="# 注释\na = b\n" + rule))
        with self.assertRaisesRegex(ValueError, "第 2 行"):
            process("不变", dict(hotwords="海兰\n|没有目标"))
        for bad in [dict(hot_threshold=-0.01), dict(hot_threshold=float("nan")), dict(max_units=-1),
                    dict(max_units=1.2), dict(conversion="unknown"), dict(strip_apps=[]), dict(rules=None)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate(bad)

    def test_missing_optional_dependencies_report_which_setting_to_fix(self):
        source = """
import sys
sys.path.insert(0, sys.argv[1])
from voice.dictation_text import process
assert process('abc.', {'punctuation': '.'}) == 'abc'
for settings, dependency in [({'hotwords': 'abc'}, 'pypinyin'), ({'conversion': 't2s'}, 'opencc')]:
    try:
        process('abc', settings)
    except ValueError as error:
        assert dependency in str(error)
    else:
        raise AssertionError('expected missing dependency error')
"""
        subprocess.run([sys.executable, "-I", "-S", "-B", "-c", source, str(Path(__file__).resolve().parents[1])],
                       check=True)
