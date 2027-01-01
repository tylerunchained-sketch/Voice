"""Exercise turn admission through the local channel, with no browser or account."""

import asyncio
import json
import time
from unittest.mock import patch
from uuid import uuid4

from companion_fixtures import READING, SessionTest


THOUGHT = "灯影沿着石阶移动"
QUESTION = "想一起看看海面吗？"
MESSAGE = "111000000000000010"


class RecallTests(SessionTest):
    async def start(self, **options):
        await self.connect(open_web=True, recall_enabled=True, consult_sites="reddit", **options)
        self.sol, self.memory = self.ws.solitude, self.ws.memory
        self.scope = dict(audience=self.ws.audience, role="daily", session=self.ws.session("home"))
        # Enable historical receipts without starting a delivery worker.
        self.sol.options.update(questions=True, flexible_contact=True, delivery_enabled=True)
        self.results = []

    def event(self, thought=THOUGHT, *, sent=False):
        key, at = uuid4().hex, int(time.time()) - 10
        with self.sol.db(write=True) as db:
            db.execute("""INSERT INTO notes VALUES(?,?,?,'public','source','海岸','["潮汐"]',?,?,?,?,?,0)""",
                       (key, at, self.ws.audience, thought, QUESTION if sent else "", "sent" if sent else "private",
                        MESSAGE if sent else None, at if sent else None))
            if sent:
                db.execute("INSERT INTO routes VALUES(?,?,NULL,?)", (key, json.dumps(self.ext.binding.target), at))
        return "E" + key

    async def query(self, turn, user, prompt, ctx):
        self.results.append((
            await ctx.tool("consult_source", dict(source="reflection", topic="潮汐")),
            await ctx.tool("consult_source", dict(source="sent", topic="")),
            await ctx.tool("life_memory", dict(action="experience", topic="")),
        ))
        return "好的。"

    def denied(self):
        for marker in (THOUGHT, QUESTION, "对先前联系的回复", "与本轮有关的独处感想"):
            self.assertNotIn(marker, self.calls[-1][2])
        self.assertEqual([item.get("ok") for item in self.results[-1]], [False] * 3)

    async def test_only_complete_current_opening_suppresses_topic_match(self):
        await self.start()
        key = self.event()
        self.step = self.query
        await self.respond("谈谈潮汐。")
        prompt = self.calls[-1][2]
        self.assertIn(key, prompt)
        self.assertEqual(prompt.count(THOUGHT), 1)
        self.assertIn(THOUGHT, self.results[-1][0]["material"])
        self.assertEqual(self.results[-1][2]["items"][0]["id"], key)
        await self.respond("再说说潮汐。")
        self.assertIn("与本轮有关的独处感想", self.calls[-1][2])
        self.memory.usage(**self.scope, compacted=True)
        await self.respond("潮汐呢？")
        self.assertIn(key, self.calls[-1][2])
        self.assertEqual(self.calls[-1][2].count(THOUGHT), 1)
        self.assertTrue(self.sol.hide(self.ws.audience, key))
        await self.respond("潮汐呢？")
        self.assertNotIn(THOUGHT, self.calls[-1][2] + str(self.results[-1]))

    async def test_partial_preview_still_supplies_match_and_manual_pages_are_independent(self):
        await self.start()
        self.event("海" * 4000 + THOUGHT)

        async def query_twice(*args):
            await self.query(*args)
            return await self.query(*args)

        self.step = query_twice
        await self.respond("潮汐呢？")
        self.assertIn("部分内容", self.calls[-1][2])
        self.assertIn(THOUGHT, self.calls[-1][2])
        self.assertIn(THOUGHT, self.results[0][0]["material"])
        self.assertIn(THOUGHT, str(self.results[0][2]["items"]))
        self.assertFalse(self.results[1][0]["material"] or self.results[1][2]["items"])

    async def test_decline_pause_resume_and_explicit_reply(self):
        await self.start()
        self.event(sent=True)
        self.step = self.query
        await self.respond("这段别记，谈谈潮汐。")
        self.denied()
        await self.respond("这段别记，为什么？", reply_id=MESSAGE)
        self.denied()
        await self.respond("暂停自动记忆")
        await self.respond("谈谈潮汐。")
        self.denied()
        await self.respond("为什么？", reply_id=MESSAGE)
        self.denied()
        await self.respond("恢复自动记忆")
        await self.respond("谈谈潮汐。")
        self.assertIn(THOUGHT, self.calls[-1][2])
        self.assertEqual(self.results[-1][1]["sent"], [QUESTION])
        await self.respond("为什么？", reply_id=MESSAGE)
        self.assertIn("quoted_message_reason", self.calls[-1][2])
        self.assertIn(QUESTION, self.calls[-1][2])

    async def test_no_retention_means_no_automatic_or_manual_history(self):
        await self.start(dialogue=False, notes=False, quotes=False)
        self.event(sent=True)
        self.step = self.query
        await self.respond("说说潮汐。")
        self.denied()
        self.assertFalse(self.memory._visits)

    async def test_terminal_denials_do_not_accumulate_or_enable_late_tools(self):
        await self.start()
        await self.respond("暂停自动记忆")
        for index in range(4):
            await self.respond(f"暂时聊天 {index}。")
        previous = self.calls[-1][-1]
        await self.respond("我的提醒")
        self.assertFalse(self.host.turns)
        self.assertFalse(self.memory._visits)
        await self.respond("恢复自动记忆")
        with self.assertRaises(RuntimeError):
            await previous.tool("life_memory", {"action": "dialogue", "topic": ""})
        self.assertFalse(self.memory.recent(audience=self.ws.audience, session=self.ws.session("home")))

    async def test_not_remembering_does_not_mean_not_wanting_recall(self):
        await self.start()
        self.event()
        self.step = self.query
        await self.respond("我不太记得上次聊了什么，能再讲讲潮汐吗？")
        self.assertIn(THOUGHT, self.results[-1][0]["material"])
        await self.respond("别再提潮汐了，换个话题。")
        self.denied()

    async def test_site_exclusion_only_allows_the_requested_alternative(self):
        await self.start()
        self.ws.options["consult_sites"] = ["reddit", "bilibili"]

        async def request(turn, user, prompt, ctx):
            await ctx.tool("consult_source", dict(source="edge", topic=""))
            return "收到。"

        self.step = request
        with patch("voice_companion.adaptive_browser.read", return_value="公开结果") as read:
            await self.respond("不去 Reddit 查，直接去 B 站查潮汐。")
            read.assert_awaited_once()
            self.assertEqual(read.await_args.args[2], ("bilibili",))
            await self.respond("不去 Reddit 查。")
            await self.respond("不去 Reddit 查，我只想聊聊天。")
            await self.respond("不要联网，也不要去 B 站查潮汐。")
            await self.respond("不去 Reddit 查，直接去 YouTube 查潮汐。")
            self.assertEqual(read.await_count, 1)

    async def test_reply_keeps_its_link_without_repeating_the_reflection(self):
        await self.start()
        key = self.event(sent=True)
        for _ in range(2):
            await self.respond("你当时在想潮汐吗？", reply_id=MESSAGE)
            prompt = self.calls[-1][2]
            self.assertIn("quoted_message_reason", prompt)
            self.assertIn(QUESTION, prompt)
            self.assertEqual(prompt.count(THOUGHT), 1)
        self.assertIn(key, self.calls[0][2])

    async def test_bound_lookup_cannot_change_input_or_reopen_a_cancelled_visit(self):
        await self.start()
        self.event()
        request = dict(**self.scope, source="discord_text", turn_id="turn", occurred=100, incoming_id=MESSAGE)
        text = "谈谈潮汐。"
        self.assertFalse(self.memory.can_read(**request, text=text))
        self.assertIsNotNone(self.memory.open_turn(**request, text=text, include_context=False))
        for changes in (dict(audience="other"), dict(role="reading"), dict(session="next"), dict(occurred=101),
                        dict(source="channel_voice"), dict(incoming_id=None), dict(turn_id="other")):
            self.assertFalse(self.memory.can_read(**{**request, **changes}, text=text))
        self.assertFalse(self.memory.can_read(**request, text="这段别记"))
        self.assertTrue(self.memory.can_read(**request, text=text))
        self.memory.cancel_turn(**self.scope, turn_id="turn")
        self.assertFalse(self.memory.can_read(**request, text=text))
        self.assertIsNone(self.memory.open_turn(**request, text=text))
        self.memory.command("暂停自动记忆", **self.scope, occurred=101)
        self.memory.command("恢复自动记忆", **self.scope, occurred=102)
        late = dict(request, turn_id="late")
        self.assertIsNone(self.memory.open_turn(**late, text=text, include_context=False))
        self.assertIsNone(self.memory.open_turn(**dict(late, occurred=103), text=text))

    async def test_empty_channel_id_is_stable_and_settlement_cannot_move_a_statement_in_time(self):
        await self.start()
        request = dict(**self.scope, source="discord_text", turn_id="empty-id", occurred=100, incoming_id="")
        text = "谈谈潮汐。"
        self.assertIsNotNone(self.memory.open_turn(**request, text=text))
        self.assertTrue(self.memory.can_read(**request, text=text))
        self.assertFalse(self.memory.can_read(**dict(request, incoming_id=MESSAGE), text=text))
        self.assertIsNone(self.memory.record_turn(**self.scope, turn_id="empty-id", source="discord_text",
                                                  user=text, assistant="好。", delivered=True, occurred=101))
        self.assertFalse(self.memory.can_read(**request, text=text))

    async def test_interruption_does_not_consume_opening_or_tool_page(self):
        await self.start()
        key = self.event()
        entered = asyncio.Event()

        async def interrupt(*args):
            await self.query(*args)
            entered.set()
            await asyncio.Event().wait()

        self.step = interrupt
        await self.emit("潮汐呢？")
        await asyncio.wait_for(entered.wait(), 2)
        first = self.calls[-1][3]
        self.step = self.query
        await self.respond("再问一次潮汐。")
        self.assertFalse(first.check())
        with self.assertRaises(RuntimeError):
            await first.tool("consult_source", dict(source="reflection", topic="潮汐"))
        for _, _, prompt, _ in self.calls:
            self.assertIn(key, prompt)
            self.assertEqual(prompt.count(THOUGHT), 1)
        self.assertEqual(len(self.results), 2)
        self.assertIn(THOUGHT, self.results[0][0]["material"])
        # The merged interruption is not a new direct request for consult_source.
        self.assertFalse(self.results[1][0]["ok"])
        for _, _, page in self.results:
            self.assertEqual(page["items"][0]["id"], key)
        await self.respond("再说说潮汐。")
        self.assertIn(THOUGHT, self.results[-1][0]["material"])

    async def test_captionless_attachment_is_read_only_and_cannot_request_search(self):
        await self.start()
        key = self.event()

        async def check(turn, user, prompt, ctx):
            self.results.append(await ctx.tool("life_memory", dict(action="experience", topic=key)))
            self.results.append(await ctx.tool("keep_current_moment", dict(topic="潮汐", quote="潮汐")))
            self.results.append(await ctx.tool("consult_source", dict(source="edge", topic="")))
            return "好的。"

        self.step = check
        with patch("voice.conversation.prepare_attachments", return_value=("附件 · 潮汐", (), [])), \
                patch("voice_companion.public.PublicSources.lookup") as lookup:
            await self.respond("", attachments=[{"name": "潮汐.png"}])
            lookup.assert_not_awaited()
        self.assertNotIn(THOUGHT, self.calls[-1][2])
        self.assertIn(THOUGHT, str(self.results[0]["items"]))
        self.assertEqual([item["ok"] for item in self.results], [True, False, False])

    async def test_screenshot_can_query_but_policy_changes_retire_its_visit(self):
        await self.start(view=True)
        self.event(sent=True)

        async def prepare(turn, incoming, ctx, command):
            ctx.captured_at = incoming.occurred
            ctx.images.append("fixture")
            return False

        async def change(*args):
            await self.query(*args)
            self.memory.configure(audience=self.ws.audience, notes=False)
            self.memory.configure(audience=self.ws.audience, notes=True)
            return await self.query(*args)

        self.step = change
        with patch.object(self.ext.screen, "prepare", prepare):
            await self.respond("谈谈潮汐。")
        self.assertNotIn("[共享记忆]", self.calls[-1][2])
        self.assertIn(THOUGHT, self.calls[-1][2])
        self.assertIn(THOUGHT, self.results[0][0]["material"])
        self.assertEqual(self.results[0][1]["sent"], [QUESTION])
        self.assertTrue(self.results[0][2]["items"])
        self.assertEqual([item.get("ok") for item in self.results[1]], [False] * 3)

    async def test_public_reader_and_book_quote_have_separate_authority(self):
        await self.start()
        await self.respond("上一轮才说过的悄悄话。")

        async def search(turn, user, prompt, ctx):
            self.results.append(await ctx.tool("consult_source", dict(source="edge", topic="")))
            return "好的。"

        self.step = search
        with patch("voice_companion.public.PublicSources.lookup", return_value="公开资料") as lookup:
            await self.respond("去 Reddit 搜潮汐。")
            self.assertIn("悄悄话", str(lookup.await_args.args[1]))
            await self.respond("这段别记，去 Reddit 搜潮汐。")
            self.assertEqual(lookup.await_args.args[1], [])
            await self.respond("重点不是上次的事，去 Reddit 搜潮汐。")
            self.assertEqual(lookup.await_args.args[1], [])
            await self.respond("暂停自动记忆")
            await self.respond("重点不是上次的事，去 Reddit 搜潮汐。")
            self.assertEqual(lookup.await_count, 4)
            self.assertEqual(lookup.await_args.args[1], [])
        with patch("voice_companion.adaptive_browser.read", return_value="公开资料") as read:
            await self.respond("不要联网，也不要去 Reddit 搜潮汐。")
            read.assert_not_awaited()
            await self.respond("重点不是上次的事，去 Reddit 搜潮汐。")
            self.assertEqual(read.await_args.args[1]["recent"], [])
            self.assertEqual(read.await_args.args[2], ("reddit",))

        async def quote(turn, user, prompt, ctx):
            self.results.append(await ctx.tool("consult_source", dict(source="quote", topic="")))
            return "好的。"

        self.step = quote
        (self.ws.books.library / "水面.md").write_text("序。纸船沿着月光漂向远方。", encoding="utf-8")
        await self.respond("我说的不是结局，查一下《水面》里“纸船沿着月光漂向远方”。", READING)
        self.assertIn("序。纸船", self.results[-1]["material"])
        await self.respond("别查书，《水面》里“纸船沿着月光漂向远方”。", READING)
        self.assertFalse(self.results[-1]["ok"])
