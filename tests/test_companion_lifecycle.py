"""Whole routed journeys through the installed-extension contract, never a live channel."""
import asyncio
from datetime import datetime
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from companion_fixtures import DAILY, READING, SessionTest
from turn_fixtures import FakeTTS, VOICE, eventually
from voice.models import VoiceState
from voice_companion.daily_view import CapturedFrame
from voice_companion.management import manage
from voice_companion.clock import DEFAULT as ZONE


class ContinuityTests(SessionTest):
    async def test_reading_tool_selects_and_advances_only_reading(self):
        await self.connect()
        body = "夜空很晴朗。" + "云" * 3494 + "下一场日出。" + "海" * 5000
        (self.ws.books.library / "纸船.txt").write_text(body, encoding="utf8")
        reads = []

        async def turn(_, __, prompt, context):
            call = context.tool
            listed = await call("read_book", {"action": "list"})
            if not reads:
                token = listed["books"][0]["book"]
                await call("read_book", {"action": "select", "book": token})
            result = await call("read_book", {"action": "continue"})
            reads.append(result)
            return "继续读到夜空。"

        self.step = turn
        await self.respond("请读一下《纸船》。", READING)
        self.assertIn("夜空很晴朗", str(reads[0]))
        self.assertFalse(self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home")))
        await self.disconnect()
        await self.connect()
        await self.respond("接着上次的位置。", READING)
        self.assertEqual(reads[0]["text"] + reads[1]["text"], body[:7000])
        self.assertTrue(reads[1]["text"].startswith("下一场日出。"))
        self.assertIsNotNone(self.calls[-1][3].prior)

    async def test_abandoned_page_finishing_after_an_interrupt_never_advances_reading(self):
        from voice_companion.books import files

        await self.connect()
        body = "开篇的帆船。" + "云" * 4000 + "第二页。"
        (self.ws.books.library / "岸边.txt").write_text(body, encoding="utf8")
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        parse = files.parse
        reads = []

        def slow(*args, **kwargs):
            result = parse(*args, **kwargs)
            entered.set()
            if not release.wait(8):
                raise AssertionError("test timed out")
            returned.set()
            return result

        async def reading(_, __, prompt, ctx):
            books = await ctx.tool("read_book", dict(action="list"))
            if not entered.is_set():
                await ctx.tool("read_book", dict(action="select", book=books["books"][0]["book"]))
            reads.append(await ctx.tool("read_book", dict(action="continue")))
            return "船在岸边。"

        self.step = reading
        with patch.object(files, "parse", slow):
            try:
                await self.emit("读一下《岸边》。", READING)
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                old = self.calls[-1][3]
                self.step = None
                await self.emit("停一下。", READING)
                await eventually(lambda: not old.check())
            finally:
                release.set()
            self.assertTrue(await asyncio.to_thread(returned.wait, 3))
            event = await self.pop()
            if "confirm" in event:
                await self.transport.received.put(self.transport.receipt(event))
            await eventually(lambda: not self.host.turns)
        self.assertFalse(reads)
        self.step = reading
        await self.respond("继续读。", READING)
        self.assertEqual(reads[0]["text"], body[:3500])

    async def test_context_meter_triggers_one_private_review_in_same_thread(self):
        await self.connect(review=True)
        observed = []

        async def turn(_, __, prompt, context):
            if context.private:
                observed.append((context.purpose, context.prior, prompt))
                return '{"entries":[]}'
            context.observe(usage=dict(modelContextWindow=475000, total=dict(totalTokens=700000),
                                       last=dict(inputTokens=390000, totalTokens=390010, cachedInputTokens=0)))
            return "那我们明天读。"

        self.step = turn
        await self.respond("想找一天重读。")
        remote = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        self.host.interaction -= 75
        await self.ext.tick()
        await self.ext.tick()
        self.assertEqual([pair[:2] for pair in observed], [("review", remote)])
        self.assertTrue(self.transport.sent.empty())
        self.assertEqual(self.ws.memory.status(audience=self.ws.audience)["review_pending"], 0)
        await self.respond("!new")
        self.host.interaction -= 75
        await self.ext.tick()
        self.assertNotEqual(observed[-1][1], remote)
        self.assertIn("想找一天重读", observed[-1][2])
        self.assertTrue(self.transport.sent.empty())

    async def test_exploration_keeps_main_session_and_receipt_links_the_actual_reply(self):
        await self.connect(worker_enabled=True, questions=True, delivery_enabled=True, flexible_contact=True,
                           daily_topics=1, web=True)
        # A scripted encyclopedia article. Only the selected search term reaches it.
        clock = [datetime(2026, 8, 10, 12, tzinfo=ZONE).timestamp()]
        self.ext.sol.clock = lambda: clock[0]
        records = []
        backend = self.host.provider("home")

        class Reading:
            engine = backend

            async def __call__(self, kind, query):
                records.append((kind, query))
                return dict(status="ok", results=[{"title": "海洋", "text": "海浪从远处涌过来。"}])

            async def close(self):
                pass

        self.ext.public = Reading()

        async def turn(_, __, prompt, context):
            if not context.private:
                return "我也喜欢这个话题。"
            return json.dumps({
                "solitude.plan": {"venue": "web", "query": "海洋"},
                "solitude.reflect": {"thought": "我感觉海风很熟悉。", "topics": "海洋，海风"},
                "solitude.closing": dict(entries=[], messages=[
                    dict(message="你在海边见过日出吗？", reason="今天在想大海的颜色。",
                         delay_minutes="4", reply_terms="日出，海边")]),
            }[context.purpose], ensure_ascii=False)

        self.step = turn
        await self.respond("先聊一句。")
        clock[0] += 601
        self.host.interaction -= 601
        result = await self.ext.tick()
        self.assertEqual(result["exploration"]["status"], "done", result)
        self.assertEqual(records, [("web", "海洋")])
        remote = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        self.assertTrue(all(ctx.private and ctx.prior == remote for *_, ctx in self.calls[1:]))
        self.assertTrue(self.transport.sent.empty())
        self.assertEqual(len(manage(self.ws, "drafts", {})), 1)
        self.assertEqual(len(manage(self.ws, "diary", {})["entries"]), 1)
        clock[0] += 241
        future = asyncio.create_task(self.ext.tick())
        event = await self.pop()
        self.assertEqual(event["channel"], DAILY)
        self.assertEqual(event["confirm"]["purpose"], "initiative")
        self.assertEqual(event["text"], "你在海边见过日出吗？")
        self.assertNotIn("今天在想", str(event))
        self.assertFalse(self.ext.sol.sent(self.ws.audience))
        ident = str((int(clock[0] * 1000) - 1420070400000) << 22)
        receipt = self.transport.receipt(event, message_id=ident)
        await self.transport.received.put(receipt)
        self.assertEqual((await asyncio.wait_for(future, 4))["delivery"]["status"], "sent")
        await self.respond("看过几次。", reply_id=ident)
        self.assertIn("你在海边见过日出吗", self.calls[-1][2])
        self.assertIn("今天在想大海的颜色", self.calls[-1][2])
        self.assertNotIn("今天在想大海的颜色", self.calls[-1][1])
        await self.respond("看过几次。", READING, reply_id=ident)
        self.assertNotIn("今天在想大海的颜色", self.calls[-1][2])
        self.assertEqual(len(self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))), 2)

    async def test_reminder_disconnect_after_queue_does_not_double_send(self):
        await self.connect(reminders=True)
        await self.respond("十分钟后提醒我读书")
        item, = self.ws.reminders.pending()
        with patch.object(self.ext.reminders, "_clock", return_value=item.due_at + 1):
            await self.ext.reminders._tick()
            sent = await self.pop()
            self.assertEqual(sent["confirm"]["purpose"], "reminder")
            await self.disconnect()
        await self.connect()
        with patch.object(self.ext.reminders, "_clock", return_value=item.due_at + 25):
            await self.ext.reminders._tick()
            self.assertTrue(self.transport.sent.empty())
            self.assertEqual(manage(self.ws, "reminders", {})[0]["status"], "送达待核对")


class ScreenTests(SessionTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connect(view=True, screen_watch=True)
        self.transport.voice_active = True
        self.enterContext(patch("voice_companion.view.daily_view.normal_desktop", return_value=True))
        self.window = self.enterContext(patch("voice_companion.view.daily_view.maximized_foreground", return_value=(10, 20)))
        self.enterContext(patch("voice_companion.view.daily_view.window_exists", return_value=True))
        self.enterContext(patch("voice_companion.view._identity", side_effect=lambda target: (target, 12, "sample")))
        self.capture = self.enterContext(patch("voice_companion.view._capture",
            return_value=CapturedFrame("data:image/jpeg;base64,c2FtcGxl", time.time())))
        self.screen = self.ext.screen

    async def voice(self, phrase, *, audio=False, action=None, minutes=0):
        if action:
            async def request(_, __, prompt, ctx):
                self.tool_result = await ctx.tool("voice_view", dict(action=action, speech=phrase, minutes=minutes))
                return "模型的回答。"
            self.step = request
        controller = self.host.controller
        controller._speech_available = lambda: audio
        if audio:
            controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("低声", phrase)])
        turn = await controller.begin_capture(VOICE, b"\x30\x30" * 16000)
        self.assertTrue(await controller.end_utterance(turn, semantic_eou=True))
        return turn, await self.pop()

    async def test_spoken_effort_adjustment_applies_to_active_profile_only(self):
        await self.disconnect()
        await self.connect(agent=dict(name="cli", options=dict(provider="codex", effort="low")))
        self.transport.voice_active = True
        _, event = await self.voice("把推理强度调高一点。")
        self.assertIn("medium", event["text"])
        self.assertEqual(self.bridge.agent_specs["home"]["options"]["effort"], "medium")
        self.assertEqual(self.bridge.agent_specs["reading"]["options"]["effort"], "low")
        self.assertFalse(self.calls)
        self.capture.assert_not_called()

    def dialogue(self, topic=""):
        return self.ws.memory.tool("life_memory", dict(action="dialogue", topic=topic),
                                   audience=self.ws.audience, role="daily", session=self.ws.session("home"))["items"]

    async def test_look_once_keeps_dialogue_and_timestamp_but_never_stores_pixels(self):
        _, event = await self.voice("看一眼我的屏幕", action="glance")
        self.capture.assert_called_once_with("primary", None)
        self.assertIn("_image", self.tool_result)
        self.assertEqual(event["text"], "好，图截到了。模型的回答。")
        self.assertFalse(self.calls[-1][3].images)
        self.assertNotIn("data:image", str(event))
        await self.transport.received.put(self.transport.receipt(event))
        await eventually(lambda: not self.host.turns)
        self.assertFalse(self.screen.busy)
        row, = self.dialogue("屏幕")
        self.assertEqual(row["助手"], event["text"])
        self.assertIn("截图时间", row)
        self.assertNotIn("data:image", str(row))
        self.assertFalse(list(self.home.rglob("*.jpg")))

    async def test_screen_check_keeps_report_and_read_only_lookups_then_closes_after_first_frame(self):
        results = []
        observations = []

        async def check(_, user, prompt, ctx):
            if ctx.purpose == "observation":
                observations.append(ctx.images)
                return '{"received":true}'
            results.append(await ctx.tool("voice_view", dict(action="screen", speech=phrase, minutes=0)))
            for action in ("notes", "dialogue", "experience", "drafts"):
                results.append(await ctx.tool("life_memory", dict(action=action, topic="")))
            results.append(await ctx.tool("recall_context", dict(topic="测试", reread=True)))
            results.append(await ctx.tool("keep_current_moment", dict(topic="今天")))
            results.append(await ctx.tool("recall_context", dict(topic='回忆：{"action":"skip","topic":"P1"}')))
            return "测试结果如下。记忆查询完成。<!-- nospeak -->[资料](https://example.org)<!-- /nospeak -->"

        phrase = "测试一下持续观察屏幕，看到一张图片了，确认能看到了就再把它关上，顺便检查记忆。"
        self.step = check
        _, event = await self.voice(phrase)
        self.assertEqual([r["ok"] for r in results], [True] * 6 + [False, False], results)
        self.assertIn("只取一帧", event["text"])
        self.assertIn("记忆查询完成", event["text"])
        self.assertIn("example.org", event["text"])
        self.assertNotIn("nospeak", event["text"])
        self.capture.assert_not_called()
        await self.ack(event)
        await self.screen.tick()
        await self.screen.background
        self.assertIsNone(self.screen.watch)
        self.capture.assert_called_once_with("primary", None)
        self.assertEqual(len(observations), 1)
        self.assertIn("自动关闭", self.screen.messages[0][1])
        row, = self.dialogue("持续观察")
        self.assertEqual(row["助手"], event["text"])
        self.assertNotIn("截图时间", row)

    async def test_legacy_open_then_close_needs_no_frame_keyword_or_second_command(self):
        phrase = "再试一下吧，我现在让你打开屏幕陪看再关闭，你看你能不能做到。"
        _, event = await self.voice(phrase, action="screen")
        self.assertIn("一帧", self.tool_result["message"])
        self.assertNotIn("一小时", event["text"])
        self.capture.assert_not_called()
        await self.ack(event)
        self.assertTrue(self.screen.watch.once)
        self.step = None
        await self.screen.tick()
        await self.screen.background
        self.assertFalse(self.screen.busy)
        self.capture.assert_called_once()
        self.assertEqual(self.dialogue()[0]["本人"], phrase)

    async def test_status_and_view_replies_are_searchable_with_local_stop(self):
        _, start = await self.voice("开启屏幕陪看", action="screen")
        await self.ack(start)
        _, status = await self.voice("你知道执行结果吗", action="status")
        self.assertIn("屏幕陪看已开启", self.tool_result["message"])
        await self.ack(status)
        self.step = None
        _, follow = await self.voice("画面中间是什么")
        await self.ack(follow)
        _, stop = await self.voice("好的，关闭陪看吧。")
        await self.ack(stop)
        rows = self.dialogue()
        self.assertEqual([r["助手"] for r in rows], [e["text"] for e in (stop, follow, status, start)])
        self.assertIn("截图时间", rows[1])
        self.assertNotIn("data:image", str(rows))

    async def test_one_frame_failure_and_timeout_never_fall_back_to_continuous_watch(self):
        self.capture.side_effect = OSError()
        for timeout in (True, False):
            _, event = await self.voice("请帮我测试陪看", action="screen_test")
            await self.ack(event)
            if timeout:
                self.screen.watch.deadline = time.monotonic() - 1
            await self.screen.tick()
            if timeout:
                message = await self.pop()
                self.assertIn("未能及时确认", message["text"])
                await self.ack(message)
            await asyncio.wait_for(self.screen.background, 2)
            self.assertFalse(self.screen.busy)
            self.screen.stop()
        self.capture.assert_called_once()

    async def test_interrupt_during_first_frame_discards_late_confirmation(self):
        _, event = await self.voice("试一下持续陪看，看到就关掉", action="screen")
        await self.ack(event)
        started = asyncio.Event()

        async def observe(*_):
            started.set()
            await asyncio.Event().wait()

        self.step = observe
        await self.screen.tick()
        await asyncio.wait_for(started.wait(), 2)
        self.screen.interact(None, True)
        await asyncio.gather(self.screen.background, return_exceptions=True)
        self.assertFalse(self.screen.busy)
        self.assertFalse(self.screen.messages)
        self.capture.assert_called_once()

    async def test_resumed_retest_is_bounded_and_sends_private_close_receipt_to_same_thread(self):
        phrase = "你再测试一下，我又修了一遍。"
        _, start = await self.voice(phrase, action="screen")
        self.assertIn("只取一帧", start["text"])
        self.capture.assert_not_called()
        await self.ack(start)
        self.assertTrue(self.screen.watch.once)
        self.step = None
        await self.screen.tick()
        await self.screen.background
        self.assertFalse(self.screen.watch)
        await self.screen.tick()
        notice = await self.pop()
        await self.ack(notice)
        await self.screen.background
        await self.screen.tick()
        await self.screen.background
        _, _, prompt, receipt = self.calls[-1]
        self.assertEqual(receipt.purpose, "view_receipt")
        self.assertTrue(receipt.private)
        self.assertFalse(receipt.tool or receipt.images or receipt.tools or receipt.search)
        self.assertEqual(receipt.prior, self.calls[-2][-1].prior)
        self.assertIn("屏幕陪看已关闭", prompt)
        self.assertFalse(self.screen.receipts)
        self.capture.assert_called_once()
        await self.voice("刚才测试结束了吗")
        self.assertIn("屏幕陪看没开", self.calls[-1][2])
        self.assertIn("上次陪看结束回执", self.calls[-1][2])
        self.assertNotIn("Voice 操作回执", str(self.dialogue()))

    async def test_manual_stop_receipt_cannot_leak_to_a_new_session_or_watch(self):
        _, start = await self.voice("开启屏幕陪看", action="screen")
        await self.ack(start)
        _, stop = await self.voice("关闭陪看")
        await self.ack(stop)
        self.assertIn("home", self.screen.receipts)
        self.ext.reset("home")
        self.assertFalse(self.screen.receipts)
        self.assertFalse(self.screen.ended)
        await self.screen.tick()
        self.assertFalse(any(c[-1].purpose == "view_receipt" for c in self.calls))

    async def test_spoken_report_waits_for_drain_and_memory_is_available_while_watching(self):
        results = []

        async def check(_, user, prompt, ctx):
            if ctx.images:
                for action in ("dialogue", "notes", "experience", "drafts"):
                    results.append(await ctx.tool("life_memory", dict(action=action, topic="")))
                results.append(await ctx.tool("recall_context", dict(topic="回忆：{\"action\":\"dialogue\",\"topic\":\"主屏\"}")))
                results.append(await ctx.tool("recall_context", dict(topic="主屏", reread=True)))
                results.append(await ctx.tool("keep_current_moment", dict(topic="山茶花")))
                return "画面已收到。"
            results.append(await ctx.tool("voice_view", dict(action="screen", speech=phrase, minutes=0)))
            return "检查完了。第二项正常。<!-- nospeak -->只显示在文字里<!-- /nospeak -->"

        phrase = "请持续陪我看主屏，顺便反馈检查结果。"
        self.step = check
        turn, event = await self.voice(phrase, audio=True)
        await self.pop(types=("end",))
        await self.ack(event)
        spoken = "".join(piece.text for _, piece in self.bridge.tts.pieces)
        self.assertIn("一小时", spoken)
        self.assertIn("第二项正常", spoken)
        self.assertNotIn("只显示", spoken)
        self.assertIn("只显示", event["text"])
        self.assertIsNone(self.screen.watch)
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=3000))
        await eventually(lambda: self.screen.watch is not None)
        self.assertFalse(self.screen.watch.once)
        _, second = await self.voice("我喜欢山茶花。请再查一下历史。")
        await self.ack(second)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertIn(phrase, str(results[1]))
        self.assertIn(phrase, str(results[5]))
        self.assertNotIn("data:image", str(results))
        with self.ws.memory.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM revisions").fetchone()[0], 1)

    async def test_attachment_without_caption_can_query_but_not_invent_owner_words(self):
        await self.respond("刚才说到月光。")
        results = []

        async def check(_, user, prompt, ctx):
            for action in ("dialogue", "notes", "experience", "drafts"):
                results.append(await ctx.tool("life_memory", dict(action=action, topic="")))
            results.append(await ctx.tool("recall_context", dict(topic="月光")))
            results.append(await ctx.tool("keep_current_moment", dict(topic="月光", quote="这是图片里的话")))
            return "查到了。"

        self.step = check
        with patch("voice.conversation.prepare_attachments", return_value=("附件 · 图片", (), [])):
            await self.respond("", attachments=[{"name": "picture.png"}])
        self.assertEqual([r["ok"] for r in results], [True] * 5 + [False])
        self.assertIn("刚才说到月光", str(results[0]))
        self.assertEqual(len(self.dialogue()), 1)

    async def test_screen_test_status_stays_current_while_waiting_and_does_not_replace_a_watch(self):
        from voice_companion.view import status

        _, event = await self.voice("测试一下陪看", action="screen_test")
        await self.ack(event)
        self.screen.status_at -= 6
        with patch.object(self.host, "available", return_value=False), patch("voice_companion.view.time", return_value=time.time()+6):
            await self.screen.tick()
            self.assertTrue(status(self.ws.root)["active"])
        self.capture.assert_not_called()
        self.screen.stop()
        _, event = await self.voice("开启屏幕陪看", action="screen")
        await self.ack(event)
        original = self.screen.watch
        _, event = await self.voice("测试一下陪看", action="screen_test")
        self.assertIn("未另开测试", event["text"])
        await self.ack(event)
        self.assertIs(self.screen.watch, original)

    async def test_legacy_test_fallback_respects_negation_and_other_objects(self):
        from voice_companion.view import first_frame_only

        for phrase in ("看到画面后不用关掉", "看到第一帧别把它关掉", "看看刚收到的弹窗怎么关掉",
                       "开启持续陪看，不要看到第一帧就关掉", "别一看到画面就关掉", "请不要只看到一帧就关闭",
                       "别打开再关闭", "打开屏幕陪看再关闭弹窗", "打开屏幕陪看之后不用关闭",
                       "打开屏幕陪看再关一下浏览器", "打开屏幕陪看再关了弹窗", "测试过了，保持陪看一小时",
                       "这次不是测试，打开持续陪看", "测试的时候请一直开着"):
            self.assertFalse(first_frame_only(phrase))
        for phrase in ("看到第一帧就关掉", "能不能看到第一帧就关闭", "不要持续陪看，看到第一帧就关掉",
                       "打开再关闭", "先开一下再关", "打开屏幕陪看然后再把它关上，告诉我结果"):
            self.assertTrue(first_frame_only(phrase))
        self.assertTrue(first_frame_only("如果你看到了一张图片了，你确认能看到了，你就再把它关上。"))
        _, event = await self.voice("好的，不用看了。")
        self.assertNotIn("停止陪看", event["text"])

    async def test_memory_proposed_before_test_is_not_committed_by_its_receipt(self):
        phrase = "我喜欢山茶花。帮我测试一下屏幕陪看。"
        results = []

        async def propose(_, user, prompt, ctx):
            results.append(await ctx.tool("keep_current_moment", dict(topic="山茶花")))
            results.append(await ctx.tool("voice_view", dict(action="screen_test", speech=phrase, minutes=0)))
            return ""

        self.step = propose
        _, event = await self.voice(phrase)
        self.assertEqual([r["ok"] for r in results], [True, True])
        await self.ack(event)
        self.screen.stop()
        with self.ws.memory.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM revisions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM life_turns").fetchone()[0], 1)
        self.assertEqual(self.dialogue()[0]["助手"], event["text"])

    async def test_close_watch_with_polite_prefix_precedes_another_capture(self):
        _, start = await self.voice("开启屏幕陪看", action="screen")
        await self.ack(start)
        _, stopped = await self.voice("好的，关闭陪看吧。")
        self.assertIn("停止陪看", stopped["text"])
        self.assertFalse(self.screen.busy)
        self.capture.assert_not_called()

    async def test_screen_mode_has_no_pixels_before_the_bound_text_receipt_and_stop_revokes(self):
        _, response = await self.voice("开启屏幕陪看", action="screen")
        self.assertEqual(response["confirm"]["purpose"], "screen")
        self.assertFalse(self.screen.watch)
        self.capture.assert_not_called()
        await self.transport.received.put(self.transport.receipt(response))
        await eventually(lambda: self.screen.watch is not None)
        item = self.screen.watch
        self.assertIsNone(item.window)
        item.next_observation = 0
        comments = []

        async def turn(_, __, prompt, ctx):
            comments.append((ctx.purpose, ctx.private, ctx.images))
            return '{"comment":""}'

        self.step = turn
        await self.screen.tick()
        await self.screen.background
        self.assertEqual(comments[0][:2], ("observation", True))
        item.next_observation = 0
        await self.screen.tick()
        await self.screen.background
        self.assertEqual(len(comments), 1)
        self.assertEqual(self.capture.call_count, 1)
        manage(self.ws, "stop-view", {})
        self.assertFalse(self.screen._valid(item))
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)
        self.assertIsNone(item.frame)

    async def test_speech_confirmation_requires_actual_audio_completion(self):
        turn, event = await self.voice("开启屏幕陪看", action="screen", audio=True)
        await self.pop(types=("end",))
        await self.transport.received.put(self.transport.receipt(event))
        await asyncio.sleep(0.02)
        self.assertFalse(self.screen.watch)
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=1000))
        await eventually(lambda: self.screen.watch is not None)
        self.capture.assert_not_called()
        self.assertEqual(self.host.controller.state, VoiceState.IDLE)
        self.screen.stop()
        turn, event = await self.voice("开启屏幕陪看", action="screen", audio=True)
        await self.pop(types=("end",))
        await self.host.controller.stop()
        await self.transport.received.put(self.transport.receipt(event))
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=1000))
        await asyncio.sleep(0.03)
        self.assertFalse(self.screen.watch)
        self.capture.assert_not_called()

    async def test_manual_follow_stops_continuous_view_and_cannot_change_source_or_process(self):
        _, response = await self.voice("开启屏幕陪看", action="screen")
        await self.transport.received.put(self.transport.receipt(response))
        await eventually(lambda: self.screen.watch is not None)
        self.step = None
        with patch("voice_companion.view.daily_view.foreground", return_value=(10, 20)):
            event = await self.respond("跟随当前窗口五分钟")
            self.assertIn("最多六次", event["text"])
            self.assertIsNone(self.screen.watch)
            self.capture.assert_not_called()
            await self.respond("再看看这个游戏窗口")
            self.capture.assert_called_once_with("window", (10, 20))
            self.capture.reset_mock()
            with patch("voice_companion.view._identity", return_value=((10, 20), 99, "sample")):
                self.assertIn("没有取得画面", (await self.respond("再看看这个游戏窗口"))["text"])
            self.assertIsNone(self.screen.follow.target)
            await self.respond("跟随当前窗口五分钟")
            _, response = await self.voice("再看看这个游戏窗口")
            self.assertIn("没有取得画面", response["text"])
            self.capture.assert_not_called()

    async def test_play_chat_is_scoped_and_stop_with_more_words_answers_without_another_action(self):
        await self.respond("陪我玩游戏")
        self.assertTrue(self.screen.busy)
        self.assertTrue(self.screen.playing)
        await self.respond("刚过了第一关。")
        self.assertIn("一起玩游戏", self.calls[-1][2])
        await self.respond("另一件事。", READING)
        self.assertNotIn("一起玩游戏", self.calls[-1][2])
        results = []

        async def try_again(_, user, prompt, ctx):
            self.assertIn("下一关", prompt)
            results.append(await ctx.tool("voice_view", dict(action="screen", speech=user, minutes=0)))
            return "下一关要找钥匙。"

        self.step = try_again
        response = await self.respond("别看了，下一关怎么玩？")
        self.assertEqual(response["text"], "好，已经停止陪看。下一关要找钥匙。")
        self.assertFalse(self.screen.busy)
        self.assertFalse(results[0]["ok"])
        self.capture.assert_not_called()

    async def test_follow_does_not_change_windows_and_never_captures_on_a_different_desktop(self):
        _, response = await self.voice("开启游戏模式半小时", action="game")
        await self.transport.received.put(self.transport.receipt(response))
        await eventually(lambda: self.screen.watch is not None)
        item = self.screen.watch
        self.assertEqual(item.minutes(), 30)
        self.window.return_value = (100, 101)
        self.assertFalse(await self.screen._sample(item))
        self.capture.assert_not_called()
        self.window.return_value = (10, 20)
        await self.screen._sample(item)
        self.capture.assert_called_once_with("window", (10, 20))
        with patch("voice_companion.view.daily_view.normal_desktop", return_value=False):
            await self.screen.tick()
        self.assertFalse(self.screen.watch)
        self.assertIsNone(item.frame)

    async def test_model_view_tool_cannot_use_other_words_or_text_messages(self):
        results = []

        async def step(_, user, prompt, ctx):
            tool = ctx.tool
            results.append(await tool("voice_view", dict(minutes=0, action="glance", speech="请看个位数")))
            results.append(await tool("voice_view", dict(minutes=0, action="glance", speech="瞄一眼屏幕右下角。")))
            return "看到这里了。"

        self.step = step
        await self.respond("瞄一眼屏幕右下角。")
        self.assertTrue(all(not x["ok"] for x in results))
        self.capture.assert_not_called()
        await self.voice("瞄一眼屏幕右下角。")
        self.assertFalse(results[2]["ok"])
        self.assertTrue(results[3]["ok"])
        self.capture.assert_called_once()

    async def ack(self, event):
        if event.get("confirm"):
            await self.transport.received.put(self.transport.receipt(event))
            await eventually(lambda: event["id"] not in self.host.waiting)

    async def test_discussing_an_exact_phrase_does_not_execute_it(self):
        initial = self.ws.session("home")
        for phrase in ("开启游戏模式半小时", "看一眼我的屏幕", "新开对话"):
            _, response = await self.voice(phrase)
            self.assertIn("new_session", self.calls[-1][2])
            self.assertIn(f"speech 原文为「{phrase}」", self.calls[-1][2])
            self.assertFalse(self.screen.busy)
            self.assertEqual(initial, self.ws.session("home"))
            await self.ack(response)
        self.capture.assert_not_called()

    async def test_overbroad_request_rejected_and_status_requires_no_new_frame(self):
        for phrase in ("只看一眼我的屏幕", "游戏模式开了吗？", "开启游戏模式半小时", "续看一小时", "新开对话"):
            _, response = await self.voice(phrase, action="screen")
            self.assertFalse(self.tool_result["ok"], phrase)
            self.assertFalse(self.screen.busy)
            await self.ack(response)
        _, response = await self.voice("开启游戏模式三分钟", action="game", minutes=15)
        await self.ack(response)
        self.assertEqual(self.screen.watch.minutes(), 3)
        self.assertIn("3 分钟", response["text"])
        _, status = await self.voice("屏幕陪看还剩几分钟？", action="status")
        self.assertIn("屏幕陪看没开", status["text"])
        self.assertIn("游戏模式已开启", status["text"])
        self.assertFalse(self.calls[-1][3].images)
        self.capture.assert_not_called()
        count = len(self.calls)
        _, response = await self.voice("别看了")
        self.assertIn("停止", response["text"])
        self.assertFalse(self.screen.watch)
        self.assertEqual(len(self.calls), count)

    async def test_can_reset_only_after_success_current_and_in_this_channel(self):
        home = self.ws.session("home")
        reading = self.ws.session("reading")
        observations = []

        async def request(turn, _, prompt, ctx):
            for _ in range(2):
                result = await ctx.tool("voice_view", dict(action="new_session", speech="新开对话", minutes=0))
                observations.append((result["ok"], self.ws.session(turn.profile_id)))
            return "故意重复的口头确认。"

        self.step = request
        await self.host.controller.select_profile("reading")
        _, response = await self.voice("新开对话")
        self.assertEqual(observations, [(True, reading), (False, reading)])
        self.assertEqual(response["text"], "已新开读书对话。")
        self.assertEqual(response["channel"], READING)
        self.assertEqual(home, self.ws.session("home"))
        self.assertNotEqual(reading, self.ws.session("reading"))
        self.assertIsNone(self.ws.journal.get_session(self.ext.binding.slot("reading"), "codex"))
        await self.ack(response)
        self.step = None
        await self.voice("你好呀")
        self.assertFalse(self.calls[-1][-1].prior)
        self.assertNotIn("故意重复", self.calls[-1][2])

    async def test_epoch_changes_while_request_is_being_made(self):
        session = self.ws.session("home")
        observations = []

        async def step(turn, _, prompt, ctx):
            result = await ctx.tool("voice_view", dict(action="new_session", speech="新开对话", minutes=0))
            observations.append(result["ok"])
            self.host.voice_epoch += 1
            return "已经切换。"

        self.step = step
        _, response = await self.voice("新开对话")
        self.assertEqual(observations, [True])
        self.assertIn("没能确认", response["text"])
        self.assertEqual(self.ws.session("home"), session)

    async def test_renewal_cannot_start_a_new_watch_after_expiry(self):
        _, response = await self.voice("开启屏幕陪看", action="screen")
        await self.ack(response)
        self.assertTrue(self.screen.watch)

        async def step(turn, _, prompt, ctx):
            await ctx.tool("voice_view", dict(action="renew", speech="续看", minutes=0))
            self.screen.watch.deadline = time.monotonic() - 1
            return "延长一小时。"

        self.step = step
        _, response = await self.voice("续看")
        self.assertIn("没有可续期", response["text"])
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)
        self.capture.assert_not_called()

    async def test_capture_is_dropped_if_connection_closed_during_grab(self):
        def switched(*_):
            self.host.voice_epoch += 1
            return CapturedFrame("data:image/jpeg;base64,c2FtcGxl", time.time())

        self.capture.side_effect = switched
        values = []

        async def step(turn, _, prompt, ctx):
            from voice.agent_protocol import invoke_tool
            result = await invoke_tool(ctx, "voice_view", dict(action="glance", speech="看一眼我的屏幕", minutes=0))
            values.append(result)
            return "没有取得画面。"

        self.step = step
        await self.voice("看一眼我的屏幕")
        self.assertFalse(values[0]["success"])
        self.assertNotIn("image", str(values))
        self.capture.assert_called_once()

    async def test_old_thread_keeps_commands_but_gets_no_unregistered_tool(self):
        slot = self.ext.binding.slot("home")
        journal = self.ws.journal
        journal.bind_new_thread(slot, "codex", journal.current_epoch(slot), "older", lookup=False, view=False)
        _, response = await self.voice("聊点别的")
        await self.ack(response)
        self.assertIn("沿用旧版", self.calls[-1][2])
        self.assertNotIn("voice_view", {t["name"] for t in self.calls[-1][3].tools})
        self.assertNotIn("consult_source", {t["name"] for t in self.calls[-1][3].tools})
        _, response = await self.voice("开启屏幕陪看")
        await self.ack(response)
        self.assertTrue(self.screen.watch)
        self.assertEqual(len(self.calls), 1)

    async def test_view_only_thread_has_no_reset_tool(self):
        slot = self.ext.binding.slot("home")
        journal = self.ws.journal
        journal.bind_new_thread(slot, "codex", journal.current_epoch(slot), "old-view", lookup=True, view=True)
        with journal.connection as db:
            db.execute("DELETE FROM voice_tool_versions")
        _, response = await self.voice("能不能给我换个新对话", action="new_session")
        await self.ack(response)
        self.assertFalse(self.tool_result["ok"])
        self.assertNotIn("new_session", self.calls[-1][2])
        self.assertEqual(journal.voice_tool_version(slot, "codex"), 1)
        _, response = await self.voice("新开对话")
        self.assertIn("已新开", response["text"])
        self.assertIsNone(journal.get_session(slot, "codex"))


class ClockTests(SessionTest):
    async def test_iana_time_applies_to_dialogue_diary_and_reminders(self):
        from datetime import UTC
        from voice_companion.clock import zone

        await self.connect(timezone="Asia/Tokyo", reminders=True)
        before = zone()
        clock = datetime(2026, 8, 14, 21, 0, tzinfo=UTC).timestamp()
        self.ext.reminders._clock = self.ws.solitude.clock = lambda: clock
        response = await self.respond("今天早上七点提醒我看日出")
        self.assertIn("Asia/Tokyo", response["text"])
        self.assertIn("08月15日 07:00", response["text"])
        reminder = manage(self.ws, "reminders", {})[0]
        self.assertIn("2026-08-15T07:00:00+09:00", reminder["due"])
        self.assertEqual(manage(self.ws, "diary", {})["date"], "2026-08-15")
        self.assertIn("看日出", (await self.respond("今天有什么提醒？"))["text"])
        await self.respond("清晨是什么样的？")
        self.assertIn("Asia/Tokyo", self.calls[-1][2])
        self.assertIs(before, zone())

    async def test_gaps_repeats_and_independent_clocks(self):
        from datetime import UTC
        from voice_companion.clock import bound, resolve, zone
        from voice_companion.reminders import _next_daily

        when = datetime(2026, 3, 29, 0, 35, tzinfo=UTC).timestamp()

        async def tomorrow():
            first = zone()
            await asyncio.sleep(0)
            self.assertEqual(await asyncio.to_thread(zone), first)
            return datetime.fromtimestamp(_next_daily("01:30", when), first).isoformat()

        london, tokyo = resolve("Europe/London"), resolve("Asia/Tokyo")
        self.assertEqual(await asyncio.gather(bound(london, tomorrow)(), bound(tokyo, tomorrow)()),
                         ["2026-03-29T02:30:00+01:00", "2026-03-30T01:30:00+09:00"])
        first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC).timestamp()
        next_time = bound(london, _next_daily)
        self.assertEqual(next_time("01:30", first - 5), first)
        self.assertEqual(next_time("01:30", first), first + 25 * 3600)
        with self.assertRaises(ValueError):
            resolve("Not/A_Timezone")

    async def test_daily_reminders_cover_future_queries_receipts_and_profile_scope(self):
        from datetime import UTC

        await self.connect(timezone="Europe/London", reminders=True)
        now = datetime(2026, 3, 28, 10, tzinfo=UTC).timestamp()
        self.ext.reminders._clock = lambda: now
        daily = await self.respond("请每天晚上七点一刻，提醒我读书。")
        self.assertIn("19:15", daily["text"])
        self.assertIn("每天", daily["text"])
        daily = await self.respond("每晚七点一刻提醒我读书")
        self.assertIn("已核对", daily["text"])
        self.assertIn("已有", (await self.respond("今晚七点一刻提醒我读书"))["text"])
        item, = self.ws.reminders.pending()
        for day in ("今天", "明天", "后天"):
            shown = (await self.respond(day + "有什么提醒？"))["text"]
            self.assertIn("19:15", shown)
            self.assertIn("读书", shown)
        self.assertNotIn("读书", (await self.respond("我的提醒", READING))["text"])
        await self.respond("每晚七点一刻提醒我读书", READING)
        self.assertEqual(len(self.ws.reminders.pending()), 2)
        self.assertIn("编号", (await self.respond("取消读书的提醒"))["text"])
        self.assertIn("已取消", (await self.respond(f"取消提醒 #{item.id}"))["text"])
        self.assertEqual(len(self.ws.reminders.pending()), 1)
        self.assertIn("读书", (await self.respond("我的提醒", READING))["text"])
        self.assertFalse(self.calls)

    async def test_elapsed_duration_crosses_daylight_change_and_rejects_zero(self):
        from datetime import UTC

        await self.connect(timezone="Europe/London", reminders=True)
        now = datetime(2026, 3, 29, 0, 40, tzinfo=UTC).timestamp()
        self.ext.reminders._clock = lambda: now
        for phrase in ("零分钟后提醒我出门", "每天八点提醒我出门", "今天01:10提醒我出门"):
            self.assertIn("请确认", (await self.respond(phrase))["text"])
        await self.respond("昨天听到一句话，‘每天上午八点提醒我看海’。")
        self.assertFalse(self.ws.reminders.pending())
        for span, minutes in (("半小时", 30), ("一个半小时", 90), ("两小时", 120)):
            self.assertIn("已核对", (await self.respond(f"{span}之后提醒我出门"))["text"])
            self.assertEqual(self.ws.reminders.pending()[-1].due_at, now + minutes * 60)

    async def test_local_reminder_management_preserves_scope_and_never_connects_or_posts(self):
        from datetime import timedelta, UTC
        from voice_companion.management import execute

        options = dict(self.options, reminders=True)
        from companion_fixtures import DISCORD

        def control(op, **data):
            return execute(op, data, options=options, identity=dict(profile="", discord=DISCORD))

        when = (datetime.now(UTC) + timedelta(hours=12)).isoformat()
        for invalid in (dict(profile="tech"), dict(profile="missing"), dict(at="today"),
                        dict(at="2028-01-01T06:48:00"), dict(daily="false"), dict(unknown=True)):
            with self.assertRaises(ValueError):
                control("add-reminder", **{**dict(profile="reading", text="整理书架", at=when), **invalid})
        self.assertFalse(control("reminders"))
        for _ in range(2):
            saved = control("add-reminder", profile="reading", text="整理书架", at=when, daily=True)
        entry, = saved["reminders"]
        self.assertTrue(entry["daily"])
        self.assertEqual(entry["profile"], "reading")
        self.assertFalse(control("cancel-reminder", profile="home", id=entry["id"])["changed"])
        self.assertTrue(control("cancel-reminder", profile="reading", id=entry["id"])["changed"])
        self.assertFalse(control("reminders"))
        self.assertIsNone(self.runtime.bridge)
