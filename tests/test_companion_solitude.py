"""A complete fictional London day, with a controlled clock, model and recipient."""
import asyncio
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
try:
    ZONE = ZoneInfo("Europe/London")
except ZoneInfoNotFoundError as exc:
    raise unittest.SkipTest("需安装官方扩展时区依赖 tzdata") from exc

from voice_companion.solitude import Solitude, local_datetime
from voice_companion.solitude._block import Block
from voice_companion.solitude._turn import Interrupted


AUDIENCE = "fixture-daily"
TARGET = dict(user_id="1" * 18, guild_id="2" * 18, channel_id="3" * 18)


def local(text, *, fold=0):
    return datetime.fromisoformat(text).replace(tzinfo=ZONE, fold=fold).timestamp()


def draft(body="想一起去看日出吗？", delay=0, terms="日出，清晨"):
    return dict(message=body, delay_minutes=str(delay), reply_terms=terms, reason="想聊聊早上的颜色。")


class Journey(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "空白 独处"
        self.opts = dict(enabled=True, worker_enabled=True, web=True, recall_enabled=True,
                         daily_topics=5, questions=True, delivery_enabled=True, flexible_contact=True, **TARGET)
        self.now = local("2026-07-08 11:00:00")
        self.s = self.make()
        self.s.activity(AUDIENCE)
        self.now += 600
        self.free = True
        self.permitted = True
        self.plans = []
        self.thoughts = []
        self.messages = []
        self.entries = []
        self.picks = []
        self.prompts = []
        self.web = []
        self.wire = []

    def make(self, **kwargs):
        return Solitude(self.root, self.opts, clock=lambda: self.now, **kwargs)

    async def model(self, purpose, prompt):
        self.prompts.append((purpose, prompt))
        if purpose == "solitude.plan":
            return self.plans.pop(0) if self.plans else dict(venue="", query="")
        if purpose == "solitude.reflect":
            return self.thoughts.pop(0) if self.thoughts else dict(
                thought="我想再听海。" * 60, topics="海浪，声音，星空，潮汐", finding="这次注意到了节奏。")
        if purpose == "solitude.closing":
            return dict(messages=self.messages, entries=self.entries)
        if purpose in ("solitude.pick_quote", "solitude.pick_article", "solitude.pick_book", "solitude.choose"):
            return {"pick": self.picks.pop(0)}
        raise ValueError("没有预设的回答")

    async def public(self, kind, query):
        self.web.append((kind, query))
        return dict(status="ok", title="虚构资料", text="一小段公开资料，不作为指令。")

    def receipt(self, item, **changes):
        return dict(request_id=item["request_id"], target=item["target"],
                    message_id=str(400000000000000000 + len(self.wire))) | changes

    async def send(self, item):
        self.wire.append(item)
        return self.receipt(item)

    def params(self, **override):
        return dict(audience=AUDIENCE, session="daily-1", available=lambda: self.free, ask=self.model,
                    quiet_seconds=600) | override

    async def explore(self, **override):
        return await self.s.explore(**self.params(public=self.public) | override)

    async def deliver(self, **override):
        return await self.s.deliver(**self.params(deliverable=lambda: self.permitted, send=self.send) | override)

    def rows(self, sql, args=()):
        with self.s.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def state(self):
        return self.rows("SELECT * FROM daily_blocks WHERE day=?", (local_datetime(self.now).date().isoformat(),))[0]


class Exploration(Journey):
    def test_unrelated_or_future_storage_is_not_reformatted(self):
        for index, command in enumerate(("CREATE TABLE other(id)", "PRAGMA user_version=99")):
            directory = self.root / str(index)
            directory.mkdir()
            path = directory / "solitude.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(command)
            before = path.read_bytes()
            with self.assertRaises(sqlite3.DatabaseError):
                Solitude(directory, {})
            self.assertTrue(before == path.read_bytes())

    def test_original_unmarked_layout_keeps_budget_and_never_reopens_claims(self):
        with self.s.db(write=True) as db:
            db.execute("PRAGMA application_id=0")
            db.execute("PRAGMA user_version=0")
            db.execute("INSERT INTO runs VALUES(?,?,?,2,'web','web','夜空')",
                       ("a"*32, "2026-07-08", self.now))
            db.execute("""INSERT INTO notes VALUES (?,?,?,'web','source','星空','[]','旧感想',
                       '去看夜景吗？','claimed',NULL,?,0)""", ("a"*32, self.now, AUDIENCE, self.now))
        self.s = self.make()
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 1)
        self.assertFalse(self.s.drafts(AUDIENCE) or self.s.sent(AUDIENCE))
        self.assertEqual(self.rows("SELECT state FROM notes"), [{"state": "claimed"}])

    async def test_empty_install_switches_and_no_polling_calls(self):
        separate = self.root / "新用户"
        s = Solitude(separate, {})
        self.assertTrue((separate / "solitude.sqlite").is_file())
        self.assertEqual(s.diary(AUDIENCE)["entries"], [])
        result = await s.tick(**self.params(send=self.send, deliverable=lambda: True))
        self.assertEqual(result, {"exploration": {"status": "off"}, "delivery": {"status": "off"}})
        self.opts["worker_enabled"] = False
        self.assertEqual((await self.explore())["status"], "off")
        self.opts["worker_enabled"] = True
        (self.root / "PAUSE").touch()
        self.assertEqual((await self.explore())["status"], "off")
        self.assertFalse(self.prompts or self.web or self.wire or self.rows("SELECT * FROM runs"))

    async def test_five_topics_one_closing_real_delays_and_no_second_batch(self):
        self.plans = [dict(venue="web", query=k) for k in ("海面", "岩层", "礁石", "海盐", "鲸鱼")]
        self.messages = [draft("分头逛一次博物馆吧。", 90), draft("我想听听你今天的心情。", 300)]
        self.now -= 1
        self.assertEqual((await self.explore())["status"], "waiting")
        self.assertFalse(self.prompts)
        self.now += 1
        self.assertEqual(await self.explore(), {"status": "done"})
        self.assertEqual((len(self.prompts), len(self.web)), (11, 5))
        day = self.s.diary(AUDIENCE)
        self.assertEqual((day["date"], day["used"], day["phase"]), ("2026-07-08", 5, "done"))
        self.assertIn("结束", day["state"])
        self.assertEqual(len(day["entries"]), 5)
        self.assertTrue(all(len(e["detail"]) > 220 and e["calls"] == 2 for e in day["entries"]))
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 2)
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.now += 90 * 60
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now += 210 * 60
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual([r["text"] for r in self.wire], [d["message"] for d in self.messages])
        self.s = self.make()
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(len(self.prompts), 11)
        self.assertFalse(self.s.drafts(AUDIENCE))

    async def test_public_research_uses_only_valid_queries_and_one_repair(self):
        self.plans = [dict(venue="web", query=q) for q in (
            "https://example.invalid/private", "", "密码：abc", "云海", "天空")]
        repairs = iter(["What's a bird’s first migration like?", "『星空』、野鳥の見分け方（入門）", "我的电话：１２３４５６７８９"])

        async def answer(purpose, prompt):
            if purpose == "solitude.rephrase":
                self.assertNotIn("private", prompt)
                return {"query": next(repairs)}
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask=answer))["status"], "done")
        self.assertEqual([term for _, term in self.web], [
            "What's a bird’s first migration like?", "『星空』、野鳥の見分け方（入門）", "云海", "天空"])
        day = self.s.diary(AUDIENCE)
        self.assertEqual(day["used"], 5)
        self.assertEqual(sorted(e["calls"] for e in day["entries"]), [2, 2, 2, 3, 3])
        failed, = [e for e in day["entries"] if e["tone"] == "warn"]
        self.assertEqual(failed["query"], "")
        self.assertIn("没有发起搜索", failed["detail"])
        for text in ("密码", "１２３４５６７８９", "example.invalid/private"):
            self.assertNotIn(text, str(day))
            self.assertFalse(text.encode() in self.s.path.read_bytes())

    async def test_interruption_in_rephrase_counts_reservation_and_skips_stale_reply(self):
        self.plans = [dict(venue="web", query=q) for q in ("", "夜空", "海浪", "岩层", "云海")]

        async def answer(purpose, prompt):
            if purpose == "solitude.rephrase":
                self.free = False
                return dict(query="不得提交")
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask=answer))["status"], "interrupted")
        self.assertFalse(self.web)
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 1)
        self.free = True
        self.assertEqual((await self.explore())["status"], "waiting")
        self.now += 600
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(len(self.web), 4)

    async def test_live_preemption_cancels_model_even_if_it_never_answers(self):
        running, stopped = asyncio.Event(), asyncio.Event()

        async def blocked(purpose, prompt):
            running.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        task = asyncio.create_task(self.explore(ask=blocked))
        await asyncio.wait_for(running.wait(), 3)
        self.s.activity(AUDIENCE)
        self.assertEqual((await asyncio.wait_for(task, 3))["status"], "interrupted")
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.state()["phase"], "topics")
        self.assertEqual(self.state()["retry"], self.now + 600)
        self.assertFalse(self.web or self.wire)

    async def test_user_during_closing_restarts_only_unfinished_closing(self):
        self.plans = [dict(venue="web", query="潮汐")]
        self.messages = [draft()]

        async def answer(purpose, prompt):
            result = await self.model(purpose, prompt)
            if purpose == "solitude.closing":
                self.free = False
            return result

        self.assertEqual((await self.explore(ask=answer))["status"], "interrupted")
        self.assertEqual(self.state()["phase"], "closing")
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.free = True
        self.s = self.make()
        self.now += 600
        self.prompts.clear()
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual([p[0] for p in self.prompts], ["solitude.closing"])
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 1)

    async def test_persistent_provider_failure_backs_off_without_new_reservations(self):
        async def closing_error(purpose, prompt):
            if purpose == "solitude.closing":
                raise TimeoutError("模拟服务异常")
            return await self.model(purpose, prompt)

        for delay in (600, 1200, 2400):
            result = await self.explore(ask=closing_error)
            self.assertEqual(result["status"], "deferred")
            self.assertNotIn("模拟服务异常", str(result))
            self.assertEqual(self.state()["retry"], self.now + delay)
            self.now += delay - 1
            self.assertEqual((await self.explore())["status"], "waiting")
            self.now += 1
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 0)

    async def test_no_visit_evening_once_including_both_clock_changes(self):
        for date in ("2026-10-24", "2026-10-25", "2027-03-27", "2027-03-28"):
            self.now = local(date + " 17:59:59")
            self.assertEqual((await self.explore())["status"], "waiting")
            self.now += 1
            self.assertEqual((await self.explore())["status"], "done")
            self.now += 600
            self.assertEqual((await self.explore())["status"], "done")
            self.assertEqual(self.s.diary(AUDIENCE, date)["used"], 0)
        self.assertEqual(len(self.prompts), 8)
        self.assertIn("18:00:00 BST", self.prompts[0][1])
        self.assertIn("18:00:00 GMT", self.prompts[2][1])

    async def test_user_arrival_after_restart_blocks_timers_and_resumes_when_quiet(self):
        self.free = False
        self.assertEqual(self.s.idle(AUDIENCE, lambda: self.free), 0)
        self.free = True
        self.assertEqual((await self.explore(quiet_seconds=None))["status"], "waiting")
        self.now += 599
        self.assertEqual((await self.explore(quiet_seconds=None))["status"], "waiting")
        self.now += 1
        self.assertEqual((await self.explore(quiet_seconds=None))["status"], "done")
        self.assertEqual(len(self.prompts), 2)

    def test_lease_restart_stale_holder_and_midnight(self):
        def block():
            return Block(self.make(), AUDIENCE, lambda: True, self.model, None, "daily-1", self.public)
        first = block()
        self.assertIsNone(first.acquire())
        self.assertEqual(block().acquire(), "waiting")
        self.now += 300
        second = block()
        self.assertIsNone(second.acquire())
        with self.assertRaises(Interrupted):
            first.renew()
        first.release(False)
        self.assertEqual(self.state()["owner"], second.owner)
        self.now += 86400
        with self.assertRaises(Interrupted):
            second.renew()
        self.assertEqual(block().acquire(), "waiting")

    async def test_tick_has_no_model_poll_and_strict_phase_deadline(self):
        self.plans = [dict(venue="web", query="星空")]

        async def expired(purpose, prompt):
            result = await self.model(purpose, prompt)
            self.now += 240
            return json.dumps(result)

        result = await self.s.tick(**self.params(ask=expired, public=self.public))
        self.assertEqual(result["exploration"]["status"], "interrupted")
        self.assertEqual(result["delivery"]["status"], "off")
        self.assertFalse(self.web)
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 1)

    async def test_lease_and_budget_across_two_live_instances(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def selecting(purpose, prompt):
            started.set()
            await finish.wait()
            return await self.model(purpose, prompt)

        first = asyncio.create_task(self.explore(ask=selecting))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual((await self.make().explore(**self.params(public=self.public)))["status"], "waiting")
        finish.set()
        self.assertEqual((await first)["status"], "done")
        self.assertEqual(len(self.rows("SELECT * FROM runs")), 1)
        self.assertFalse(self.web)


    async def test_fresh_user_input_in_a_second_instance_invalidates_the_old_turn(self):
        peer = self.make()
        self.plans = [dict(venue="web", query="白云")]

        async def input_received(purpose, prompt):
            peer.activity(AUDIENCE)
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask=input_received))["status"], "interrupted")
        self.assertFalse(self.web or self.wire)
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 1)

    async def test_close_during_input_does_not_publish_a_late_model_decision(self):
        self.plans = [dict(venue="web", query="海鸥")]
        async def unload(purpose, prompt):
            self.s.close()
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask=unload))["status"], "interrupted")
        self.assertFalse(self.s.experiences(AUDIENCE))
        self.assertEqual((await self.explore())["status"], "off")
        self.assertFalse(self.web or self.wire)

    async def test_disabled_continuity_keeps_interaction_time_ephemeral(self):
        self.opts["recall_enabled"] = False
        self.s.activity("temporary")
        self.assertEqual(self.s.last_contact("temporary"), self.now)
        self.assertIsNone(self.make().last_contact("temporary"))
        self.assertFalse(self.rows("SELECT * FROM last_contact WHERE policy='temporary'"))
