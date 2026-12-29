"""Streamed final answers and tool ownership against scripted local provider boundaries."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from test_agents import turn
from voice.agent_protocol import CodexAnswer
from voice.agents import ChatAPI, CommandAgent
from voice.extension_host import Interaction


TOOL = dict(name="lookup", description="查找", inputSchema={"type": "object"})


def item(identity, phase=None, text=""):
    return dict(type="agentMessage", id=identity, phase=phase, text=text)


class AnswerTests(unittest.TestCase):
    def test_classification_can_arrive_after_the_first_delta(self):
        parser = CodexAnswer()
        self.assertFalse(parser.delta(dict(itemId="a", delta="过程")))
        self.assertFalse(parser.item(item("a", "commentary", "过程"), completed=True))
        self.assertFalse(parser.delta(dict(itemId="b", delta="海")))
        self.assertEqual(parser.item(item("b", "final_answer"), completed=False), "海")
        self.assertEqual(parser.delta(dict(itemId="b", delta="面")), "面")
        self.assertEqual(parser.item(item("b", "final_answer", "海面上。"), completed=True), "上。")
        self.assertFalse(parser.item(item("b", "final_answer", "海边。"), completed=True))
        self.assertFalse(parser.delta(dict(itemId="b", delta="过期")))
        self.assertFalse(parser.legacy_reply())

    def test_legacy_uses_just_the_last_unlabelled_answer_after_a_tool(self):
        parser = CodexAnswer()
        parser.item(item("a", text="中间消息"), completed=True)
        parser.boundary()
        self.assertFalse(parser.legacy_reply())
        self.assertFalse(parser.delta(dict(itemId="b", delta="结果")))
        self.assertFalse(parser.item(item("b", text="结果。"), completed=True))
        self.assertEqual(parser.legacy_reply(), "结果。")
        self.assertFalse(parser.item(dict(type="contextCompaction"), completed=True))
        self.assertFalse(parser.legacy_reply())


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_tool_request_runs_once_after_the_server_confirms_ownership(self):
        def request(number, **updates):
            data = dict(threadId="here", turnId="first", callId="call", tool="lookup", arguments=dict(q="sea"))
            return dict(id=number, method="item/tool/call", params={**data, **updates})

        def delta(key, phase=None, text="说明。"):
            return dict(method="item/agentMessage/delta",
                        params=dict(threadId="here", turnId="first", itemId=key, phase=phase, delta=text))

        events = [
            dict(id=1, result={}),
            request(40),
            dict(id=2, result=dict(thread=dict(id="here"))),
            delta("a", "commentary"), request(41, threadId="other"), request(42, turnId="old"),
            request(43, namespace="other"), request(44), request(45),
            dict(id=3, result=dict(turn=dict(id="first"))),
            delta("b", "final_answer", "大海。"),
            dict(method="turn/completed", params=dict(threadId="here", turn=dict(id="first", status="completed"))),
        ]
        ctx = Interaction(tools=[TOOL], tool=AsyncMock(return_value={"ok": True, "value": "海"}))
        engine = CommandAgent()
        engine.configure(dict(provider="codex", executable=sys.executable))
        with patch("voice.agents.write_message") as send, patch("voice.agents.read_message", side_effect=events):
            self.assertEqual([s async for s in engine._codex(None, "home", None, "看看", ctx)], ["大海。"])
        ctx.tool.assert_awaited_once_with("lookup", {"q": "sea"})
        results = [c.args[1] for c in send.await_args_list if "result" in c.args[1]]
        self.assertEqual([v["id"] for v in results], list(range(40, 46)))
        self.assertEqual([v["id"] for v in results if v["result"]["success"]], [44])

    async def test_unexpected_saved_workspace_never_gets_a_resume_request_or_prompt(self):
        events = [
            dict(id=1, result={}),
            dict(id=10, result=dict(thread=dict(id="here", cwd=str(Path.cwd() / "unrelated")))),
        ]
        ctx = Interaction(cwd=Path.cwd() / "selected", previous_cwd=Path.cwd() / "before", controlled=True)
        engine = CommandAgent()
        engine.configure(dict(provider="codex", executable=sys.executable))
        with patch("voice.agents.write_message") as send, patch("voice.agents.read_message", side_effect=events):
            with self.assertRaisesRegex(ValueError, "工作目录"):
                _ = [s async for s in engine._codex(None, "home", "here", "不应交付", ctx)]
        self.assertEqual([c.args[1]["method"] for c in send.await_args_list],
                         ["initialize", "initialized", "thread/read"])
        self.assertNotIn("不应交付", str(send.await_args_list))

    async def test_thread_compaction_alone_does_not_promote_a_legacy_preamble(self):
        events = [
            dict(id=1, result={}), dict(id=2, result=dict(thread=dict(id="here"))),
            dict(id=3, result=dict(turn=dict(id="first"))),
            dict(method="item/agentMessage/delta", params=dict(turnId="first", delta="正在查找")),
            dict(method="thread/compacted", params=dict(threadId="here")),
            dict(method="turn/completed", params=dict(threadId="here", turn=dict(id="first", status="completed"))),
        ]
        ctx = Interaction(observe=Mock(), metrics={})
        engine = CommandAgent()
        engine.configure(dict(provider="codex", executable=sys.executable))
        with patch("voice.agents.write_message"), patch("voice.agents.read_message", side_effect=events):
            self.assertEqual([s async for s in engine._codex(None, "home", None, "看看", ctx)], [])
        ctx.observe.assert_called_once_with(compacted=True)
        self.assertIn("compaction_done_ms", ctx.metrics)

    async def test_compaction_progress_only_for_current_turn_without_usage_observer(self):
        events = [dict(id=1, result={}), dict(id=2, result=dict(thread=dict(id="here"))),
                  dict(id=3, result=dict(turn=dict(id="first")))]
        for thread, turn in (("other", "first"), ("here", "old"), ("here", "first")):
            for method in ("item/started", "item/completed"):
                events.append(dict(method=method, params=dict(threadId=thread, turnId=turn,
                                                             item=dict(type="contextCompaction"))))
        events.append(dict(method="turn/completed", params=dict(threadId="here",
                                                                turn=dict(id="first", status="completed"))))
        stages = []
        ctx = Interaction(progress=stages.append, model_window=("gpt-6.3-astra", 544000))
        engine = CommandAgent()
        engine.configure(dict(provider="codex", executable=sys.executable, model="other"))
        with patch("voice.agents.write_message") as send, patch("voice.agents.read_message", side_effect=events):
            self.assertEqual([s async for s in engine._codex(None, "home", None, "看看", ctx)], [])
        self.assertEqual(stages, ["compacting", "resuming"])
        self.assertNotIn("model_context_window", str(send.await_args_list))

    async def test_custom_lines_rechecks_watch_before_serializing_prompt_and_attachments(self):
        engine = CommandAgent()
        engine.configure(dict(provider="custom", executable=sys.executable))
        ctx = Interaction(images=["attachment", "game"])

        def revoke():
            ctx.images[:] = ["attachment"]
            ctx.revoked_image_note = "本轮新截图", "未附陪看截图"
            return True

        ctx.check = revoke
        child = Mock()
        child.stdin.drain = AsyncMock()
        with patch("voice.agents.read_message", return_value=dict(done=True, text="收到")):
            reply = [s async for s in engine._lines(child, "home", None, "本轮新截图\n问题", ctx)]
        self.assertEqual(reply, ["收到"])
        body = json.loads(child.stdin.write.call_args.args[0])
        self.assertEqual(body["images"], ["attachment"])
        self.assertEqual(body["text"], "未附陪看截图\n问题")

    def connect(self, api):
        engine = ChatAPI()
        engine.configure(dict(url="http://localhost/test", model="test"))
        engine.client = httpx.AsyncClient(transport=httpx.MockTransport(api))
        self.addAsyncCleanup(engine.close)
        return engine

    @staticmethod
    def response(*deltas):
        lines = [dict(choices=[dict(delta=d)]) for d in deltas]
        data = ["data: " + json.dumps(x) for x in lines] + ["data: [DONE]"]
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content="\n\n".join(data))

    async def test_sse_reassembles_parallel_tools_in_index_order_and_returns_images_only_once(self):
        messages = []
        def api(request):
            messages.append(json.loads(request.content))
            if len(messages) == 1:
                return self.response(
                    dict(tool_calls=[
                        dict(index=1, id="b", function=dict(name="lookup", arguments='{"n":')),
                        dict(index=0, id="a", function=dict(name="look", arguments='{"n":1}'))]),
                    dict(tool_calls=[dict(index=0, function=dict(name="up")),
                                     dict(index=1, function=dict(arguments="2}"))]))
            return self.response(dict(content="海"), dict(content="浪"))

        calls = []
        async def run(name, args):
            calls.append((name, args))
            if args["n"] == 2:
                return dict(ok=True, _image="data:image/png;base64,AA==")
            return dict(ok=True)

        engine = self.connect(api)
        ctx = Interaction(tools=[TOOL], tool=run)
        self.assertEqual([s async for s in engine.stream_context(turn(), "读书", interaction=ctx)], ["海", "浪"])
        self.assertEqual(calls, [("lookup", {"n": 1}), ("lookup", {"n": 2})])
        second = messages[1]["messages"]
        self.assertEqual([x["tool_call_id"] for x in second if x["role"] == "tool"], ["a", "b"])
        self.assertEqual(second[-1]["content"][0]["type"], "image_url")
        await an_answer(engine, ctx, "接着")
        self.assertNotIn("data:image", str(messages[2]["messages"]))

    async def test_invalid_batch_cannot_apply_only_the_first_tool(self):
        for second, arguments in (("a", "{}"), ("b", "{"), ("b", "[]")):
            with self.subTest(second=second, arguments=arguments):
                response = self.response(dict(tool_calls=[
                    dict(index=0, id="a", function=dict(name="lookup", arguments="{}")),
                    dict(index=1, id=second, function=dict(name="lookup", arguments=arguments))]))
                ctx = Interaction(tool=AsyncMock(), tools=[TOOL])
                with self.assertRaises(ValueError):
                    await an_answer(self.connect(lambda request: response), ctx, "查找")
                ctx.tool.assert_not_awaited()

    async def test_history_commits_visible_replies_in_original_order_despite_late_receipts(self):
        messages = []
        def api(request):
            messages.append(json.loads(request.content)["messages"])
            return self.response(dict(content="未验证的原回复"))

        engine = self.connect(api)
        first, second, failed, last = (Interaction(finish=Mock(), session_key="same") for _ in range(4))
        for ctx in (first, second, failed):
            await an_answer(engine, ctx, "未清理的输入")
        self.assertEqual([len(m) for m in messages], [1, 1, 1])
        second.commit_reply("二", "第二句")
        first.commit_reply("一", "第一句")
        await an_answer(engine, last, "接着")
        self.assertEqual([m["content"] for m in messages[-1]], ["一", "第一句", "二", "第二句", "接着"])


async def an_answer(engine, ctx, text):
    return [s async for s in engine.stream_context(turn(), text, interaction=ctx)]
