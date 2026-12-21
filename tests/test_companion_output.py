"""Offline daily-output contracts, with synthetic replies only."""
import unittest

import companion_fixtures  # noqa: F401
from voice_companion.daily_output import daily_opening, daily_reply, looks_like_receipt
from voice.voice_protocol import VoiceProtocolParser


def render(*deltas):
    parser = VoiceProtocolParser()
    chunks = [parser.feed(delta, flush_opening=True) for delta in deltas] + [parser.finish()]
    return ("".join(chunk.visible for chunk in chunks),
            "".join(piece.text for chunk in chunks for piece in chunk.pieces))


class ReceiptAutonomy(unittest.TestCase):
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
                opening = daily_opening(prefix + "我已保存。")
                self.assertEqual(opening, prefix)
                self.assertTrue(VoiceProtocolParser().feed(opening, flush_opening=True).pieces)
                result = daily_reply(prefix + "我已保存。明天也不错。", None)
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
