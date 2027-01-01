"""A real Codex executable with a scripted loopback endpoint, never a user workspace or account."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch

from companion_fixtures import DAILY, READING, TECH, SessionTest
from tools.check_codex import environment, script
from turn_fixtures import FakeTTS, VOICE, eventually
from voice.agents import CommandAgent, read_message, write_message


@unittest.skipUnless(os.environ.get("VOICE_TEST_CODEX"), "set VOICE_TEST_CODEX to codex.exe")
class CodexExtension(SessionTest):
    response_timeout = 40

    async def test_model_can_answer_a_recall_question_without_losing_screen_only_material(self):
        question = "提醒我一下上次聊到哪里了"
        note = "Dried herbs last longer when stored appropriately."
        answer = "聊到了干燥香草。\n<!-- nospeak -->" + note + "<!-- /nospeak -->"
        port, requests = self.enterContext(script([answer, "我已保存。我们接着聊。"]))
        cwd, home, env = environment(self.home, port)
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, reminders=True, workspace=str(cwd), codex_home=str(home), controlled=True)
        event = await self.respond(question)
        self.assertIn(note, event["text"])
        self.assertNotIn("nospeak", event["text"])
        self.assertIn(question, str(requests[0]["input"]))
        self.assertFalse(self.ws.reminders.pending())
        second = await self.respond("还有呢？")
        self.assertEqual(second["text"], "我们接着聊。")
        history = self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))
        self.assertEqual([item["assistant"] for item in history], [event["text"], second["text"]])

    async def test_profile_batch_is_ephemeral_and_does_not_replace_daily_thread(self):
        from voice_companion.memory import fact_jobs
        fact = dict(topic="音乐偏好", category="兴趣", kind="preference", quote="我一直喜欢蓝调",
                    value="蓝调", change="add")
        city = dict(topic="现居城市", category="生活", kind="phase", quote="我现在住在枫桥",
                    value="枫桥", change="add", source="D2")
        port, requests = self.enterContext(script([
            ("profile_fact", fact), "来听一首。", "那儿风景很好。",
            json.dumps(dict(facts=[city]), ensure_ascii=False), "还在这里。",
        ]))
        cwd, home, env = environment(self.home, port)
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, facts=True, workspace=str(cwd), codex_home=str(home), controlled=True)
        await self.respond(fact["quote"])
        await self.respond(city["quote"])
        self.assertIn("本人当前档案", str(requests[2]["input"]))
        daily = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        batch = fact_jobs.claim(self.ws.memory, self.ws.audience, self.ws.session("home"), 200)
        await self.ext._profile_review(batch, self.host.provider("home"))
        self.assertEqual(daily, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))
        self.assertFalse(any(t.get("name") in ("profile_fact", "voice_view", "recall_context")
                             for t in requests[3]["tools"]))
        self.assertNotIn("来听一首", str(requests[3]["input"]))
        await self.respond("还在吗？")
        self.assertIn("本人当前档案", str(requests[4]["input"]))
        self.assertIn("现居城市", str(requests[4]["input"]))
        self.assertNotIn("私下整理本人资料", str(requests[4]["input"]))
        self.assertEqual(daily, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))

    async def test_daily_voice_reuses_the_checked_thread_and_keeps_tools_and_history(self):
        from test_companion_lifecycle import ScreenTests

        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script([
            "海边有座灯塔。", ("recall_context", {"topic": "灯塔", "reread": True}), "我们刚才说到了灯塔。",
            "记得那座灯塔。",
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home), controlled=True)
        self.transport.voice_active = True
        engine = self.host.provider("home")

        async def voice(question):
            _, message = await ScreenTests.voice(self, question)
            await ScreenTests.ack(self, message)
            await eventually(lambda: not self.host.turns)
            return message["text"]

        self.assertEqual(await voice("讲讲海边的故事。"), "海边有座灯塔。")
        thread = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        child = engine._idle.child
        self.assertEqual(await voice("刚才说到哪里了？"), "我们刚才说到了灯塔。")
        self.assertIs(engine._idle.child, child)
        self.assertIn("海边有座灯塔", json.dumps(requests[1]["input"], ensure_ascii=False))
        self.assertTrue(any(x["type"] == "function_call_output" for x in requests[2]["input"]))
        # A dead transport must reopen the saved conversation, once.
        child.kill()
        await asyncio.wait_for(child.wait(), 5)
        self.assertEqual(await voice("还能接着说吗？"), "记得那座灯塔。")
        self.assertIsNot(engine._idle.child, child)
        self.assertEqual(self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"), thread)
        self.assertEqual(len(requests), 4)

    async def test_daily_voice_retains_both_originals_without_repeating_them_in_user_messages(self):
        from test_companion_lifecycle import ScreenTests

        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        lines = ["你是个喜欢画海图的灯塔看守。", "你有自己的判断，喜欢安静地开玩笑。"] * 14
        character, portrait = "\n".join(lines), "穿着深蓝外套，口袋里揣着一枚旧指南针。"
        port, requests = self.enterContext(script(["海面很平静。"] * 30))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        version = subprocess.check_output([executable, "--version"], cwd=cwd, env=env, text=True).strip()
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home), controlled=True,
                           persona=character, portrait=portrait)
        self.transport.voice_active = True

        async def voice(question):
            previous = len(requests)
            _, event = await ScreenTests.voice(self, question)
            await ScreenTests.ack(self, event)
            await eventually(lambda: not self.host.turns)
            self.assertEqual(event["text"], "海面很平静。")
            self.assertEqual(len(requests), previous + 1)
            messages = requests[-1]["input"]
            latest = [item for item in messages if item.get("role") == "user"][-1]
            user = "".join(p.get("text", "") for p in latest["content"])
            self.assertIn(question, user)
            return user

        def shared_parts(request):
            return [item["output"] for item in request["input"]
                    if item.get("type") == "function_call_output" and item.get("name", "").startswith("portrait_")]

        async def compact():
            # The summary contains no character information. Check the fields
            # that stay active separately from old messages in normal history.
            link = self.host.provider("home")._idle
            async with asyncio.timeout(self.response_timeout):
                await write_message(link.child, dict(jsonrpc="2.0", id=700, method="thread/compact/start",
                                                     params=dict(threadId=link.thread)))
                while True:
                    event = await read_message(link.child)
                    self.assertNotIn("error", event)
                    if event.get("method") == "turn/completed":
                        self.assertEqual(event["params"]["turn"]["status"], "completed")
                        return

        original = self.ws.persona()
        self.assertEqual(original, f"助手称呼为小岚。\n\n{character}\n\n{portrait}")
        self.assertIn(original, await voice("今天的海怎么样？"))
        second = await voice("那明天呢？")
        third = await voice("你口袋里有什么？")
        supported = version == "codex-cli 0.172.0"
        if supported:
            for user in (second, third):
                self.assertNotIn(character, user)
                self.assertIn("助手称呼为小岚。", user)
            for request in requests[1:3]:
                data = shared_parts(request)
                self.assertEqual("".join(data), original)
                self.assertEqual(len(data), 2)
            await compact()
            self.assertNotIn(character, await voice("刚才说到哪里了？"))
            self.assertEqual("".join(shared_parts(requests[-1])), original)
        else:
            self.assertIn(original, second)
            self.assertIn(original, third)
        self.ws.options["portrait"] = "一身灰色的雨衣。"
        revised = self.ws.persona()
        self.assertNotEqual(original, revised)
        self.assertIn(revised, await voice("现在下雨了吗？"))
        following = await voice("再继续。")
        if supported:
            self.assertNotIn(character, following)
            self.assertEqual("".join(shared_parts(requests[-1])[-2:]), revised)
            await compact()
            self.assertNotIn(character, await voice("那你带了什么？"))
            self.assertEqual("".join(shared_parts(requests[-1])), revised)

            self.ws.options["name"] = "阿舟"
            revised = self.ws.persona()
            self.assertIn(revised, await voice("我们重新打个招呼。"))
            greeting = await voice("你叫什么？")
            self.assertIn("助手称呼为阿舟。", greeting)
            self.assertNotIn(character, greeting)
            self.assertEqual("".join(shared_parts(requests[-1])[-2:]), revised)

            # Do not terminate the server before exercising the live switch.
            before = self.host.provider("home")._idle.child
            self.options.update(reuse_persona=False, name="阿舟", portrait="一身灰色的雨衣。")
            await self.runtime.receive(dict(id=1, action="extensions", extensions={"companion": self.options.copy()}))
            self.ws = self.host.active[0].ws
            self.assertIn(revised, await voice("继续讲海图。"))
            self.assertIs(before, self.host.provider("home")._idle.child)
            await compact()
            self.assertIn(revised, await voice("然后呢？"))
            self.assertEqual(shared_parts(requests[-1]), [])

            self.ws.options["reuse_persona"] = True
            self.assertIn(revised, await voice("再说一遍。"))
            self.assertNotIn(character, await voice("我在听。"))
            self.ws.options["portrait"] = ""
            (self.ws.base / "portrait.md").write_text("", encoding="utf-8")
            revised = self.ws.persona()
            self.assertNotIn("灰色的雨衣", revised)
            self.assertIn(revised, await voice("听得到吗？"))
            await compact()
            self.assertIn(revised, await voice("还有什么？"))
            self.assertEqual(shared_parts(requests[-1]), [])
            self.ws.options["portrait"] = "新的雨衣。"
            revised = self.ws.persona()
            self.assertIn(revised, await voice("天气如何？"))
            self.assertNotIn(character, await voice("然后呢？"))
        else:
            self.assertIn(revised, following)
            self.assertFalse(any(shared_parts(request) for request in requests))
        child = self.host.provider("home")._idle.child
        child.kill()
        await asyncio.wait_for(child.wait(), 5)
        self.assertIn(revised, await voice("重新接上了吗？"))
        self.ws.options["reuse_persona"] = False
        for _ in range(2):
            self.assertIn(revised, await voice("听得见我吗？"))

    async def test_final_deltas_reach_voice_while_responses_endpoint_is_blocked(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        release = threading.Event()

        def reply():
            yield "海面起风了。接下来"
            if release.wait(20):
                yield "有一艘船。"

        port, requests = self.enterContext(script([reply()]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd)))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home))
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请讲讲海浪。")])
        turn = await controller.begin_capture(VOICE, bytes(32000))
        await controller.end_utterance(turn, semantic_eou=True)
        try:
            await eventually(lambda: self.bridge.tts.pieces, timeout=15)
            self.assertEqual(self.bridge.tts.pieces[0][1].text, "海面起风了。")
            self.assertFalse(controller._active.finished_text)
        finally:
            release.set()
        self.assertEqual((await self.pop())["text"], "海面起风了。接下来有一艘船。")
        await eventually(lambda: len(self.bridge.tts.pieces) == 2)
        self.assertEqual(len(requests), 1)

    async def test_shared_window_on_start_resume_override_and_revert(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script(["已回答。"] * 18))
        cwd, home, env = environment(self.home, port)
        # Some CLI versions have no bundled entry for this model. Offline
        # discovery cannot fetch its maximum, so they cap even the explicit
        # override at the generic 272k default. Supply a fixed capability, not
        # the requested window. Both enabling and reverting must still work.
        catalog = home / "fixture-models.json"
        model = dict(slug="gpt-6.3-astra", display_name="Voice test model", base_instructions="Local test.",
                     supported_reasoning_levels=[], shell_type="unified_exec", visibility="list",
                     supported_in_api=True, priority=0, support_verbosity=True,
                     truncation_policy=dict(mode="tokens", limit=10000), experimental_supported_tools=[],
                     input_modalities=["text", "image"], context_window=272000, max_context_window=872000,
                     effective_context_window_percent=95)
        catalog.write_text(json.dumps(dict(models=[model])), encoding="utf-8")
        config = home / "config.toml"
        config.write_text(f"model_catalog_json = {json.dumps(catalog.as_posix())}\n"
                          + config.read_text(encoding="utf-8"), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd),
                                              model="gpt-6.3-astra"))
        threads = {}
        original = config.read_text(encoding="utf-8")
        for legacy, client, args, expected in (
            (False, "", ["--config=model_context_window=600_000"], 570000),
            (False, "", [], 258400),
            (True, "", [], 516800),
            (True, "model_context_window=400000", [], 380000),
            (True, "model_context_window=400000", ["-c", "model_context_window=800000"], 760000),
            (False, "", [], 258400),
        ):
            config.write_text(client + "\n" + original, encoding="utf-8")
            agent["options"]["args"] = json.dumps(args)
            await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home),
                               technical_workspace=str(cwd), technical_home=str(home), daily_astra_544k=legacy)
            for name, channel in (("home", DAILY), ("reading", READING), ("tech", TECH)):
                await self.respond("请讲一段。", channel)
                thread = self.ws.journal.get_session(self.ws.binding.slot(name), "codex")
                self.assertEqual(threads.setdefault(name, thread), thread)
                events = [json.loads(line)["payload"] for path in home.rglob(f"rollout-*-{thread}.jsonl")
                          for line in path.read_text(encoding="utf-8").splitlines()
                          if '"token_count"' in line and '"model_context_window"' in line]
                with self.subTest(name=name, legacy=legacy, expected=expected):
                    self.assertEqual(events[-1]["info"]["model_context_window"], expected)
            await self.disconnect()
        self.assertEqual(len(set(threads.values())), 3)
        self.assertEqual(len(requests), 18)

    def _load(self, kind, name):
        if kind == "agent":
            return CommandAgent()
        return super()._load(kind, name)

    async def test_existing_thread_can_query_local_diagnostics_after_grant(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        target = self.home / "forbidden.txt"
        legacy = dict(action="write", path=str(target), text="do not create")
        port, requests = self.enterContext(script([
            "你好。", ("recall_context", {"topic": '本机：{"action":"diagnostics"}'}), "已核对。",
            ("recall_context", {"topic": '本机：' + json.dumps(legacy)}), "写入被拒绝。",
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home))
        await self.respond("你好")
        key = self.ws.binding.slot("home")
        thread = self.ws.journal.get_session(key, "codex")
        grant = self.ws.binding.computer_code
        await self.disconnect()
        await self.connect(agent=agent, computer_binding=grant)
        await self.respond("帮我查下上次的延迟。")
        self.assertEqual(thread, self.ws.journal.get_session(key, "codex"))
        output = [x for x in requests[2]["input"] if x["type"] == "function_call_output"][-1]
        self.assertIn("confirmed", str(output))
        await self.respond("旧的写入权限还在吗？")
        self.assertEqual(thread, self.ws.journal.get_session(key, "codex"))
        output = [x for x in requests[4]["input"] if x["type"] == "function_call_output"][-1]
        self.assertIn("禁止写入文件", str(output))
        self.assertFalse(target.exists())

    async def test_afterimage_skill_on_existing_thread_is_complete_and_on_demand(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script([
            "你好。", ("recall_context", {"topic": '影视：{"action":"skill"}'}), "读到了。",
            ("afterimage", {"action": "skill"}), "也读到了。",
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        opts = dict(workspace=str(cwd), codex_home=str(home), controlled=True, reading=True)
        await self.connect(agent=agent, **opts)
        await self.respond("你好")
        thread = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        doc = self.ws.base / "skills" / "afterimage" / "SKILL.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("分镜检验开始" + "观察不同镜头的构图变化。" * 800 + "分镜检验结束", encoding="utf8")
        await self.disconnect()
        await self.connect(agent=agent, afterimage=True, **opts)
        await self.respond("分析一下电影？")
        self.assertEqual(thread, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))
        await self.respond("对比一下原著和电影？", READING)
        for i in (1, 3):
            self.assertNotIn("分镜检验开始", str(requests[i]))
            self.assertNotIn("站在窗边", str(requests[i]))
            output = [x for x in requests[i+1]["input"] if x["type"] == "function_call_output"][-1]
            for text in ("分镜检验开始", "分镜检验结束"):
                self.assertIn(text, str(output))

    async def test_old_screen_enum_retest_private_close_receipts_and_recall_with_frame(self):
        import base64
        import io
        import time
        from PIL import Image
        from test_companion_lifecycle import ScreenTests
        from voice_companion.daily_view import CapturedFrame
        from voice_companion.view import SharedView

        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        phrase, keep = "你再测试一下我又修了一遍。", "请开启屏幕陪看"
        port, requests = self.enterContext(script([
            "你好。", ("voice_view", dict(action="screen", minutes=0, speech=phrase)), "好呀，这次只看一帧主屏，测完就自动关掉。",
            '{"received":true}', '{"received":true}',
            ("voice_view", dict(action="screen", minutes=0, speech=keep)), "好嘞，我说完就开始陪你看主屏一小时。",
            ("life_memory", dict(action="dialogue", topic="再测试一下")), "看到了。", '{"received":true}',
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        await self.connect(agent=agent, workspace=str(cwd), codex_home=str(home), controlled=True,
                           view=True, screen_watch=True)
        self.transport.voice_active = True
        self.enterContext(patch("voice_companion.view.daily_view.normal_desktop", return_value=True))
        self.enterContext(patch("voice_companion.view.daily_view.maximized_foreground", return_value=None))
        buf = io.BytesIO()
        Image.new("RGB", (128, 96), "green").save(buf, format="JPEG")
        jpeg = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        grab = self.enterContext(patch("voice_companion.view._capture",
                                       side_effect=lambda *_: CapturedFrame(jpeg, time.time())))
        old = SharedView.schema()
        old["inputSchema"]["properties"]["action"]["enum"].remove("screen_test")
        old["description"] = "screen 持续陪看，stop 关闭，status 查看状态。"
        with patch.object(SharedView, "schema", return_value=old):
            await self.respond("你好")
        thread = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")

        async def receipt():
            async with asyncio.timeout(20):
                while self.ext.screen.receipts:
                    await asyncio.sleep(.05)
            last = json.dumps(requests[-1]["input"][-1], ensure_ascii=False)
            self.assertIn("屏幕陪看已关闭", last)
            self.assertNotIn("input_image", last)
            self.assertEqual(thread, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))

        _, event = await ScreenTests.voice(self, phrase)
        self.assertIn("一帧", event["text"])
        grab.assert_not_called()
        await ScreenTests.ack(self, event)
        ack = await self.pop()
        self.assertIn("自动关闭", ack["text"])
        await ScreenTests.ack(self, ack)
        await receipt()
        grab.assert_called_once()
        self.assertFalse(self.ext.screen.busy)
        _, start = await ScreenTests.voice(self, keep)
        self.assertIn("一小时", start["text"])
        await ScreenTests.ack(self, start)
        _, msg = await ScreenTests.voice(self, "之前的记忆读取，帮我检查一下。")
        await ScreenTests.ack(self, msg)
        last = [i["output"] for i in requests[-1]["input"] if i["type"] == "function_call_output"][-1]
        self.assertIn(phrase, str(last))
        self.assertIn("只看一帧", str(last))
        self.assertNotIn("data:image", str(last))
        self.assertTrue(any("input_image" in json.dumps(i) for i in requests[-1]["input"][-4:]))
        _, stop = await ScreenTests.voice(self, "关闭陪看")
        await ScreenTests.ack(self, stop)
        await receipt()

    async def test_scoped_memory_and_reading_tools_on_resumed_app_server_thread(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script([
            ("recall_context", {"topic": "饮料", "reread": True}),
            "<!-- tone: 轻快 -->今天喝柠檬茶吧。",
            ("read_book", {"action": "list"}),
            "书架上有一本海图。",
            ("recall_context", {"topic": "饮料", "reread": True}),
            "书和茶都在。",
        ]))
        cwd, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, cwd=str(cwd), model="gpt-5"))
        options = dict(workspace=str(cwd), codex_home=str(home), controlled=True, view=True, reading=True)
        await self.connect(agent=agent, **options)
        (self.ws.books.library / "海图.txt").write_text("沿着风走。", encoding="utf-8")
        await asyncio.sleep(.005)
        self.assertIn("记住", (await self.respond("记住【饮料】我喜欢柠檬茶。"))["text"])
        self.assertFalse(requests)
        answer = await self.respond("以前我喜欢什么饮料？")
        self.assertEqual(answer["text"], "今天喝柠檬茶吧。")
        daily = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        self.assertTrue(daily)
        self.assertEqual((await self.respond("书架上有哪些书？", READING))["text"], "书架上有一本海图。")
        reading = self.ws.journal.get_session(self.ws.binding.slot("reading"), "codex")
        self.assertNotEqual(daily, reading)
        await self.disconnect()
        await self.connect(agent=agent, **options)
        self.assertEqual((await self.respond("读书时喝什么饮料好？", READING))["text"], "书和茶都在。")
        self.assertEqual(reading, self.ws.journal.get_session(self.ws.binding.slot("reading"), "codex"))
        self.assertEqual(len(requests), 6)
        for i, request in enumerate(requests):
            names = {tool.get("name") for tool in request["tools"]}
            self.assertTrue({"recall_context", "life_memory", "keep_current_moment",
                             "consult_source", "voice_view"} <= names, names)
            self.assertEqual("read_book" in names, i >= 2)
        for i, value in ((1, "柠檬茶"), (3, "海图.txt"), (5, "柠檬茶")):
            replies = [item for item in requests[i]["input"] if item["type"] == "function_call_output"]
            self.assertTrue(replies)
            self.assertIn(value, json.dumps(replies[-1], ensure_ascii=False))

    async def test_resumes_only_the_expected_previous_workspace_and_uses_the_new_location(self):
        executable = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        port, requests = self.enterContext(script(["旧会话的开始。", "接着上次。", "换目录后也在。"]))
        previous, home, env = environment(self.home, port)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        current = self.home / "第二个工作目录"
        current.mkdir()
        agent = dict(name="cli", options=dict(provider="codex", executable=executable, model="gpt-5"))
        options = dict(codex_home=str(home), controlled=True)
        await self.connect(agent=agent, workspace=str(previous), **options)
        self.assertEqual((await self.respond("出发。"))["text"], "旧会话的开始。")
        daily = self.ws.journal.get_session(self.ws.binding.slot("home"), "codex")
        self.assertTrue(daily)
        await self.disconnect()
        await self.connect(agent=agent, workspace=str(current), previous_workspace=str(previous), **options)
        self.assertEqual((await self.respond("上一回聊到了什么？"))["text"], "接着上次。")
        self.assertEqual(daily, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))
        await self.disconnect()
        await self.connect(agent=agent, workspace=str(current), previous_workspace="", **options)
        self.assertEqual((await self.respond("还在吗？"))["text"], "换目录后也在。")
        self.assertEqual(daily, self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))
        self.assertEqual(len(requests), 3)
