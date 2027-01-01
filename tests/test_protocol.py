from functools import partial
import json
import unittest

from voice.breeze_protocol import BREEZE_PROTOCOL
from voice.models import CHAT_DELIVERY, CHAT_TONES, SpeechPiece as _SpeechPiece
from voice.voice_protocol import (
    VoiceProtocolParser as _VoiceProtocolParser, delivery_label, is_model_allowed_for_provider,
    parse_voice_command, plan_chat_speech as _plan_chat_speech,
)

VoiceProtocolParser = partial(_VoiceProtocolParser, protocol=BREEZE_PROTOCOL)
plan_chat_speech = partial(_plan_chat_speech, protocol=BREEZE_PROTOCOL)


def SpeechPiece(text, **kwargs):
    kwargs.setdefault("direction", CHAT_DELIVERY)
    return _SpeechPiece(text, **kwargs)


class VoiceProtocolTests(unittest.TestCase):
    def test_daily_opening_does_not_end_a_two_sentence_tone(self):
        for name, base in CHAT_TONES.items():
            with self.subTest(name=name):
                parser = VoiceProtocolParser()
                first = parser.feed(f"<!-- tone: {name} 2 -->你还真信了？", flush_opening=True)
                self.assertFalse(first.pieces)
                self.assertEqual(first.visible, "你还真信了？")
                self.assertEqual(parser.pending_pieces(), (SpeechPiece(first.visible, direction=base),))
                second = parser.feed("<!-- cue: [笑] -->我就随口一说。接着聊。", flush_opening=True)
                self.assertEqual(second.pieces, (SpeechPiece("你还真信了？[笑]我就随口一说。", direction=base),))
                self.assertEqual(parser.finish().pieces, (SpeechPiece("接着聊。"),))
                self.assertEqual(delivery_label(base), "default" if name == "自然" else name)

    def test_auditioned_chinese_cues_map_only_in_hidden_comments(self):
        for cue, rendered, seed in (
            ("笑", "[笑]", None), ("调侃笑", "[笑]", 43),
            ("叹气", " [叹气] ", None), ("短叹", " [叹气] ", None), ("长叹", "[叹气]", 43),
        ):
            raw = f"<!-- tone: 自然 2 -->好吧。 <!-- cue: [{cue}] --> 明天再说。接着聊。"
            for chunks in ([raw], list(raw)):
                with self.subTest(cue=cue, chunks=len(chunks)):
                    _, visible, pieces = self.parse(chunks)
                    self.assertEqual(visible, "好吧。  明天再说。接着聊。")
                    self.assertEqual(pieces, (SpeechPiece(f"好吧。{rendered}明天再说。", cue_seed=seed,
                                                          pace_long_sigh=cue == "长叹"),
                                              SpeechPiece("接着聊。")))
        for raw in ("<!-- nospeak --><!-- cue: [长叹] --><!-- /nospeak -->",
                    "<!-- cue: [轻笑] -->", "<!-- cue: [呼气] -->", "<!-- cue: [长叹] 43 -->"):
            self.assertEqual(self.parse([raw + "你好。"])[2], (SpeechPiece("你好。"),))
        self.assertEqual(self.parse(["好。 [笑] 明天见。"])[2], (SpeechPiece("好。 [笑] 明天见。"),))

    def test_sigh_pause_requires_one_unambiguous_lead_in(self):
        for before in ("", "我想", "好。再说吧。", "等会儿，没赶上。", "先来。<!-- cue: [笑] -->等等。"):
            pieces = self.parse([before + "<!-- cue: [长叹] -->算了。"])[2]
            self.assertFalse(any(piece.pace_long_sigh for piece in pieces), before)
        self.assertFalse(self.parse(["重来。[叹气]算了。"])[2][0].pace_long_sigh)
        self.assertTrue(self.parse(list("又得重来。<!-- cue: [长叹] -->算了。"))[2][0].pace_long_sigh)

    def test_local_inflection_stays_in_direction_and_restores(self):
        note = "前半句故作认真，后半句才露出笑意"
        raw = f"<!-- tone: 自然 2 | {note} -->真的？好吧。还有呢？"
        for chunks in ([raw], list(raw)):
            _, visible, pieces = self.parse(chunks)
            self.assertEqual(visible, "真的？好吧。还有呢？")
            self.assertEqual(pieces, (SpeechPiece("真的？好吧。", direction=CHAT_DELIVERY + note + "。"),
                                      SpeechPiece("还有呢？")))
            self.assertEqual(delivery_label(pieces[0].direction), "自然+细节")
        for bad in ("[笑]", "轻" * 37, "慢一点\n笑", "abc", "好。再说", "   "):
            self.assertEqual(self.parse([f"<!-- tone: 轻快 | {bad} -->你好。"])[2], (SpeechPiece("你好。"),))
        self.assertIsNone(delivery_label(CHAT_DELIVERY + "x" * 99))

    @staticmethod
    def parse(chunks):
        parser = VoiceProtocolParser()
        output = [parser.feed(chunk) for chunk in chunks] + [parser.finish()]
        return (parser.muted, "".join(delta.visible for delta in output),
                tuple(piece for delta in output for piece in delta.pieces))

    def test_temporary_tones_restore_chat_and_can_recur_in_one_turn(self):
        raw = ("聊聊今天。<!-- tone: 低落 2 --><!-- cue: [叹气] -->有点伤心。还舍不得。"
               "现在好多了。<!-- tone: 轻快 -->走吧！接着聊。")
        for chunks in ([raw], list(raw)):
            muted, visible, pieces = self.parse(chunks)
            self.assertFalse(muted)
            self.assertEqual(visible, "聊聊今天。有点伤心。还舍不得。现在好多了。走吧！接着聊。")
            self.assertEqual([p.text for p in pieces],
                             ["聊聊今天。", "[叹气]有点伤心。还舍不得。", "现在好多了。", "走吧！", "接着聊。"])
            self.assertEqual([p.direction for p in pieces],
                             [CHAT_DELIVERY, CHAT_TONES["低落"], CHAT_DELIVERY, CHAT_TONES["轻快"], CHAT_DELIVERY])

    def test_tone_markers_are_bounded_and_do_not_split_mid_sentence(self):
        for raw in ("刚刚，<!-- tone: 低落 -->我在想。", "<!-- tone: 低落 99 -->普通。正常。",
                    "<!-- nospeak --><!-- tone: 低落 --><!-- /nospeak -->普通。正常。",
                    "<!-- tone: 改变声线 -->普通。正常。", "```html\n<!-- tone: 低落 -->\n```\n普通。正常。"):
            _, _, pieces = self.parse(raw)
            self.assertEqual(len(pieces), 1)
            self.assertEqual(pieces[0].direction, CHAT_DELIVERY)
        parser = VoiceProtocolParser()
        parser.feed("<!-- tone: 低落 2 -->一。")
        self.assertEqual(parser.pending_pieces()[0].direction, CHAT_TONES["低落"])
        delta = parser.feed("二。<!-- tone: 轻快 -->三。")
        self.assertEqual(delta.pieces[0].text, "一。二。")
        self.assertEqual(parser.finish().pieces[0].direction, CHAT_DELIVERY)
        _, _, pieces = self.parse("<!-- tone: 认真 -->" + "话" * 400)
        self.assertEqual([p.direction for p in pieces], [CHAT_TONES["认真"], CHAT_DELIVERY])
        _, _, pieces = self.parse("<!-- tone: 无奈 2 -->" + "话" * 75 + "？！怎么这样。好了。")
        self.assertEqual([p.direction for p in pieces], [CHAT_TONES["无奈"], CHAT_DELIVERY])
        self.assertEqual(pieces[-1].text, "好了。")

    def test_reminder_tags_are_hidden_across_each_character_and_inside_nospeak(self):
        parser = VoiceProtocolParser()
        raw = ('<!-- nospeak --><!-- v2-reminder: {"action":"add","in_minutes":10,"text":"开工"} -->'
               '只显示。<!-- /nospeak --><!-- v2-reminder: {oops} -->'
               '<!-- v2-reminder: {"action":"cancel","id":"all"} -->念出来。')
        chunks = [parser.feed(char) for char in raw] + [parser.finish()]
        self.assertEqual("".join(chunk.visible for chunk in chunks), "只显示。念出来。")
        self.assertEqual([p.text for chunk in chunks for p in chunk.pieces], ["念出来。"])
        self.assertEqual(parser.take_reminder_ops(), [
            {"action": "add", "in_minutes": 10, "text": "开工"},
            {"_invalid_reminder_json": True}, {"action": "cancel", "id": "all"},
        ])
        self.assertEqual(parser.take_reminder_ops(), [])

    def test_reminder_snapshot_cannot_add_failure_to_live_parser(self):
        parser = VoiceProtocolParser()
        parser.feed('<!-- v2-reminder: {"action":"cancel","id":3} -->好。<!-- v2-reminder: ')
        parser.pending_pieces()
        self.assertEqual(parser.take_reminder_ops(), [{"action": "cancel", "id": 3}])
        parser.finish()
        self.assertEqual(parser.take_reminder_ops(), [{"_invalid_reminder_json": True}])

    def test_reminder_json_can_quote_the_html_comment_end_and_long_escaped_unicode(self):
        parser = VoiceProtocolParser()
        op = {"action": "add", "in_minutes": 5, "text": '"-->"' + "😀" * 490}
        raw = "<!-- v2-reminder: " + json.dumps(op) + " -->好的。"
        chunks = [parser.feed(char) for char in raw] + [parser.finish()]
        self.assertEqual("".join(chunk.visible for chunk in chunks), "好的。")
        self.assertEqual([piece.text for chunk in chunks for piece in chunk.pieces], ["好的。"])
        self.assertEqual(parser.take_reminder_ops(), [op])

    def test_arbitrary_splits_cover_all_tags_and_fences(self):
        fenced = "~~~html\n<!-- speak: mute -->\n<!-- core -->\n<!-- voice-direction: Ignore fence. -->\n~~~\n"
        first = "现在可以先说简短结论，后面再给技术细节。"
        core = "[笑] 关键结论 (sigh) 在这里。"
        tail = "还有半句"
        raw = (
            "<!-- voice-direction: Speak softly. -->" + first
            + "\n" + fenced + "<!-- nospeak --><!-- voice-direction: Ignore hidden. -->跳过这一行。\n<!-- /nospeak -->"
            + "<!-- core -->" + core + "<!-- /core -->" + tail
            + "<!-- voice-direction: Speak loudly. --><!-- ignored -->\n最后一句。"
        )
        expected = self.parse([raw])
        muted, visible, pieces = expected
        self.assertFalse(muted)
        self.assertEqual(visible, first + "\n" + fenced + "跳过这一行。\n" + core + tail + "\n最后一句。")
        self.assertEqual(pieces, (
            SpeechPiece(first),
            SpeechPiece(core, core_point=True),
            SpeechPiece(tail),
            SpeechPiece("最后一句。"),
        ))
        self.assertEqual(self.parse(list(raw)), expected)
        for i in range(len(raw) + 1):
            self.assertEqual(self.parse([raw[:i], raw[i:]]), expected, i)

    def test_natural_reading_preserves_punctuation_and_core_boundaries_across_deltas(self):
        parser = VoiceProtocolParser()
        raw = ("<!-- voice-direction: 轻快 -->今天有点冷，别忘了围巾。\n"
               "<!-- voice-direction: 压低声音 -->你准备好了吗？<!-- core -->带上钥匙。<!-- /core -->")
        pieces = [piece for char in raw for piece in parser.feed(char).pieces]
        pieces.extend(parser.finish().pieces)
        self.assertEqual(pieces, [SpeechPiece("今天有点冷，别忘了围巾。 你准备好了吗？"),
                                  SpeechPiece("带上钥匙。", core_point=True)])
        self.assertTrue(all(piece.direction == CHAT_DELIVERY for piece in pieces))

    def test_blank_lines_and_direction_changes_do_not_reset_continuous_speech(self):
        first = "窗外的雨已经停了。" * 7
        second = "那我们现在就出去散散步吧！"
        raw = first + "\n\n<!-- voice-direction: 喊出来 -->\n" + second
        for chunks in ([raw], list(raw)):
            parser = VoiceProtocolParser()
            deltas = [parser.feed(chunk) for chunk in chunks] + [parser.finish()]
            self.assertEqual("".join(delta.visible for delta in deltas), first + "\n\n\n" + second)
            piece, = [piece for delta in deltas for piece in delta.pieces]
            self.assertEqual(piece.text, first + " " + second)
            self.assertEqual(piece.direction, CHAT_DELIVERY)

    def test_natural_reading_bounds_long_runs_and_keeps_unfinished_speech(self):
        parser = VoiceProtocolParser()
        opening = "我们等雨停了再出门，" * 8 + "好不好？"
        self.assertEqual([piece.text for piece in parser.feed(opening).pieces], [opening])
        long_text = "长" * 438
        pieces = parser.feed(long_text).pieces
        self.assertTrue(pieces)
        self.assertEqual("".join(piece.text for piece in pieces + parser.pending_pieces()), long_text)
        self.assertEqual(parser.pending_pieces(), parser.finish().pieces)

    def test_duplicate_direction_does_not_split_a_buffered_piece(self):
        raw = (
            "<!-- voice-direction: Speak softly. -->先说半句"
            "<!-- voice-direction: Speak softly. --><!-- voice-direction:   Speak softly.  -->再说后半句。"
        )
        result = self.parse(list(raw))
        self.assertEqual(result, self.parse([raw]))
        self.assertEqual(result[2], (SpeechPiece("先说半句再说后半句。"),))

    def test_pending_snapshot_retains_current_direction(self):
        parser = VoiceProtocolParser()
        delta = parser.feed(
            "<!-- voice-direction: Speak softly. -->开场。"
            "<!-- voice-direction: Speak loudly. --><!-- core -->后半句"
        )
        self.assertEqual(delta.pieces, (SpeechPiece("开场。"),))
        self.assertEqual(parser.pending_pieces(), (SpeechPiece("后半句", core_point=True),))
        delta = parser.feed("还没结束<!-- voice-direction:   -->接着说。<!-- /core -->")
        self.assertEqual(delta.pieces, (SpeechPiece("后半句还没结束接着说。", core_point=True),))

    def test_mute_strips_comments_and_preserves_display(self):
        raw = " \n<!-- speak: mute -->文字照常显示。<!-- core -->重点。<!-- /core -->"
        self.assertEqual(self.parse(list(raw)), (True, " \n文字照常显示。重点。", ()))
        self.assertFalse(self.parse(["已经开始说话了。<!-- speak: mute -->还要说。"])[0])

    def test_markdown_preserves_vocal_events_and_link_label(self):
        ticks = chr(96)
        raw = (
            "## **结论**\n1. [链接](https://example.org/a_(b)) (laugh) [笑] (sigh) "
            + ticks + "[叹气]" + ticks
            + "，略过 " + ticks + "print(1)" + ticks
            + "、X:\\Example\\config.json、/tmp/secret.txt、../foo/data.txt、src/sample_core/module.py、https://foo.test/bar。\n"
            "| 表格 | 跳过 |\n| --- | --- |\n| 只有 | 可见 |\n"
            "![截图](./image.png)\n"
            "    secret_indented_code()\n"
        )
        parsed = self.parse(list(raw))
        self.assertEqual(parsed, self.parse([raw]))
        self.assertEqual(parsed[1], raw)
        spoken = " ".join(piece.text for piece in parsed[2])
        for text in ("结论", "链接", "(laugh)", "[笑]", "(sigh)", "[叹气]"):
            self.assertIn(text, spoken)
        for text in ("##", "**", "http", "config.json", "secret.txt", "data.txt",
                     "print(1)", "表格", "截图", "module.py", "secret_indented_code"):
            self.assertNotIn(text, spoken)

    def test_invisible_inline_cue_comments_stay_hidden_from_visible_text(self):
        opening = "像跟熟人开玩笑，语气轻快，尾音略微上扬。"
        raw = (
            f"<!-- voice-direction: {opening} -->"
            "<!-- cue: [笑] -->这话你问得挺直接的。<!-- cue: [叹气] -->不过确实值得细聊。"
            "<!-- cue: [清嗓子] --><!-- cue: (whispering) -->先别声张。"
            "<!-- cue: not-a-valid-cue -->"
        )
        expected = self.parse([raw])
        muted, visible, pieces = expected
        self.assertTrue(all(piece.direction == CHAT_DELIVERY for piece in pieces))
        self.assertFalse(muted)
        self.assertEqual(visible, "这话你问得挺直接的。不过确实值得细聊。先别声张。")
        spoken = " ".join(p.text for p in pieces)
        for cue in ("[笑]", "[叹气]", "[清嗓子]", "(whispering)"):
            self.assertIn(cue, spoken)
        self.assertNotIn("not-a-valid-cue", spoken)
        self.assertEqual(self.parse(list(raw)), expected)

    def test_initial_chunk_flushes_while_the_reply_is_still_streaming(self):
        parser = VoiceProtocolParser()
        self.assertEqual(parser.feed("字" * 69 + "。").pieces, ())
        first = "字" * 69 + "。好。"
        self.assertEqual(parser.feed("好。还有").pieces, (SpeechPiece(first),))
        self.assertEqual(parser.feed("字" * 137 + "。").pieces, ())
        second = SpeechPiece("还有" + "字" * 137 + "。好。")
        self.assertEqual(parser.feed("好。").pieces, ())
        self.assertEqual(parser.pending_pieces(), (second,))
        self.assertEqual(parser.feed("字").pieces, (second,))
        self.assertEqual(parser.feed("字" * 199).pieces, (SpeechPiece("字" * 200),))

    def test_long_stop_before_sigh_is_spoken_as_a_continuation_only(self):
        first = "今天走过了好长的一段路，" * 7 + "天已经黑了。"
        raw = first + " <!-- tone: 无奈 --> <!-- cue: [叹气] --> 算了，回家吧。"
        expected = (False, first + "   算了，回家吧。", (
            SpeechPiece(first[:-1] + "……"),
            SpeechPiece("[叹气]算了，回家吧。", direction=CHAT_TONES["无奈"]),
        ))
        self.assertEqual(self.parse(list(raw)), expected)
        for i in range(len(raw) + 1):
            self.assertEqual(self.parse([raw[:i], raw[i:]]), expected, i)
        parser = VoiceProtocolParser()
        self.assertEqual(parser.feed(first).visible, first)
        self.assertEqual(parser.pending_pieces(), (SpeechPiece(first),))
        self.assertEqual(parser.feed("<!-- cue: [叹气] -->").pieces, expected[2][:1])
        self.assertEqual(parser.feed("明天见。").pieces, ())
        self.assertEqual(parser.finish().pieces, (SpeechPiece("[叹气]明天见。"),))

    def test_long_stop_lookahead_preserves_non_sighs_and_flushes_at_end(self):
        first = "春" * 72 + "。"
        for after in ("", "<!-- tone: 认真 -->", "<!-- cue: [笑] -->你好。",
                      "<!-- cue: (sigh) -->Hello.", "<!-- nospeak -->跳过。<!-- /nospeak -->"):
            self.assertEqual(self.parse(list(first + after))[2][0], SpeechPiece(first))
        self.assertEqual(self.parse(["<!-- cue: [叹气] -->Hello."])[2][0].text, "[叹气] Hello.")

    def test_ignored_directions_and_pending_snapshot_does_not_mutate_settings(self):
        raw = (
            "<!-- voice-direction: Soft -->第一句。"
            "<!-- voice-direction: Brisk -->第二句。"
            "<!-- voice-direction: -->第三句。"
        )
        muted, visible, pieces = self.parse([raw])
        self.assertFalse(muted)
        self.assertEqual(visible, "第一句。第二句。第三句。")
        self.assertEqual(pieces, (SpeechPiece(visible, direction=CHAT_DELIVERY),))
        self.assertEqual(self.parse(list(raw)), (muted, visible, pieces))

        parser = VoiceProtocolParser()
        parser.feed("先说一句，`未闭合<!-- v2-settings: {\"effort\":\"high\"} -->")
        self.assertEqual(parser.settings_patch, {})
        _ = parser.pending_pieces()
        self.assertEqual(parser.settings_patch, {})


class VoiceCommandParserTests(unittest.TestCase):
    def patch(self, text):
        command = parse_voice_command(text)
        self.assertIsNotNone(command, text)
        return command.settings_patch, command.remainder

    def test_switch_then_question_is_split_into_patch_and_remainder(self):
        self.assertEqual(self.patch("切到 Opus 5.5 帮我想这个"),
                         ({"provider": "claude", "model": "claude-opus-5-5"}, "帮我想这个"))
        self.assertEqual(self.patch("切到Opus 5.5，帮我分析一下这个架构。"),
                         ({"provider": "claude", "model": "claude-opus-5-5"}, "帮我分析一下这个架构。"))
        self.assertEqual(self.patch("换成 Sonnet 5.5，高思考，然后帮我想想"),
                         ({"provider": "claude", "model": "claude-sonnet-5-5", "effort": "high"}, "帮我想想"))
        self.assertEqual(self.patch("切到 haiku。"), ({"provider": "claude", "model": "claude-haiku-5-5"}, ""))
        self.assertEqual(self.patch("切回 claude"), ({"provider": "claude"}, ""))
        self.assertEqual(self.patch("切到 Gemini 4 Neon"), ({"provider": "agy", "model": "gemini-4-neon"}, ""))
        self.assertEqual(self.patch("切到 GPT-6.3 Astra，帮我想想"),
                         ({"provider": "codex", "model": "gpt-6.3-astra", "effort": "medium"}, "帮我想想"))
        self.assertEqual(self.patch("切到 Codex"), ({"provider": "codex"}, ""))
        self.assertEqual(self.patch("切到 hydrogen"), ({"provider": "agy", "model": "gemini-4-hydrogen"}, ""))

    def test_real_log_mishearings_work_in_command_position(self):
        for text, expected in (
            ("帮我开到高四考", {"effort": "high"}), ("切回第一次考", {"effort": "low"}),
            ("切到高四考。", {"effort": "high"}), ("高四考", {"effort": "high"}),
            ("换成 opnsense 5.5", {"provider": "claude", "model": "claude-opus-5-5"}),
            ("切到 opos5.5 吧", {"provider": "claude", "model": "claude-opus-5-5"}),
            ("换成 opo 帮我想想", {"provider": "claude", "model": "claude-opus-5-5"}),
            ("切到 cloud", {"provider": "claude"}),
            ("切换到 Geminai four", {"provider": "agy", "model": ""}),
            ("换成 JMS Neo", {"provider": "agy", "model": ""}),
            ("拍成日常聊天的对话", {"profile_id": "casual"}), ("开成日常聊天", {"profile_id": "casual"}),
            ("切到技术讨论", {"profile_id": "engineering"}), ("切到读书频道", {"profile_id": "reading"}),
            ("先看一段干净的对话", {"new_session": True}), ("新开一段干净的对话。", {"new_session": True}),
            ("把语音输入切到 Omni 30B", {"asr_engine": "omni_30b"}),
            ("切到欧米尼 30B 吧", {"asr_engine": "omni_30b"}),
            ("把语音识别切回 CapsWriter", {"asr_engine": "capswriter"}),
            ("开启户外模式", {"outdoor_enabled": True}), ("关闭户外模式。", {"outdoor_enabled": False}),
            ("切换到极高思考", {"effort": "xhigh"}), ("把思考调到高", {"effort": "high"}),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.patch(text)[0], expected)

    def test_new_session_and_other_settings_combine(self):
        self.assertEqual(self.patch("新开一段对话，帮我总结一下"), ({"new_session": True}, "帮我总结一下"))
        self.assertEqual(self.patch("切到opus并新开对话，帮我写个脚本"),
                         ({"provider": "claude", "model": "claude-opus-5-5", "new_session": True}, "帮我写个脚本"))

    def test_ambiguous_cloud_before_a_question_does_not_change_provider(self):
        for text in ("换 cloud，然后帮我查一下备份", "用 Cloud，帮我看看文件", "use cloud, then check the backup"):
            self.assertIsNone(parse_voice_command(text))
        self.assertEqual(self.patch("切到 cloud，帮我看看"), ({"provider": "claude"}, "帮我看看"))
        self.assertEqual(self.patch("用 Claude，帮我看看"), ({"provider": "claude"}, "帮我看看"))
        self.assertEqual(self.patch("换 Cloud。"), ({"provider": "claude"}, ""))
        chosen = {"provider": "codex", "model": "gpt-custom"}
        self.assertEqual(parse_voice_command("换 cloud，帮我查备份", targets=[("cloud", chosen)]).settings_patch, chosen)

    def test_ordinary_conversation_never_matches(self):
        for text in (
            "我已经给 cloud 充了个会员", "我觉得 Opus 5.5 审美很好", "这是我第一次考驾照", "那个 opnsense 路由器",
            "我今天高四考得不错", "为什么要切到 Opus", "我想切换到 Opus 5.5 之后会不会更好",
            "cloud storage 怎么用", "切到 cloud storage 怎么用", "切换到 opnsense 路由器",
            "用 Opus 5.5 写代码很爽", "切到第一次考试", "换成第一次考驾照", "先看一段干净的对话示例",
            "打开 Claude", "Omni 30B 的效果真不错", "户外模式挺好用的", "今天天气不错，帮我想想晚饭",
            "高思考很贵", "", "。", "切到",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_voice_command(text))

    def test_agy_can_never_be_bound_to_a_claude_model(self):
        for text in ("切到 gemini 4 neon 帮我想", "切到 opus 5.5，再切到 gemini", "切到 sonnet 然后切到 neon",
                     "换成 hydrogen 吧", "切到 claude，切到 agy"):
            patch, _ = self.patch(text)
            provider = patch.get("provider")
            self.assertTrue(provider and is_model_allowed_for_provider(provider, patch.get("model")), (text, patch))
        patch, _ = self.patch("切到 opus 5.5，再切到 gemini")
        self.assertEqual(patch, {"provider": "agy", "model": ""})

    def test_v2_settings_directive_still_blocks_agy_with_claude_model(self):
        parser = VoiceProtocolParser()
        parser.feed('<!-- v2-settings: {"provider":"agy","model":"claude-opus-5-5","effort":"high"} -->好。')
        parser.finish()
        self.assertEqual(parser.settings_patch, {"provider": "agy", "effort": "high"})


class ChatSpeechPlanTests(unittest.TestCase):
    """T3 replies and the reader use the Discord parser in 聊天连读 plus the T3 speak scripts."""

    def discord_pieces(self, text):
        parser = VoiceProtocolParser()
        pieces = [piece for char in text for piece in parser.feed(char).pieces]
        return [piece.text for piece in (*pieces, *parser.finish().pieces)]

    def test_cue_comments_become_real_cues_and_directions_are_ignored(self):
        pieces, muted = plan_chat_speech(
            "<!-- voice-direction: 像跟熟人吐槽 -->真的吗<!-- cue: [笑] -->那太好了。"
            "<!-- voice-direction: 认真 -->说正事<!-- cue: (sigh) -->还得改。<!-- cue: 随便写的 -->"
        )
        self.assertFalse(muted)
        self.assertEqual(pieces, ["真的吗 [笑] 那太好了。说正事 (sigh) 还得改。"])

    def test_segmentation_matches_a_streamed_discord_reply(self):
        text = (
            "先说结论：这个改动可以上线。\n\n" + "我把原因展开讲一下，顺便说说风险在哪里。" * 12 +
            "\n- 第一点，配置不会丢。\n- 第二点，回滚只要一步。\n\n"
            "看 [tts_server.py:42](X:/Example/tts_server.py#L42) 和 `config.json`，"
            "提交 0123456789abcdef0123456789abcdef，线程 12345678-1234-4123-8123-123456789abc。\n"
            "| 项 | 值 |\n| --- | --- |\n| cfg | 1.0 |\n"
            "```py\nprint('skip')\n```\n收尾一句<!-- cue: [笑] -->。"
        )
        pieces, muted = plan_chat_speech(text)
        self.assertFalse(muted)
        self.assertEqual(pieces, self.discord_pieces(text))
        self.assertGreater(len(pieces), 1)
        spoken = " ".join(pieces)
        for absent in ("0123456789abcdef0123456789abcdef", "12345678", ":42", "cfg", "print", "X:/"):
            self.assertNotIn(absent, spoken)
        self.assertIn("server.py", spoken)  # link label kept, line number dropped
        self.assertIn("[笑]", spoken)

    def test_speak_scripts_replace_the_body_without_their_direction(self):
        pieces, muted = plan_chat_speech(
            "下面是参数表：\n| key | val |\n| --- | --- |\n| cfg | 2.4 |\n\n"
            "<!-- speak\ndirection: 轻快一点。\n(laugh) 表格我放上面了，你直接看结论就行。\n-->"
        )
        self.assertFalse(muted)
        self.assertEqual(pieces, ["(laugh) 表格我放上面了，你直接看结论就行。"])
        self.assertEqual(plan_chat_speech("正文。<!-- speak: 只读这句。 -->"), (["只读这句。"], False))

    def test_prose_slashes_nested_lists_and_readable_inline_code_are_read(self):
        text = (
            "头发/衣角微动，来自 29 个国家/地区的人。配置在/etc/hosts 里，见 ./docs/a.md。\n"
            "- 外层要点：\n"
            "    - 内层第一点，改衣服颜色。\n"
            "\t- 内层第二点。\n"
            "\n"
            "      补充说明也要读。\n"
            "结论段落。\n\n"
            "    pip install not-spoken\n\n"
            "状态 `調査中`，引擎 `Breeze TTS 2`，CFG `2.5`，文件 `config.json`，命令 `nvidia-smi`。"
        )
        pieces, _ = plan_chat_speech(text)
        self.assertEqual(pieces, self.discord_pieces(text))  # streamed char by char, same result
        spoken = " ".join(pieces)
        for present in ("头发/衣角微动", "国家/地区的人", "内层第一点，改衣服颜色", "内层第二点", "补充说明也要读",
                        "结论段落", "調査中", "Breeze TTS 2", "2.5"):
            self.assertIn(present, spoken)
        for absent in ("/etc/hosts", "docs", "pip install", "config.json", "nvidia-smi"):
            self.assertNotIn(absent, spoken)

    def test_rules_and_brackets_emptied_by_skipped_code_are_silent(self):
        text = (
            "两项修复已经完成。\n\n---\n\n### 已完成\n"
            "主程序（`pythonw.exe`）、前端（ `node.exe` ）都没动，见 notes.md（`X:/a.md`）。\n"
            "- [ ] 待办一项\n* * *\n标题\n===\n"
            "- 普通列表 - 中间的横线照读\n收尾 [笑] 一句。\n___"
        )
        pieces, _ = plan_chat_speech(text)
        self.assertEqual(pieces, self.discord_pieces(text))  # rules may arrive one dash at a time
        spoken = " ".join(pieces)
        for absent in ("---", "* *", "===", "___", "（", "）", "[ ]"):
            self.assertNotIn(absent, spoken)
        for present in ("两项修复已经完成。", "已完成", "主程序、前端都没动", "notes.md。", "待办一项", "标题",
                        "普通列表 - 中间的横线照读", "收尾 [笑] 一句。"):
            self.assertIn(present, spoken)

    def test_long_desktop_script_still_replaces_the_visible_body(self):
        text = "保留原文。" * 1000
        pieces, muted = plan_chat_speech("正文。<!-- speak: " + text + " -->")
        self.assertFalse(muted)
        self.assertEqual("".join(pieces), text)

    def test_examples_do_not_mute_or_replace_real_speech(self):
        for sample in ("~" * 3 + "html\n<!-- speak: mute -->\n~~~",
                       "`<!-- speak: mute -->`", "    <!-- speak: 替换 -->",
                       "```html\n<!-- speak: 替换 -->"):
            with self.subTest(sample=sample):
                self.assertEqual(plan_chat_speech("照常念。\n" + sample), (["照常念。"], False))

    def test_silent_links_do_not_break_a_long_sentence(self):
        for label in ("", "https://example.com", "。！"):
            with self.subTest(label=label):
                head = "字" * 70
                raw = head + f"[{label}](https://example.com)还没有结束。"
                expected = [head + ("。！" if label == "。！" else "") + "还没有结束。"]
                self.assertEqual(plan_chat_speech(raw), (expected, False))
                self.assertEqual(self.discord_pieces(raw), expected)

    def test_long_readable_tokens_do_not_overflow_breeze(self):
        for raw in ("[" + "字" * 1600 + "](https://example.com)", "`长句` " * 1000):
            pieces, muted = plan_chat_speech(raw)
            self.assertFalse(muted)
            self.assertEqual(pieces, self.discord_pieces(raw))
            self.assertEqual("".join(pieces).replace(" ", ""), "字" * 1600 if raw.startswith("[") else "长句" * 1000)
            self.assertTrue(all(sum(1 if c.isascii() else 3 for c in piece) <= 600 for piece in pieces))

    def test_mute_anywhere_outside_code_and_nospeak_blocks(self):
        self.assertEqual(plan_chat_speech("纯数据列表\n<!-- speak: mute -->"), ([], True))
        pieces, muted = plan_chat_speech("示例：\n```html\n<!-- speak: mute -->\n```\n照常念。")
        self.assertFalse(muted)
        self.assertEqual(pieces, ["示例：", "照常念。"])  # a code block ends the piece, as on Discord
        pieces, _ = plan_chat_speech(
            "第一句照常念。\n<!-- nospeak -->这段全是参数不要念<!-- /nospeak -->\n最后一句也念。")
        self.assertEqual(pieces, ["第一句照常念。 最后一句也念。"])
        self.assertEqual(plan_chat_speech(""), ([], False))
