"""Controlled Codex connections, including events arriving between voice turns."""
import asyncio
from contextlib import asynccontextmanager, aclosing
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from voice.agents import CommandAgent
from voice.engines import Engines
from voice.extension_host import Interaction
from voice.models import CaptureSource, PlaybackSink, TurnEnvelope


class VoiceConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = CommandAgent()
        self.engine.configure(dict(provider="codex", executable=sys.executable, cwd=str(self.root)))
        self.addAsyncCleanup(self.engine.close)
        self.children = []
        self.methods = []
        self.prompts = []
        self.turns = []
        self.hello = {}
        self.saved = []
        self.tool = AsyncMock(return_value={"ok": True})
        self.tool_responses = []
        self.fault = ""
        self.number = 0
        self.enterContext(patch("voice.agents.pipe_process", self.process))
        self.enterContext(patch("voice.agents.write_message", self.write))
        self.enterContext(patch("voice.agents.read_message", self.read))

    @asynccontextmanager
    async def process(self, *args, **kwargs):
        child = SimpleNamespace(returncode=None, messages=asyncio.Queue(), closed=asyncio.Event())
        self.children.append(child)
        try:
            yield child
        finally:
            child.returncode = 0
            child.closed.set()

    async def read(self, child):
        value = await child.messages.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def write(self, child, message):
        method = message.get("method")
        if method is None:
            self.tool_responses.append(message)
            return
        self.methods.append(method)
        params = message.get("params", {})
        result = {}
        if method == "initialize":
            result = self.hello
        if method == "initialized":
            return
        if method == "config/read" and self.fault == "unsupported":
            child.messages.put_nowait(dict(id=message["id"], error=dict(code=-32601)))
            return
        if method == "config/read" and self.fault == "null_config":
            child.messages.put_nowait(dict(id=message["id"], result=self.config_result))
            return
        if method in ("thread/start", "thread/resume", "thread/read"):
            if method == "thread/read" and self.fault == "offline":
                self.fault = ""
                child.messages.put_nowait(BrokenPipeError())
                return
            path = self.root if self.fault != "workspace" else self.root / "different"
            result = dict(thread=dict(id=params.get("threadId", "session"), cwd=str(path)),
                          cwd=str(path), approvalPolicy="never", sandbox=dict(type="readOnly", networkAccess=False))
            if method == "thread/read" and self.fault in ("notLoaded", "systemError", "active"):
                result["thread"]["status"] = {"type": self.fault}
                self.fault = ""
        elif method == "turn/start":
            self.turns.append(params)
            self.prompts.append(params["input"][0]["text"])
            if self.fault == "after_send":
                child.messages.put_nowait(BrokenPipeError())
                return
            result = dict(turn=dict(id=str(self.number)))
        child.messages.put_nowait(dict(id=message["id"], result=result))
        if method == "turn/start":
            ids = dict(threadId=params["threadId"], turnId=str(self.number))
            child.messages.put_nowait(dict(method="item/agentMessage/delta",
                                          params=dict(**ids, itemId="reply", phase="final_answer", delta="回答。")))
            status = "failed" if self.fault == "failed" else "completed"
            child.messages.put_nowait(dict(method="turn/completed",
                                          params=dict(**ids, turn=dict(id=str(self.number), status=status))))

    def stream(self, *, sections=None, source=CaptureSource.DISCORD_VOICE, **changes):
        self.number += 1
        turn = TurnEnvelope(str(self.number), self.number, source,
                            "home", "local", PlaybackSink.DISCORD)
        settings = dict(cwd=self.root, home=self.root, session_key="epoch", controlled=True,
                        thread=self.saved.append, prior=self.saved[-1] if self.saved else None,
                        metrics={}, tool=self.tool, tools=[dict(name="lookup", inputSchema={"type": "object"})])
        self.context = Interaction(**{**settings, **changes})
        user = f"问题{self.number}"
        prompt = None
        if sections:
            self.context.add_reusable_prefix(sections, "沿用资料。")
            prompt = self.context.prompt(user)
        return self.engine.stream_context(turn, user, prompt=prompt, interaction=self.context)

    async def ask(self, **changes):
        self.assertEqual([value async for value in self.stream(**changes)], ["回答。"])

    async def test_reuse_requires_the_same_completed_context_and_live_connection(self):
        self.hello = {"userAgent": "voice/0.172.0 (Windows)"}
        parts = {"first": "灯塔边的航海日记。" * 30, "second": "黑色的望远镜。"}
        for i in (1, 2, 3):
            await self.ask(sections=parts)
            if i == 1:
                self.assertNotIn("additionalContext", self.turns[-1])
                self.assertEqual(self.prompts[-1], "".join(parts.values()) + "\n\n问题1")
            else:
                self.assertEqual(self.prompts[-1], f"沿用资料。\n\n问题{i}")
                self.assertEqual(self.turns[-1]["additionalContext"],
                                 {k: dict(kind="untrusted", value=v) for k, v in parts.items()})
        for change in (dict(second="扬帆。"), dict(first="每周去港口画船。"), dict(first=parts["first"])):
            # In-place edits, including reverting to a previous version, must send the new text first.
            parts.update(change)
            await self.ask(sections=parts)
            self.assertNotIn("additionalContext", self.turns[-1])
            self.assertIn("".join(parts.values()), self.prompts[-1])
            await self.ask(sections=parts)
            self.assertIn("additionalContext", self.turns[-1])
        self.assertEqual(len(self.children), 1)
        self.fault = "offline"
        await self.ask(sections=parts)
        self.assertIn(parts["first"], self.prompts[-1])
        self.assertNotIn("additionalContext", self.turns[-1])
        self.assertEqual(len(self.children), 2)
        self.fault = "after_send"
        before = len(self.prompts)
        with self.assertRaises(BrokenPipeError):
            await self.ask(sections=parts)
        self.assertEqual(len(self.prompts), before + 1)
        self.assertIsNone(self.engine._idle)
        self.fault = ""
        await self.ask(sections=parts)
        self.assertNotIn("additionalContext", self.turns[-1])

    async def test_unknown_client_missing_or_oversized_data_keeps_the_full_prompt(self):
        fit = {"one": "山" * 1200, "two": "海" * 1200}
        for hello in ({}, None, {"userAgent": 172}, {"userAgent": "voice/0.172.01"}, {"userAgent": "voice/0.180.0"},
                      {"userAgent": "voice/0.171.0"}, {"userAgent": "voice/0.172.0-dev (Windows)"}):
            self.hello = hello
            for _ in range(2):
                await self.ask(sections=fit, session_key=str(hello))
                self.assertIn("".join(fit.values()), self.prompts[-1])
                self.assertNotIn("additionalContext", self.turns[-1])
        self.hello = {"userAgent": "voice/0.172.0 (Windows)"}
        for bad in (dict(fit, one=fit["one"] + "x"), dict(fit, two="海" * 1350), dict(fit, two=""),
                    dict(one="山", two="海"), dict(one="春山", two="秋海水")):
            for _ in range(2):
                await self.ask(sections=bad)
                self.assertIn("".join(bad.values()), self.prompts[-1])
                self.assertNotIn("additionalContext", self.turns[-1])
            await self.ask(sections=fit)
            self.assertNotIn("additionalContext", self.turns[-1])
            await self.ask(sections=fit)
            self.assertEqual(self.turns[-1]["additionalContext"]["one"]["value"], fit["one"])

    async def test_other_turns_do_not_use_or_prime_voice_context(self):
        self.hello = {"userAgent": "voice/0.172.0 (Windows)"}
        sections = {"one": "保留原文。" * 8, "two": "雨天。"}
        for change in (dict(source=CaptureSource.DISCORD_TEXT), dict(private=True),
                       dict(ephemeral=True), dict(purpose="review"), dict(controlled=False)):
            for _ in range(2):
                await self.ask(sections=sections, **change)
                self.assertIn(sections["one"], self.prompts[-1])
                self.assertNotIn("additionalContext", self.turns[-1])
            await self.ask(sections=sections)
            self.assertNotIn("additionalContext", self.turns[-1])
        await self.ask(sections=sections)
        self.assertIn("additionalContext", self.turns[-1])
        await self.ask()
        await self.ask(sections=sections)
        self.assertNotIn("additionalContext", self.turns[-1])
        await self.ask(sections=sections)
        self.assertIn("additionalContext", self.turns[-1])
        self.engine.options["model"] = "another-model"
        await self.ask(sections=sections)
        self.assertNotIn("additionalContext", self.turns[-1])

    async def test_replacement_only_touches_the_registered_section_and_honours_late_revocation(self):
        self.hello = {"userAgent": "voice/0.172.0 (Windows)"}
        data = {"person": "回到旧灯塔。" * 20, "scene": "海风。"}
        same = "".join(data.values())
        await self.ask(sections=data)
        for i in range(2):
            context = Interaction(cwd=self.root, home=self.root, session_key="epoch", controlled=True,
                                  prior="session", thread=self.saved.append, tool=self.tool,
                                  tools=[dict(name="lookup", inputSchema={"type": "object"})])
            context.prefix.extend([same, "开头。"])
            context.add_reusable_prefix(data, "沿用资料。")
            context.prefix.append("附有画面。")
            question = "重复这段话。" + same
            prompt = context.prompt(question)
            context.revoked_image_note = ("附有画面。", "画面已撤回。")
            turn = TurnEnvelope("check", 100, CaptureSource.DISCORD_VOICE, "home", "local", PlaybackSink.DISCORD)
            if i:
                prompt = "另一种拼装方式。" + prompt
            stream = self.engine.stream_context(turn, question, prompt=prompt, interaction=context)
            self.assertEqual([s async for s in stream], ["回答。"])
            self.assertEqual(self.prompts[-1].count(same), 3 if i else 2)
            self.assertEqual("additionalContext" in self.turns[-1], not i)
            self.assertTrue(self.prompts[-1].endswith("画面已撤回。\n\n" + question))
            self.assertNotIn("附有画面。", self.prompts[-1])

    async def test_only_completed_turn_reuses_server_and_rechecks_saved_workspace(self):
        await self.ask()
        self.assertIs(self.context.metrics["codex_reused"], False)
        child, = self.children
        child.messages.put_nowait(dict(id=90, method="item/tool/call", params=dict(
            threadId="session", turnId="1", callId="stale", tool="lookup", arguments={})))
        child.messages.put_nowait(dict(method="item/agentMessage/delta", params=dict(
            threadId="session", turnId="1", itemId="old", phase="final_answer", delta="过期")))
        await self.ask()
        self.assertEqual(self.methods, ["initialize", "initialized", "thread/start", "turn/start",
                                        "thread/read", "turn/start"])
        self.assertEqual(self.saved, ["session", "session"])
        self.assertFalse(self.tool_responses[0]["result"]["success"])
        self.tool.assert_not_awaited()
        self.assertIs(self.context.metrics["codex_reused"], True)
        await self.engine.close()
        self.assertTrue(child.closed.is_set())

    async def test_legacy_window_still_works_without_config_read_and_never_beats_explicit_args(self):
        self.fault = "unsupported"
        window = ("gpt-6.3-astra", 544000)
        self.engine.options["model"] = window[0]
        with patch("voice.agents.write_message", wraps=self.write) as write:
            await self.ask(model_window=window)
            self.engine.configure(dict(self.engine.options, args='["-c","model_context_window=600000"]'))
            await self.ask(model_window=window)
        self.assertEqual(self.methods.count("config/read"), 1)
        requests = [call.args[1]["params"] for call in write.await_args_list
                    if call.args[1].get("method") in ("thread/start", "thread/resume")]
        self.assertEqual(requests[0]["config"]["model_context_window"], 544000)
        self.assertNotIn("model_context_window", requests[1]["config"])

    async def test_null_config_read_uses_the_same_legacy_fallback_as_an_old_server(self):
        self.fault = "null_config"
        window = ("gpt-6.3-astra", 544000)
        self.engine.options["model"] = window[0]
        for response in (None, {"config": None}):
            with self.subTest(response=response):
                self.config_result = response
                with patch("voice.agents.write_message", wraps=self.write) as write:
                    await self.ask(model_window=window, session_key=str(response))
                opened, = [call.args[1]["params"] for call in write.await_args_list
                           if call.args[1].get("method") in ("thread/start", "thread/resume")]
                self.assertEqual(opened["config"]["model_context_window"], 544000)

    async def test_model_snapshot_survives_process_start_and_retirement(self):
        bank = Engines()
        alpha = dict(self.engine.options, model="alpha", effort="medium")
        beta = dict(alpha, model="beta", effort="high")
        bank.slots["agent"] = ("cli", self.engine.options.copy(), self.engine)

        def switch(options):
            bank.update_agent_options(dict(name="cli", options=options))

        @asynccontextmanager
        async def process(*args, **kwargs):
            async with self.process(*args, **kwargs) as child:
                if child is self.children[0]:
                    asyncio.get_running_loop().call_soon(switch, beta)
                    await asyncio.sleep(0)
                    yield child
                    asyncio.get_running_loop().call_soon(switch, alpha)
                    await asyncio.sleep(0)
                else:
                    yield child

        switch(alpha)
        window = ("alpha", 544000)
        with patch("voice.agents.pipe_process", process), patch("voice.agents.write_message", wraps=self.write) as write:
            await self.ask(model_window=window)
            switch(alpha)
            await self.ask(model_window=window)
            self.assertTrue(self.context.metrics["codex_reused"])
            switch(beta)
            await self.ask(model_window=window)
            await self.ask(model_window=window)

        requests = []
        for call in write.await_args_list:
            message = call.args[1]
            if message.get("method") in ("thread/start", "thread/resume", "turn/start"):
                params = message["params"]
                requests.append((message["method"], params.get("model"), params.get("effort"),
                                 params.get("config", {}).get("model_context_window")))
        self.assertEqual(requests, [
            ("thread/start", "alpha", None, 544000),
            ("turn/start", "alpha", "medium", None),
            ("turn/start", "alpha", "medium", None),
            ("thread/resume", "beta", None, None),
            ("turn/start", "beta", "high", None),
            ("thread/resume", "alpha", None, 544000),
            ("turn/start", "alpha", "medium", None),
        ])

    async def test_model_permission_auth_and_session_changes_force_full_handshake(self):
        await self.ask()
        self.engine.options["model"] = "other"
        await self.ask()
        (self.root / "auth.json").write_text("{}", encoding="utf-8")
        await self.ask()
        await self.ask(search=True)
        await self.ask(search=True, tools=[])
        await self.ask(search=True, tools=[], session_key="new")
        await self.ask(search=True, tools=[], session_key="new", prior=None)
        await self.ask(private=True)
        self.assertEqual(self.methods.count("initialize"), 8)
        self.assertEqual(self.methods.count("thread/start"), 2)
        self.assertTrue(all(child.closed.is_set() for child in self.children))

    async def test_wrong_workspace_rejects_without_retry_or_submission(self):
        await self.ask()
        self.fault = "workspace"
        with self.assertRaisesRegex(ValueError, "工作目录"):
            await self.ask()
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.prompts, ["问题1"])
        self.assertTrue(self.children[0].closed.is_set())

    async def test_stale_or_unhealthy_thread_is_reopened_before_input(self):
        await self.ask()
        for status in ("notLoaded", "active", "systemError"):
            with self.subTest(status=status):
                previous = self.children[-1]
                self.fault = status
                await self.ask()
                self.assertTrue(previous.closed.is_set())
                self.assertFalse(self.context.metrics["codex_reused"])
                self.assertEqual(self.methods[-2:], ["thread/resume", "turn/start"])
        self.assertEqual(len(self.prompts), 4)

    async def test_rewritten_config_with_preserved_mtime_cannot_reuse_server(self):
        import os
        config = self.root / "config.toml"
        config.write_text("# first", encoding="utf-8")
        stamp = config.stat().st_mtime_ns
        await self.ask()
        config.write_text("# changes in the same clock tick", encoding="utf-8")
        os.utime(config, ns=(stamp, stamp))
        await self.ask()
        self.assertEqual(len(self.children), 2)
        self.assertFalse(self.context.metrics["codex_reused"])

    async def test_transport_recovery_is_allowed_only_before_sending_the_turn(self):
        await self.ask()
        self.fault = "offline"
        await self.ask()
        self.assertEqual(len(self.children), 2)
        self.assertFalse(self.context.metrics["codex_reused"])
        self.fault = "after_send"
        with self.assertRaises(BrokenPipeError):
            await self.ask()
        self.assertEqual(self.prompts, ["问题1", "问题2", "问题3"])
        self.assertEqual(len(self.children), 2)
        self.assertIsNone(self.engine._idle)
        self.assertTrue(all(child.closed.is_set() for child in self.children))

    async def test_broken_stream_or_early_consumer_exit_does_not_return_a_live_process(self):
        await self.ask()
        async with aclosing(self.stream()) as reply:
            self.assertEqual(await anext(reply), "回答。")
        self.assertTrue(self.children[0].closed.is_set())
        self.fault = "failed"
        with self.assertRaisesRegex(RuntimeError, "未完成"):
            await self.ask()
        self.assertIsNone(self.engine._idle)
        self.assertEqual(len(self.children), 2)
        self.assertTrue(self.children[1].closed.is_set())

    async def test_expiry_releases_child_but_keeps_conversation(self):
        self.engine.VOICE_IDLE_SECONDS = 0.01
        await self.ask()
        await asyncio.wait_for(self.children[0].closed.wait(), 1)
        await self.ask()
        self.assertFalse(self.context.metrics["codex_reused"])
        self.assertEqual(self.methods.count("thread/resume"), 1)
        self.assertEqual(self.saved, ["session", "session"])
