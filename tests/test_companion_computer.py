"""All paths and channels are synthetic. Never launch a live app."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from companion_fixtures import DISCORD, READING, TECH, SessionTest
from turn_fixtures import FakeTTS, VOICE, eventually
from voice_companion import computer
from voice_companion.settings import Bindings, digest, normalize


def code(**changes):
    return Bindings(normalize({}), dict(discord={**DISCORD, **changes})).computer_code


async def call(ctx, action="diagnostics", **kw):
    return await ctx.tool("recall_context", {"topic": computer.PREFIX + json.dumps(dict(action=action, **kw))})


class AccessTests(SessionTest):
    async def test_read_open_code_cannot_enable_older_write_capable_release(self):
        binding = Bindings(normalize({}), dict(discord=DISCORD))
        writable = digest(["local-computer-v1", binding.audience, binding.daily, "", DISCORD["mode"]])
        self.assertNotEqual(writable, binding.computer_code)
        await self.connect(computer_binding=writable)
        self.assertFalse(self.ext.binding.computer_enabled)

    async def test_voice_trace_separates_recognition_synthesis_and_bridge(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请介绍一下这本书。")])
        turn = await controller.begin_capture(VOICE, b"\x30\x30"*16000)
        await controller.end_utterance(turn, semantic_eou=True)
        message = await self.pop()
        await self.transport.received.put(self.transport.receipt(message))
        await eventually(lambda: self.calls[-1][3].metrics.get("tts_pieces") == 1)
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=1000))
        await eventually(lambda: not self.host.turns)
        trace = computer.diagnostics(self.ws.journal, self.ws.binding.slot("home"), "", 0)["turns"][0]["metrics"]
        self.assertEqual(trace["sent_audio_ms"], 1000)
        self.assertEqual(trace["piece_audio_ms"], [1000])
        self.assertIsInstance(trace["asr_final_ms"], int)
        self.assertLessEqual(trace["tts_start_ms"], trace["first_pcm_ms"])
        self.assertLessEqual(trace["first_pcm_ms"], trace["drained_ms"])

    async def test_grant_scope_old_session_and_delivery(self):
        result = []

        async def step(turn, text, prompt, ctx):
            if ctx.tool:
                result.append(await call(ctx))
            return "已核对。"

        self.step = step
        await self.connect()
        await self.respond("查上一次。")
        self.assertFalse(result[-1]["ok"])
        await self.disconnect()
        await self.connect(computer_binding=code())
        self.assertTrue(self.ext.binding.computer_enabled)
        await self.respond("查一下后台处理。")
        self.assertIsNotNone(self.calls[-1][3].prior)
        self.assertTrue(result[-1]["ok"])
        self.assertIn(computer.PREFIX, self.calls[-1][2])
        await self.respond("刚才慢在哪里？")
        last = result[-1]["turns"][0]
        self.assertEqual(last["delivery"], "confirmed")
        self.assertIn("text_receipt_ms", last["metrics"])
        self.assertIn("agent_first_text_ms", last["metrics"])
        self.assertNotIn("查一下", str(last))
        for extra in (dict(forwarded=True), dict(reply_id="123456789012345678")):
            await self.respond("查一下", **extra)
            self.assertFalse(result[-1]["ok"])
        await self.respond("查一下", READING)
        self.assertFalse(result[-1]["ok"])
        await self.respond("查一下", TECH)
        self.assertFalse(self.calls[-1][3].tool)
        await self.disconnect()
        await self.connect(computer_binding=code(user="222222222222222222"))
        await self.respond("重新查询。")
        self.assertFalse(result[-1]["ok"])

    async def test_voice_epoch_and_retired_call(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: False
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "刚才为何延迟？")])
        results = []

        async def step(turn, text, prompt, ctx):
            results.append(await call(ctx))
            self.host.voice_epoch += 1
            results.append(await call(ctx))
            return "已查。"

        self.step = step
        turn = await controller.begin_capture(VOICE, b"\x30\x30"*16000)
        await controller.end_utterance(turn, semantic_eou=True)
        message = await self.pop()
        self.assertEqual([r["ok"] for r in results], [True, False])
        await self.transport.received.put(self.transport.receipt(message))
        ctx = self.calls[-1][3]
        await self.disconnect()
        with self.assertRaises(RuntimeError):
            await call(ctx)

    @unittest.skipUnless(os.name == "nt", "Windows desktop")
    async def test_bound_desktop_read_open_but_no_text_or_binary_writes(self):
        await self.connect(computer_binding=code())
        path = self.home / "海岸.txt"
        path.write_text("原件", encoding="utf8")
        info = path.stat()
        legacy = f"{info.st_dev:x}-{info.st_ino:x}-{info.st_mtime_ns:x}-{info.st_size:x}"
        candidate = self.home / "新文件.txt"
        program = self.home / "画图.exe"
        program.write_bytes(b"stub")
        seen = []

        async def step(turn, text, prompt, ctx):
            async def use(action, target=path, **kw):
                result = await call(ctx, action, path=str(target), **kw)
                seen.append(result)
                return result
            await use("read")
            await use("read", program, binary=True)
            await use("write", candidate, text="新文件")
            await use("write", candidate, base64="YQ==")
            await use("write", text="新内容", version=legacy)
            await use("write", base64="YQ==", version=legacy)
            await use("list", self.home)
            await use("open", program)
            await use("open", program, args=["/c"])
            return "已核对本机操作。"

        self.step = step
        with patch("os.startfile") as opened:
            await self.respond("保存并打开。")
        self.assertEqual([r["ok"] for r in seen], [True, True, False, False, False, False, True, True, False], seen)
        self.assertEqual(seen[0]["text"], "原件")
        self.assertEqual(seen[1]["base64"], "c3R1Yg==")
        self.assertNotIn("version", seen[0])
        self.assertFalse(candidate.exists())
        self.assertEqual(path.read_text(encoding="utf8"), "原件")
        self.assertFalse(list(self.home.glob(".voice-*.bak")))
        self.assertIn(path.name, seen[6]["names"])
        opened.assert_called_once_with(str(program), "open", cwd=str(program.parent))

    @unittest.skipUnless(os.name == "nt", "Windows desktop")
    async def test_system_aliases_links_and_revocation(self):
        path = self.home / "draft.txt"
        path.write_bytes(b"abc")
        link = self.home / "hard.exe"
        os.link(path, link)
        with patch("os.startfile") as opened:
            for invalid in (Path(os.environ["WINDIR"]) / "System32" / "cmd.exe", link,
                            self.home / ".." / "alias", str(path) + ":alt", r"\\server\share\item",
                            r"\\?\C:\Temp\data", "relative", "C:/NUL"):
                with self.assertRaises((ValueError, OSError), msg=str(invalid)):
                    computer._operate(dict(action="open", path=str(invalid)), lambda: True)
            opened.assert_not_called()
        program = self.home / "example.exe"
        program.write_bytes(b"stub")
        with patch("os.startfile") as opened, self.assertRaises(ValueError):
            computer._operate(dict(action="open", path=str(program)), iter([True, False]).__next__)
        opened.assert_not_called()
        self.assertEqual(path.read_bytes(), b"abc")
