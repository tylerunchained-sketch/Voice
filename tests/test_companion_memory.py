"""Anonymous, temporary stores only. No audio, account, model, or live channel."""

import asyncio
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
try:
    from voice_companion.memory import Memory, daily_memory, storage
    from voice_companion.memory.review import Usage
    from voice_companion.memory.topic_match import matches, normalize, topic_query
except ZoneInfoNotFoundError as error:
    raise unittest.SkipTest("Install the companion extension's timezone data") from error


DAILY = dict(audience="reader-a", role="daily", session="day-1")
READING = dict(DAILY, role="reading", session="book-1")
OTHER = dict(DAILY, audience="reader-b")
NEW = dict(DAILY, session="day-2")


def counter(tokens, window=475000):
    return dict(total=dict(totalTokens=92000000), modelContextWindow=window,
                last=dict(totalTokens=tokens, inputTokens=tokens - 20, cachedInputTokens=tokens - 100))


def note(topic, text, *refs, keep=False):
    return dict(topic=topic, note=text, refs=list(refs), keep=keep)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "空白 记忆"
        self.now = 1797206400.0
        self.enterContext(patch.object(storage, "time", SimpleNamespace(time=lambda: self.now)))
        self.events = {}
        self.drafts = {}
        self.declined = []
        self.reopen()

    def reopen(self):
        if hasattr(self, "m"):
            self.m.close()
        self.m = Memory(self.root, experiences=self.experiences, drafts=lambda a: dict(self.drafts.get(a, {})),
                        decline=lambda a, choices: self.declined.append((a, choices)))
        self.addCleanup(self.m.close)

    def experiences(self, audience, topic, *, seen=None, budget=3200, incoming_id=None):
        found = []
        for entry in self.events.get(audience, []):
            if topic not in str(entry) or (incoming_id and entry.get("message", "") >= incoming_id):
                continue
            if seen is not None:
                if entry["id"] in seen:
                    continue
                seen.add(entry["id"])
            found.append(dict(entry))
        return found

    def settle(self, key, user="原来的来话", answer="已收到", scope=DAILY, *, source="discord_text",
               delivered=True, **options):
        self.now += 1
        return self.m.record_turn(**scope, turn_id=key, user=user, assistant=answer, source=source,
                                  delivered=delivered, **options)

    def call(self, action, topic="", *, key="", user="", scope=DAILY, **args):
        return self.m.tool("life_memory", dict(action=action, topic=topic, **args), **scope,
                           turn_id=key, user_text=user)

    def read(self, action="notes", topic="", **options):
        result = self.call(action, topic, **options)
        self.assertTrue(result["ok"], result)
        return result["items"]

    def save(self, key, topic, body, *refs, user="原来的来话", keep=False, scope=DAILY):
        result = self.call("save", key=key, user=user, scope=scope, **note(topic, body, *refs, keep=keep))
        self.assertTrue(result["ok"], result)
        return result

    def control(self, text, scope=DAILY, **kwargs):
        self.now += 1
        return self.m.command(text, **scope, **kwargs)

    def keep(self, key, user, topic, **options):
        return self.m.tool("keep_current_moment", dict(topic=topic, **options),
                           **DAILY, turn_id=key, user_text=user)["ok"]

    def recall(self, topic, key="", scope=DAILY, **options):
        result = self.m.tool("recall_context", dict(topic=topic, **options), **scope, turn_id=key)
        self.assertTrue(result["ok"])
        return result["items"]


class AccessTests(Fixture):
    def test_private_context_keeps_substantive_changes_of_mind(self):
        for text in (
            "我已经不喜欢那个电影了，我现在更喜欢纪录片。",
            "不用写代码，想聊一下故事。",
            "我不希望周五下雨。",
            "我随口问了一下，他答应了。",
            "我不知道你为什么要搜这个，能跟我讲讲吗？",
            "还记不记得你上次查了什么？",
            "你能不能记得两天前聊过的事情？",
            "你不记得我刚才提的那件事了吗？",
            "能不能告诉我不联系你的这几天你都在搜什么呢？",
            "你是不是已经忘掉了我上次跟你提的那本书？",
            "有没有什么你觉得不应该忘掉的事？",
            "那你为什么不能记住自己为什么发这条消息呢？",
            "我们分别搜了些什么？",
            "我还不希望今天查得太晚。",
            "I don't remember what you asked me.",
        ):
            self.assertTrue(daily_memory.private_turn(text), text)
        for text in (
            "今天去了看电影。别记。",
            "这段对话我不希望你保留。",
            "不用写进日记。",
            "别再提电影。",
            "不要去查以前的聊天。",
            "off the record",
            "我只说给你听。",
            "刚才那句话请帮我忘掉。",
            "我不知道你为什么会记得。以后不要再记了。",
            "I don't want you to keep this.",
        ):
            self.assertFalse(daily_memory.private_turn(text), text)

    def test_blank_opt_in_store_is_not_a_migration(self):
        self.assertEqual(self.read(), [])
        self.assertEqual(self.read("dialogue"), [])
        self.assertEqual(self.m.status(audience="reader-a"),
                         dict(paused=False, dialogue=True, quotes=True, notes=True, review_pending=0))
        self.assertEqual([p.name for p in self.root.iterdir()], ["memory.sqlite3"])
        self.m.close()
        with self.assertRaises(RuntimeError):
            self.read()
        other = self.root / "foreign"
        other.mkdir()
        path = other / "memory.sqlite3"
        path.write_bytes(b"unrelated existing bytes")
        with self.assertRaises(sqlite3.DatabaseError):
            Memory(other)
        self.assertEqual(path.read_bytes(), b"unrelated existing bytes")

    def test_separate_audiences_independent_reading_and_no_technical_or_desktop(self):
        self.save("a", "博物馆", "想再看一次兔子灯。", keep=True)
        self.settle("a")
        self.assertIn("兔子灯", self.m.context(**READING, text="展品"))
        self.assertNotIn("原来的来话", self.m.context(**READING, text="过来"))
        self.assertEqual(self.read(scope=OTHER), [])
        self.assertEqual(self.read("dialogue", scope=OTHER), [])
        self.assertNotIn("兔子灯", self.m.context(**OTHER, text="你好"))
        self.assertFalse(self.call("dialogue", scope=READING)["ok"])
        self.assertFalse(self.call("drafts", scope=READING)["ok"])
        self.save("b", "猫头鹰", "好奇这本书的开头。", scope=READING)
        self.assertIsNone(self.settle("b", scope=READING))
        self.assertIn("猫头鹰", str(self.read()))
        self.assertEqual(len(self.read("dialogue")), 1)
        self.assertIn("原来的来话", str(self.read("dialogue", scope=dict(DAILY, role="solitude"))))
        for role in ("technical", "desktop", "unknown"):
            scope = dict(DAILY, role=role)
            self.assertEqual(self.m.schemas(role), [])
            self.assertEqual(self.m.context(**scope, text="博物馆"), "")
            self.assertIsNone(self.control("暂停自动记忆", scope=scope))
            self.assertFalse(self.call("notes", scope=scope)["ok"])
            self.assertIsNone(self.settle("no-" + role, scope=scope))
        self.assertIsNone(self.settle("bad-source", source="desktop"))
        self.assertIsNone(self.settle("bad-audience", scope=dict(DAILY, audience="")))
        self.assertEqual(len(self.read("dialogue")), 1)

    def test_dialogue_metadata_and_actual_delivery(self):
        self.settle("a", "[轻声]看花", "没有播完", delivered=False, source="discord_voice",
                    occurred=1782864000, captured_at=1782864003)
        self.settle("b", "照片里是什么？", "一盆花", attachment=True)
        self.settle("c", "等待发送", "错误的送达类型", delivered="yes")
        a, = self.read("dialogue", "D1")
        self.assertEqual(a["时间"], "2026-07-01 01:00:00 BST")
        self.assertEqual(a["截图时间"], "2026-07-01 01:00:03 BST")
        self.assertEqual(a["本人"], "[轻声]看花")
        self.assertIn("转写提示", a)
        self.assertNotIn("助手", a)
        self.assertEqual(self.read("dialogue", "附件")[0]["助手"], "一盆花")
        self.assertNotIn("错误的送达类型", str(self.read("dialogue")))
        with self.m.store.connect() as db:
            self.assertEqual(db.execute("SELECT assistant FROM life_turns WHERE id=1").fetchone()[0], "")
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE life_turns SET assistant='改过的回复' WHERE id=2")
            db.execute("UPDATE life_turns SET user='改过的原文' WHERE id=1")
        self.assertNotIn("助手", self.read("dialogue", "D2")[0])
        self.assertFalse(self.read("dialogue", "D1"))

    def test_decline_cancel_duplicate_and_stale_input(self):
        user = "这段别记。"
        self.assertEqual(self.m.context(**DAILY, text=user, turn_id="private"), "")
        self.assertFalse(self.call("dialogue", key="private")["ok"])
        self.assertFalse(self.call("save", "去处", key="private", user=user, note="不要写")["ok"])
        self.assertIsNone(self.settle("private", user))
        self.save("old", "海岸", "迟到的提案。")
        self.assertIsNone(self.settle("old", "已经换了一段话。"))
        self.save("abort", "海岸", "打断的提案。")
        self.m.cancel_turn(**DAILY, turn_id="abort")
        self.assertIsNone(self.settle("abort"))
        self.assertFalse(self.call("notes", key="abort")["ok"])
        self.settle("never", completed=False)
        self.settle("never")
        self.assertFalse(self.read())
        self.assertFalse(self.read("dialogue"))
        self.assertEqual(self.settle("good"), "D1")
        self.assertIsNone(self.settle("good", "重放消息"))
        self.assertNotIn("重放", str(self.read("dialogue")))

    def test_delayed_input_cannot_be_relabelled_by_a_following_tool_request(self):
        old = self.now
        self.control("暂停自动记忆")
        self.control("恢复自动记忆")
        self.assertFalse(self.m.context(**DAILY, text="迟到的来话", turn_id="late", occurred=old))
        self.assertFalse(self.call("notes", key="late", user="迟到的来话")["ok"])
        self.assertIsNone(self.settle("late", "迟到的来话"))
        self.assertFalse(self.read("dialogue"))

    def test_pending_turn_cannot_move_between_audiences_roles_or_sessions(self):
        self.m.context(**DAILY, text="本人刚才的话", turn_id="current")
        for scope in (OTHER, READING, NEW):
            self.assertFalse(self.call("notes", key="current", scope=scope)["ok"])
            self.assertIsNone(self.settle("current", "本人刚才的话", scope=scope))
        self.assertEqual(self.settle("current", "本人刚才的话"), "D1")
        self.assertFalse(self.read("dialogue", scope=OTHER))
        self.m.context(**DAILY, text="来晚的回复", turn_id="before-reset")
        self.m.reset_session(**DAILY)
        self.reopen()
        self.assertIsNone(self.settle("before-reset", "来晚的回复", scope=NEW))
        self.assertEqual([x["id"] for x in self.read("dialogue", scope=NEW)], ["D1"])

    def test_pause_is_shared_with_reading_and_ownership_applies_even_while_paused(self):
        self.save("day", "公园", "今天有小雨。")
        self.settle("day")
        self.save("late", "公园", "不该再写的提案。")
        old = self.now
        self.control("暂停自动记忆", source="discord_voice")
        self.assertEqual(self.m.context(**DAILY, text="还记得吗"), "")
        self.assertFalse(self.call("notes", scope=READING)["ok"])
        self.assertFalse(self.m.visible("reader-a", "D1"))
        self.assertTrue(self.m.status(audience="reader-a")["paused"])
        self.control("恢复自动记忆", source="discord_voice")
        self.control("恢复自动记忆", occurred=old)
        self.assertTrue(self.m.status(audience="reader-a")["paused"])
        self.assertNotIn("已撤回", self.control("撤回回忆 M1", OTHER))
        self.assertIn("已撤回", self.control("撤回回忆 M1"))
        self.control("恢复自动记忆", scope=READING)
        self.assertIsNone(self.settle("late"))
        self.assertFalse(self.read())
        self.reopen()
        self.assertIsNone(self.settle("delayed", occurred=old))
        self.assertEqual([row["id"] for row in self.read("dialogue")], ["D1"])

    def test_independent_retention_switches_are_durable_and_rechecked(self):
        self.m.configure(audience="reader-a", dialogue=False, quotes=False)
        self.save("a", "明天", "想去散步。")
        self.assertFalse(self.keep("a", "原来的来话", "来话"))
        self.assertIsNone(self.settle("a"))
        self.reopen()
        self.assertFalse(self.call("dialogue")["ok"])
        self.assertEqual(self.read()[0]["依据"], [])
        self.m.configure(audience="reader-a", quotes=True, notes=False)
        self.assertFalse(self.call("notes")["ok"])
        self.assertTrue(self.keep("b", "我想学跳舞。", "跳舞"))
        self.settle("b", "我想学跳舞。")
        self.assertEqual(self.recall("跳舞")[0]["id"], "Q1")
        self.m.configure(audience="reader-a", quotes=False)
        self.assertFalse(self.m.visible("reader-a", "Q1"))
        self.assertEqual(self.m.context(**DAILY, text="跳舞"), "")
        self.assertIn("已撤回", self.control("撤回【跳舞】"))
        self.m.configure(audience="reader-a", quotes=True)
        self.assertFalse(self.recall("跳舞"))


    def test_cross_model_context_only_contains_current_delivered_visible_pairs(self):
        scope = dict(audience="reader-a", session="day-1")
        self.settle("first", "第一句", "先回答")
        self.settle("second", "第二句", "再回答")
        self.settle("lost", "第三句", "没有送达", delivered=False)
        self.settle("other", "他人的内容", scope=OTHER)
        self.settle("reading", "阅读频道的内容", scope=READING)
        self.settle("fourth", "第四句", "最后回答", source="discord_voice")
        self.control("撤回回忆 D2")
        pairs = self.m.recent(**scope, limit=2)
        self.assertEqual([p["user"] for p in pairs], ["第一句", "第四句"])
        self.assertEqual([p["assistant"] for p in pairs], ["先回答", "最后回答"])
        self.assertEqual(self.m.recent(**scope, limit=1), pairs[-1:])
        self.assertEqual(pairs[-1]["source"], "discord_voice")
        self.assertEqual(self.m.recent(**scope, limit=0), [])
        self.assertFalse(self.m.recent(audience="reader-a", session="book-1"))
        self.control("暂停自动记忆")
        self.assertFalse(self.m.recent(**scope))
        self.control("恢复自动记忆")
        self.m.configure(audience="reader-a", dialogue=False)
        self.assertFalse(self.m.recent(**scope))
        self.m.configure(audience="reader-a", dialogue=True)
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE life_turns SET assistant='修改过' WHERE user='第四句'")
        self.assertEqual(self.m.recent(**scope), pairs[:1])
        self.m.reset_session(**DAILY)
        self.assertFalse(self.m.recent(**scope))


class OriginTests(Fixture):
    def setUp(self):
        super().setUp()
        with self.m.store.connect(write=True) as db:
            for n, (source, topic, body) in enumerate([
                ("document", "航海笔记", "离港以前先看潮汐表。"),
                ("voice_summary", "上课时间", "周三通常有课。"),
                ("profile_document", "平时口味", "茉莉花茶"),
            ], 1):
                db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (n, DAILY["audience"], topic, 1, f"row{n}", source, self.now - 100,
                            body, 0, storage.digest(body)))
                db.execute("INSERT INTO terms VALUES(?,?,?)", (topic[:2], topic, n))

    def test_search_keeps_summary_and_document_attribution(self):
        doc, = self.recall("潮汐表", key="doc")
        self.assertEqual(doc["摘录"], "离港以前先看潮汐表。")
        self.assertIn("入库时间", doc)
        self.assertNotIn("quote", doc)
        summary, = self.recall("Q2", key="summary", scope=READING)
        self.assertEqual(summary["大意"], "周三通常有课。")
        self.assertIn("语音", summary["来源"])
        self.assertNotIn("quote", summary)
        self.assertFalse(self.recall("航海笔记", key="other", scope=OTHER))

    def test_no_document_in_opening_or_solitude_quote_menu(self):
        self.control("记住【书店】想看楼下那家新书店。")
        unrelated = self.m.context(**DAILY, text="早上好", turn_id="open")
        self.assertIn("新书店", unrelated)
        self.assertNotIn("潮汐表", unrelated)
        self.assertNotIn("周三通常", unrelated)
        self.assertNotIn("茉莉花茶", unrelated)
        self.assertEqual([item["topic"] for item in self.m.quotes(audience="reader-a")], ["书店"])
        self.m.profile_topics = ("平时口味",)
        matched = self.m.context(**READING, text="航海笔记里写了什么", turn_id="matched")
        self.assertIn("茉莉花茶", matched)
        self.assertIn("潮汐表", matched)
        self.assertNotIn("本人选留的原话", matched)
        self.assertNotIn("本人资料的当前原话", matched)
        self.assertIn("文档摘录", matched)

    def test_correct_and_withdraw_recheck_the_linked_note(self):
        doc, = self.recall("航海笔记", key="old")
        self.save("old", "旅行准备", "出海前再查一遍。", doc["id"])
        self.settle("old")
        self.assertTrue(self.read())
        self.assertIn("已更正", self.control("更正【航海笔记】v1改成早上到港。"))
        self.assertFalse(self.read())
        self.assertFalse(self.m.visible("reader-a", doc["id"]))
        self.assertIn("早上到港", self.recall("航海笔记", key="new")[0]["quote"])
        self.assertIn("已撤回", self.control("撤回【上课时间】"))
        self.assertFalse(self.recall("上课时间", key="check", scope=READING))
        self.assertFalse(self.m.visible("reader-a", "Q2"))

    def test_paused_or_disabled_material_does_not_reappear_in_the_other_room(self):
        self.m.profile_topics = ("平时口味",)
        self.control("暂停自动记忆")
        self.assertNotIn("茉莉花茶", self.m.context(**READING, text="平时口味", turn_id="paused"))
        self.assertFalse(self.m.visible("reader-a", "Q3"))
        self.control("恢复自动记忆")
        self.assertTrue(self.m.visible("reader-a", "Q3"))
        self.m.configure(audience="reader-a", quotes=False)
        self.assertNotIn("茉莉花茶", self.m.context(**READING, text="平时口味", turn_id="disabled"))
        self.assertFalse(self.m.visible("reader-a", "Q3"))
        self.assertFalse(self.m.tool("recall_context", {"topic": "平时口味"}, **DAILY, turn_id="no")["ok"])


class QuoteTests(Fixture):
    def test_only_exact_contiguous_owner_passage_and_one_per_turn(self):
        user = "今晚我不去看电影。我明天想去听音乐。"
        self.assertFalse(self.keep("one", user, "电影", quote="去看电影"))
        self.assertFalse(self.keep("one", user, "音乐", quote="我明天一定听音乐。"))
        self.assertTrue(self.keep("one", user, "日程，音乐", quote="我明天想去听音乐。"))
        self.assertFalse(self.keep("one", user, "电影", quote="今晚我不去看电影。"))
        self.assertEqual(self.recall("日程"), [])
        self.settle("one", user)
        item, = self.recall("音乐")
        self.assertEqual(item["quote"], "我明天想去听音乐。")
        self.assertEqual(self.recall("日程")[0]["id"], item["id"])
        self.assertEqual(self.m.quotes(audience="reader-a", seen={item["id"]}), [])
        self.assertTrue(self.keep("two", "好呀。", "演出"))
        self.settle("two", "好呀。")
        self.assertEqual(self.recall("演出")[0]["quote"], "好呀。")

    def test_quote_revision_invalidates_original_dialogue_and_linked_notes(self):
        text = "我喜欢早场电影。"
        self.assertTrue(self.keep("a", text, "早场电影"))
        self.save("a", "影厅", "想试试早场。", user=text)
        self.settle("a", text)
        self.assertEqual(len(self.read()), 1)
        self.assertIn("版本不符", self.control("更正【早场电影】v2改成周五晚上"))
        self.assertIn("v2", self.control("更正【早场电影】v1改成周五晚上"))
        self.assertFalse(self.m.visible("reader-a", "Q1"))
        self.assertFalse(self.read("dialogue"))
        self.assertFalse(self.read())
        self.assertEqual(self.recall("早场电影")[0]["quote"], "改成周五晚上")
        self.control("撤回【早场电影】")
        self.assertFalse(self.recall("早场电影"))
        self.keep("b", text, "换个名字")
        self.settle("b", text)
        self.assertFalse(self.recall("换个名字"))

    def test_natural_edit_and_explicit_privacy_qualifiers(self):
        self.assertIn("v1", self.control("记住【旅行】下次去湖边。"))
        self.assertIn("v2", self.control("请把旅行的记忆改成下次去海边。"))
        self.assertIn("海边", self.recall("旅行")[0]["quote"])
        self.assertIn("已撤回", self.control("请忘掉关于旅行的记录。"))
        for text in ("记住【甜点】我喜欢奶茶，别保存。", "记住【电影】这是例子", "记住【主题】off the record"):
            self.control(text)
        self.assertFalse(self.recall(""))

    def test_confirmed_receipts_reread_and_role_isolation(self):
        self.control("记住【画展】下次去看墙画。")
        self.assertTrue(self.recall("画展", "x"))
        self.assertFalse(self.recall("画展", "x"))
        self.m.cancel_turn(**DAILY, turn_id="x")
        self.assertTrue(self.recall("画展", "y"))
        self.settle("y")
        self.assertFalse(self.recall("画展", "z"))
        self.assertTrue(self.recall("画展", "z", reread=True))
        self.assertTrue(self.recall("画展", "other", scope=READING))
        self.assertFalse(self.recall("画展", scope=OTHER))
        self.m.usage(**DAILY, compacted=True)
        self.assertTrue(self.recall("画展", "after"))

    def test_word_boundaries_and_query_length(self):
        self.assertTrue(matches("café", normalize("读CAFÉ吧")))
        self.assertFalse(matches("art", normalize("cart")))
        self.assertFalse(matches("art", normalize("İart")))
        self.assertFalse(matches("art", normalize("artİ")))
        self.assertEqual(topic_query(" " * 4096 + "art"), "")
        self.assertEqual(topic_query("ﬃ" * 2000), "")
        self.control("记住【art】watercolour")
        self.assertFalse(self.recall("cart"))
        self.assertTrue(self.recall("art"))


class RecollectionTests(Fixture):
    def test_old_tool_and_new_session_can_check_the_original_without_injecting_it(self):
        text = "昨晚修了黄铜齿轮。"
        legacy = '回忆：{"action":"save","topic":"修复","note":"想再聊机械。","keep":true}'
        result = self.m.tool("recall_context", {"topic": legacy}, **DAILY, turn_id="a", user_text=text)
        self.assertTrue(result["ok"])
        self.assertFalse(self.read())
        self.settle("a", text)
        self.m.reset_session(**DAILY, new_session=NEW["session"])
        self.reopen()
        prompt = self.m.context(**NEW, text="早上好。")
        self.assertIn("想再聊机械", prompt)
        self.assertNotIn("黄铜齿轮", prompt)
        items = self.recall('回忆：{"action":"dialogue","topic":"齿轮"}', scope=NEW)
        self.assertEqual(items[0]["本人"], text)
        self.assertFalse(self.m.tool("recall_context", {"topic": "回忆：坏数据"}, **NEW)["ok"])

    def test_offer_is_local_to_turn_and_invalid_or_hidden_sources_cannot_return(self):
        self.settle("a")
        self.read("dialogue", "D1", key="b")
        refused = self.call("save", "旅行", key="c", user="原来的来话", note="未查过", refs=["D1"])
        self.assertFalse(refused["ok"])
        self.save("b", "旅行", "我想看看晨雾。", "D1")
        self.control("撤回回忆 D1")
        self.settle("b")
        self.assertFalse(self.read())
        for args in (dict(note="假的", refs=["D99"]), dict(note="假的", keep="yes"),
                     dict(note="假的", refs=["P3"]), dict(note="假的", unexpected=True)):
            self.assertFalse(self.call("save", "旅行", key="x", user="今天", **args)["ok"])

    def test_literal_search_by_id_date_and_text_does_not_match_field_names(self):
        self.save("a", "雨后", "等一束光。")
        self.settle("a")
        for index in range(9):
            self.settle("other" + str(index), user="别的话题")
        self.assertEqual(len(self.read("dialogue", "2026-12-14")), 10)
        self.assertEqual([x["id"] for x in self.read("dialogue", "d1")], ["D1"])
        self.assertEqual(self.read("dialogue", "本人"), [])
        self.assertEqual(self.read(topic="当前版本"), [])
        self.assertEqual(self.read(topic="一束光")[0]["id"], "M1")

    def test_transitive_experience_revocation_and_actual_contact_before_reply(self):
        self.events["reader-a"] = [
            {"id": "E1", "message": "100", "已发原文": "去看星星吗？", "联系缘由": "想看看银河。"},
            {"id": "E2", "message": "300", "已发原文": "新的消息"},
        ]
        first = self.m.context(**DAILY, turn_id="a", text="为什么提起这个？", incoming_id="200")
        self.assertIn("银河", first)
        self.assertNotIn("新的消息", first)
        self.assertEqual([x["id"] for x in self.read("experience", key="a")], ["E1"])
        self.assertFalse(self.read("experience", key="a"))
        self.save("a", "银河", "想一起找北斗七星。", "E1", user="为什么提起这个？")
        self.settle("a", user="为什么提起这个？")
        self.assertEqual(self.read(key="b")[0]["依据"], ["D1", "E1"])
        self.save("b", "北斗", "这周想去山里。", "M1")
        self.settle("b")
        self.assertTrue(self.m.visible("reader-a", "M2"))
        self.assertFalse(self.m.visible("reader-b", "M2"))
        self.events["reader-a"].clear()
        self.assertFalse(self.m.visible("reader-a", "M2"))
        self.assertFalse(self.read())
        self.assertNotIn("北斗", self.m.context(**DAILY, text="那晚怎么样？"))

    def test_latest_available_topic_controls_priority_even_when_querying_old_text(self):
        self.save("one", "海岸", "想去看灯塔。", keep=True)
        self.settle("one")
        self.save("two", "海岸", "后来去过了。")
        self.settle("two")
        self.save("three", "树林", "那里有野兔。")
        self.settle("three")
        self.assertFalse(self.read(topic="M1")[0]["当前挂念"])
        self.assertFalse(self.read(topic="灯塔")[0]["当前挂念"])
        self.assertNotIn("灯塔", self.m.context(**NEW, text="早安"))
        self.control("撤回回忆 M2")
        self.assertTrue(self.read(topic="M1")[0]["当前挂念"])
        prompt = self.m.context(**NEW, text="早安")
        self.assertLess(prompt.index("灯塔"), prompt.index("野兔"))
        self.save("four", "海岸", "看过了。")
        self.settle("four")
        self.control("撤回回忆 D4")
        self.assertTrue(self.read(topic="M1")[0]["当前挂念"])

    def test_a_single_oversize_item_is_whole_on_manual_lookup(self):
        long_note = "某个具体细节。" * 3000
        self.save("a", "窗", "有光。", keep=True)
        self.save("a", "海", long_note, keep=True)
        self.settle("a")
        self.assertLess(len(self.m.context(**NEW, text="早啊")), 6000)
        self.assertEqual(self.read(key="b")[0]["我的记忆"], long_note)
        self.assertEqual(self.read(key="b")[0]["主题"], "窗")
        self.assertFalse(self.read(key="b"))
        self.assertEqual(self.read(topic="M2", key="b")[0]["我的记忆"], long_note)

    def test_drafts_can_only_be_declined_exactly_as_offered_after_turn_completion(self):
        self.drafts["reader-a"] = {"Pa": "想去散步吗？", "Pb": "喜欢海风吗？", "Pc": "早上好。"}
        text = "刚散过步。"
        prompt = self.m.context(**DAILY, text=text, turn_id="x")
        self.assertIn("尚有未发草稿", prompt)
        self.assertNotIn("喜欢海风", prompt)
        self.assertFalse(self.call("skip", "Pa", key="x")["ok"])
        self.assertEqual(len(self.call("drafts", key="x")["drafts"]), 3)
        for ref in ("Pa", "Pb", "Pc"):
            self.assertTrue(self.call("skip", ref, key="x")["ok"])
        self.assertFalse(self.declined)
        self.drafts["reader-a"].pop("Pa")
        self.drafts["reader-a"]["Pb"] = "改过的草稿"
        self.settle("x", text)
        self.assertEqual(self.declined, [("reader-a", {"Pc": "早上好。"})])
        self.call("drafts", key="y", user=text)
        self.assertTrue(self.call("skip", "Pb", key="y")["ok"])
        self.settle("y", text, completed=False)
        self.assertEqual(len(self.declined), 1)
        self.assertNotIn("草稿", str(self.read("dialogue")))

    def test_snapshot_controls_and_tool_definitions_are_role_scoped(self):
        names = {s["name"] for s in self.m.schemas("daily")}
        self.assertEqual(names, {"life_memory", "keep_current_moment", "recall_context"})
        public = self.m.schemas("daily")
        public[0]["inputSchema"]["properties"]["action"]["enum"].clear()
        self.assertIn("save", self.m.schemas("daily")[0]["inputSchema"]["properties"]["action"]["enum"])
        private = dict(DAILY, role="solitude")
        self.assertFalse(self.call("save", "事", user="正文", scope=private, key="v", note="测试")["ok"])
        self.assertFalse(self.call("drafts", key="v", scope=private)["ok"])
        self.assertNotIn("keep_current_moment", [s["name"] for s in self.m.schemas("solitude")])

    def test_blocked_edits_cannot_be_replayed_even_when_typed_at_a_later_time(self):
        self.control("暂停自动记忆", turn_id="pause")
        self.control("恢复自动记忆", turn_id="resume")
        self.control("暂停自动记忆", turn_id="pause")
        self.assertFalse(self.m.status(audience="reader-a")["paused"])
        self.control("暂停自动记忆", turn_id="second")
        self.control("恢复自动记忆", turn_id="resume")
        self.assertTrue(self.m.status(audience="reader-a")["paused"])


class ReviewTests(Fixture):
    def review(self, scope=DAILY, idle=60):
        return self.m.review(audience=scope["audience"], session=scope["session"], idle_seconds=idle)

    def finish(self, job, *entries, scope=DAILY, **kwargs):
        return self.m.finish_review(audience=scope["audience"], session=scope["session"],
                                    turn_id=job["turn_id"], result={"entries": list(entries)}, **kwargs)

    def test_bad_usage_and_lifetime_never_replace_pending_progress(self):
        for value in (None, {}, {"last": "oops"}, counter(-1), counter(True), counter(0),
                      {"last": dict(inputTokens=5, cachedInputTokens=6, totalTokens=7)}):
            self.assertIsNone(Usage.parse(value))
        self.settle("a")
        self.m.usage(**DAILY, usage=counter(379999))
        self.assertFalse(self.review())
        self.m.usage(**DAILY, usage=counter(380000))
        self.m.usage(**DAILY, usage=counter(10000))
        self.m.usage(**DAILY, usage={"last": 42})
        self.reopen()
        self.assertFalse(self.review(idle=59))
        first = self.review()
        self.assertEqual(first["kind"], "compaction")
        self.assertFalse(self.review())
        self.assertTrue(self.finish(first))
        self.assertFalse(self.review())
        self.m.usage(**DAILY, usage=counter(440000))
        self.assertFalse(self.review())
        self.m.usage(**DAILY, compacted=True)
        self.m.usage(**DAILY, usage=counter(440000))
        self.assertFalse(self.review(idle=14))
        self.assertTrue(self.review(idle=15))
        self.assertTrue(Usage.parse(counter(220000, 258400)).due)

    def test_missed_compaction_preemption_and_private_results(self):
        self.settle("a", "我选那件有尘埃的展品。")
        self.m.usage(**DAILY, usage=counter(440000))
        self.m.usage(**DAILY, compacted=True)
        self.m.usage(**DAILY, usage=counter(25000))
        first = self.review()
        self.assertIn("已经压缩过", first["prompt"])
        self.assertIn("尘埃", first["prompt"])
        self.assertFalse(self.finish(first, note("展品", "迟到结果"), interrupted=True))
        job = self.review()
        self.assertNotEqual(job["turn_id"], first["turn_id"])
        self.m.usage(**DAILY, compacted=True)
        self.assertTrue(self.finish(job, note("展品", "错误依据", "D99"),
                                    note("展品", "光穿过尘埃。", "D1", keep=True)))
        self.assertFalse(self.review())
        self.assertEqual([x["我的记忆"] for x in self.read()], ["光穿过尘埃。"])
        self.assertEqual(len(self.read("dialogue")), 1)
        self.assertIn("光穿过尘埃", self.m.context(**DAILY, text="我回来了。"))

    def test_expired_claim_or_changed_source_never_consumes_newer_opportunity(self):
        self.settle("day")
        self.m.usage(**DAILY, usage=counter(390000))
        first = self.review()
        self.now += 301
        second = self.review()
        self.assertFalse(self.call("dialogue", key=first["turn_id"], scope=dict(DAILY, role="solitude"))["ok"])
        self.assertFalse(self.finish(first, note("晚到", "过期决定")))
        self.assertFalse(self.call("dialogue", key=first["turn_id"], scope=dict(DAILY, role="solitude"))["ok"])
        self.assertTrue(self.m.review_current(audience="reader-a", session="day-1", turn_id=second["turn_id"]))
        self.control("撤回回忆 D1")
        self.assertFalse(self.m.review_current(audience="reader-a", session="day-1", turn_id=second["turn_id"]))
        self.assertFalse(self.finish(second, note("已失效", "不应保存")))
        self.assertFalse(self.read())

    def test_new_session_pages_are_whole_in_order_and_resumed_without_duplicate_notes(self):
        self.settle("a", "第一段" * 17000)
        self.settle("b", "第二段")
        self.settle("c", "第三段")
        self.assertTrue(self.m.reset_session(**DAILY, new_session="day-2"))
        self.assertFalse(self.m.reset_session(**DAILY, new_session="day-2"))
        self.assertIsNone(self.settle("late", "过期发言"))
        self.assertFalse(self.review(DAILY))
        self.assertFalse(self.review(NEW, idle=59))
        job = self.review(NEW)
        self.assertIn("第一段" * 17000, job["prompt"])
        self.assertNotIn("第二段", job["prompt"])
        self.assertTrue(self.finish(job, note("主题一", "先看看开头。"), scope=NEW))
        self.reopen()
        page = self.review(NEW)
        self.assertNotIn("第一段", page["prompt"])
        self.assertLess(page["prompt"].index("第二段"), page["prompt"].index("第三段"))
        self.assertTrue(self.finish(page, note("主题二", "看看结尾。", "D3"), scope=NEW))
        self.assertFalse(self.review(NEW))
        self.assertEqual(self.read(topic="主题一", scope=NEW)[0]["依据"], ["D1"])
        self.control("撤回回忆 D1", NEW)
        self.assertEqual([x["主题"] for x in self.read(scope=NEW)], ["主题二"])

    def test_old_session_review_is_scoped_and_never_replaces_a_new_decision(self):
        self.settle("a", "周末想去散步。")
        self.m.reset_session(**DAILY)
        self.save("b", "散步", "已经去过了。", scope=NEW)
        self.settle("b", scope=NEW)
        job = self.review(NEW)
        private = dict(NEW, role="solitude")
        rows = self.read("dialogue", key=job["turn_id"], scope=private)
        self.assertEqual([x["id"] for x in rows], ["D1"])
        self.assertTrue(self.finish(job, note("散步", "旧的想法。", "D1", keep=True), scope=NEW))
        new, old = self.read(scope=NEW)
        self.assertEqual(new["我的记忆"], "已经去过了。")
        self.assertFalse(old["当前挂念"])

    def test_only_nonempty_daily_sessions_enqueue_and_interruption_preserves_ranges(self):
        self.settle("reading", scope=READING)
        self.m.reset_session(**READING)
        self.m.reset_session(**dict(DAILY, session="empty"))
        self.assertFalse(self.review(NEW))
        self.settle("a", "上一段对话")
        self.m.reset_session(**DAILY)
        old = self.review(NEW)
        self.settle("b", "新的一段对话", scope=NEW)
        self.m.reset_session(**NEW)
        self.assertFalse(self.finish(old, note("错过", "过期决定"), scope=NEW))
        third = dict(DAILY, session="third")
        self.assertEqual(self.m.status(audience="reader-a")["review_pending"], 2)
        for expected in ("上一段对话", "新的一段对话"):
            job = self.review(third)
            self.assertIn(expected, job["prompt"])
            self.assertTrue(self.finish(job, scope=third))
        self.assertFalse(self.review(third))

    def test_failed_review_waits_and_withdrawn_pages_skip_the_model(self):
        self.settle("a")
        self.m.reset_session(**DAILY)
        job = self.review(NEW)
        self.assertFalse(self.m.finish_review(audience="reader-a", session="day-2", turn_id=job["turn_id"]))
        self.assertFalse(self.review(NEW))
        self.control("撤回回忆 D1", NEW)
        self.now += 300
        self.assertFalse(self.review(NEW))
        self.assertEqual(self.m.status(audience="reader-a")["review_pending"], 0)


class ClosingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.db = sqlite3.connect(self.root / "solitude.sqlite3")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE drafts(body TEXT)")
        self.when = self.now - 86400
        self.day = "2026-12-13"

    def stage(self, entries=None):
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("INSERT INTO drafts VALUES('待发送的独立草稿')")
        count = self.m.stage_closing(self.db, audience="reader-a", session="day-1", turn_id="closing",
                                     day=self.day, entries=entries if entries is not None else [
                                         note("散步", "想到海边走走。", keep=True)], created=self.when)
        return count

    def recover(self, audience="reader-a", **options):
        self.db.execute("BEGIN IMMEDIATE")
        result = self.m.recover_closing(self.db, audience=audience, **options)
        self.db.commit()
        return result

    def test_busy_store_and_restart_across_midnight_preserve_old_time_and_new_decision(self):
        with self.m.store.connect(write=True):
            self.assertEqual(self.stage(), 1)
            self.db.commit()
            self.assertIsNone(self.recover())
        self.reopen()
        self.save("new", "散步", "已经去海边走过了。")
        self.settle("new")
        self.assertEqual(self.recover(), self.day)
        self.assertIsNone(self.recover())
        new, old = self.read()
        self.assertEqual(old["记录时间"], storage.stamp(self.when))
        self.assertFalse(old["当前挂念"])
        self.assertIn("已经", new["我的记忆"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM drafts").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM closing_memories").fetchone()[0], 0)

    def test_rollback_before_first_commit_never_leaves_a_pending_copy(self):
        self.assertEqual(self.stage(), 1)
        self.db.rollback()
        self.assertFalse(self.recover())
        self.assertFalse(self.read())
        self.assertEqual(self.db.execute("SELECT count(*) FROM drafts").fetchone()[0], 0)

    def test_lost_acknowledgement_does_not_replay_or_revive_a_withdrawn_note(self):
        self.stage()
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.assertEqual(self.m.recover_closing(self.db, audience="reader-a"), self.day)
        self.db.rollback()
        self.control("撤回回忆 M1")
        self.reopen()
        self.assertEqual(self.recover(), self.day)
        self.assertFalse(self.read())
        with self.m.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM life_notes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM life_closings").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM drafts").fetchone()[0], 1)

    def test_recovery_rechecks_references_permissions_and_interruptions(self):
        self.settle("a")
        self.events["reader-a"] = [{"id": "E1", "经历": "阅读"}]
        offered = self.m.offer(audience="reader-a", session="day-1", turn_id="closing", refs=["D1", "E1", "D99"])
        self.assertEqual(offered, ["D1", "E1"])
        self.assertEqual(self.stage([note("阅读", "想到一首诗。", "D1", "E1"),
                                     note("猜测", "不应被保存。", "M99")]), 1)
        self.db.commit()
        self.assertFalse(self.recover("reader-b"))
        self.control("暂停自动记忆")
        self.assertFalse(self.recover())
        self.control("恢复自动记忆")
        still_allowed = iter((True, True, False))
        self.assertFalse(self.recover(permitted=lambda: next(still_allowed)))
        self.assertFalse(self.read())
        with self.m.store.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM life_closings").fetchone())
        self.events.clear()
        self.assertEqual(self.recover(), self.day)
        self.assertFalse(self.read())

    def test_private_tool_citations_require_a_real_offer_and_no_drafts(self):
        self.settle("a")
        scope = dict(DAILY, role="solitude")
        self.assertEqual(self.read("dialogue", key="closing", scope=scope)[0]["id"], "D1")
        self.assertEqual(self.stage([note("交流", "这件事可以再想想。", "D1"),
                                     note("未查过", "忽略。", "E9")]), 1)
        self.db.commit()
        self.assertTrue(self.recover())
        self.assertTrue(self.m.visible("reader-a", "M1"))
        self.control("撤回回忆 D1")
        self.assertFalse(self.m.visible("reader-a", "M1"))

    def test_solitude_reflection_rechecks_quote_through_experience_and_closing_note(self):
        from voice_companion.solitude import Solitude

        self.control("记住【旅行】偶尔坐海边的小火车。")
        self.settle("one", "还有一次天快黑了去看灯。")
        self.now += 19 * 3600
        options = dict(enabled=True, worker_enabled=True, recall_enabled=True, reflect=True, daily_topics=1)
        sol = Solitude(self.root, options, memory=self.m, clock=lambda: self.now)
        self.addCleanup(sol.close)
        self.m.experiences = sol.experiences
        self.m.visible_event = sol.visible
        self.m.drafts = sol.drafts
        self.m.decline = sol.decline
        calls = []

        async def model(purpose, prompt, *, turn_id, image=None):
            calls.append(purpose)
            if purpose == "solitude.plan":
                return dict(venue="relationship", query="", curiosity="想看看原因。")
            if purpose == "solitude.pick_quote":
                self.assertIn("海边的小火车", prompt)
                return dict(pick="1")
            if purpose == "solitude.reflect":
                return dict(thought="或许是想看海边岩石上闪烁的亮光。", topics="海边，日落，岩石",
                            finding="天黑后可以看到灯塔。")
            self.assertEqual(purpose, "solitude.closing")
            event, = sol.experiences("reader-a")
            self.assertIn(event["id"], prompt)
            pair, = self.read("dialogue", "D1", key=turn_id, scope=dict(DAILY, role="solitude"))
            return dict(entries=[note("晚霞", "以后想看看天黑的海边。", event["id"], pair["id"], keep=True)])

        state = asyncio.run(sol.explore(audience="reader-a", session="day-1", available=lambda: True,
                                        ask_turn=model, quiet_seconds=700))
        self.assertEqual(state["status"], "done")
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.read()[0]["主题"], "晚霞")
        self.assertIn("天黑的海边", self.m.context(**NEW, text="后来呢？"))
        self.assertEqual(len(self.read("dialogue")), 1)
        self.control("撤回【旅行】")
        self.assertFalse(sol.experiences("reader-a"))
        self.assertFalse(self.read())
        self.assertFalse(self.m.visible("reader-a", "M1"))


class RaceTests(Fixture):
    def test_a_paused_or_interrupted_turn_cannot_return_on_retry(self):
        self.m.context(**DAILY, text="暂停之前", turn_id="old")
        self.control("暂停自动记忆")
        self.assertFalse(self.m.context(**DAILY, text="暂停期间", turn_id="paused"))
        self.control("恢复自动记忆")
        for key, text in (("old", "暂停之前"), ("paused", "暂停期间")):
            for _ in range(2):
                self.assertIsNone(self.settle(key, text))
        self.assertFalse(self.read("dialogue"))

    def test_compaction_inside_a_turn_does_not_mark_the_new_window_as_informed(self):
        self.control("记住【饮料】偏爱柠檬茶。")
        self.save("a", "饮料", "备些热茶。", keep=True)
        self.settle("a")
        self.assertIn("热茶", self.m.context(**DAILY, text="早安", turn_id="before"))
        self.m.usage(**DAILY, compacted=True)
        self.settle("before", "早安")
        after = self.m.context(**DAILY, text="你好", turn_id="after")
        self.assertIn("热茶", after)
        self.assertIn("柠檬茶", after)

    def test_no_two_reviews_of_one_thread_while_a_page_is_being_reviewed(self):
        self.settle("a")
        self.m.reset_session(**DAILY)
        self.settle("b", scope=NEW)
        self.m.reset_session(**NEW)
        args = dict(audience="reader-a", session="third", idle_seconds=90)
        self.assertTrue(self.m.review(**args))
        self.assertFalse(self.m.review(**args))

    def test_local_failure_rolls_back_review_and_progress_together(self):
        self.settle("day")
        self.m.reset_session(**DAILY)
        job = self.m.review(audience="reader-a", session="day-2", idle_seconds=65)
        with self.m.store.connect(write=True) as db:
            db.execute("""CREATE TRIGGER fail_write BEFORE INSERT ON life_notes
                          BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.m.finish_review(audience="reader-a", session="day-2", turn_id=job["turn_id"],
                                 result={"entries": [note("下次", "再试一次。")]})
        with self.m.store.connect(write=True) as db:
            db.execute("DROP TRIGGER fail_write")
        self.assertFalse(self.read(scope=NEW))
        self.assertEqual(self.m.status(audience="reader-a")["review_pending"], 1)
        self.now += 301
        self.assertTrue(self.m.review(audience="reader-a", session="day-2", idle_seconds=90))
