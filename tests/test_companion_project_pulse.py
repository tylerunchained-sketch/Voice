"""Temporary accounts and synthetic project summaries only."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
try:
    from voice_companion.memory import Memory, project_pulse
except ZoneInfoNotFoundError as error:
    raise unittest.SkipTest("Install the companion extension's timezone data") from error


class ProjectPulseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "owner"
        self.memory = Memory(self.root)
        self.addCleanup(self.memory.close)
        self.folder = self.root / "ProjectPulse"
        self.folder.mkdir()
        self.path = self.folder / "delivery.sqlite"
        for path in [self.path, self.path.with_suffix(".sqlite.head")]:
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("CREATE TABLE generation(id, stamp);INSERT INTO generation VALUES(1, 'a');")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE pulse_heads(id INTEGER PRIMARY KEY, occurred, recorded, body)")
        self.now = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
        self.write("灯塔校准成功")

    def write(self, text, *, days=1, path=None, **fields):
        when = (self.now - timedelta(days=days)).isoformat()
        data = dict(action="upsert", audience="voice", occurred=when, terms=["灯塔"], summary=text)
        data.update(fields)
        with closing(sqlite3.connect(path or self.path)) as db, db:
            db.execute("INSERT INTO pulse_heads VALUES(NULL,?,?,?)", (when, when, json.dumps(data)))

    def read(self, role="daily", query="灯塔", who="owner", turn_id=""):
        return self.memory.context(audience=who, role=role, session="one", text=query,
                                   occurred=self.now.timestamp(), turn_id=turn_id)

    def test_account_and_roles(self):
        for role in ("daily", "reading"):
            self.assertIn("灯塔校准成功", self.read(role))
            self.assertNotIn("灯塔校准成功", self.read(role, "其他话题"))
        self.assertIn("灯塔校准成功", self.read("solitude", ""))
        scope = dict(audience="owner", role="daily", session="one")
        with patch.object(project_pulse, "_snapshot", side_effect=AssertionError("unexpected read")):
            self.assertNotIn("灯塔校准成功", self.read("technical"))
            self.assertNotIn("灯塔校准成功", self.read(who="other"))
            self.memory.command("暂停自动记忆", **scope, occurred=self.now.timestamp() - 2)
            self.assertEqual("", self.read())
            self.assertEqual("", self.read("reading"))
            self.assertEqual("", self.read("solitude", ""))
        self.memory.command("恢复自动记忆", **scope, occurred=self.now.timestamp() - 1)
        self.assertIn("灯塔校准成功", self.read())

    def test_only_a_completed_turn_acknowledges_the_current_summaries(self):
        scope = dict(audience="owner", role="daily", session="one")
        self.assertIn("灯塔校准成功", self.read(turn_id="cancelled"))
        self.memory.cancel_turn(**scope, turn_id="cancelled")
        self.assertIn("灯塔校准成功", self.read(turn_id="complete"))
        self.memory.record_turn(**scope, turn_id="complete", user="灯塔", assistant="收到。",
                                source="discord_text", delivered=True)
        self.assertNotIn("灯塔校准成功", self.read())
        self.write("已经点亮", days=0)
        self.assertIn("已经点亮", self.read())

    def test_topic_boundaries_and_generic_words(self):
        self.write("船上的新作品", terms=["Art", "更新", "PROJECT"])
        self.assertNotIn("船上的新作品", self.read(query="project 更新 cart"))
        self.assertIn("船上的新作品", self.read("reading", "看ＡＲＴ吧"))

    def test_invalid_unicode_cannot_break_the_other_context(self):
        self.memory.background = [{"terms": [], "text": "保留普通背景"}]
        self.write("异常\ud800", days=0)
        context = self.read()
        self.assertIn("保留普通背景", context)
        self.assertIn("灯塔校准成功", context)
        self.assertNotIn("异常", context)

    def test_whitespace_cannot_bypass_summary_limit(self):
        self.write("亮度正常" + " " * 5000)
        self.write("甲" * 400)
        self.write("乙" * 401, days=0)
        items = project_pulse.select(self.root, "owner", "daily", "灯塔", self.now.timestamp())
        self.assertCountEqual([item["摘要"] for item in items], ["灯塔校准成功", "亮度正常", "甲" * 400])

    def test_only_summary_and_time_are_offered_even_for_a_private_update(self):
        self.write("灯塔开始试运行", action="private", days=0, id="M42", source="内部编号", raw="原始线程")
        result = self.read(turn_id="private")
        self.assertIn("灯塔开始试运行", result)
        for value in ("M42", "内部编号", "原始线程"):
            self.assertNotIn(value, result)
        self.assertFalse(self.memory.quotes(audience="owner"))

    def test_linked_delivery_or_witness_is_not_an_account_local_snapshot(self):
        for path in (self.path, self.path.with_suffix(".sqlite.head")):
            with self.subTest(path=path.name):
                alias = self.root.parent / path.name
                alias.hardlink_to(path)
                self.assertNotIn("灯塔校准成功", self.read())
                alias.unlink()
                self.assertIn("灯塔校准成功", self.read())

    def test_busy_database_skips_only_updates_and_recovers(self):
        self.memory.background = [{"terms": [], "text": "其他背景"}]
        for path in (self.path, self.path.with_suffix(".sqlite.head")):
            with self.subTest(path=path.name), closing(sqlite3.connect(path)) as db:
                db.execute("BEGIN EXCLUSIVE")
                context = self.read()
                self.assertIn("其他背景", context)
                self.assertNotIn("灯塔校准成功", context)
                db.rollback()
                self.assertIn("灯塔校准成功", self.read())

    def test_witness_cannot_supply_missing_delivery_rows(self):
        witness = self.path.with_suffix(".sqlite.head")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE pulse_heads")
        with closing(sqlite3.connect(witness)) as db:
            db.execute("CREATE TABLE pulse_heads(id INTEGER PRIMARY KEY, occurred, recorded, body)")
        self.write("错误来源", path=witness)
        self.assertNotIn("错误来源", self.read())

    def test_live_refresh_and_limits(self):
        self.assertIn("灯塔校准成功", self.read())
        self.write("刚同步的消息", days=0)
        self.write("过期", days=14)
        self.write("将来", days=-1)
        self.write("撤回", action="withdraw")
        self.write("其他端", audience="t3")
        for role in ("daily", "reading", "solitude"):
            result = self.read(role)
            self.assertIn("刚同步的消息", result)
            for value in ("过期", "将来", "撤回", "其他端"):
                self.assertNotIn(value, result)
        for day in range(2, 8):
            self.write(str(day), days=day)
        items = project_pulse.select(self.root, "owner", "solitude", "", self.now.timestamp())
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["摘要"], "刚同步的消息")

    def test_missing_corrupt_or_mismatched_store(self):
        witness = self.path.with_suffix(".sqlite.head")
        with closing(sqlite3.connect(witness)) as db, db:
            db.execute("UPDATE generation SET stamp='different'")
        self.assertNotIn("灯塔校准成功", self.read())
        self.path.write_bytes(b"not sqlite")
        self.assertNotIn("灯塔校准成功", self.read())
        self.path.unlink()
        self.assertNotIn("灯塔校准成功", self.read())
        self.assertFalse(self.path.exists())
