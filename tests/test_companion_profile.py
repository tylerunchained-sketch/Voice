"""Anonymous, isolated tests of the profile and its real dialogue, desktop and scheduler boundaries."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, PropertyMock

from companion_fixtures import DISCORD, READING, TECH, SessionTest
from voice_companion.management import manage
from voice_companion.memory import Memory, fact_jobs, fact_store, storage
from voice_companion.memory.facts import Profile
from voice_companion.workspace import Workspace


def fact(value="星霜城", quote=None, topic="出生地", *, category="基本信息", kind="fixed", change="add"):
    return dict(topic=topic, category=category, value=value, quote=quote or f"我是在{value}出生的",
                kind=kind, change=change)


def city(name, change="add"):
    return fact(name, f"我现在住在{name}", "现居城市", kind="phase", change=change)


def taste(value="蓝调"):
    return fact(value, f"我一直喜欢听{value}", "音乐偏好", category="兴趣", kind="preference")


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.who = "demo"
        self.snapshot = fact_store.snapshot_path(self.root, self.who)
        self.m = Memory(self.root)
        self.m.configure(audience=self.who, facts=True)
        self.n = 0
        self.base = dict(audience=self.who, role="daily", session="one")

    def say(self, entry=None, *, text=None, source="discord_text", options=None, expect=True):
        self.n += 1
        info = dict(self.base, turn_id=f"t{self.n}")
        user = text or entry["quote"]
        self.m.context(**info, text=user, source=source)
        if entry:
            result = self.m.tool("profile_fact", entry, **info, user_text=user)
            self.assertEqual(result["ok"], expect, result)
        return self.m.record_turn(**info, user=user, source=source, assistant="收到。", delivered=True,
                                  **(options or {}))

    def query(self, topic="", admin=False):
        with self.m.store.connect() as db:
            return list(Profile(db, self.who).items(topic, admin=admin))

    def claim(self, idle=181):
        return fact_jobs.claim(self.m, self.who, "one", idle)

    def action(self, text):
        return self.m.command(text, **self.base)

    def test_active_summary_same_topic_recall_and_evidence(self):
        item = fact()
        self.say(item, text="说起冬天，我是在星霜城出生的。不过你刚才问了什么？")
        self.assertEqual(self.query()[0]["内容"], "星霜城")
        self.assertIn("星霜城", self.snapshot.read_text(encoding="utf-8"))
        self.assertIn("星霜城", self.m.context(**self.base, text="你好"))
        self.say(text="新对话")
        self.assertNotIn("星霜城", self.m.context(**self.base, text="今天下雨"))
        self.assertIn("星霜城", self.m.context(**self.base, text="我出生在哪？"))
        details = self.m.tool("recall_context", {"topic": "档案：F1"}, **self.base)
        self.assertEqual(details["items"][0]["原话"], item["quote"])
        reading = dict(self.base, role="reading", session="reader")
        other = self.m.tool("recall_context", {"topic": "档案：出生地"}, **reading)
        self.assertNotIn("原话", other["items"][0])
        self.assertFalse(self.m.tool("profile_fact", item, user_text=item["quote"], turn_id="r", **reading)["ok"])
        self.assertNotIn("星霜城", self.m.context(**dict(self.base, audience="other"), text="出生地"))
        self.assertNotIn("星霜城", self.m.context(**dict(self.base, role="technical"), text="出生地"))
        self.assertNotIn("星霜城", self.m.context(**self.base, text="这段别记，我出生在哪？"))

    def test_proposal_cancelled_and_legacy_tool(self):
        item = taste()
        for completed in (False, True):
            info = dict(self.base, turn_id="turn" + str(completed))
            user = item["quote"]
            self.m.context(**info, text=user)
            args = dict(topic="档案提议：" + json.dumps(item, ensure_ascii=False))
            self.assertFalse(self.m.tool("recall_context", args, user_text=user, read_only=True, **info)["ok"])
            self.assertTrue(self.m.tool("recall_context", args, user_text=user, **info)["ok"])
            self.assertFalse(self.query())
            self.m.record_turn(**info, user=user, assistant="嗯", source="discord_text",
                               delivered=True, completed=completed)
            self.assertEqual(len(self.query()), int(completed))

    def test_one_utterance_has_one_automatic_presentation_after_idle_extraction(self):
        entry = taste()
        text = entry["quote"]
        info = dict(self.base, turn_id="original")
        self.m.context(**info, text=text)
        self.assertTrue(self.m.tool("keep_current_moment", {"topic": "音乐偏好", "quote": text},
                                    **info, user_text=text)["ok"])
        source = self.m.record_turn(**info, user=text, assistant="好", delivered=True, source="discord_text")
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": [dict(entry, source=source)]}))
        question = dict(self.base, turn_id="question")
        prompt = self.m.context(**question, text="音乐偏好")
        self.assertIn("F1", prompt)
        self.assertEqual(prompt.count("蓝调"), 1)
        result = self.m.tool("recall_context", {"topic": "音乐偏好"}, **question, user_text="音乐偏好")
        self.assertEqual(result["items"][0]["quote"], text)
        self.action("撤回回忆 " + source)
        self.assertFalse(self.query())
        self.assertTrue(self.m.visible(self.who, "Q1"))

    def test_same_text_from_independent_sources_keeps_both_origins(self):
        entry = taste()
        self.say(entry)
        self.action("记住【原话核对】" + entry["quote"])
        prompt = self.m.context(**self.base, text="原话核对")
        self.assertIn("Q1", prompt)
        self.assertIn("F1", prompt)

    def test_rejected_source_cannot_be_relabelled_or_replayed(self):
        self.say(dict(taste(), topic="喜欢的音乐"))
        self.say(dict(taste("Adele"), topic="喜欢的歌手"), source="discord_voice")
        self.assertEqual(len(self.query(admin=True)), 2)
        self.action("撤回档案 F1")
        self.action("撤回档案 F2")
        self.assertFalse(self.query(admin=True))
        self.assertIsNone(self.claim())
        with self.m.store.connect(write=True) as db:
            p = Profile(db, self.who)
            self.assertIsNone(p.propose(p.source("D1"), taste()))
            self.assertIsNone(p.propose(p.source("D2"), taste("Adele")))
        self.assertFalse(self.query(admin=True))

    def test_voice_cannot_inherit_trust_from_removed_text(self):
        self.say(fact())
        self.say(fact(), source="discord_voice")
        self.assertTrue(self.query())
        self.action("撤回回忆 D1")
        self.assertFalse(self.query())
        self.assertNotIn("星霜城", self.snapshot.read_text(encoding="utf-8"))

    def test_idle_update_between_live_statements_cannot_replace_latest_city(self):
        at = storage.timestamp() - 3600
        entries = [city("北城"), city("南城", "update"), city("北城", "update")]
        for i, entry in enumerate(entries):
            self.say(None if i == 1 else entry, text=entry["quote"], options=dict(occurred=at + i * 600))
        job = self.claim()
        self.assertFalse(job.history)
        self.assertEqual(list(job.sources), ["D1", "D2", "D3"])
        batch = [dict(entry, source=f"D{i}") for i, entry in enumerate(entries, 1)]
        self.assertTrue(fact_jobs.finish(self.m, job, {"facts": batch}))
        self.assertEqual([item["内容"] for item in self.query()], ["北城"])
        current, = self.query("F1", True)
        self.assertEqual((current["陈述时间"], current["依据"]), (storage.stamp(at), "D3"))
        self.assertEqual(self.query(admin=True), [current])
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.assertNotIn("南城", self.snapshot.read_text(encoding="utf-8"))

    def test_pending_confirmation_rechecks_later_support_and_its_withdrawal(self):
        self.say(city("北城"))
        self.say(city("南城"))
        self.assertEqual(self.query("F2", True)[0]["状态"], "待核实")
        self.say(city("北城", "update"))
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.action("撤回回忆 D3")
        self.assertEqual(self.query("F1", True)[0]["依据"], "D1")
        self.assertIn("已确认", self.action("确认档案 F2"))

    def test_present_tense_preference_update_keeps_its_original_wording(self):
        self.say(taste())
        self.say(dict(taste("爵士"), quote="我现在很喜欢爵士", change="update"))
        self.assertEqual([row["内容"] for row in self.query()], ["爵士"])
        self.assertEqual(self.query("F1", True)[0]["状态"], "曾经")
        self.assertEqual(self.query("F2", True)[0]["原话"], "我现在很喜欢爵士")

    def test_spoken_restart_remains_in_the_original_quote_after_idle_extraction(self):
        item = fact("星河A型键盘", "我在家是用星河A型键盘", "键盘品牌", kind="phase")
        text = "呃我" + item["quote"]
        self.say(item, text=text, source="discord_voice")
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": [dict(item, source="D1")]}))
        self.assertFalse(self.query())
        self.assertEqual([(x["原话"], x["依据"]) for x in self.query(admin=True)], [(text, "D1")])

    def test_withdrawn_pending_source_does_not_lend_its_time_to_older_evidence(self):
        at = storage.timestamp() - 3600
        self.say(city("北城"), options=dict(occurred=at))
        self.say(city("南城"), options=dict(occurred=at + 300))
        self.say(city("南城"), options=dict(occurred=at + 100))
        self.say(city("北城"), options=dict(occurred=at + 200))
        self.action("撤回回忆 D2")
        self.assertEqual(self.query("F2", True)[0]["依据"], "D3")
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.assertEqual(self.query()[0]["内容"], "北城")

    def test_later_evidence_can_refresh_a_pending_confirmation(self):
        at = storage.timestamp() - 7200
        self.say(city("北城"), options=dict(occurred=at))
        self.say(city("南城"), source="discord_voice", options=dict(occurred=at + 1000))
        self.say(city("北城"), options=dict(occurred=at + 1500))
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.say(dict(city("南城", "update"), quote="我搬到南城了"),
                 source="discord_voice", options=dict(occurred=at + 2000))
        self.assertEqual(self.query("F2", True)[0]["依据"], "D4")
        self.assertIn("已确认", self.action("确认档案 F2"))
        self.assertEqual([r["内容"] for r in self.query()], ["南城"])
        self.assertEqual(self.query("F1", True)[0]["截至"], storage.stamp(at + 2000))

    def test_unconfirmed_voice_does_not_block_an_earlier_text_update(self):
        at = storage.timestamp() - 3600
        self.say(city("北城"), options=dict(occurred=at))
        self.say(city("北城"), source="discord_voice", options=dict(occurred=at + 1800))
        self.assertEqual(self.query("F1", True)[0]["依据"], "D1")
        self.say(city("南城", "update"), options=dict(occurred=at + 600))
        self.assertEqual(self.query()[0]["内容"], "南城")

    def test_same_literal_in_two_relations_is_deduplicated_per_slot(self):
        birth, home = fact("风港"), city("风港")
        self.say(birth, text=birth["quote"] + "。" + home["quote"])
        batch = [dict(entry, source="D1") for entry in (birth, home, home)]
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": batch}))
        self.assertCountEqual([(item["topic"], item["内容"]) for item in self.query(admin=True)],
                              [("出生地", "风港"), ("现居城市", "风港")])
        self.action("撤回回忆 D1")
        self.assertFalse(self.query(admin=True))
        self.say(taste())
        alias = dict(taste(), topic="喜欢的音乐", source="D2")
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": [alias]}))
        self.assertEqual(len(self.query(admin=True)), 1)

    def test_birthplace_aliases_share_one_relation_and_owner_controls(self):
        self.say(fact("风港", topic="出生的城市"))
        self.say(fact("月湾", topic="出生地"))
        self.assertEqual([item["内容"] for item in self.query("出生城市")], ["风港"])
        self.assertEqual([item["内容"] for item in self.query("出生的城市")], ["风港"])
        self.assertEqual(self.query("F2", True)[0]["状态"], "待核实")
        self.action("暂停建档【出生地】")
        self.assertFalse(self.query())
        self.action("恢复建档【出生的城市】")
        self.assertEqual([row["id"] for row in self.query()], ["F1"])

    def test_negative_habit_requires_complete_wording_and_owner_confirmation(self):
        quote = "我不吃香菜"
        entry = fact("不吃香菜", quote, "饮食习惯", category="饮食", kind="preference")
        self.say(dict(entry, value="香菜"), expect=False)
        self.say(entry)
        self.assertFalse(self.query())
        self.assertEqual(self.query(admin=True)[0]["状态"], "待核实")
        self.assertIn("已确认", self.action("确认档案 F1"))
        self.assertEqual(self.query()[0]["内容"], "不吃香菜")

    def test_legacy_birthplace_alias_keeps_its_ids_and_evidence(self):
        self.say(fact("风港", topic="出生的城市"))
        # Recreate the slot spelling used by an installation before alias unification.
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE profile_facts SET slot='出生的城市'")
            db.execute("UPDATE profile_evidence SET slot='出生的城市'")
        self.say(fact("月湾"))
        self.assertEqual([row["id"] for row in self.query("出生地")], ["F1"])
        self.assertEqual(self.query("F2", True)[0]["状态"], "待核实")
        self.action("暂停建档【出生地】")
        self.assertFalse(self.query())
        self.action("恢复建档【出生的城市】")
        self.assertIn("已确认", self.action("确认档案 F2"))
        self.assertEqual([row["内容"] for row in self.query()], ["月湾"])
        self.action("撤回档案 F2")
        self.assertFalse(self.query(admin=True))

    def _legacy_alias(self, fid, *, active=False, prior=None):
        # Simulate a database from before these two topics shared a relation.
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE profile_facts SET slot='出生的城市',prior=?,state=? WHERE id=?",
                       (prior, "active" if active else "pending", fid))
            db.execute("UPDATE profile_evidence SET slot='出生的城市',trusted=? WHERE fact=?", (active, fid))
            db.execute("UPDATE profile_state SET dirty=1")

    def test_legacy_pending_cannot_bypass_an_active_birthplace_under_another_name(self):
        self.say(fact("风港"))
        self.say(fact("海城", topic="出生的城市"))
        self._legacy_alias(2)
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.assertEqual([r["内容"] for r in self.query()], ["风港"])
        self._legacy_alias(2, prior=1)
        self.assertIn("已确认", self.action("确认档案 F2"))
        self.assertEqual([r["内容"] for r in self.query()], ["海城"])
        self.assertFalse(self.m.visible(self.who, "F1"))
        self.assertNotIn("风港", self.snapshot.read_text(encoding="utf-8"))

    def test_legacy_active_aliases_use_only_the_newest_supported_value_and_end_together(self):
        self.say(fact("风港"))
        self.say(fact("海城", topic="出生的城市"))
        self._legacy_alias(2, active=True)
        self.assertEqual([r["内容"] for r in self.query()], ["海城"])
        self.assertNotIn("风港", self.snapshot.read_text(encoding="utf-8"))
        self.assertFalse(self.m.visible(self.who, "F1"))
        self.assertTrue(self.m.visible(self.who, "F2"))
        self.assertEqual(self.query("F1", True)[0]["状态"], "旧称记录")
        self.assertEqual(self.query("F1", True)[0]["依据"], "D1")
        self.say(fact("星城", change="correct"), text="我刚才说错了，我是在星城出生的")
        self.assertEqual([r["内容"] for r in self.query()], ["星城"])
        for fid in ("F1", "F2"):
            self.assertEqual(self.query(fid, True)[0]["状态"], "已纠正")
        self.action("撤回档案 F3")
        self.assertFalse(self.query(admin=True))

    def test_active_alias_priority_uses_evidence_not_the_larger_record_id(self):
        at = storage.timestamp() - 7200
        self.say(fact("风港"), options=dict(occurred=at))
        self.say(fact("风港"), options=dict(occurred=at + 300))
        self.say(fact("海城", topic="出生的城市"), options=dict(occurred=at + 100))
        self._legacy_alias(2, active=True)
        self.assertEqual([r["内容"] for r in self.query()], ["风港"])
        self.action("撤回回忆 D2")
        self.say(fact("右手", "我用右手写字", "惯用手"), options=dict(occurred=at + 500))
        with self.m.store.connect() as db:
            self.assertEqual([r["id"] for r in Profile(db, self.who).summary()], ["F2", "F3"])

    def test_legacy_alternative_pending_prevents_automatic_voice_promotion(self):
        at = storage.timestamp() - 7200
        self.say(fact("风港"), source="discord_voice", options=dict(occurred=at))
        self.say(fact("海城", topic="出生的城市"), source="discord_voice", options=dict(occurred=at + 100))
        self._legacy_alias(2)
        self.say(fact("海城", quote="我出生在海城"), source="discord_voice", options=dict(occurred=at + 1800))
        self.assertFalse(self.query())
        self.assertEqual({r["id"] for r in self.query(admin=True)}, {"F1", "F2"})
        self.assertEqual(self.query("F2", True)[0]["依据"], "D3")

    def test_valid_pending_after_previous_source_withdrawn_and_casefolded_evidence(self):
        self.say(fact())
        self.say(fact("月湾"))
        self.action("撤回回忆 D1")
        self.assertIn("已确认", self.action("确认档案 F2"))
        self.assertEqual(self.query("出生地")[0]["内容"], "月湾")
        self.say(taste("Folk"))
        self.say(taste("folk"))
        self.action("撤回回忆 D3")
        self.assertEqual(len(self.query("音乐偏好")), 1)

    def test_auto_quote_in_reading_is_not_an_explicit_profile_override(self):
        self.say(taste())
        k = dict(self.base, role="reading", session="books", turn_id="r1")
        text = "我也喜欢听蓝调"
        self.m.context(**k, text=text)
        self.assertTrue(self.m.tool("keep_current_moment", dict(topic="音乐偏好", quote=text), **k,
                                    user_text=text)["ok"])
        self.m.record_turn(**k, user=text, assistant="好", source="discord_text", delivered=True)
        self.assertTrue(self.query())
        self.assertIn("已更正", self.action("更正【音乐偏好】我更喜欢听民谣。"))
        self.assertFalse(self.query())
        self.m.configure(audience=self.who, quotes=False)
        self.assertTrue(self.query())

    def test_reverse_order_corroboration_and_wrong_commands(self):
        now = storage.timestamp()
        self.say(text="我是在星霜城出生的", source="discord_voice", options=dict(occurred=now-3600))
        self.say(fact(), text="对了，我是在星霜城出生的", source="discord_voice", options=dict(occurred=now-100))
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": [dict(fact(), source="D1")]}))
        self.assertTrue(self.query())
        for cmd in ("确认档案 1", "暂停建档【茶】", "撤回档案 F", "恢复建档"):
            self.assertIn("未更改", self.action(cmd))

    def test_reopening_reader_does_not_require_write_lock(self):
        self.say(taste())
        with self.m.store.connect(write=True):
            other = Memory(self.root)
            self.assertTrue(other.visible(self.who, "F1"))
            other.close()

    def test_reject_wrong_claims_even_if_model_selects_literal_clause(self):
        for prefix in ("举个例子，", "他说：", "如果，", "开玩笑，", "这只是假设。", "比如说。"):
            self.say(fact(), text=prefix + fact()["quote"], expect=False)
        self.say(fact(), text="这段别记，" + fact()["quote"], expect=False)
        self.say(fact(), text="我小时候在星霜城住过几年", expect=False)
        self.say(fact(), text=fact()["quote"] + "。只是举个例子。", expect=False)
        self.assertEqual(self.query(admin=True), [])

    def test_spoken_asides_preserve_the_entire_claim_and_ambiguous_positions_need_review(self):
        work = fact("修琴师", "我是这边刚入行的修琴师", "职业身份", category="职业", kind="phase")
        self.say(work, text="后来聊天时。然后你知道的我是这边刚入行的修琴师，我附近没有别的琴行。", source="discord_voice")
        item = self.query(admin=True)[0]
        self.assertIn("然后你知道的", item["原话"])
        self.assertEqual(item["状态"], "待核实")
        stance = fact("积极的开源拥护者", "我是一个积极的开源拥护者", "对开源的态度", category="兴趣", kind="preference")
        self.say(stance, text="虽然我对软件有美好的想象，我是一个积极的开源拥护者。但也会考虑成本。")
        self.assertEqual(self.query("对开源的态度", True)[0]["状态"], "待核实")
        self.assertFalse(self.query())
        for prefix in ("比如说", "其实我不是", "你想象一下，", "他开玩笑说，", "扮演一个角色。"):
            self.say(work, text=prefix + work["quote"], expect=False)
        self.say(work, text=work["quote"] + "，其实不是。", expect=False)
        self.assertEqual(len(self.query(admin=True)), 2)
        self.assertTrue(self.action("确认档案 F1").startswith("已确认"))
        self.assertEqual(self.query()[0]["内容"], "修琴师")

    def test_contradiction_correction_and_changing_circumstances(self):
        self.say(fact())
        self.say(fact("月湾", topic="出生城市"))
        self.assertEqual(self.query()[0]["内容"], "星霜城")
        self.assertEqual(self.query("F2", True)[0]["状态"], "待核实")
        self.say(fact("海港", change="correct"), text="上次说错了，我是在海港出生的。")
        self.assertEqual(self.query()[0]["内容"], "海港")
        self.assertEqual(self.query("F1", True)[0]["状态"], "已纠正")
        self.assertNotIn("已撤回", self.action("撤回档案 F1"))
        self.assertEqual(self.query()[0]["内容"], "海港")
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        self.say(city("北城"))
        self.say(city("南城", change="update"))
        self.assertEqual(self.query("现居地")[0]["内容"], "南城")
        self.assertEqual(self.query("北城", True)[0]["状态"], "曾经")
        body = self.snapshot.read_text(encoding="utf-8")
        self.assertIn("南城", body)
        self.assertTrue(all(x not in body for x in ("北城", "星霜城", "月湾")))
        self.assertIn("已撤回", self.action("撤回档案 F5"))
        self.assertFalse(self.query("现居地", True))

    def test_pending_voice_personal_confirmation_and_cascade(self):
        self.say(fact(), source="discord_voice")
        self.assertFalse(self.query())
        self.assertEqual(self.query(admin=True)[0]["状态"], "待核实")
        self.assertNotIn("星霜城", self.snapshot.read_text(encoding="utf-8"))
        self.assertIn("文字", self.m.command("确认档案 F1", **self.base, source="discord_voice"))
        self.assertIn("已确认", self.action("确认档案 F1"))
        self.assertTrue(self.m.visible(self.who, "F1"))
        info = dict(**self.base, turn_id="related")
        self.m.context(**info, text="出生地")
        args = dict(action="save", topic="回忆", note="那一天的事", refs=["F1"])
        self.assertTrue(self.m.tool("life_memory", args, **info, user_text="出生地")["ok"])
        self.m.record_turn(**info, user="出生地", assistant="对", source="discord_text", delivered=True)
        self.assertTrue(self.m.visible(self.who, "M1"))
        self.action("撤回回忆 D1")
        self.assertFalse(self.m.visible(self.who, "M1"))
        self.assertFalse(self.query(admin=True))
        self.assertNotIn("星霜城", self.snapshot.read_text(encoding="utf-8"))

    def test_pause_mute_resume_and_replay(self):
        self.say(taste())
        self.action("暂停自动记忆")
        self.assertFalse(self.query())
        self.assertNotIn("蓝调", self.snapshot.read_text(encoding="utf-8"))
        self.assertIsNone(self.claim())
        self.action("恢复自动记忆")
        self.assertTrue(self.query())
        self.action("暂停建档【兴趣】")
        self.assertFalse(self.query())
        self.say(taste("民谣"))
        self.action("恢复建档【兴趣】")
        job = self.claim()
        self.assertTrue(fact_jobs.finish(self.m, job, {"facts": [dict(taste("民谣"), source="D2")]}))
        self.assertEqual(len(self.query(admin=True)), 1)
        self.assertIn("已撤回", self.action("撤回档案 F1"))
        self.assertFalse(self.query())
        self.assertFalse(self.m.visible(self.who, "F1"))

    def test_incremental_restart_invalid_reply_and_race_with_withdrawal(self):
        self.say(text=fact()["quote"])
        self.say(text="我一直喜欢听蓝调")
        self.assertIsNone(self.claim(179))
        job = self.claim()
        self.assertTrue(fact_jobs.alive(self.m, job))
        self.assertIsNone(self.claim())
        self.assertFalse(fact_jobs.finish(self.m, job, {"facts": [dict(fact(), source="D999")]}))
        self.assertFalse(self.query())
        self.assertIsNone(self.claim())
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE profile_state SET until_time=0")
        self.m.close()
        self.m = Memory(self.root)
        job = self.claim()
        self.assertCountEqual(job.sources, ["D1", "D2"])
        self.action("撤回回忆 D1")
        self.assertFalse(fact_jobs.alive(self.m, job))
        self.assertFalse(fact_jobs.finish(self.m, job, {"facts": [dict(fact(), source="D1")]}))
        job = self.claim()
        self.assertCountEqual(job.sources, ["D2"])
        self.assertFalse(fact_jobs.finish(self.m, job, interrupted=True))
        reissued = self.claim()
        self.assertNotEqual(job.token, reissued.token)
        self.assertFalse(fact_jobs.finish(self.m, job, {"facts": []}))
        self.assertTrue(fact_jobs.finish(self.m, reissued, {"facts": [dict(taste(), source="D2")]}))
        self.assertIsNone(self.claim())
        self.say(text="好啊")
        self.assertEqual(list(self.claim().sources), ["D3"])

    def test_only_original_valid_owner_speech_is_supplied(self):
        for options in (dict(dialogue_only=True), dict(attachment=True), dict(owner_statement=False),
                        dict(captured_at=100), dict(completed=False)):
            self.say(text="这不该提供", options=options)
        self.say(text="我的密码是测试")
        self.say(text="我喜欢白茶。")
        job = self.claim()
        self.assertEqual(len(job.sources), 1)
        self.assertTrue(all(s not in job.prompt for s in ("收到。", "这不该提供", "我的密码")))
        self.assertIn("我喜欢白茶", job.prompt)
        with self.m.store.connect(write=True) as db:
            db.execute("UPDATE life_turns SET user='意外变化'")
        self.assertFalse(fact_jobs.finish(self.m, job, {"facts": []}))

    def test_history_opt_in_bounded_pending_only_and_no_duplicate(self):
        self.who = "existing"
        self.base["audience"] = self.who
        self.say(text=fact()["quote"])
        self.m.configure(audience=self.who, facts=True)
        self.assertIsNone(self.claim())
        with self.m.store.connect(write=True) as db:
            self.assertTrue(fact_jobs.history(Profile(db, self.who)))
        self.say(taste())
        job = self.claim()
        self.assertFalse(job.history)
        self.assertEqual(list(job.sources), ["D2"])
        self.assertTrue(fact_jobs.finish(self.m, job, {"facts": [dict(taste(), source="D2")]}))
        history = self.claim()
        self.assertTrue(history.history)
        self.assertEqual(list(history.sources), ["D1"])
        self.assertTrue(fact_jobs.finish(self.m, history, {"facts": [dict(fact(), source="D1")]}))
        self.assertEqual(len(self.query(admin=True)), 2)
        self.assertFalse(self.query("出生地"))
        self.assertIsNone(self.claim())
        with self.m.store.connect(write=True) as db:
            self.assertFalse(fact_jobs.history(Profile(db, self.who)))

    def test_corroborating_speech_requires_independent_sources_and_live_evidence(self):
        at = storage.timestamp() - 86400
        for offset, prefix in ((0, ""), (30, "对了，"), (1800, "")):
            self.say(fact(), source="discord_voice", text=prefix + fact()["quote"],
                     options=dict(occurred=at + offset))
            if offset < 1800:
                self.assertFalse(self.query())
        self.assertEqual(len(self.query()), 1)
        self.action("撤回回忆 D2")
        self.assertFalse(self.query())
        self.say(fact())
        self.assertEqual(len(self.query()), 1)

    def test_history_neither_corroborates_nor_blocks_two_new_voices(self):
        at = storage.timestamp() - 7200
        for old_source in ("discord_text", "discord_voice"):
            for first in (True, False):
                with self.subTest(old_source=old_source, history_first=first):
                    self.who = self.base["audience"] = old_source + str(first)
                    old = self.say(text="对了，" + fact()["quote"], source=old_source, options=dict(occurred=at))
                    self.m.configure(audience=self.who, facts=True)
                    with self.m.store.connect(write=True) as db:
                        self.assertTrue(fact_jobs.history(Profile(db, self.who)))
                    job = self.claim()
                    self.assertTrue(job.history)
                    batch = {"facts": [dict(fact(), source=old)]}
                    if first:
                        self.assertTrue(fact_jobs.finish(self.m, job, batch))
                        self.assertEqual(self.query(admin=True)[0]["状态"], "待核实")
                    new = self.say(fact(), source="discord_voice", options=dict(occurred=at + 1800))
                    self.assertFalse(self.query())
                    self.say(fact(), source="discord_voice", text="嗯，" + fact()["quote"],
                             options=dict(occurred=at + 2699))
                    self.assertFalse(self.query())
                    last = self.say(fact(), source="discord_voice", text="其实，" + fact()["quote"],
                                    options=dict(occurred=at + 2700))
                    if not first:
                        self.assertTrue(fact_jobs.finish(self.m, job, batch))
                    self.assertEqual([r["内容"] for r in self.query()], ["星霜城"])
                    self.assertEqual(self.query(admin=True)[0]["依据"], last)
                    self.action("撤回回忆 " + new)
                    self.assertFalse(self.query())

    def test_latest_corroborated_voice_can_straddle_a_trusted_text(self):
        at = storage.timestamp() - 3600
        self.say(city("北城"), options=dict(occurred=at))
        self.say(city("北城"), source="discord_voice", options=dict(occurred=at + 100))
        self.say(city("北城"), options=dict(occurred=at + 200))
        self.say(city("北城"), source="discord_voice", text="对了，我现在住在北城", options=dict(occurred=at + 1000))
        self.assertEqual(self.query("F1", True)[0]["依据"], "D4")
        self.say(city("南城", "update"), options=dict(occurred=at + 500))
        self.assertEqual(self.query()[0]["内容"], "北城")
        self.action("撤回回忆 D2")
        self.assertEqual(self.query("F1", True)[0]["依据"], "D3")
        self.say(city("南城", "update"), options=dict(occurred=at + 500))
        self.assertEqual(self.query()[0]["内容"], "南城")

    def test_confirmed_speech_still_corroborates_an_independent_later_statement(self):
        at = storage.timestamp() - 7200
        self.say(city("北城"), source="discord_voice", options=dict(occurred=at))
        self.assertIn("已确认", self.action("确认档案 F1"))
        self.say(city("北城"), source="discord_voice", text="对了，我现在住在北城",
                 options=dict(occurred=at + 1000))
        self.assertEqual(self.query("F1", True)[0]["依据"], "D2")
        self.say(city("南城", "update"), options=dict(occurred=at + 500))
        self.assertEqual(self.query()[0]["内容"], "北城")
        self.action("撤回回忆 D1")
        self.assertFalse(self.query())

    def test_confirmed_history_is_not_a_new_speech_witness(self):
        at = storage.timestamp() - 7200
        self.who = self.base["audience"] = "opt-in"
        old = self.say(text=city("北城")["quote"], source="discord_voice", options=dict(occurred=at))
        self.m.configure(audience=self.who, facts=True)
        with self.m.store.connect(write=True) as db:
            self.assertTrue(fact_jobs.history(Profile(db, self.who)))
        self.assertTrue(fact_jobs.finish(self.m, self.claim(), {"facts": [dict(city("北城"), source=old)]}))
        self.assertIn("已确认", self.action("确认档案 F1"))
        self.say(city("北城"), source="discord_voice", text="对了，我现在住在北城",
                 options=dict(occurred=at + 1000))
        self.assertEqual(self.query("F1", True)[0]["依据"], old)

    def test_review_only_speech_is_not_a_witness_even_after_reopening(self):
        at = storage.timestamp() - 7200
        for offset, quote in enumerate(("我是这边刚入行的修琴师A", "我的职业是修琴师A", "我是修琴师A")):
            entry = fact("修琴师A", quote, "职业", category="职业", kind="phase")
            self.say(entry, source="discord_voice", options=dict(occurred=at + offset * 900))
            if offset == 0:
                self.assertEqual(self.query(admin=True)[0]["说明"], "口语自述待核实")
            if offset == 1:
                self.assertFalse(self.query())
                self.m.close()
                self.m = Memory(self.root)
        self.assertEqual(self.query()[0]["内容"], "修琴师A")
        self.action("撤回回忆 D2")
        self.assertFalse(self.query())

    def test_corroborated_fact_keeps_later_casefolded_voice_evidence(self):
        at = storage.timestamp() - 3600
        for i, (prefix, value) in enumerate((("", "Nova"), ("嗯，", "Nova"), ("对了，", "NOVA"))):
            entry = fact(value)
            self.say(entry, source="discord_voice", text=prefix + entry["quote"], options=dict(occurred=at + i * 900))
        self.action("撤回回忆 D1")
        self.assertEqual(self.query("F1", True)[0]["依据"], "D3")

    def test_old_database_and_blocked_projection(self):
        old = self.root / "legacy"
        old.mkdir()
        with closing(sqlite3.connect(old / "memory.sqlite3")) as db, db:
            for statement in storage.DDL:
                db.execute(statement)
            db.execute("PRAGMA application_id=" + str(storage.APPLICATION_ID))
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO retention VALUES('legacy',0,1,1,1,0,0)")
        m = Memory(old)
        m.configure(audience="legacy", facts=True)
        self.assertFalse(m.status(audience="legacy")["paused"])
        self.snapshot.write_text("另有用途", encoding="utf-8")
        self.say(fact())
        self.assertTrue(self.query())
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), "另有用途")
        self.snapshot.unlink()
        self.say(text="再聊一会")
        self.assertIn("星霜城", self.snapshot.read_text(encoding="utf-8"))

    def test_summary_is_bounded_but_topic_can_reach_older_records(self):
        self.m.background = (dict(terms=[], text="曾说起星霜城。"), dict(terms=[], text="无关的背景"))
        self.say(fact())
        self.say(taste())
        for i in range(16):
            self.say(dict(taste(f"练习曲{i}号"), topic=f"曲目{i}号"))
        with self.m.store.connect() as db:
            p = Profile(db, self.who)
            summary = p.summary()
            self.assertLessEqual(len(storage.encode(summary)), 1102)
            self.assertEqual(summary[0]["内容"], "星霜城")
            self.assertNotIn("蓝调", str(summary))
        ctx = self.m.context(**self.base, text="想听听蓝调。")
        self.assertIn("蓝调", ctx)
        self.assertIn("无关的背景", ctx)
        self.assertNotIn("曾说起星霜城", ctx)
        self.action("撤回档案 F1")
        self.assertNotIn("星霜城", self.m.context(**self.base, text="你好"))

    def test_historical_claim_cannot_overwrite_an_edit_or_jump_across_pause(self):
        self.say(text=city("旧城")["quote"])
        job = self.claim()
        self.say(city("新城"))
        self.assertTrue(fact_jobs.finish(self.m, job, {"facts": [dict(city("旧城", "update"), source="D1")]}))
        self.assertEqual(self.query()[0]["内容"], "新城")
        self.assertNotIn("已确认", self.action("确认档案 F2"))
        job = self.claim()
        self.action("暂停自动记忆")
        self.action("恢复自动记忆")
        self.assertFalse(fact_jobs.finish(self.m, job, {"facts": []}))
        self.assertEqual(list(self.claim().sources), ["D2"])


class DesktopTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.opts = dict(directory=root, enabled=True, facts=True, profile_bridge=True)
        self.identity = dict(discord=DISCORD, profile="test")
        self.ws = self.enterContext(Workspace(self.opts, self.identity, active=True))
        self.pin = self.ws.audience

    def run_action(self, action, **data):
        return manage(self.ws, "profile", dict(binding=self.pin, action=action, **data))

    def test_bridge_pin_flags_event_dedup_and_explicit_correction(self):
        event = "3" * 64
        params = dict(text=fact()["quote"], event=event, fact=fact())
        for binding in ("other", None):
            self.assertFalse(manage(self.ws, "profile", dict(action="propose", binding=binding, **params))["ok"])
        self.assertFalse(self.run_action("confirm", id="F1")["ok"])
        self.assertFalse(self.run_action("backfill")["ok"])
        self.assertTrue(self.run_action("propose", **params)["ok"])
        self.assertEqual(self.run_action("propose", **params)["id"], "F1")
        self.assertEqual(len(self.run_action("summary")["items"]), 1)
        update = dict(text="之前说错了，我是在绿洲出生的。", quote="我是在绿洲出生的", value="绿洲",
                      event="8" * 64, id="F1")
        self.assertEqual(self.run_action("correct", **update)["state"], "active")
        self.assertEqual(self.run_action("search", topic="出生地")["items"][0]["内容"], "绿洲")
        self.assertFalse(self.run_action("correct", **dict(update, event="f" * 64))["ok"])
        exported = self.run_action("export")
        self.assertIn("绿洲", Path(exported["path"]).read_text(encoding="utf-8"))
        self.assertEqual(manage(self.ws, "memory", {"kind": "facts"})["items"][1]["状态"], "已纠正")
        self.ws.options["profile_bridge"] = False
        self.assertFalse(self.run_action("summary")["ok"])
        self.ws.options["profile_bridge"] = True
        self.assertTrue(self.run_action("withdraw", id="F2")["ok"])
        self.assertFalse(self.run_action("summary")["items"])
        self.assertFalse(self.run_action("propose", **params)["ok"])

    def test_disabled_by_default_and_pause_applies_to_read_and_write(self):
        from voice_companion.settings import normalize
        self.assertFalse(normalize({})["facts"])
        self.assertFalse(normalize({})["profile_bridge"])
        manage(self.ws, "memory-pause", {})
        self.assertFalse(self.run_action("summary")["ok"])
        self.assertFalse(self.run_action("propose", text=fact()["quote"], fact=fact(), event="f" * 64)["ok"])

    def test_offline_setting_sync_and_repeated_sentence_after_moving_back(self):
        for i, name in enumerate(("北城", "南城", "北城")):
            item = city(name, "update" if i else "add")
            answer = self.run_action("propose", text=item["quote"], fact=item, event=str(i)*64)
            self.assertEqual(answer["state"], "active")
        self.assertEqual(self.run_action("summary")["items"][0]["内容"], "北城")
        path = Path(self.run_action("export")["path"])
        self.ws.close()
        with Workspace(dict(self.opts, facts=False, dialogue=False), self.identity) as offline:
            self.assertFalse(manage(offline, "memory", dict(kind="facts"))["ok"])
            self.assertNotIn("北城", path.read_text(encoding="utf8"))
        with Workspace(self.opts, self.identity) as offline:
            self.assertEqual(manage(offline, "memory", dict(kind="facts"))["items"][0]["内容"], "北城")

    def test_daily_and_desktop_share_the_same_database(self):
        m = self.ws.memory
        m.record_turn(audience=self.pin, session=self.ws.session("home"), role="daily", user=taste()["quote"],
                      turn_id="1", source="discord_voice", delivered=True, assistant="好")
        job = fact_jobs.claim(m, self.pin, self.ws.session("home"), 180)
        self.assertTrue(fact_jobs.finish(m, job, {"facts": [dict(taste(), value_type="common", source="D1")]}))
        with Workspace(self.opts, self.identity) as other:
            read = manage(other, "profile", dict(action="summary", binding=self.pin))
            self.assertEqual(read["items"][0]["内容"], "蓝调")
            item = city("云岭")
            payload = dict(action="propose", binding=self.pin, text=item["quote"], fact=item, event="e" * 64)
            self.assertTrue(manage(other, "profile", payload)["ok"])
        prompt = m.context(audience=self.pin, session=self.ws.session("home"), role="daily", text="我住在哪")
        self.assertIn("云岭", prompt)
        with Workspace(self.opts, dict(self.identity, profile="elsewhere")) as switched:
            self.assertFalse(manage(switched, "profile", dict(action="summary", binding=self.pin))["ok"])

    def test_unspecified_listening_target_stays_pending_on_desktop_until_confirmed(self):
        m = self.ws.memory
        m.record_turn(audience=self.pin, session=self.ws.session("home"), role="daily", user=taste()["quote"],
                      turn_id="original", source="discord_voice", delivered=True, assistant="好")
        job = fact_jobs.claim(m, self.pin, self.ws.session("home"), 180)
        self.assertTrue(fact_jobs.finish(m, job, {"facts": [dict(taste(), source="D1")]}))
        with Workspace(self.opts, self.identity) as other:
            self.assertEqual(manage(other, "profile", dict(action="summary", binding=self.pin))["items"], [])
            self.assertTrue(manage(other, "profile-admin", dict(action="confirm", id="F1"))["ok"])
            self.assertEqual(self.run_action("summary")["items"][0]["内容"], "蓝调")


class RuntimeTests(SessionTest):
    async def test_busy_commit_retries_validated_answer_without_a_new_model_call(self):
        await self.connect(facts=True, review=True)
        await self.respond(taste()["quote"])
        job = fact_jobs.claim(self.ws.memory, self.ws.audience, self.ws.session("home"), 181)
        count = len(self.calls)
        with self.ws.memory.store.connect(write=True):
            self.ext._settle_profile(job, {"facts": [dict(taste(), source="D1")]})
            self.assertIsNotNone(self.ext._profile_commit)
        await self.ext.tick()
        self.assertIsNone(self.ext._profile_commit)
        self.assertEqual(len(self.calls), count)
        self.assertEqual(manage(self.ws, "memory", dict(kind="facts"))["items"][0]["内容"], "蓝调")

    async def test_direct_proposal_recall_roles_and_read_only(self):
        await self.connect(facts=True)
        hits = []

        async def propose(turn, user, prompt, interaction):
            hits.append(await interaction.tool("profile_fact", taste()))
            return "这首歌我也喜欢。"

        self.step = propose
        await self.respond(taste()["quote"])
        self.assertTrue(hits[0]["ok"])
        self.step = None
        await self.respond("随便聊点儿", READING)
        self.assertIn("蓝调", self.calls[-1][2])
        self.assertNotIn("profile_fact", [tool["name"] for tool in self.calls[-1][3].tools])
        await self.respond("测试", TECH)
        self.assertNotIn("蓝调", self.calls[-1][2])
        await self.respond("撤回档案 F1")
        self.assertFalse(manage(self.ws, "memory", dict(kind="facts"))["items"])

    async def test_silent_isolated_batch_and_interruption(self):
        await self.connect(facts=True, review=True)
        await self.respond(fact()["quote"])
        prior = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        seen = []
        started = asyncio.Event()

        async def private(turn, user, prompt, interaction):
            seen.append(interaction)
            if len(seen) == 1:
                started.set()
                await asyncio.Event().wait()
            return json.dumps({"facts": [dict(fact(), source="D1")]})

        self.step = private
        with patch.object(type(self.host), "quiet_seconds", new_callable=PropertyMock, return_value=200):
            self.ext.work = asyncio.create_task(self.ext.tick())
            async with asyncio.timeout(2):
                await started.wait()
            self.ext.activity(self.ext.binding.target["channel_id"], owner=True)
            with self.assertRaises(asyncio.CancelledError):
                await self.ext.work
            self.assertFalse(manage(self.ws, "memory", dict(kind="facts"))["items"])
            await self.ext.tick()
        self.assertTrue(seen[-1].private and seen[-1].ephemeral and seen[-1].controlled)
        self.assertFalse(seen[-1].tools or seen[-1].prior or seen[-1].search)
        self.assertEqual(seen[-1].purpose, "profile")
        self.assertEqual(prior, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))
        self.assertEqual(len(manage(self.ws, "memory", dict(kind="dialogue"))["items"]), 1)
        self.assertEqual(manage(self.ws, "memory", dict(kind="facts"))["items"][0]["状态"], "有效")
        self.assertTrue(self.transport.sent.empty())
