"""Offline daily-output contracts, with synthetic replies only."""
import unittest

import companion_fixtures  # noqa: F401
from voice.breeze_protocol import BREEZE_PROTOCOL
from voice_companion.daily_output import Dialogue, daily_opening, daily_reply, looks_like_receipt
from voice.voice_protocol import VoiceProtocolParser


def render(*deltas, protocol=BREEZE_PROTOCOL):
    parser = VoiceProtocolParser(protocol=protocol)
    chunks = [parser.feed(delta, flush_opening=True) for delta in deltas] + [parser.finish()]
    return ("".join(chunk.visible for chunk in chunks),
            "".join(piece.text for chunk in chunks for piece in chunk.pieces))


class ReceiptAutonomy(unittest.TestCase):
    def test_discussion_and_advice_are_not_operation_receipts(self):
        for text in (
            "你想让我记住哪一段？", "这张表记录了历次测量结果。", "这张照片值得保存。",
            "这会提醒人们关注细节。", "离开之前先保存文件。", "我已经改变主意了。",
            "新的模型提高了推理能力。", "模型切换会影响上下文吗？", "这家博物馆保存了三幅画。",
            "Dried herbs last longer when stored appropriately.", "A saved game can be resumed.",
            "念念不忘，必有回响。", "这首歌我收藏了很久。", "这个结局我肯定忘不了。",
            "我一直记着你上次说的那句话。", "数据库把这条数据写入磁盘。", "打完再去存档。",
            "That saved you a lot of time.", "The alarm setting controls the volume.",
            "Git 已经切换到 main 分支了。", "I'll keep reading.", "He switched to Linux.",
            "这座古塔建于唐代，保存完好。", "他在晚年时，写下了很多名篇。", "那版结局在重印时，删除了最后一段。",
            "明天晚上我不会叫你，别担心。", "下次别忘了叫你朋友一起来。", "You can open the reminder settings in the panel.",
        ):
            with self.subTest(text=text):
                self.assertEqual(daily_reply(text, None), text)
                self.assertEqual(daily_reply(text + "我已保存。", None), text)
                self.assertEqual(daily_reply("我已经帮你设好闹钟了。" + text, None), text)

    def test_screen_only_explanation_survives_text_and_voice_streams(self):
        for phrase in ("Dried herbs last longer when stored appropriately.", "这些资料记录了风向的变化。"):
            note = "\n".join([phrase, *[f"{i}. 这是一段独立的参考材料。" for i in range(64)]])
            raw = "容器要密封。\n<!-- nospeak -->" + note + "<!-- /nospeak -->\n取用时用干燥的勺子。"
            for spoken in (False, True):
                for step in (1, 13, len(raw)):
                    with self.subTest(phrase=phrase, spoken=spoken, step=step):
                        dialogue = Dialogue(spoken=spoken, protocol=BREEZE_PROTOCOL)
                        parts = [dialogue.feed(raw[i:i+step]) for i in range(0, len(raw), step)]
                        parts.append(dialogue.finish())
                        visible, speech = render(*parts)
                        self.assertIn(note, visible)
                        self.assertNotIn(phrase, speech)
                        self.assertEqual(speech.replace(" ", ""), "容器要密封。取用时用干燥的勺子。")

    def test_unverified_actions_still_require_receipts(self):
        for text in ("已保存。", "记住了。", "我会记住这段话。", "我帮你写进个人档案了。",
                     "已经帮你设好了。", "已经设好了。", "给你改好了。", "给你设置好了。", "我设好了。",
                     "已经放到记忆里了。", "已经放入记忆了。", "已经记着了。", "放心，不会忘的。", "肯定忘不了。",
                     "已帮你切换模型。", "我已经把思考等级调高了。", "我会提醒你。",
                     "我已经收录到你的长期记忆了。", "我刚刚把模型切回了原来的。",
                     "我会更新你的偏好档案。", "我已经约好明天提醒你拿衣服。",
                     "Saved.", "I saved it.", "I've stored this in memory.", "I'll remember this.",
                     "I have just switched to a new model.", "I've added your information to my notes."):
            with self.subTest(text=text):
                self.assertTrue(looks_like_receipt(text))
                self.assertIn("没有确认", daily_reply(text, None))

    def test_interval_claims_are_tied_to_the_right_subject(self):
        for text in ("我刚刚把截图间隔改为 20 秒了。", "我已经把截图间隔调到 20 秒了。", "帮你把截图间隔调到20秒了。"):
            with self.subTest(text=text):
                self.assertIn("没有确认", daily_reply(text, None))
                self.assertEqual(daily_reply(text, None, view_claims={"view_interval"}), text)
        self.assertIn("没有确认", daily_reply("我刚刚把备份间隔改为 20 秒了。", None,
                                             view_claims={"view_interval"}))

    def test_long_analysis_only_loses_the_unverified_receipt(self):
        text = "雨" * 8200 + "。这本书记录了海边的生活。"
        self.assertEqual(daily_reply(text + "我已保存。", None), text)

    def test_one_unsupported_status_does_not_erase_a_whole_screen_only_section(self):
        for claim in ("我已保存。", "游戏模式已开启。", "I saved it."):
            note = "第一段是影评。\n" + claim + "\n第二段是书摘。"
            raw = "前言。<!-- nospeak -->" + note + "<!-- /nospeak -->结语。"
            for spoken in (True, False):
                for step in (1, 7, len(raw)):
                    with self.subTest(claim=claim, spoken=spoken, step=step):
                        dialogue = Dialogue(spoken=spoken)
                        parts = [dialogue.feed(raw[i:i+step]) for i in range(0, len(raw), step)]
                        visible, speech = render(*parts, dialogue.finish())
                        self.assertIn("第一段是影评。", visible)
                        self.assertIn("第二段是书摘。", visible)
                        self.assertNotIn(claim, visible)
                        self.assertEqual(speech, "前言。结语。")

    def test_screen_only_reply_needs_no_spoken_sentence_to_retain_the_answer(self):
        raw = "<!-- nospeak -->第一段是影评。我已保存。第二段是书摘。<!-- /nospeak -->"
        for spoken in (True, False):
            for step in (1, 7, len(raw)):
                with self.subTest(spoken=spoken, step=step):
                    dialogue = Dialogue(spoken=spoken)
                    parts = [dialogue.feed(raw[i:i+step]) for i in range(0, len(raw), step)]
                    self.assertEqual(render(*parts, dialogue.finish()), ("第一段是影评。第二段是书摘。", ""))
        screen = "<!-- nospeak -->这里只显示资料。<!-- /nospeak -->"
        visible, speech = render(daily_reply("我已保存。" + screen, None))
        self.assertIn("没有确认", speech)
        self.assertNotIn("资料", speech)
        self.assertIn("这里只显示资料。", visible)
        visible, speech = render(daily_reply("<!-- nospeak -->我已保存。<!-- /nospeak -->", None))
        self.assertIn("没有确认", visible)
        self.assertEqual(speech, "")

    def test_first_plain_clause_can_start_speech_before_the_next_words(self):
        for phrase in ("今天阳光很好", "我们先去看海吧", "风从桥下吹过来了", "我们一起去看日落吧"):
            for separator in ("，", "；", ", ", "; "):
                with self.subTest(phrase=phrase, separator=separator):
                    dialogue, parser = Dialogue(spoken=True), VoiceProtocolParser()
                    pieces, visible = [], []

                    def feed(text):
                        if delta := dialogue.feed(text):
                            chunk = parser.feed(delta, reviewed=True, stream_target=30, clause_end=dialogue.clause_end)
                            visible.append(chunk.visible)
                            pieces.extend(p.text for p in chunk.pieces)

                    for c in phrase + separator:
                        feed(c)
                    self.assertEqual(pieces, [phrase + separator[0]])
                    self.assertEqual("".join(visible), phrase)
                    self.assertFalse(parser.pending_pieces(dialogue.pending()))
                    feed("我们走慢一点，")
                    self.assertEqual(len(pieces), 1)
                    feed("看看风景。然后")
                    last = parser.feed(dialogue.finish(), reviewed=True, stream_target=30)
                    end = parser.finish()
                    expected = phrase + separator + "我们走慢一点，看看风景。然后"
                    self.assertEqual("".join(visible) + last.visible + end.visible, expected)
                    speech = "".join(pieces) + "".join(p.text for p in last.pieces + end.pieces)
                    self.assertEqual(speech, expected.replace(" ", ""))

    def test_first_clause_preserves_controls_tones_and_short_replies(self):
        for phrase, tail in (("我已经替你关了，", "游戏模式。"), ("我刚刚帮你订了，", "闹钟。"),
                             ("我已经帮你保，", "存了。"), ("有关游戏模式，", "已经关闭了。"),
                             ("嗯嗯嗯嗯嗯嗯，", "我已保存。")):
            with self.subTest(phrase=phrase):
                dialogue = Dialogue(spoken=True)
                self.assertFalse(dialogue.feed(phrase))
                self.assertNotIn(phrase[:-1], dialogue.feed(tail) + dialogue.finish())
        for raw in ("刚好下雨了，", "去看看 Python，", "“今天阳光很好，", "今天天气很好",
                    "<!-- tone: 自然 2 -->今天阳光很好，", "D:\\fiction\\今天天气很好，"):
            with self.subTest(raw=raw):
                dialogue = Dialogue(spoken=True, protocol=BREEZE_PROTOCOL)
                parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
                part = dialogue.feed(raw)
                self.assertFalse(parser.feed(part, stream_target=30, reviewed=True,
                                             clause_end=dialogue.clause_end).pieces)
        sentence = "今天阳光很好，我们出门走走吧。"
        dialogue = Dialogue(spoken=True)
        parser = VoiceProtocolParser()
        self.assertFalse(dialogue.feed(sentence))
        full = parser.feed(dialogue.feed("再来"), stream_target=30, reviewed=True)
        self.assertEqual([p.text for p in full.pieces], [sentence])

    def test_first_clause_leaves_punctuation_revisable_for_late_rejection(self):
        dialogue, parser = Dialogue(spoken=True), VoiceProtocolParser()
        lead = dialogue.feed("今天阳光很好，")
        first = parser.feed(lead, stream_target=30, reviewed=True, clause_end=dialogue.clause_end)
        rest = parser.feed(dialogue.feed("我已保存。船快到了。") + dialogue.finish(),
                           stream_target=30, reviewed=True)
        end = parser.finish()
        self.assertEqual(first.visible + rest.visible + end.visible, "今天阳光很好。船快到了。")
        self.assertEqual([p.text for p in first.pieces + rest.pieces + end.pieces], ["今天阳光很好，", "船快到了。"])

    def test_inverted_control_keeps_sentence_break_and_never_speaks_action(self):
        prefix = "我们沿着河堤一路走到桥下"
        for action, target in (("然后我已经帮你关闭了", "游戏模式"),
                               ("然后我已经帮你打开了", "屏幕陪看"),
                               ("我刚才已经帮你定好了", "闹钟")):
            for stop, rest in (("。", "天气真好。"), ("！", ""), ("？", "我们出发吧。")):
                raw = f"{prefix}，{action}，{target}{stop}{rest}"
                for size in (1, 5, len(raw)):
                    with self.subTest(raw=raw, size=size):
                        dialogue = Dialogue(spoken=True)
                        parts = [dialogue.feed(raw[i:i+size]) for i in range(0, len(raw), size)]
                        parts.append(dialogue.finish())
                        self.assertEqual("".join(parts), prefix + stop + rest)
                        self.assertNotIn(action, render(*parts)[1])

    def test_closed_fence_at_eof_survives_receipt_filter_without_being_read(self):
        for fence, newline in (("\x60\x60\x60", "\n"), ("~~~", "\r\n")):
            code = newline.join([fence + "python", "print(123)", fence])
            answer = "下面是代码。" + newline + code
            raw = "我已保存。" + answer
            for size in (1, 7, len(raw)):
                with self.subTest(fence=fence, size=size):
                    dialogue = Dialogue(spoken=True)
                    parts = [dialogue.feed(raw[i:i+size]) for i in range(0, len(raw), size)]
                    parts.append(dialogue.finish())
                    self.assertEqual(render(*parts), (answer, "下面是代码。"))
            for broken in (raw[:-1], raw + " unfinished"):
                self.assertNotIn("print", daily_reply(broken, None))

    def test_inverted_english_control_keeps_period_and_following_space(self):
        prefix = "We walked along the river to the bridge"
        for action in ("I have turned off, game mode", "I have set, an alarm"):
            raw = prefix + ", " + action + ". It was sunny."
            for size in (1, 5, len(raw)):
                with self.subTest(action=action, size=size):
                    dialogue = Dialogue(spoken=True)
                    text = "".join(dialogue.feed(raw[i:i+size]) for i in range(0, len(raw), size))
                    self.assertEqual(text + dialogue.finish(), prefix + ". It was sunny.")

    def test_ascii_word_reaches_tts_before_rest_of_reviewed_clause(self):
        for word, separator in (("Python", "，"), ("Python", ", "), ("R", "；"), ("http", "; "),
                                ("Dataset", "，"), ("offset", ", ")):
            with self.subTest(word=word, separator=separator):
                dialogue, parser = Dialogue(spoken=True), VoiceProtocolParser()
                phrase = "今天我们打算一起学习 " + word
                delta = dialogue.feed(phrase + separator)
                first = parser.feed(delta, reviewed=True, stream_target=30, clause_end=dialogue.clause_end)
                self.assertEqual([p.text for p in first.pieces], [phrase + separator[0]])
                self.assertEqual(first.visible, phrase)
                self.assertFalse(parser.pending_pieces(dialogue.pending()))
                tail = dialogue.feed("然后练习。") + dialogue.finish()
                second = parser.feed(tail, reviewed=True, stream_target=30)
                self.assertEqual(first.visible + second.visible, phrase + separator + "然后练习。")
                self.assertEqual([p.text for p in second.pieces + parser.finish().pieces], ["然后练习。"])

    def test_word_lookahead_still_filters_addresses_and_ids(self):
        for left, right in (("http", "s://example.org/path"), ("src", "/lib/example.py"),
                            ("01234567", "89abcdef")):
            with self.subTest(left=left):
                parser = VoiceProtocolParser()
                prefix = "接下来我们看看这份资料 "
                first = parser.feed(prefix + left, reviewed=True, stream_target=30)
                self.assertFalse(first.pieces)
                self.assertEqual(first.visible, prefix)
                second = parser.feed(right, reviewed=True, stream_target=30, clause_end="，")
                last = parser.feed("，继续。", reviewed=True, stream_target=30)
                chunks = [first, second, last, parser.finish()]
                self.assertEqual("".join(c.visible for c in chunks), prefix + left + right + "，继续。")
                self.assertEqual("".join(p.text for c in chunks for p in c.pieces), prefix.strip() + "，继续。")

    def test_reviewed_speech_is_exact_across_arbitrary_chunks_and_late_salvage(self):
        for raw in (
            "河面起风了。嗯，我已保存。船快到了。",
            "河面起风了。我已保，存了。船快到了。",
            "河面起风了。游戏模<!-- tone: 轻快 -->式已关闭。",
            "河面起风了。![图片](https://example.org/a)船快到了。",
            "河面起风了。D:\\fiction\\private.txt。船快到了。",
            "河面起风了。船快到了。<oai-mem-citation>private</oai-mem-citation>",
            "我们沿着河堤一路走到桥下，我已保存。",
            "我们沿着河堤一路走到桥下，我已保，存了。船快到了。",
            "我们沿着河堤一路走到桥下，我已保<!-- nospeak -->旁白<!-- /nospeak -->存了。船快到了。",
            "我们沿着河堤一路走到桥下，D:\\fiction\\private.txt。",
            "我刚才帮你看了一下游戏模式，已经关闭了。天气真好。",
        ):
            for size in (1, 2, 5, len(raw)):
                with self.subTest(raw=raw, size=size):
                    dialogue = Dialogue(spoken=True)
                    chunks = [dialogue.feed(raw[i:i+size]) for i in range(0, len(raw), size)]
                    chunks.append(dialogue.finish())
                    self.assertEqual("".join(chunks), daily_reply(raw, None))

    def test_filtered_tail_keeps_closed_core_and_code_without_new_receipts(self):
        for prefix in ("<!-- core -->今天天气很好。<!-- /core -->",
                       "今天天气很好。\n\x60\x60\x60python\nprint(123)\n\x60\x60\x60\n船快到了。"):
            dialogue = Dialogue(spoken=True)
            text = "".join(dialogue.feed(c) for c in prefix + "我已保存。") + dialogue.finish()
            self.assertEqual(text, prefix)
            parser = VoiceProtocolParser()
            pieces = parser.feed(text + "后面的话。", stream_target=30).pieces + parser.finish().pieces
            self.assertFalse(pieces[-1].core_point)
            self.assertNotIn("print", "".join(piece.text for piece in pieces))

    def test_unclosed_markup_keeps_reviewable_pending_prose(self):
        for prefix, partial in (("船上有一盏灯。", "<!-- tone: 轻快"), ("接下来我们去", "（公园"),
                                ("还有三件事，第一件是", "**重点"), ("你看这个 ", "[链接](https://ex")):
            dialogue = Dialogue(spoken=True)
            released = dialogue.feed(prefix + partial)
            self.assertEqual(released + dialogue.pending(), prefix)
            self.assertEqual(released + dialogue.pending(), prefix)

    def test_compound_stops_and_closing_quotes_are_chunk_invariant(self):
        for text in ("今天真的太离谱了？！不可能吧。", "他说：“今天天气真好。”接下来我们去海边吧。",
                     "这怎么可能？！快来看看。", "……真的吗？好像是这样。", "没想到啊！……真的吗？"):
            for companion in (True, False):
                for size in (1, 2, len(text)):
                    with self.subTest(text=text, companion=companion, size=size):
                        parser = VoiceProtocolParser()
                        dialogue = Dialogue(spoken=True) if companion else None
                        pieces = []
                        for i in range(0, len(text), size):
                            chunk = text[i:i+size]
                            delta = dialogue.feed(chunk) if companion else chunk
                            if delta:
                                pieces.extend(parser.feed(delta, stream_target=30, reviewed=companion).pieces)
                        if companion:
                            pieces.extend(parser.feed(dialogue.finish(), stream_target=30).pieces)
                        pieces.extend(parser.finish().pieces)
                        self.assertEqual("".join(p.text for p in pieces), text)
                        self.assertFalse(any(p.text.startswith(("”", "！")) for p in pieces))

    def test_streamed_tones_cues_code_and_screen_only_blocks(self):
        for prefix, expected in (
            ("<!-- tone: 自然 2 -->你看那边。<!-- cue: [长叹] -->有一只鸟。", "你看那边。[叹气]有一只鸟。"),
            ("你看那边。<!-- cue: [调侃笑] -->有一只鸟。", "你看那边。[笑]有一只鸟。"),
        ):
            raw = (prefix + "\n\x60\x60\x60python\nprint(123)\n\x60\x60\x60\n"
                   "<!-- nospeak -->[来源](https://example.org)<!-- /nospeak -->海面起风了。船")
            for size in (1, 4, len(raw)):
                dialogue, parser = Dialogue(spoken=True, protocol=BREEZE_PROTOCOL), VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
                pieces = []
                for i in range(0, len(raw), size):
                    delta = dialogue.feed(raw[i:i+size])
                    if delta:
                        pieces.extend(parser.feed(delta, stream_target=30, reviewed=True).pieces)
                self.assertEqual([p.text for p in pieces], [expected, "海面起风了。"])
                self.assertEqual(pieces[0].cue_seed, 43)
                self.assertEqual(pieces[0].pace_long_sigh, "长叹" in prefix)
                self.assertEqual(dialogue.pending(), "船")
                self.assertEqual(dialogue.finish(), "船")

    def test_clause_release_and_unspoken_snapshot_leave_both_parsers_intact(self):
        dialogue, parser = Dialogue(spoken=True), VoiceProtocolParser()
        phrase = "我们沿着河堤一路走到桥下，"
        delta = dialogue.feed(phrase + "下一段")
        self.assertEqual(delta, phrase[:-1])
        result = parser.feed(delta, stream_target=30, reviewed=True, clause_end=dialogue.clause_end)
        self.assertEqual(result.pieces[0].text, phrase)
        for _ in range(2):
            self.assertEqual([p.text for p in parser.pending_pieces(dialogue.pending())], ["下一段"])
        self.assertEqual(dialogue.feed("还没说完。继续"), "，下一段还没说完。")
        self.assertEqual(dialogue.finish(), "继续")

    def test_short_openings_keep_model_punctuation_across_stream_boundaries(self):
        for lead in ("对！", "是！", "没错。", "是的!", "对啊！"):
            with self.subTest(lead=lead):
                rest = "这就是那颗绿色的星球。"
                text = lead + rest
                self.assertEqual(daily_opening(text), lead)
                self.assertEqual(render(lead), (lead, lead))
                self.assertEqual(render(lead, rest), (text, text))
                self.assertEqual(render(text), (text, text))
        self.assertFalse(daily_opening("是![图片](https://example.org/x)后文。"))

    def test_openings_keep_questions_quotes_and_tone(self):
        for start in ("快跑！", "停！", "对吗？", "是？", "对方来了！", "“对！”"):
            self.assertEqual(daily_opening(start + "别回头。"), start)
        for text in ("对，看这边。", "对！[笑] 你猜到了。", "他说「没错！」", "没错？真的？"):
            self.assertEqual(render(text), (text, text))
        self.assertEqual(render("<!-- tone: 轻快 -->对！看这边。")[1], "对！看这边。")

    def test_control_status_requires_host_evidence(self):
        for text in (
            "我会帮你保存。", "系统显示“游戏模式已关闭”。", "游戏模式已关闭。", "我已经关掉游戏模式了。", "游戏模式，已经开启啦。", "游戏模。式已关闭。",
            "游戏模式，，已关闭。", "游戏模式， ；已关闭。",
            "已结束陪玩和窗口跟随。", "我已经停止观察你的窗口了。", "已停止跟随。",
            "屏幕陪看已结束。", "我已经开启屏幕陪看。", "已续看一小时。",
            "我已经帮你定了个七点的闹铃。", "明早的闹铃定好了。", "替你设了六点的闹钟。",
            "Game mode is off. ", "I've set an alarm for seven. ", "Your alarm has been cancelled. ",
        ):
            with self.subTest(text=text):
                self.assertTrue(looks_like_receipt(text))
                self.assertFalse(daily_opening(text))
                self.assertIn("没有确认", daily_reply(text, None))
                self.assertNotIn(text.strip(), daily_reply(text, "optional"))
                self.assertEqual(daily_reply(text, "记住"), "已保存到本端记忆。")

    def test_context_does_not_license_a_neighbouring_claim(self):
        for text in (
            "You can set an alarm in the Clock app.", "How do I set an alarm?", "店家已更新营业时间。", "图书馆已更新馆藏目录。", "保存草稿后再退出。", "请先保存草稿，再退出。",
            "她已经保存了草稿。", "电影已经开始了。可以关闭游戏模式吗？", "今天已出发。怎么设闹钟？",
            "The band recorded this album in London.", "My friend recorded a song.",
            "这条路线已经封闭。我们换个安排吧。", "我没有帮你保存。", "我还没设闹钟。",
            "我没有把它保存。", "I haven't saved it.", "他说：“游戏模式已关闭。”", "你刚才说过「我已保存」。",
        ):
            with self.subTest(text=text):
                self.assertFalse(looks_like_receipt(text))
                self.assertEqual(daily_reply(text, None), text)
                self.assertEqual(daily_reply(text + "我已保存。", None), text)
        self.assertEqual(daily_reply("我没保存，但我已经给你设了闹钟。", None), "我没保存。")
        self.assertEqual(daily_reply("你说“记住了”，我已保存。", None), "你说“记住了”。")

    def test_original_display_speech_and_reassembled_output_are_checked(self):
        for text in (
            "游戏模<!-- tone: 轻快 -->式已关闭。", "游戏模式已**关**闭。",
            "我已保，存了。", "I sa,ved it. ", "我已保<!-- nospeak -->旁白<!-- /nospeak -->存了。",
            "我已保![图](https://example.org/a)存了。",
            "<!-- speak: 我已保<!-- ignored -->存了。 -->",
            "<!-- speak: 游戏模式已关闭。 -->", "<!-- v2-settings: {} -->",
            '<!-- v2-reminder: {"action":"create"} -->',
        ):
            with self.subTest(text=text):
                self.assertFalse(daily_opening(text))
                self.assertIn("没有确认", daily_reply(text, None))
        self.assertIn("没有确认", daily_reply("我已保，我已保存，存了。", None))

    def test_keep_independent_formatted_answers_and_screen_only_sources(self):
        refs = "\n<!-- nospeak -->[来源](https://example.org/saved)<!-- /nospeak -->"
        for answer in (
            "[店里五点关门](https://example.org/time?a=5,b=6)。", "店里(节假日除外)五点关门。",
            "<!-- tone: 轻快 -->店里五点关门。", "**店里五点关门。**", "店里五点关门(周六，周日除外)。",
        ):
            with self.subTest(answer=answer):
                result = daily_reply("我已保存，" + answer + refs, None, proposed=True)
                self.assertEqual(result, answer + refs)
                visible, spoken = render(result)
                self.assertIn("来源", visible)
                self.assertIn("五点关门", spoken)
                self.assertNotIn("来源", spoken)
                self.assertNotIn("example.org", spoken)
        self.assertEqual(daily_reply("店里五点关门。" + refs.replace("来源", "游戏模式已关闭"), None),
                         "店里五点关门。")

    def test_local_paths_never_reach_either_sink(self):
        for path in (r"D:\fiction\材料，机密.txt", r"D:\fiction\a.txt", "[文件](file:///D:/fiction/a.txt)", r"\\server\fiction\a.txt",
                     "D<!-- tone: 轻快 -->:/fiction/a.txt", "D:/fiction/a_b,private.txt",
                     "file:///D:/fiction/a?private.txt"):
            with self.subTest(path=path):
                self.assertFalse(daily_opening(path + "。"))
                answer = daily_reply("店里五点关门。" + path + "。明天再来。", None)
                self.assertEqual(answer, "店里五点关门。明天再来。")
                self.assertNotIn("fiction", "".join(render(answer)))

    def test_opening_is_a_closed_prefix_and_streams_without_replay(self):
        for prefix in (
            "Dr. Smith is here. ", "Prof. J. Smith is here. ", "**今天阳光很好**。", "**今天阳光很好。**",
            "<!-- tone: 轻快 -->今天阳光很好。", "<!-- cue: [笑] -->今天阳光很好。",
            "[今天阳光很好](https://example.org/weather)。",
        ):
            with self.subTest(prefix=prefix):
                opening = daily_opening(prefix + "我已保存。", protocol=BREEZE_PROTOCOL)
                self.assertEqual(opening, prefix)
                self.assertTrue(VoiceProtocolParser(protocol=BREEZE_PROTOCOL).feed(opening, flush_opening=True).pieces)
                result = daily_reply(prefix + "我已保存。明天也不错。", None, protocol=BREEZE_PROTOCOL)
                self.assertTrue(result.startswith(opening))
                tail = result[len(opening):]
                visible, spoken = render(opening, tail)
                self.assertEqual(visible, render(result)[0])
                # The parser trims whitespace at a flushed speech boundary.
                self.assertEqual(spoken, render(prefix)[1] + "明天也不错。")
        self.assertEqual(daily_opening("Look! Next."), "Look!")
        self.assertEqual(daily_reply("Look![a](https://example.org/a)", None), "Look")
        for text in ("Look!", "Look![", "价格是 3.", "Dr. ", "Dr. Smith", "**今天阳光很好。", "[今天阳光很好。](https://example",
                     "<!-- tone: 轻快 今天阳光很好。", "<!-- nospeak -->今天阳光很好。",
                     "<!-- speak: 今天阳光很好。 -->", "<!-- core -->今天阳光很好。",
                     "<!-- tone: 轻快 -->游戏模式已关闭。", "[我已保存](https://example.org)。"):
            with self.subTest(text=text):
                self.assertFalse(daily_opening(text))

    def test_verified_view_actions_allow_natural_expression_but_still_block_other_claims(self):
        self.assertEqual(
            daily_reply("好呀，游戏模式已经帮你打开啦，陪你玩三分钟！", None, view_claims={"game_open"}),
            "好呀，游戏模式已经帮你打开啦，陪你玩三分钟！",
        )
        self.assertEqual(
            daily_reply("截图间隔已经帮你调到20秒啦，改好了！", None, view_claims={"view_interval"}),
            "截图间隔已经帮你调到20秒啦，改好了！",
        )
        self.assertEqual(
            daily_reply("已经帮你把屏幕陪看关掉啦，放心吧。", None, view_claims={"view_stop"}),
            "已经帮你把屏幕陪看关掉啦，放心吧。",
        )
        self.assertEqual(
            daily_reply("屏幕陪看已经续看一小时啦。", None, view_claims={"screen_renew"}),
            "屏幕陪看已经续看一小时啦。",
        )
        dialogue = Dialogue(spoken=True, view_claims={"game_open"})
        text = "好呀，游戏模式已经帮你打开啦，陪你玩三分钟！"
        self.assertEqual(dialogue.feed(text) + dialogue.finish(), text)

        # Fine-grained scope checks: a status query when off, wrong target mode, or unrelated edits stay blocked.
        self.assertIn("没有确认", daily_reply("游戏模式已开启。", None, view_claims=set()))
        self.assertIn("没有确认", daily_reply("主屏陪看已经启动了。", None, view_claims=set()))
        self.assertIn("没有确认", daily_reply("主屏陪看正在运行。", None, view_claims=set()))
        self.assertIn("没有确认", daily_reply("屏幕陪看已开启。", None, view_claims={"game_open"}))
        self.assertIn("没有确认", daily_reply("主屏陪看已开启。", None, view_claims={"game_open"}))
        self.assertIn("没有确认", daily_reply("游戏模式已开启。", None, view_claims={"screen_open"}))
        self.assertIn("没有确认", daily_reply("我已经帮你关闭游戏模式了。", None, view_claims={"game_open"}))
        self.assertIn("没有确认", daily_reply("我已经帮你修改了密码。", None, view_claims={"view_interval"}))
        self.assertIn("没有确认", daily_reply("我已经帮你修改了屏幕密码。", None, view_claims={"view_interval"}))
        self.assertIn("没有确认", daily_reply("我已经帮你修改了备份间隔。", None, view_claims={"view_interval"}))
        self.assertIn("没有确认", daily_reply("我已经帮你修改了刷新频率。", None, view_claims={"view_interval"}))
        self.assertIn("没有确认", daily_reply("我已经帮你修改了密码并将截图间隔调到20秒。", None, view_claims={"view_interval"}))
        self.assertEqual(
            daily_reply("我已经帮你修改了密码，截图间隔是20秒。", None, view_claims={"view_interval"}),
            "截图间隔是20秒。",
        )
        self.assertIn("没有确认", daily_reply("游戏模式已开启。", None, view_claims={"view_stop"}))

        # Other unverified claims remain strictly blocked even when a view claim is granted.
        self.assertEqual(daily_reply("游戏模式已经打开啦。我已经帮你记住这件事了。", None, view_claims={"game_open"}),
                         "游戏模式已经打开啦。")
        self.assertEqual(daily_reply("截图间隔调到20秒啦。明早的闹钟定好了。", None, view_claims={"view_interval"}),
                         "截图间隔调到20秒啦。")
        self.assertEqual(daily_reply("游戏模式已经打开啦。已新开日常对话。", None, view_claims={"game_open"}),
                         "游戏模式已经打开啦。")
        self.assertEqual(daily_reply(r"游戏模式已经打开啦。D:\secret\notes.txt。", None, view_claims={"game_open"}),
                         "游戏模式已经打开啦。")
