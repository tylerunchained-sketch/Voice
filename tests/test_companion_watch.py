"""Synthetic Discord turns. Neither the desktop nor a real provider is used."""
import asyncio
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

from companion_fixtures import DAILY, SessionTest, TECH, snowflake
import test_companion_lifecycle as lifecycle
from turn_fixtures import VOICE, eventually
from voice.agents import ChatAPI, CommandAgent
from voice_companion.view import MAX_BUFFERED_FRAMES, request_stop


class WatchFixture(SessionTest):
    voice = lifecycle.ScreenTests.voice
    ack = lifecycle.ScreenTests.ack
    jpeg = lifecycle.ScreenTests._jpeg_frame

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Advance the periodic path explicitly, independent of the test machine's speed.
        self.enterContext(patch("voice_companion.view.SharedView.start"))
        self.enterContext(patch("voice_companion.daily_view.normal_desktop", return_value=True))
        self.front = self.enterContext(patch("voice_companion.daily_view.maximized_foreground", return_value=(10, 20)))
        self.enterContext(patch("voice_companion.daily_view.foreground", return_value=(30, 40)))
        self.enterContext(patch("voice_companion.daily_view.window_title", return_value="Demo"))
        self.enterContext(patch("voice_companion.daily_view.window_exists", return_value=True))
        self.enterContext(patch("voice_companion.view._identity", side_effect=lambda t: (t, 12, "demo")))
        self.capture = self.enterContext(patch("voice_companion.view._capture", side_effect=lambda *_: self.jpeg("red")))

    async def speak(self, phrase, **opts):
        _, event = await self.voice(phrase, **opts)
        await self.ack(event)
        await eventually(lambda: not self.host.turns)
        return event


class WatchTurns(WatchFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connect(view=True, screen_watch=True)
        self.transport.voice_active = True
        self.screen = self.ext.screen

    async def start_watch(self, game=False):
        if game:
            await self.speak("开启游戏模式", action="game")
        else:
            await self.speak("开启屏幕陪看", action="screen")
        self.step = None
        self.capture.assert_not_called()
        self.assertIsNotNone(self.screen.watch)
        return self.screen.watch

    async def arm_test(self, actions, phrase="请测试屏幕陪看，同时截一张图。"):
        results = []

        async def combine(_, __, prompt, ctx):
            for action in actions:
                results.append(await ctx.tool("voice_view", dict(action=action, minutes=0, speech=phrase)))
            return "说完后只看一帧。"

        self.step = combine
        _, event = await self.voice(phrase)
        self.assertTrue(all(r.get("ok") and r.get("one_frame_test") for r in results))
        self.assertFalse(any("_image" in r for r in results))
        self.capture.assert_not_called()
        self.assertIsNone(self.screen.watch)
        await self.ack(event)
        self.step = None
        self.assertTrue(self.screen.watch.once)

    async def test_confirmed_test_and_glance_share_follow_up_frame(self):
        await self.arm_test(("screen_test", "glance"))
        await self.speak("你收到第一张截图了吗？")
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.assertIn("陪看测试", self.calls[-1][2])
        self.assertFalse(self.screen.busy)
        await self.speak("你收到第一张截图了吗？", action="glance")
        self.assertFalse(self.tool_result["ok"])
        self.assertFalse(self.calls[-1][-1].images)
        self.capture.assert_called_once_with("primary", None)

    async def test_reverse_order_and_explicit_stop_before_first_frame(self):
        await self.arm_test(("glance", "screen_test"))
        await self.speak("别看了。")
        self.assertFalse(self.screen.busy)
        self.capture.assert_not_called()

    async def test_glance_wording_cannot_bypass_the_test_confirmation(self):
        await self.arm_test(("glance", "screen_test"), "测试一下屏幕陪看，同时看一眼我的屏幕。")
        await self.speak("画面收到了吗？")
        self.capture.assert_called_once_with("primary", None)
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.assertFalse(self.screen.busy)

    async def test_invalid_interval_allows_only_a_corrected_setting_in_the_same_turn(self):
        phrase = "游戏画面能不能改成每十二秒截一次？"

        async def step(_, __, prompt, ctx):
            async def configure(tool, **fields):
                args = dict(action="configure", target="game", speech=phrase, **fields)
                if tool == "voice_view":
                    return await ctx.tool(tool, dict(args, minutes=0))
                return await ctx.tool(tool, dict(topic="陪看：" + json.dumps(args)))

            with patch.object(self.host.controller, "settle_control",
                              wraps=self.host.controller.settle_control) as settle:
                results.append(await configure(first, capture_seconds=2))
                results.append(await ctx.tool("voice_view", dict(action="glance", minutes=0, speech=phrase)))
                results.append(await configure(first, capture_seconds=12, send_seconds=-1))
                settles.append(settle.call_count)
                results.append(await configure(second, capture_seconds=12))
                results.append(await configure(first, capture_seconds=15))
                settles.append(settle.call_count)
            return "好，改好了。"

        self.step = step
        for send, first, second in ((self.speak, "voice_view", "recall_context"),
                                    (self.speak, "recall_context", "voice_view"),
                                    (self.respond, "recall_context", "recall_context")):
            with self.subTest(first=first, second=second):
                results, settles = [], []
                with patch.object(self.host, "save_extension_settings") as save:
                    await send(phrase)
                self.assertEqual([r["ok"] for r in results], [False, False, False, True, False])
                self.assertEqual(settles, [0, int(send == self.speak)])
                save.assert_called_once_with("companion", {"game_capture_interval": 12})
                self.capture.assert_not_called()

    async def test_failed_save_does_not_release_the_turn_for_a_second_write(self):
        phrase = "游戏画面能不能改成每十二秒截一次？"
        results = []

        async def step(_, __, prompt, ctx):
            for seconds in (12, 15):
                results.append(await ctx.tool("voice_view", dict(
                    action="configure", minutes=0, target="game", speech=phrase, capture_seconds=seconds)))
            return "保存结果不确定。"

        self.step = step
        with patch.object(self.host, "save_extension_settings", side_effect=ValueError("保存结果不明")) as save:
            await self.speak(phrase)
        self.assertEqual([r["ok"] for r in results], [False, False])
        save.assert_called_once_with("companion", {"game_capture_interval": 12})
        self.assertEqual(self.ext.opts["game_capture_interval"], 12)

    async def test_capture_attempt_or_watch_start_blocks_interval_write(self):
        async def step(_, __, prompt, ctx):
            results.append(await ctx.tool("voice_view", dict(action=action, minutes=0, speech=phrase)))
            args = dict(action="configure", target="game", capture_seconds=12, speech=phrase)
            results.append(await ctx.tool("recall_context", dict(topic="陪看：" + json.dumps(args))))
            return "收到。"

        self.step = step
        for action, phrase, success in (("glance", "瞄一眼屏幕右下角。", True),
                                        ("glance", "瞄一眼屏幕右下角。", False),
                                        ("screen", "一起看我的主屏好不好？", True),
                                        ("game", "咱们开启游戏模式吧。", True)):
            with self.subTest(action=action, success=success):
                results = []
                self.capture.reset_mock()
                if not success:
                    self.capture.side_effect = OSError("取图失败")
                with patch.object(self.host, "save_extension_settings") as save:
                    await self.speak(phrase)
                self.assertEqual([r["ok"] for r in results], [success, False])
                self.assertEqual(self.capture.call_count, int(action == "glance"))
                save.assert_not_called()
                self.screen.stop()

    async def begin(self, phrase, *, attachment=None):
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", phrase)])
        ctrl = self.host.controller
        turn = await ctrl.begin_capture(VOICE, bytes(32000))
        if attachment:
            attached = await ctrl.submit_text(DAILY, "图片说明", has_attachments=True,
                                              attachment_paths=[str(attachment)], message_id=snowflake())
            self.assertEqual(attached, turn)
        self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))

    def block_capture(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def delayed(*_):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return self.jpeg("blue")

        self.capture.side_effect = delayed
        return entered, release

    async def test_inflight_idle_test_capture_moves_to_next_voice_only_once(self):
        await self.arm_test(("glance", "screen_test"))
        entered, release = self.block_capture()
        await self.screen.tick()
        await eventually(entered.is_set)
        await self.begin("现在看到画面了吗？")
        await eventually(lambda: bool(self.host.turns))
        release.set()
        await self.ack(await self.pop())
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.capture.assert_called_once()
        self.assertFalse(self.screen.busy)

    async def test_long_response_keeps_sent_batch_and_failed_capture_preserves_queue(self):
        item = await self.start_watch()
        await self.screen._capture_into_buffer(item)
        old, = item.buffer
        self.capture.side_effect = OSError("synthetic")
        await self.speak("现在呢？")
        self.assertFalse(self.calls[-1][-1].images)
        self.assertIn("未取得画面", self.calls[-1][2])
        self.assertEqual(item.buffer, [old])
        self.capture.side_effect = lambda *_: self.jpeg("green")

        async def slow(_, __, prompt, ctx):
            with patch("voice_companion.view.time", return_value=time.time() + 50):
                ctx.validate()
            return "收到。"

        self.step = slow
        await self.speak("再试试。")
        self.assertEqual(len(self.calls[-1][-1].images), 2)
        self.assertEqual(item.buffer, [])

    async def test_panel_stop_during_capture_cannot_attach_old_or_new_frame(self):
        item = await self.start_watch()
        await self.screen._capture_into_buffer(item)
        entered, release = self.block_capture()
        await self.begin("现在呢？")
        await eventually(entered.is_set)
        request_stop(self.ws.root)
        release.set()
        await self.ack(await self.pop())
        self.assertFalse(self.calls[-1][-1].images)
        await self.screen.tick()
        self.assertIsNone(self.screen.watch)
        self.assertFalse(item.buffer)

    async def test_reaction_during_capture_does_not_cancel_authorized_speech(self):
        item = await self.start_watch()
        await self.screen._capture_into_buffer(item)
        entered, release = self.block_capture()
        await self.begin("现在呢？")
        await eventually(entered.is_set)
        self.host.activity(DAILY)
        release.set()
        await self.ack(await self.pop())
        self.assertEqual(len(self.calls[-1][-1].images), 2)
        self.assertFalse(item.buffer)

    async def test_focus_lost_and_regained_during_capture_invalidates_previous_batch(self):
        item = await self.start_watch(game=True)
        await self.screen._capture_into_buffer(item)
        entered, release = self.block_capture()
        await self.begin("现在呢？")
        await eventually(entered.is_set)
        self.front.return_value = None
        await self.screen.tick()
        self.front.return_value = (10, 20)
        release.set()
        await self.ack(await self.pop())
        self.assertFalse(self.calls[-1][-1].images)
        self.assertFalse(item.buffer)
        await self.speak("回来了。")
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.assertEqual(self.capture.call_args_list, [call("window", (10, 20))] * 3)

    async def test_inserted_attachment_is_first_and_focus_revokes_only_watch_images(self):
        from PIL import Image
        item = await self.start_watch(game=True)
        self.transport.attachment_mode = "local"
        self.transport.attachment_folder = str(self.home)
        path = self.home / ("a"*32 + "_demo.png")
        Image.new("RGB", (6, 6), "blue").save(path)
        await self.screen._capture_into_buffer(item)
        seen = []

        async def switch(_, __, prompt, ctx):
            seen.extend(ctx.images)
            self.front.return_value = None
            ctx.validate()
            return "当前窗口已不在前台。"

        self.step = switch
        await self.begin("看看画面", attachment=path)
        await self.ack(await self.pop())
        self.assertEqual(len(seen), 3)
        self.assertTrue(seen[0].startswith("data:image/png"))
        self.assertEqual(self.calls[-1][-1].images, seen[:1])
        self.assertIsNone(self.calls[-1][-1].captured_at)
        self.assertFalse(item.buffer)

    async def test_cancelled_voice_never_commits_then_next_voice_gets_new_frame(self):
        item = await self.start_watch()
        await self.screen._capture_into_buffer(item)
        entered = asyncio.Event()

        async def pending(*_):
            entered.set()
            await asyncio.Future()

        self.step = pending
        await self.begin("看看这里。")
        await asyncio.wait_for(entered.wait(), 3)
        await self.host.controller.stop()
        self.assertEqual(len(item.buffer), 1)
        self.step = None
        await self.speak("现在呢？")
        self.assertEqual(len(self.calls[-1][-1].images), 2)
        self.assertEqual(self.capture.call_count, 3)
        self.assertFalse(item.buffer)

    async def test_interruption_coalesces_speech_but_stop_precedes_another_capture(self):
        await self.start_watch()
        entered = asyncio.Event()

        async def pending(*_):
            entered.set()
            await asyncio.Future()

        for phrase in ("那左边呢？", "别看了。"):
            entered.clear()
            self.step = pending
            await self.begin("右边有东西吗？")
            await asyncio.wait_for(entered.wait(), 3)
            self.step = None
            await self.speak(phrase)
            self.assertIn("右边有东西吗", self.calls[-1][2])
            if phrase == "那左边呢？":
                self.assertEqual(len(self.calls[-1][-1].images), 1)
                self.assertEqual(self.capture.call_count, 2)
        self.assertFalse(self.calls[-1][-1].images)
        self.assertFalse(self.screen.busy)
        self.assertEqual(self.capture.call_count, 3)

    async def test_one_shot_glance_echo_and_legacy_voice_never_start_a_watch(self):
        await self.speak("好，现在截一张图。", action="glance")
        self.assertTrue(self.tool_result["ok"])
        self.assertNotIn("_image", self.tool_result)
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.capture.assert_called_once()
        self.step = None
        with patch.object(self.ext, "voice_version", return_value=0):
            await self.speak("看看现在的画面。")
        self.assertEqual(len(self.calls[-1][-1].images), 1)
        self.assertEqual(self.capture.call_count, 2)
        self.assertFalse(self.screen.busy)

    async def test_no_visual_backend_or_disabled_view_never_captures(self):
        with patch.object(self.host.provider("home"), "provider", "claude"):
            for send in (self.speak, self.respond):
                reply = await send("跟随当前窗口五分钟")
                self.assertIn("不支持图片输入", reply["text"])
                self.assertFalse(self.screen.follow.target)
            for send in (self.speak, self.respond):
                reply = await send("好，现在截一张图。")
                self.assertIn("不支持图片输入", reply["text"])
            reply = await self.speak("开启屏幕陪看")
            self.assertIn("不支持图片输入", reply["text"])
        self.ext.opts["view"] = False
        for send in (self.speak, self.respond):
            self.assertIn("未启用主动展示", (await send("好，现在截一张图。"))["text"])
        self.capture.assert_not_called()
        self.assertFalse(self.screen.busy)

    async def test_chat_tool_round_rebuilds_images_after_revocation(self):
        import httpx
        await self.start_watch(game=True)
        requests = []
        attachment, tool_image = self.jpeg("green"), self.jpeg("yellow")

        def api(request):
            requests.append(json.loads(request.content)["messages"])
            if len(requests) == 1:
                self.front.return_value = None
                message = dict(tool_calls=[dict(id="call", function=dict(name="lookup", arguments="{}"))])
            else:
                message = dict(content="窗口已切走。")
            return httpx.Response(200, json=dict(choices=[dict(message=message, finish_reason="stop")]))

        async def chat(turn, user, prompt, ctx):
            engine = ChatAPI()
            engine.configure(dict(url="http://localhost/test", model="test"))
            ctx.images.insert(0, attachment)
            ctx.tools = [dict(name="lookup", description="lookup", inputSchema=dict(type="object"))]
            ctx.tool = AsyncMock(return_value=dict(ok=True, _image=tool_image))
            async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as engine.client:
                return "".join([s async for s in engine.stream_context(turn, user, prompt=prompt, interaction=ctx)])

        self.step = chat
        await self.speak("现在呢？")
        first, second = requests
        self.assertEqual(len(first[0]["content"]), 3)
        self.assertEqual([x["image_url"]["url"] for x in second[0]["content"] if x["type"] == "image_url"],
                         [attachment])
        self.assertIn("未附陪看截图", second[0]["content"][0]["text"])
        self.assertNotIn("本轮新截图", str(second))
        self.assertEqual(second[-1]["content"][0]["image_url"]["url"], tool_image)

    async def test_codex_serializes_only_still_authorized_images_at_turn_start(self):
        await self.start_watch(game=True)
        attachment = self.jpeg("green")
        sent = []

        async def codex(turn, user, prompt, ctx):
            engine = CommandAgent()
            engine.cwd = self.home
            child = SimpleNamespace(stdin=SimpleNamespace(write=lambda b: sent.append(json.loads(b)), drain=AsyncMock()))
            events = [dict(id=1, result={}), dict(id=2, result=dict(thread=dict(id="demo"))),
                      dict(id=3, result=dict(turn=dict(id="first"))),
                      dict(method="turn/completed", params=dict(turn=dict(id="first", status="completed")))]
            ctx.images.insert(0, attachment)
            ctx.cwd = ctx.thread = None
            ctx.controlled = False

            class SwitchOnTurnOptions(dict):
                def __getitem__(options, key):
                    # Setting the turn options is the last step before request() validates.
                    self.front.return_value = None
                    return super().__getitem__(key)

            with patch("voice.agents.read_message", side_effect=events):
                _ = [s async for s in engine._codex(child, "home", None, prompt, ctx,
                                                    options=SwitchOnTurnOptions(effort="low"))]
            return "窗口已切走。"

        self.step = codex
        await self.speak("现在呢？")
        inputs = next(row["params"]["input"] for row in sent if row["method"] == "turn/start")
        self.assertEqual([part["url"] for part in inputs if part["type"] == "image"], [attachment])
        self.assertIn("未附陪看截图", inputs[0]["text"])
        self.assertNotIn("本轮新截图", inputs[0]["text"])

    async def test_every_turn_recaptures_even_immediately_on_a_still_screen(self):
        item = await self.start_watch()
        for phrase in ("这是什么？", "现在呢？", "看一眼我的屏幕", "好，现在截一张图。"):
            current = self.jpeg("green")
            self.capture.side_effect = lambda *_: current
            await self.speak(phrase)
            ctx = self.calls[-1][-1]
            self.assertEqual(len(ctx.images), 1)
            self.assertIs(ctx.images[0], current)
            self.assertFalse(item.buffer)
        self.assertEqual(self.capture.call_args_list, [call("primary", None)] * 4)

    async def test_full_cache_plus_current_even_when_identical_and_new_arrivals_survive(self):
        item = await self.start_watch(game=True)
        previous = [self.jpeg((i*25, 0, 0)) for i in range(MAX_BUFFERED_FRAMES)]
        current = self.jpeg(((MAX_BUFFERED_FRAMES - 1)*25, 0, 0))
        later = self.jpeg("yellow")
        self.capture.side_effect = iter([*previous, current, later])
        for _ in previous:
            await self.screen._capture_into_buffer(item)
        _, event = await self.voice("我刚才打得怎么样？")
        self.assertEqual(list(map(id, self.calls[-1][-1].images)), list(map(id, [*previous, current])))
        await self.screen._capture_into_buffer(item)
        await self.ack(event)
        self.assertEqual(item.buffer, [later])
        self.assertEqual(self.capture.call_args_list, [call("window", (10, 20))] * (len(previous) + 2))

    async def test_game_glance_never_falls_back_to_desktop_or_another_window(self):
        await self.start_watch(game=True)
        await self.speak("帮我看看现在什么情况", action="glance")
        self.assertTrue(self.tool_result["ok"])
        self.capture.assert_called_once_with("window", (10, 20))
        self.front.return_value = (30, 40)
        await self.speak("能帮我看一下这边吗", action="glance")
        self.assertFalse(self.tool_result["ok"])
        self.assertFalse(self.calls[-1][-1].images)
        for phrase in ("看看当前窗口", "看一眼我的屏幕", "好，现在截一张图"):
            await self.respond(phrase)
        self.capture.assert_called_once()

    async def test_single_direct_request_both_routes_without_model_tool_and_no_implicit_grant(self):
        phrase = "好，现在截一张图。"
        for send in (self.speak, self.respond):
            await send(phrase)
            self.assertEqual(len(self.calls[-1][-1].images), 1)
            self.assertFalse(self.screen.busy)
        self.assertEqual(self.capture.call_count, 2)
        self.capture.reset_mock()
        for text in ("不要截一张图", "她说现在截一张图", "如果我说现在截一张图", "你能截图吗？",
                     "截图间隔是多少？", "“现在截一张图”", "现在截一张图是什么意思？"):
            await self.respond(text)
            await self.speak(text)
        await self.respond(phrase, forwarded=True)
        await self.respond(phrase, reply_id=snowflake())
        await self.respond(phrase, TECH)
        self.capture.assert_not_called()


@unittest.skipUnless(os.environ.get("VOICE_TEST_CODEX"), "set VOICE_TEST_CODEX to codex.exe")
class WatchCodex(WatchFixture):
    response_timeout = 40

    def _load(self, kind, name):
        return CommandAgent() if kind == "agent" else super()._load(kind, name)

    async def test_latest_user_input_contains_exact_synthetic_frames_across_turns(self):
        from tools.check_codex import environment, script

        def tool(action, phrase):
            return ("voice_view", dict(action=action, minutes=0, speech=phrase))

        phrase = "请测试一下屏幕陪看和截一张图。"
        start = "开启屏幕陪看"
        glance = "瞄一眼屏幕右下角。"
        game = "开启游戏模式"
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script([
            tool("screen_test", phrase), tool("glance", phrase), "说完后测试一帧。",
            "这一帧收到了。", "单张图。", tool("glance", glance), "看到了。",
            tool("screen", start), "好，说完后就开启。", "第一轮。", "第二轮。", "停止了。",
            tool("game", game), "开始了。", "游戏画面。", "暂停了。",
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home), controlled=True,
                           view=True, screen_watch=True, screen_capture_interval=30, screen_send_interval=90)
        self.transport.voice_active = True
        screen = self.ext.screen

        def check_latest(expected):
            content = next(m["content"] for m in reversed(requests[-1]["input"]) if m.get("role") == "user")
            actual = [part["image_url"] for part in content if part["type"] == "input_image"]
            self.assertEqual(len(actual), len(expected))
            self.assertTrue(all(a == b for a, b in zip(actual, expected)))
            self.assertFalse(any("data:image" in part.get("text", "") for part in content))

        frames = []

        def capture(*_):
            frames.append(self.jpeg((len(frames)*14, 10, 0)))
            return frames[-1]
        self.capture.side_effect = capture
        await self.speak(phrase)
        self.capture.assert_not_called()
        check_latest([])
        self.assertTrue(screen.watch.once)
        await self.speak("现在收到第一张截图了吗？")
        check_latest([frames[0]])
        self.assertFalse(screen.busy)
        await self.respond("好，现在截一张图。")
        check_latest([frames[1]])
        await self.speak(glance)
        output = next(m["output"] for m in reversed(requests[-1]["input"]) if m["type"] == "function_call_output")
        self.assertTrue(any(p.get("image_url") == frames[2] for p in output if p["type"] == "input_image"))
        await self.speak(start)
        check_latest([])
        await self.speak("你看到画面了吗？")
        check_latest([frames[3]])
        for _ in range(MAX_BUFFERED_FRAMES):
            await screen._capture_into_buffer(screen.watch)
        await self.speak("好，现在截一张图。")
        check_latest(frames[4:13])
        self.assertFalse(screen.watch.buffer)
        await self.speak("别看了。")
        check_latest([])
        await self.speak(game)
        await self.speak("现在呢？")
        check_latest([frames[13]])
        self.front.return_value = None
        await self.speak("画面呢？")
        check_latest([])
        self.assertEqual(self.capture.call_count, 14)
        self.assertEqual(self.capture.call_args, call("window", (10, 20)))
        self.assertEqual(len(requests), 16)
