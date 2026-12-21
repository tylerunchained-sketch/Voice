import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from voice.agents import ChatAPI, CommandAgent
from voice.models import CaptureSource, PlaybackSink, TurnEnvelope
from voice.runtime import Runtime


def turn(profile="desktop", number=1):
    return TurnEnvelope(str(number), number, CaptureSource.DESKTOP_TEXT, profile, "", PlaybackSink.NONE)


async def answer(engine, envelope, text):
    return "".join([part async for part in engine.stream_turn(envelope, text)])


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_empty_final_after_screen_tool_keeps_host_ack_only_for_pending_controls(self):
        from voice.extension_host import Interaction

        async def request(*_):
            ctx.settle = lambda: "等待确认"
            ctx.include_reply = True
            return {"ok": True}

        ctx = Interaction(tool=request, tools=[dict(name="voice_view", description="", inputSchema={})])
        tool = dict(id="one", function=dict(name="voice_view", arguments="{}"))
        messages = iter([dict(tool_calls=[tool]), dict(content=""), dict(content="")])

        def api(_):
            return httpx.Response(200, json=dict(choices=[dict(message=next(messages), finish_reason="stop")]))

        engine = ChatAPI()
        engine.configure(dict(url="http://localhost/test", model="fixture"))
        engine.client = httpx.AsyncClient(transport=httpx.MockTransport(api))
        self.addAsyncCleanup(engine.close)
        self.assertEqual([p async for p in engine.stream_context(turn(), "测试", interaction=ctx)], [])
        self.assertEqual(ctx.settle(), "等待确认")
        with self.assertRaisesRegex(RuntimeError, "未返回文字"):
            await answer(engine, turn(), "普通对话")

    async def test_stale_tool_cannot_send_a_result_or_start_another_model_round(self):
        from voice.agent_protocol import invoke_tool
        from voice.extension_host import Interaction

        for fail in (False, True):
            with self.subTest(fail=fail):
                live = True

                async def read(name, arguments):
                    nonlocal live
                    await asyncio.sleep(0)
                    live = False
                    if fail:
                        raise ValueError("unavailable")
                    return {"text": "a past session"}

                context = Interaction(check=lambda: live, tool=read, tools=[{"name": "read_book"}])
                with self.assertRaisesRegex(RuntimeError, "会话已改变"):
                    await invoke_tool(context, "read_book", {})
                context.tool = None
                with self.assertRaisesRegex(RuntimeError, "会话已改变"):
                    await invoke_tool(context, "read_book", {})

        async def unavailable(*args):
            raise ValueError("a local path")

        live = True
        context.tool = unavailable
        result = await invoke_tool(context, "read_book", {})
        self.assertFalse(result["success"])
        self.assertNotIn("a local path", str(result))

    async def test_chat_stream_scopes_history_and_discards_incomplete_attempts(self):
        calls = []

        def api(request):
            calls.append(json.loads(request.content))
            self.assertNotIn("authorization", request.headers)
            lines = [b'data: {"choices":[{"delta":{"content":"part"}}]}']
            if len(calls) != 2:
                lines.append(b"data: [DONE]")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"\n\n".join(lines))

        engine = ChatAPI()
        engine.configure(dict(url="http://localhost/test", model="fixture", system="s", effort="medium"))
        engine.client = httpx.AsyncClient(transport=httpx.MockTransport(api))
        self.addAsyncCleanup(engine.close)
        self.assertEqual(await answer(engine, turn(), "one"), "part")
        with self.assertRaisesRegex(RuntimeError, "提前断开"):
            await answer(engine, turn(), "two")
        await answer(engine, turn("other"), "three")
        await answer(engine, turn(), "four")
        self.assertEqual([len(c["messages"]) for c in calls], [2, 4, 2, 4])
        self.assertEqual([m["content"] for m in calls[-1]["messages"]], ["s", "one", "part", "four"])
        self.assertEqual(calls[-1]["reasoning_effort"], "medium")

    async def test_close_after_interrupt_of_a_windows_process_already_exiting(self):
        engine = CommandAgent()
        engine.sessions["context"] = "first"
        child = Mock(returncode=None)
        child.kill.side_effect = [None, PermissionError("already exiting")]
        engine.active["turn"] = child
        self.assertTrue(await engine.interrupt_turn("turn"))
        await engine.close()
        self.assertFalse(engine.sessions)

    async def test_resume_argument_starting_with_dash_stays_a_single_value(self):
        for provider, flag in (("agy", "--conversation"), ("claude", "--resume")):
            engine = CommandAgent()
            engine.configure(dict(provider=provider, executable=sys.executable))
            self.assertEqual(engine._arguments("--fixture")[-1], flag + "=--fixture")

    async def test_commands_separate_sessions_and_interrupt_owned_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "fixture.py")
            script.write_text(
                'import json,sys,time\n'
                'req=json.loads(sys.stdin.buffer.readline())\n'
                'if req["text"]=="wait": time.sleep(10)\n'
                'print(json.dumps({"session":"s","delta":str(req.get("session"))}))\n'
                'print(json.dumps({"done":True,"text":str(req.get("session"))+"!"}))\n',
                encoding="utf8")
            engine = CommandAgent()
            engine.configure(dict(provider="custom", executable=sys.executable, args=json.dumps(["-B", str(script)]),
                                  cwd=tmp))
            self.assertEqual(await answer(engine, turn(), "a"), "None!")
            self.assertEqual(await answer(engine, turn(), "b"), "s!")
            self.assertEqual(await answer(engine, turn("second"), "c"), "None!")
            task = asyncio.create_task(answer(engine, turn(), "wait"))
            async with asyncio.timeout(3):
                while not engine.active:
                    await asyncio.sleep(0.01)
            self.assertTrue(await engine.interrupt_turn("1"))
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(task, 3)
            self.assertFalse(engine.active)

    async def test_cli_protocols_do_not_repeat_finals_or_other_runs(self):
        cases = {
            "agy": [
                {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "abc"}},
                {"event": "result", "result": {"status": "SUCCESS", "response": "abcd"}},
            ],
            "claude": [
                {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "abc"}}},
                {"type": "result", "subtype": "success", "result": "abcd"},
            ],
            "codex": [
                {"id": 1, "result": {}}, {"id": 2, "result": {"thread": {"id": "sample"}}},
                {"id": 3, "result": {"turn": {"id": "current"}}},
                {"method": "item/agentMessage/delta", "params": {"turnId": "old", "delta": "stale"}},
                {"method": "item/agentMessage/delta", "params": {"turnId": "current", "itemId": "x", "delta": "abc"}},
                {"method": "item/completed", "params": {"turnId": "current", "item": {
                    "type": "agentMessage", "id": "x", "text": "abcd"}}},
                {"method": "turn/completed", "params": {"turn": {"id": "current", "status": "completed"}}},
            ],
        }
        for provider, events in cases.items():
            with self.subTest(provider=provider), patch("voice.agents.write_message"), \
                    patch("voice.agents.read_message", side_effect=events):
                engine = CommandAgent()
                engine.configure(dict(provider=provider, executable=sys.executable))

                @asynccontextmanager
                async def fake(*args):
                    yield object()

                with patch("voice.agents.pipe_process", fake):
                    self.assertEqual(await answer(engine, turn(), "a"), "abcd")


class ScriptedAgent:
    def __init__(self):
        self.calls = []

    async def stream_reply(self, text):
        self.calls.append(text)
        yield "测试"
        yield "完成。"


class TextChannel:
    def __init__(self):
        self.sent = []
        self.resumed = asyncio.Event()

    async def events(self):
        yield dict(type="text", text="hello")
        await self.resumed.wait()

    async def deliver(self, text):
        self.sent.append(text)
        self.resumed.set()


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_channel_uses_separate_agent_and_never_plays_locally(self):
        messages = []
        runtime = Runtime(messages.append)
        self.addAsyncCleanup(runtime.close)
        channel = TextChannel()
        agents = []

        def load(kind, name):
            if kind == "agent":
                agents.append(ScriptedAgent())
                return agents[-1]
            self.assertEqual(kind, "channel")
            return channel

        options = dict(agent={"name": "script"}, channel={"name": "memory"}, asr={"name": ""}, tts={"name": ""})
        with patch("voice.plugins.load", side_effect=load):
            for index, action in enumerate(("chat", "connect", "chat")):
                await runtime.receive(dict(id=index, action=action, text="local", **options))
                await asyncio.wait_for(runtime.channel_task if action == "connect" else runtime.task, 3)
                self.assertEqual(messages[-1]["event"], "done", messages)
        self.assertEqual(channel.sent, ["测试完成。"])
        self.assertEqual(len(agents), 2)
        self.assertEqual(agents[0].calls, ["local", "local"])
        self.assertEqual(agents[1].calls, ["hello"])

    async def test_disabled_tts_never_loads_and_channel_failure_can_recover(self):
        messages = []
        runtime = Runtime(messages.append)
        self.addAsyncCleanup(runtime.close)
        request = dict(id=1, action="chat", agent={"name": "story"}, tts={"name": "windows"}, muted=True,
                       text="hello")
        with patch("voice.plugins.load", return_value=ScriptedAgent()) as load:
            await runtime.receive(request)
            await asyncio.wait_for(runtime.task, 2)
            load.assert_called_once_with("agent", "story")
        self.assertEqual(messages[-1]["event"], "done")
        self.assertEqual("".join(e["text"] for e in messages if e["event"] == "reply"), "测试完成。")
