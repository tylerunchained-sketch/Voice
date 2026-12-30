"""Whole routed journeys through the installed-extension contract, never a live channel."""
import asyncio
from datetime import datetime
import json
import threading
import time
from types import SimpleNamespace
import unittest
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

    async def test_text_reminder_delivery_blocks_exit_but_muted_voice_wait_does_not(self):
        with patch("voice_companion.runtime.ReminderScheduler.start"):
            await self.connect(reminders=True)
        await self.respond("十分钟后提醒我读书")
        self.transport.voice_active = True
        scheduler = self.ext.reminders
        item, = self.ws.reminders.pending()
        with patch.object(scheduler, "_clock", return_value=item.due_at + 1):
            await scheduler._tick()
            sent = await self.pop()
            self.assertTrue(scheduler._voice)
            self.assertTrue(scheduler.exit_busy)
            await self.transport.received.put(self.transport.receipt(sent))
            await eventually(lambda: not scheduler._sends and not self.host.waiting)
        self.assertFalse(self.host.speech_available())
        self.assertFalse(self.ext.exit_busy)
        self.assertTrue(scheduler._voice)
        with patch.object(self.host.controller, "_speech_available", return_value=True):
            self.assertTrue(self.ext.exit_busy)
        self.assertFalse(self.ext.exit_busy)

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
                if action == "screen_test" or (action == "screen" and self.tool_result.get("one_frame_test")):
                    return "好呀，这轮说完我就只看一帧主屏试试，看到就自动关掉。"
                if action == "screen" and self.tool_result.get("ok"):
                    return "好呀，我说完就开始陪你看主屏啦，一小时后自动结束。"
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
        self.assertEqual(event["text"], "模型的回答。")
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
            return "好呀，这轮说完我就只看一帧主屏试试，看到就自动关掉。测试结果如下。记忆查询完成。<!-- nospeak -->[资料](https://example.org)<!-- /nospeak -->"

        phrase = "测试一下持续观察屏幕，看到一张图片了，确认能看到了就再把它关上，顺便检查记忆。"
        self.step = check
        _, event = await self.voice(phrase)
        self.assertEqual([r["ok"] for r in results], [True] * 6 + [False, False], results)
        self.assertTrue(results[0]["one_frame_test"])
        self.assertIn("只看一帧", event["text"])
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
        self.assertTrue(self.tool_result["one_frame_test"])
        self.assertIn("只看一帧", start["text"])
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
        self.assertIn('"screen_watch_open": false', self.calls[-1][2])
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
            return "好呀，我说完就陪你看主屏一小时。检查完了。第二项正常。<!-- nospeak -->只显示在文字里<!-- /nospeak -->"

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
        self.assertFalse(self.tool_result["ok"])
        self.assertIn("未另开测试", self.tool_result["error"])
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
        self.step = None
        _, stopped = await self.voice("好的，关闭陪看吧。")
        self.assertIn("已立即停止陪看", self.calls[-1][2])
        self.assertFalse(self.screen.busy)
        self.capture.assert_not_called()

    async def test_receipt_and_watch_hold_worker_busy_without_capturing(self):
        self.transport.ready.set()
        await eventually(lambda: self.bridge._reported == "idle")
        _, response = await self.voice("开启屏幕陪看", action="screen")
        await eventually(lambda: self.host.controller.state == VoiceState.IDLE)
        self.assertIn(response["id"], self.host.waiting)
        self.assertEqual(self.bridge._reported, "busy")
        await self.ack(response)
        self.assertIsNotNone(self.screen.watch)
        self.assertEqual(self.bridge._reported, "busy")
        self.screen.stop()
        await eventually(lambda: self.bridge._reported == "idle")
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
            return '{"note":""}'

        self.step = turn
        await self.screen.tick()
        await self.screen.background
        self.assertEqual(comments[0][:2], ("observation", True))
        item.next_observation = 0
        await self.screen.tick()
        await self.screen.background
        self.assertEqual(len(comments), 1)
        manage(self.ws, "stop-view", {})
        self.assertFalse(self.screen._valid(item))
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)
        self.assertFalse(item.buffer)
        self.assertIsNone(item.last_sent_sig)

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
            self.assertIn("已绑定当前窗口 5 分钟", self.calls[-1][2])
            self.assertEqual(self.screen.follow.remaining, 6)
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
        self.assertEqual(response["text"], "下一关要找钥匙。")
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
        self.assertFalse(item.buffer)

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

    async def test_overbroad_request_rejected_and_status_uses_only_the_speech_frame(self):
        for phrase in ("只看一眼我的屏幕", "游戏模式开了吗？", "开启游戏模式半小时", "续看一小时", "新开对话"):
            _, response = await self.voice(phrase, action="screen")
            self.assertFalse(self.tool_result["ok"], phrase)
            self.assertFalse(self.screen.busy)
            await self.ack(response)
        _, response = await self.voice("开启游戏模式三分钟", action="game", minutes=15)
        await self.ack(response)
        self.assertEqual(self.screen.watch.minutes(), 3)
        self.assertEqual(self.tool_result["state"]["remaining_minutes"], 3)
        _, status = await self.voice("屏幕陪看还剩几分钟？", action="status")
        self.assertFalse(self.tool_result["state"]["screen_watch_open"])
        self.assertTrue(self.tool_result["state"]["game_mode_open"])
        self.assertEqual(len(self.calls[-1][3].images), 1)
        self.capture.assert_called_once_with("window", (10, 20))
        self.capture.reset_mock()
        self.step = None
        _, response = await self.voice("别看了")
        self.assertIn("已立即停止陪看", self.calls[-1][2])
        self.assertFalse(self.screen.watch)
        self.capture.assert_not_called()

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
        self.screen.watch.deadline = time.monotonic() - 1
        results = []

        async def step(turn, _, prompt, ctx):
            results.append(await ctx.tool("voice_view", dict(action="renew", speech="续看", minutes=0)))
            return "刚才的屏幕陪看已经到期啦，需要的话我可以帮你重新打开。"

        self.step = step
        _, response = await self.voice("续看")
        self.assertFalse(results[0]["ok"])
        self.assertIn("没有可续期", results[0]["error"])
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

    def _jpeg_frame(self, color, *, at=None, accent=None):
        import base64
        from io import BytesIO
        from PIL import Image, ImageDraw
        from voice_companion.daily_view import image_thumb

        img = Image.new("RGB", (64, 64), color)
        if accent:
            box, fill = accent
            ImageDraw.Draw(img).rectangle(box, fill=fill)
        thumb = image_thumb(img)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=88)
        return CapturedFrame("data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"),
                             time.time() if at is None else at, thumb=thumb)

    async def test_cached_frames_deduplicate_similar_scenes_and_observe_silently(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=5,
                           game_send_interval=60, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        item = self.screen.watch
        self.assertEqual((item.capture_interval, item.send_interval, item.silent), (5, 60, True))
        t0 = time.time() - 20
        scene_a = self._jpeg_frame((20, 40, 60), at=t0)
        # Tiny 1-pixel change stays well under the similarity threshold.
        scene_a_jitter = self._jpeg_frame((20, 40, 60), at=t0 + 5, accent=((0, 0, 1, 1), (35, 55, 75)))
        scene_b = self._jpeg_frame((220, 180, 60), at=t0 + 10)
        scene_b_same = self._jpeg_frame((220, 180, 60), at=t0 + 15)
        scene_b_after = self._jpeg_frame((220, 180, 60), at=t0 + 75)
        frames = iter([scene_a, scene_a_jitter, scene_b, scene_b_same, scene_b_after])
        self.capture.side_effect = lambda *_: next(frames)

        # Capture 4 ticks before next_send: only 2 distinct scenes enter the cache.
        for _ in range(4):
            item.next_capture = 0
            item.next_send = time.monotonic() + 300
            await self.screen.tick()
            await self.screen.sample
        self.assertEqual(len(item.buffer), 2)

        batches = []

        async def observe(_, __, prompt, ctx):
            batches.append((ctx.purpose, prompt, list(ctx.images)))
            return '{"note":"切到明亮场景"}'

        self.step = observe
        with patch.object(self.host.controller, "speak_notice") as speak:
            item.next_send = 0
            await self.screen.tick()
            await self.screen.background
            self.assertEqual(len(batches), 1)
            self.assertEqual(batches[0][0], "observation")
            self.assertIn("静默送达", batches[0][1])
            self.assertEqual(len(batches[0][2]), 2)
            self.assertEqual(item.buffer, [])
            speak.assert_not_called()

            # Scene stays still on the next capture + send cycle: zero extra LLM calls.
            item.next_observation = 0
            await self.screen.tick()
            await self.screen.background
            self.assertEqual(len(batches), 1)
            speak.assert_not_called()

        # Capturing 10 distinct scenes caps the batch at 8 and reports dropped count.
        distinct = [self._jpeg_frame((i * 25, (i * 50) % 255, 255 - i * 25), at=t0 + 80 + i) for i in range(10)]
        self.capture.side_effect = iter(distinct)
        for _ in range(10):
            item.next_capture = 0
            item.next_send = time.monotonic() + 300
            await self.screen.tick()
            await self.screen.sample
        self.assertEqual(len(item.buffer), 8)
        self.assertEqual(item.dropped_frames, 2)
        item.next_send = 0
        await self.screen.tick()
        await self.screen.background
        self.assertEqual(len(batches), 2)
        self.assertEqual(len(batches[1][2]), 8)
        self.assertIn("2 张较早的变化画面已略过", batches[1][1])

    async def test_user_speech_drains_buffered_frames_and_appends_fresh_distinct_frame(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=5,
                           game_send_interval=120, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        item = self.screen.watch
        now = time.time()
        f1 = self._jpeg_frame((10, 10, 10), at=now - 2)
        f2 = self._jpeg_frame((240, 240, 240), at=now - 1)
        f3 = self._jpeg_frame((20, 220, 40), at=now)
        self.capture.side_effect = iter([f1, f2, f3])
        for _ in range(2):
            item.next_capture = 0
            item.next_send = time.monotonic() + 300
            await self.screen.tick()
            await self.screen.sample
        self.assertEqual(len(item.buffer), 2)
        self.step = None
        _, reply = await self.voice("刚才那波怪怎么突然秒了我？")
        await self.ack(reply)
        sent_images = self.calls[-1][3].images
        self.assertEqual(len(sent_images), 3)
        self.assertIn("前 2 帧为缓存，最后一帧为本轮新截图", self.calls[-1][2])
        self.assertEqual(item.buffer, [])

    async def test_voice_and_resumed_interval_adjustment_updates_watch_and_persists(self):
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        item = self.screen.watch

        async def adjust_step(_, __, prompt, ctx):
            self.tool_result = await ctx.tool("voice_view", dict(
                action="configure", minutes=0, speech=phrase, target="current",
                capture_seconds=5, send_seconds=45))
            return "好嘞，游戏模式截图间隔已经帮你调到20秒啦，发送间隔改成45秒咯。"

        phrase = "把截图间隔调到20秒"
        self.step = adjust_step
        _, response = await self.voice(phrase)
        await self.ack(response)
        # Explicit 20s in utterance overrides model passing 5s.
        self.assertTrue(self.tool_result["ok"])
        self.assertEqual(item.capture_interval, 20)
        self.assertEqual(self.ext.opts["game_capture_interval"], 20)
        self.assertIn("调到20秒", response["text"])
        self.capture.assert_called_once_with("window", (10, 20))
        self.assertEqual(len(self.calls[-1][3].images), 1)
        sync_events = [e for e in self.events if e.get("event") == "extension_settings"]
        self.assertTrue(sync_events)
        self.assertEqual(sync_events[-1]["extension"], "companion")
        self.assertEqual(sync_events[-1]["fields"], {"game_capture_interval": 20})

        # Simulate a resumed v2 Codex thread using recall_context("陪看：{...}") for both configure and status.
        slot = self.ext.binding.slot("home")
        with self.ws.journal.connection as db:
            db.execute("UPDATE voice_tool_versions SET version=2 WHERE profile_id=? AND provider='codex'", (slot,))
        self.assertEqual(self.ext.voice_version("home"), 2)
        results = []

        async def resumed_step(_, __, prompt, ctx):
            results.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":15,"send_seconds":40,"speech":"帮我把游戏模式截图改成15秒发送改成40秒"}')))
            results.append(await ctx.tool("recall_context", dict(topic='陪看：{"action":"status"}')))
            return "好呀，游戏模式现在改成每15秒截一张、每40秒发一次啦。"

        self.step = resumed_step
        _, response = await self.voice("帮我把游戏模式截图改成15秒发送改成40秒")
        await self.ack(response)
        self.assertTrue(results[0]["ok"])
        self.assertTrue(results[1]["ok"])
        self.assertEqual(item.capture_interval, 15)
        self.assertEqual(item.send_interval, 40)
        self.assertEqual(results[1]["state"]["capture_interval_seconds"], 15)
        self.assertEqual(results[1]["state"]["send_interval_seconds"], 40)
        self.assertIn("每15秒截一张", response["text"])

        # Text chat can also query live status anytime via recall_context without capturing a frame.
        self.capture.reset_mock()
        text_results = []

        async def text_status(_, __, prompt, ctx):
            text_results.append(await ctx.tool("recall_context", dict(topic='陪看：{"action":"status"}')))
            return "游戏模式还开着呢，大概还剩10分钟，每15秒截一次图。"

        self.step = text_status
        text_reply = await self.respond("游戏模式还剩多久？")
        self.assertTrue(text_results[0]["ok"])
        self.assertTrue(text_results[0]["state"]["game_mode_open"])
        self.assertIn("游戏模式还开着呢", text_reply["text"])
        self.capture.assert_not_called()

    async def test_model_expresses_game_and_screen_modes_freely_and_unverified_claims_stay_blocked(self):
        # Unverified rogue claim while watch is off is still stripped by daily_output.
        async def rogue(*_):
            return "游戏模式已开启。今天天气不错。"

        self.step = rogue
        _, reply = await self.voice("今天天气怎么样？")
        await self.ack(reply)
        self.assertEqual(reply["text"], "今天天气不错。")
        self.assertIsNone(self.screen.watch)

        # Verified open lets the model speak naturally in her own words.
        async def natural_open(_, __, prompt, ctx):
            res = await ctx.tool("voice_view", dict(action="game", minutes=3, speech="开启游戏模式三分钟"))
            self.assertTrue(res["ok"])
            self.assertTrue(res["state"]["game_mode_open"])
            return "好呀，游戏模式已经帮你打开啦，这三分钟我安安静静看着你打！"

        self.step = natural_open
        _, reply = await self.voice("开启游戏模式三分钟")
        await self.ack(reply)
        self.assertEqual(reply["text"], "好呀，游戏模式已经帮你打开啦，这三分钟我安安静静看着你打！")
        self.assertIsNotNone(self.screen.watch)

        # Active watch lets her truthfully answer status from live context without being censored.
        async def truthful_status(*_):
            return "游戏模式已经开启了，还剩大概3分钟。"

        self.step = truthful_status
        _, reply = await self.voice("现在开着吗？")
        await self.ack(reply)
        self.assertEqual(reply["text"], "游戏模式已经开启了，还剩大概3分钟。")

        # Direct stop clears watch immediately before calling model, then lets her speak naturally.
        async def natural_stop(*_):
            self.assertIsNone(self.screen.watch)
            return "好嘞，已经帮你关掉游戏模式啦，不看咯！"

        self.step = natural_stop
        self.capture.reset_mock()
        _, reply = await self.voice("别看了")
        await self.ack(reply)
        self.assertEqual(reply["text"], "好嘞，已经帮你关掉游戏模式啦，不看咯！")
        self.capture.assert_not_called()

    async def test_watch_silent_false_still_allows_optional_comment(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, watch_silent=False)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式五分钟", action="game", minutes=5)
        await self.ack(start)
        item = self.screen.watch
        self.assertFalse(item.silent)
        item.next_observation = 0

        async def comment(*_):
            return '{"comment":"小心左边有怪"}'

        self.step = comment
        with patch.object(self.host.controller, "speak_notice", return_value=True) as speak:
            await self.screen.tick()
            await self.screen.background
            speak.assert_called_once()
            self.assertIn("小心左边有怪", speak.call_args.args[0])

    async def test_recall_configure_enforces_explicit_bounds_speech_match_and_single_write(self):
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        results = []

        # Explicit status query cannot be hijacked into configure; mismatched voice speech is rejected.
        for bad_phrase, bad_speech in (
            ("游戏模式开了吗", "游戏模式开了吗"),
            ("把截图间隔调到20秒", "不相干的话"),
        ):
            with self.subTest(bad_phrase=bad_phrase, bad_speech=bad_speech):
                res_box = []

                async def hijack(_, __, prompt, ctx, s=bad_speech):
                    res_box.append(await ctx.tool("recall_context", dict(
                        topic='陪看：' + json.dumps(dict(action="configure", target="game",
                                                        capture_seconds=3, speech=s), ensure_ascii=False))))
                    return "好的。"

                self.step = hijack
                _, reply = await self.voice(bad_phrase)
                await self.ack(reply)
                self.assertFalse(res_box[0]["ok"])
                self.assertNotEqual(self.ext.opts["game_capture_interval"], 3)

        # Casual wording and ASR trailing question marks are judged freely by the model.
        async def casual_voice(_, __, prompt, ctx):
            results.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":20,"speech":"感觉截太慢了，改成二十秒吧？"}')))
            return "好呀，截图间隔已经改成20秒啦。"

        self.step = casual_voice
        _, reply = await self.voice("感觉截太慢了，改成二十秒吧？")
        await self.ack(reply)
        self.assertTrue(results[0]["ok"])
        self.assertEqual(self.screen.watch.capture_interval, 20)

        # Compound duration "1分钟30秒" parses cleanly to 90s on explicit command.
        async def compound_duration(_, __, prompt, ctx):
            results.append(await ctx.tool("voice_view", dict(
                action="configure", minutes=0, target="current", capture_seconds=0, send_seconds=10,
                speech="把发送间隔调到1分钟30秒")))
            return "好嘞，批量发送间隔调到90秒啦。"

        self.step = compound_duration
        _, reply = await self.voice("把发送间隔调到1分钟30秒")
        await self.ack(reply)
        self.assertTrue(results[1]["ok"])
        self.assertEqual(self.screen.watch.send_interval, 90)

        # Direct text configure works naturally without forcing verbatim speech matching.
        async def good_text(_, __, prompt, ctx):
            results.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":12}')))
            return "好呀，游戏模式截图间隔调到12秒啦。"

        self.step = good_text
        await self.respond("能不能每12秒截一次游戏画面")
        self.assertTrue(results[2]["ok"])
        self.assertEqual(self.screen.watch.capture_interval, 12)

        # Second state-changing write in the same turn (after voice_view) is blocked by shared _view_used.
        async def double_write(_, __, prompt, ctx):
            results.append(await ctx.tool("voice_view", dict(action="stop", minutes=0, speech="可以先停了")))
            results.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":9,"speech":"可以先停了"}')))
            return "好呀，已经帮你关掉游戏模式啦。"

        self.step = double_write
        _, reply = await self.voice("可以先停了")
        await self.ack(reply)
        self.assertTrue(results[3]["ok"])
        self.assertFalse(results[4]["ok"])
        self.assertEqual(self.ext.opts["game_capture_interval"], 12)

    async def test_pinned_game_exe_strictly_enforces_three_capture_budget_under_busy_or_dedup(self):
        from pathlib import Path
        exe = str(self.home / "game.exe")
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_exe=exe)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        with (patch("voice_companion.view.daily_view.foreground", return_value=(10, 20)),
              patch("voice_companion.view._identity", return_value=((10, 20), 12, Path(exe)))):
            self.step = None
            await self.respond("主动陪玩当前窗口5分钟")
            item = self.screen.watch
            self.assertIsNotNone(item)
            self.assertTrue(item.pinned)
            self.assertEqual(item.capture_budget, 3)
            # Even with model busy and identical frames across 6 ticks, capture never exceeds 3.
            same = self._jpeg_frame((50, 60, 70))
            self.capture.side_effect = lambda *_: same
            with patch.object(self.host, "available", return_value=False):
                for _ in range(6):
                    item.next_capture = 0
                    await self.screen.tick()
                    if self.screen.sample:
                        await self.screen.sample
            self.assertEqual(self.capture.call_count, 3)
            self.assertEqual(item.capture_budget, 0)

    async def test_still_frame_appended_on_speech_and_interrupted_turn_preserves_buffer(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=5,
                           game_send_interval=120, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        item = self.screen.watch
        old_scene = self._jpeg_frame((30, 50, 90), at=time.time() - 25)
        fresh_same = self._jpeg_frame((30, 50, 90), at=time.time())
        self.capture.side_effect = iter([old_scene, fresh_same])
        item.next_capture = 0
        item.next_send = time.monotonic() + 300
        await self.screen.tick()
        await self.screen.sample
        self.assertEqual(len(item.buffer), 1)
        self.step = None
        _, reply = await self.voice("画面里现在是什么？")
        await self.ack(reply)
        self.assertEqual(len(self.calls[-1][3].images), 2)
        self.assertIs(self.calls[-1][3].images[0], old_scene)
        self.assertIs(self.calls[-1][3].images[1], fresh_same)
        self.assertEqual(item.buffer, [])

        # If a user turn fails before completion, buffered frames are NOT dropped.
        b_scene = self._jpeg_frame((220, 40, 40), at=time.time())
        c_scene = self._jpeg_frame((40, 220, 40), at=time.time())
        self.capture.side_effect = iter([b_scene, c_scene])
        item.next_capture = 0
        item.next_send = time.monotonic() + 300
        await self.screen.tick()
        await self.screen.sample
        self.assertEqual(len(item.buffer), 1)

        async def fail_turn(*_):
            raise RuntimeError("transient provider error")

        self.step = fail_turn
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("低声", "能看到吗？")])
        failed_turn = await self.host.controller.begin_capture(VOICE, b"\x30\x30" * 16000)
        self.assertTrue(await self.host.controller.end_utterance(failed_turn, semantic_eou=True))
        await eventually(lambda: not self.host.turns and self.host.controller.state == VoiceState.IDLE)
        self.assertEqual(len(item.buffer), 1)
        self.assertIs(item.buffer[0], b_scene)

        # An already stale capture cannot serve as the new frame or consume the buffer.
        expired_scene = self._jpeg_frame((120, 40, 220), at=time.time() - 12)
        self.capture.side_effect = lambda *_: expired_scene
        prev_sig = item.last_sent_sig

        async def delayed_send(_, __, prompt, ctx):
            ctx.check()
            self.assertEqual(ctx.images, [])
            return "画面好像过期了。"

        self.step = delayed_send
        _, reply = await self.voice("现在呢？")
        await self.ack(reply)
        self.assertEqual(len(item.buffer), 1)
        self.assertIs(item.buffer[0], b_scene)
        self.assertEqual(item.last_sent_sig, prev_sig)

    async def test_screen_watch_allows_natural_confirmation_and_requires_delivery(self):
        # Natural free-form reply activates after audio drains (without forcing rigid keyword checklists).
        async def natural_reply(_, __, prompt, ctx):
            await ctx.tool("voice_view", dict(action="screen", speech="开启屏幕陪看", minutes=0))
            return "好嘞，我这就开始看着啦～"

        self.step = natural_reply
        turn, event = await self.voice("开启屏幕陪看", audio=True)
        await self.pop(types=("end",))
        await self.ack(event)
        self.assertIsNone(self.screen.watch)
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=1000))
        await eventually(lambda: self.screen.watch is not None)
        self.screen.stop()

        # Pure <!-- nospeak --> with zero spoken audio cannot count as spoken confirmation.
        async def silent_only(_, __, prompt, ctx):
            await ctx.tool("voice_view", dict(action="screen", speech="开启屏幕陪看", minutes=0))
            return "<!-- nospeak -->仅文字说明<!-- /nospeak -->"

        self.step = silent_only
        turn, event = await self.voice("开启屏幕陪看", audio=True)
        await self.ack(event)
        await eventually(lambda: not self.host.turns)
        self.assertIsNone(self.screen.watch)
        self.capture.assert_not_called()

    async def test_bidirectional_interval_rescheduling_and_slow_observe_overlap(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=60,
                           game_send_interval=60, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式十分钟", action="game", minutes=10)
        await self.ack(start)
        item = self.screen.watch
        # Shortening from 60s -> 5s after 10s elapsed makes next_capture due immediately.
        item.last_capture_at = time.monotonic() - 10
        item.next_capture = item.last_capture_at + 60
        self.screen.configure_intervals("home", target="game", capture_seconds=5)
        self.assertLessEqual(item.next_capture, time.monotonic())
        # Lengthening from 5s -> 600s right after capture pushes next_capture way out.
        item.last_capture_at = time.monotonic()
        self.screen.configure_intervals("home", target="game", capture_seconds=600)
        self.assertGreater(item.next_capture, time.monotonic() + 500)

        # Slow _observe overlapping a new capture preserves the newer frame and anchors next_send to send start.
        f1 = self._jpeg_frame((10, 10, 200))
        f2 = self._jpeg_frame((200, 10, 10))
        self.capture.side_effect = iter([f1, f2])
        item.next_capture = 0
        await self.screen.tick()
        await self.screen.sample
        self.assertEqual(item.buffer, [f1])
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_obs(*_):
            entered.set()
            await release.wait()
            return '{"note":"ok"}'

        self.step = slow_obs
        item.next_send = 0
        before_send = time.monotonic()
        await self.screen.tick()
        await asyncio.wait_for(entered.wait(), 2)
        item.next_capture = 0
        await self.screen.tick()
        await self.screen.sample
        self.assertEqual(item.buffer, [f1, f2])
        release.set()
        await self.screen.background
        self.assertEqual(item.buffer, [f2])
        self.assertLess(abs((item.next_send - item.last_send_at) - item.send_interval), 0.1)
        self.assertGreaterEqual(item.last_send_at, before_send)

    async def test_v0_thread_guidance_exposes_recall_status_and_configure(self):
        slot = self.ext.binding.slot("home")
        journal = self.ws.journal
        journal.bind_new_thread(slot, "codex", journal.current_epoch(slot), "older-v0", lookup=False, view=False)
        results = []

        async def step(_, __, prompt, ctx):
            self.assertIn("陪看：", prompt)
            results.append(await ctx.tool("recall_context", dict(topic='陪看：{"action":"status"}')))
            results.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":25,"speech":"把游戏模式截图改成25秒"}')))
            return "好呀，游戏模式截图间隔已经调到25秒啦。"

        self.step = step
        _, reply = await self.voice("把游戏模式截图改成25秒")
        await self.ack(reply)
        self.assertTrue(results[0]["ok"])
        self.assertTrue(results[1]["ok"])
        self.assertEqual(self.ext.opts["game_capture_interval"], 25)
        self.assertIn("25秒", reply["text"])

        # Direct v0 view_interval executed in prepare() blocks a duplicate recall_context.configure write.
        sync_before = len([e for e in self.events if e.get("event") == "extension_settings"])
        dup_box = []

        async def dup_step(_, __, prompt, ctx):
            dup_box.append(await ctx.tool("recall_context", dict(
                topic='陪看：{"action":"configure","target":"game","capture_seconds":20,"speech":"把截图间隔调到20秒"}')))
            return "截图间隔调到20秒啦。"

        self.step = dup_step
        _, reply = await self.voice("把截图间隔调到20秒")
        await self.ack(reply)
        self.assertFalse(dup_box[0]["ok"])
        sync_after = len([e for e in self.events if e.get("event") == "extension_settings"])
        self.assertEqual(sync_after - sync_before, 1)

    async def test_transient_voice_recovery_preserves_game_watch_while_terminal_loss_stops_it(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=5,
                           game_send_interval=120, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式", action="game", minutes=0)
        await self.ack(start)
        item = self.screen.watch
        self.assertIsNotNone(item)
        scene = self._jpeg_frame((30, 80, 140))
        self.capture.side_effect = lambda *_: scene
        item.next_capture = 0
        item.next_send = time.monotonic() + 300
        await self.screen.tick()
        await self.screen.sample
        self.assertEqual(len(item.buffer), 1)
        self.capture.reset_mock()

        # Simulate brief gateway_lost + transport_lost followed by ready recovery.
        epoch_before = self.host.voice_epoch
        for reason, detail in (("gateway_lost", "shard_reconnecting"), ("transport_lost", "ready:no_dave")):
            self.transport.voice_active = False
            await self.transport.received.put(dict(type="voice", active=False, voiceReason=reason, voiceDetail=detail))
            await eventually(lambda: self.host.voice_epoch > epoch_before)
            epoch_before = self.host.voice_epoch
            self.assertTrue(self.host.voice_recovering())
            await self.screen.tick()
            self.assertIs(self.screen.watch, item)
            state = self.screen.state("home")
            self.assertTrue(state["game_mode_open"])
            self.assertTrue(state["paused"])
            self.assertEqual(state["pause_reason"], "voice_recovering")
            self.assertEqual(len(item.buffer), 1)
            self.capture.assert_not_called()

            self.transport.voice_active = True
            await self.transport.received.put(dict(type="voice", active=True, voiceReason="ready"))
            await eventually(lambda: not self.host.voice_recovering())
            await self.screen.tick()
            self.assertIs(self.screen.watch, item)
            self.assertFalse(self.screen.state("home")["paused"])
            self.assertTrue(self.screen.state("home")["focused"])

        # Expired recovery grace stops the watch cleanly.
        epoch_before = self.host.voice_epoch
        self.transport.voice_active = False
        await self.transport.received.put(dict(type="voice", active=False, voiceReason="transport_lost"))
        await eventually(lambda: self.host.voice_epoch > epoch_before)
        self.assertTrue(self.host.voice_recovering())
        self.host.voice_recovering_until = time.monotonic() - 1
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)

        # Terminal voice loss (owner_left) stops a newly opened watch immediately.
        epoch_before = self.host.voice_epoch
        self.transport.voice_active = True
        await self.transport.received.put(dict(type="voice", active=True, voiceReason="ready"))
        await eventually(lambda: self.host.voice_epoch > epoch_before)
        _, again = await self.voice("开启游戏模式", action="game", minutes=0)
        await self.ack(again)
        self.assertIsNotNone(self.screen.watch)
        epoch_before = self.host.voice_epoch
        self.transport.voice_active = False
        await self.transport.received.put(dict(type="voice", active=False, voiceReason="owner_left"))
        await eventually(lambda: self.host.voice_epoch > epoch_before)
        self.assertIsNone(self.ext.watch_connection_id())
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)

    async def test_panel_interval_hot_update_keeps_active_game_watch_without_recreating_extension(self):
        await self.disconnect()
        await self.connect(view=True, screen_watch=True, game_capture_interval=30,
                           game_send_interval=60, watch_silent=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen
        _, start = await self.voice("开启游戏模式", action="game", minutes=0)
        await self.ack(start)
        original_ext = self.ext
        original_watch = self.screen.watch
        self.assertEqual((original_watch.capture_interval, original_watch.send_interval, original_watch.silent),
                         (30, 60, True))

        # Changing only watch intervals / watch_silent hot-updates in place without killing Game Mode.
        updated = dict(self.options, game_capture_interval=12, game_send_interval=45, watch_silent=False)
        await self.runtime.receive(dict(id=1, action="extensions", extensions={"companion": updated}))
        self.assertIs(self.host.active[0], original_ext)
        self.assertFalse(original_ext.closed)
        self.assertIs(self.screen.watch, original_watch)
        self.assertEqual((original_watch.capture_interval, original_watch.send_interval, original_watch.silent),
                         (12, 45, False))

        # Voice adjustment followed by desktop panel changing back to 12s still applies cleanly in place.
        self.screen.configure_intervals("home", target="game", capture_seconds=20)
        self.assertEqual(original_watch.capture_interval, 20)
        await self.runtime.receive(dict(id=1, action="extensions", extensions={"companion": updated}))
        self.assertIs(self.screen.watch, original_watch)
        self.assertEqual(original_watch.capture_interval, 12)

        # Changing a non-hot setting still performs a full reconfigure and stops the old extension.
        reloaded = dict(updated, persona="简洁风格。")
        await self.runtime.receive(dict(id=1, action="extensions", extensions={"companion": reloaded}))
        self.assertTrue(original_ext.closed)
        self.assertIsNot(self.host.active[0], original_ext)

    async def test_bound_window_metadata_and_mid_utterance_switch_hardening(self):
        from pathlib import Path
        from voice_companion import daily_view

        with (patch("voice_companion.view.daily_view.window_title", return_value="Sample Novel"),
              patch("voice_companion.view._identity",
                    side_effect=lambda target: (target, 12, Path("C:/Games/sample_game.exe")))):
            # Mid-utterance switch: onset had no maximized window, then game maximized before utterance ended.
            self.window.return_value = None
            self.screen.interact(DAILY, True)
            self.assertIsNone(self.screen.onset)
            self.window.return_value = (10, 20)
            _, response = await self.voice("我现在开游戏了，打开游戏模式", action="game", minutes=0)
            await self.ack(response)
            self.assertTrue(self.tool_result["ok"])
            state = self.tool_result["state"]
            self.assertEqual(state["window_process"], "sample_game.exe")
            self.assertEqual(state["window_title"], "Sample Novel")
            self.assertIsNone(state["pause_reason"])
            self.assertIn("Sample Novel / sample_game.exe", state["description"])

            # Switching away from the bound window marks paused with explicit reason and process name.
            self.window.return_value = (99, 100)
            paused_state = self.screen.state("home")
            self.assertTrue(paused_state["paused"])
            self.assertEqual(paused_state["pause_reason"], "window_not_foreground")
            self.assertEqual(paused_state["window_process"], "sample_game.exe")
            self.screen.stop()

            # Post-utterance switch while model is thinking is still rejected.
            self.window.return_value = (10, 20)
            results = []

            async def switched_while_thinking(_, user, prompt, ctx):
                self.window.return_value = (55, 66)
                with patch("voice_companion.view._identity", return_value=((55, 66), 77, Path("C:/Apps/other.exe"))):
                    results.append(await ctx.tool("voice_view", dict(action="game", minutes=0, speech=user)))
                return "没开成功。"

            self.step = switched_while_thinking
            _, reply = await self.voice("开启游戏模式")
            await self.ack(reply)
            self.assertFalse(results[0]["ok"])
            self.assertIsNone(self.screen.watch)


class DailyViewTests(unittest.TestCase):
    def test_maximized_foreground_accepts_borderless_fullscreen_and_rejects_windowed(self):
        from ctypes import wintypes
        from voice_companion import daily_view

        class FakeUser:
            def __init__(self, rect):
                self._rect = rect
                self.GetDesktopWindow = type("F", (), {"__call__": lambda _s: 1})()
                self.GetShellWindow = type("F", (), {"__call__": lambda _s: 2})()
                self.IsWindowVisible = lambda h: 1
                self.IsIconic = lambda h: 0
                self.IsZoomed = lambda h: 0
                self.MonitorFromWindow = type("F", (), {"__call__": lambda _s, h, f: 3})()

            def GetMonitorInfoW(self, mon, ptr):
                info = ptr._obj
                info.screen = wintypes.RECT(0, 0, 2560, 1440)
                return 1

            def GetWindowRect(self, h, ptr):
                ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = self._rect
                return 1

        with patch("voice_companion.daily_view.foreground", return_value=(10, 20)):
            with patch("voice_companion.daily_view.ctypes.WinDLL", return_value=FakeUser((-8, -8, 2568, 1448))):
                self.assertEqual(daily_view.maximized_foreground(), (10, 20))
            with patch("voice_companion.daily_view.ctypes.WinDLL", return_value=FakeUser((1, 0, 2559, 1440))):
                self.assertEqual(daily_view.maximized_foreground(), (10, 20))
            with patch("voice_companion.daily_view.ctypes.WinDLL", return_value=FakeUser((100, 100, 1200, 800))):
                self.assertIsNone(daily_view.maximized_foreground())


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
