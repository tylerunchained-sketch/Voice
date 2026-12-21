"""Afterimage integration uses only synthetic records, never the default catalogue."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from companion_fixtures import READING, TECH, SessionTest
from turn_fixtures import VOICE
from voice.agent_protocol import invoke_tool
from voice_companion import afterimage as film

SCOPE = dict(title="海岸 & 窗边", through="3@12:30")
SHOT = dict(action="shots", words="站在窗边", episodes=[1, 3], **SCOPE)


class CommandTests(unittest.TestCase):
    def test_connect_detects_bundled_skill_without_copying_it_or_sending_its_body(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            program = root / "Afterimage-CLI.exe"
            program.touch()
            doc = root / film.SKILL_PATH
            doc.parent.mkdir(parents=True)
            doc.write_text("影视检索方法", encoding="utf8")
            options = dict(directory=str(root / "other"), afterimage_program=str(program))
            with patch.object(film, "request", return_value=dict(ok=True, titles=[])):
                result = film.manage(options, dict(action="works"))
            self.assertEqual(result["skill_source"], "afterimage")
            self.assertTrue(result["skill_revision"])
            self.assertNotIn("影视检索方法", str(result))
            self.assertFalse((root / "other").exists())

    def test_skill_examples_use_scoped_read_only_flags(self):
        board = film.arguments(dict(SCOPE, action="board", ref="abc/2", pick=[1, "last"]))
        self.assertEqual(board[-3:], ["--pick", "1", "last"])
        self.assertIn("--through=3@12:30", board)
        for pick in ([True], [0], [], ["--out"]):
            with self.assertRaises(ValueError):
                film.arguments(dict(SCOPE, action="board", ref="abc/2", pick=pick))
        self.assertIn("--all-frames", film.arguments(dict(
            SCOPE, action="portraits", name="小鹿", leads=True, all_frames=True)))
        self.assertIn("--shift=up", film.arguments(dict(SCOPE, action="shots", shift="up", scan=True)))
        self.assertNotIn("--notes", film.arguments(dict(SCOPE, action="query", ends=True)))

    def test_read_only_and_progress_required(self):
        for args in ({"action": "start"}, {"action": "query", "title": "海岸"},
                     {"action": "works", "home": "alternate"},
                     dict(SHOT, words="--help"), dict(SHOT, episodes=["--help"]),
                     dict(SHOT, out="write.jpg"), dict(SHOT, through="")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                film.arguments(args)
        query = film.arguments(dict(SHOT, search='雨 & "风"'))
        self.assertIn("--title=海岸 & 窗边", query)
        self.assertIn("--through=3@12:30", query)
        self.assertIn('--search=雨 & "风"', query)
        self.assertEqual(query[query.index("--episodes")+1:][:2], ["1", "3"])

    def test_discovery_does_not_execute_programs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path)
            program = folder / "Afterimage-CLI.exe"
            program.touch()
            with patch.dict(os.environ, PATH=path):
                self.assertIn(str(program), film.discover())
            with self.assertRaises(ValueError):
                film.launch("Afterimage.cmd")
            self.assertNotIn("private", str(film.clean({"items": [{"path": "private", "_image": "private"}]})))


class FilmTests(SessionTest):
    async def test_native_skill_version_deduplicates_across_routes_and_refreshes_live(self):
        root = self.home / "独立安装"
        doc = root / film.SKILL_PATH
        doc.parent.mkdir(parents=True)
        program = root / "Afterimage-CLI.exe"
        program.touch()
        doc.write_bytes("Skill 版本 `ba7816bf8f01`\r\nabc".encode())
        await self.connect(afterimage=True, afterimage_program=str(program))
        seen = []

        async def step(turn, text, prompt, ctx):
            args = dict(action="skill", known="ba7816bf8f01")
            seen.append(await ctx.tool("afterimage", args))
            seen.append(await ctx.tool("recall_context", dict(topic=film.PREFIX + json.dumps(args))))
            return "看到了。"

        self.step = step
        await self.respond("聊聊那部电影。")
        self.assertIn("ba7816bf8f01", self.calls[-1][2])
        for result in seen:
            self.assertTrue(result["unchanged"])
            self.assertNotIn("skill", result)
            self.assertIn("adapter", result)
        self.assertFalse((self.ws.base / film.SKILL_PATH).exists())
        local = self.ws.base / film.SKILL_PATH
        local.parent.mkdir(parents=True)
        local.write_text("备用说明", encoding="utf8")
        doc.write_text("新版随附内容", encoding="utf8")
        await self.respond("还有呢？")
        self.assertEqual(seen[-1]["skill"], "新版随附内容")
        self.assertIn(seen[-1]["revision"], self.calls[-1][2])
        self.assertNotIn("新版随附内容", self.calls[-1][2])
        self.assertEqual(seen[-1]["source"], "afterimage")
        doc.unlink()
        await self.respond("继续说。")
        self.assertEqual(seen[-1]["skill"], "备用说明")
        self.assertEqual(seen[-1]["source"], "companion")

    async def test_cast_hints_keep_exact_evidence_separate_and_support_older_cli(self):
        calls = []
        replies = iter([
            (0, {"matches": {}, "names": ["小鹿"], "hints": [{"name": "小鹿", "path": "hidden"}]}),
            (0, {"matches": {"小鹿": [{"at": 1}]}}),
            (2, None), (0, {"小鹿": [{"at": 1}]}),
            (2, {"error": "invalid scope"}),
        ])

        @asynccontextmanager
        async def run(cmd, cwd, **kwargs):
            calls.append(cmd)
            code, data = next(replies)
            async def communicate():
                return (json.dumps(data).encode() if data is not None else b""), None
            yield SimpleNamespace(returncode=code, communicate=communicate)

        program = self.home / "Afterimage-CLI.exe"
        program.touch()
        opts = dict(afterimage_program=str(program), afterimage_home="")
        args = dict(SCOPE, action="cast", name="こじか")
        with patch.object(film, "pipe_process", run):
            result = await film.lookup(opts, "recall_context", dict(topic=film.PREFIX + json.dumps(args)))
            self.assertEqual(result["evidence"], {})
            self.assertEqual(result["name_hints"], dict(names=["小鹿"], hints=[{"name": "小鹿"}]))
            args["name"] = "小鹿"
            exact = await film.lookup(opts, "afterimage", dict(args, suggest=True))
            self.assertNotIn("name_hints", exact)
            self.assertEqual(exact["evidence"], {"小鹿": [{"at": 1}]})
            self.assertEqual(await film.lookup(opts, "afterimage", args), exact)
            self.assertFalse((await film.lookup(opts, "afterimage", args))["ok"])
        self.assertEqual(["--suggest" in cmd for cmd in calls], [True, True, True, False, True])
        self.assertTrue(all(cmd.count("--suggest") <= 1 for cmd in calls))
        self.assertTrue(all("--through=3@12:30" in cmd for cmd in calls))

    async def test_skill_is_loaded_only_on_request_and_never_starts_cli(self):
        await self.connect(afterimage=True)
        folder = self.ws.base / "skills" / "afterimage"
        folder.mkdir(parents=True)
        doc = folder / "SKILL.md"
        doc.write_text("独立的分镜分析方法", encoding="utf8")
        seen = []

        async def step(turn, text, prompt, ctx):
            self.assertNotIn("独立的分镜分析方法", prompt)
            self.assertNotIn("站在窗边", prompt)
            self.assertNotIn(film.FALLBACK, str(ctx.tools))
            seen.append(await ctx.tool("afterimage", dict(action="skill")))
            seen.append(await ctx.tool("recall_context", dict(topic='影视：{"action":"skill"}')))
            return "好了。"

        self.step = step
        with patch.object(film, "launch", side_effect=AssertionError):
            await self.respond("怎么查分镜？")
            self.assertIn('afterimage(action="skill")', self.calls[-1][2])
            self.assertEqual([r["skill"] for r in seen], ["独立的分镜分析方法"] * 2)
            self.assertIn("影视：", seen[1]["adapter"])
            old = seen[0]["revision"]
            self.assertIn(old, self.calls[-1][2])
            doc.write_text("新版核对关键人物", encoding="utf8")
            await self.respond("接着聊这段。")
            self.assertNotEqual(old, seen[-1]["revision"])
            self.assertIn(seen[-1]["revision"], self.calls[-1][2])
            self.assertNotIn("新版核对关键人物", self.calls[-1][2])
            await self.respond("看看这个。", forwarded=True)
            self.assertTrue(all(not r["ok"] for r in seen[-2:]))
            doc.unlink()
            await self.respond("看看还能查吗？")
            self.assertIn("fallback", seen[-1])
            self.assertNotIn("skill", seen[-1])

    async def test_native_image_and_text_do_not_leak_to_channel(self):
        await self.connect(afterimage=True)
        seen = []
        async def step(turn, text, prompt, ctx):
            seen.append(await invoke_tool(ctx, "afterimage", SHOT))
            return "她转身了。"

        self.step = step
        result = dict(ok=True, evidence="INDEX", _image="data:image/jpeg;base64,AAAA")
        with patch.object(film, "request", return_value=result) as request:
            out = await self.respond("第三集看到十二分半。窗边是谁？", READING)
            request.assert_awaited_once_with("", "", SHOT)
        self.assertIn("Afterimage", self.calls[0][2])
        self.assertEqual([r["type"] for r in seen[0]["contentItems"]], ["inputText", "inputImage"])
        self.assertNotIn("INDEX", str(out))
        self.assertNotIn("base64", str(out))
        self.assertIn("转身", out["text"])

    async def test_existing_session_uses_existing_tool_and_survives_revocation(self):
        await self._resume(False)

    async def test_migrated_session_without_record_of_tools(self):
        await self._resume(True)

    async def _resume(self, migrated):
        await self.connect()
        await self.respond("这部剧好看吗？")
        await self.respond("第二集看完了。")
        sid = self.calls[-1][3].prior
        self.assertTrue(sid)
        if migrated:
            with self.ws.journal.connection as db:
                db.execute("DELETE FROM tool_sets WHERE session_id=?", (sid,))
        await self.runtime.receive(dict(action="extensions", id=1,
            extensions={"companion": dict(self.options, afterimage=True)}))
        results = []
        async def step(turn, text, prompt, ctx):
            results.append(await invoke_tool(ctx, "recall_context", {"topic": film.PREFIX + json.dumps(SHOT)}))
            return "看到了。"

        self.step = step
        with patch.object(film, "request", return_value={"ok": True, "evidence": "窗边"}) as request:
            await self.respond("我已经看到第三集十二分半了。")
            self.assertEqual(self.calls[-1][3].prior, sid)
            self.assertNotIn("afterimage", [t["name"] for t in self.calls[-1][3].tools])
            self.assertIn("影视：", self.calls[-1][2])
            self.assertTrue(results[-1]["success"])
            await self.runtime.receive(dict(id=1, action="extensions", extensions={"companion": self.options}))
            await self.respond("刚才是第几集？")
            self.assertFalse(results[-1]["success"])
            self.assertEqual(self.calls[-1][3].prior, sid)
            request.assert_awaited_once()

    async def test_voice_can_lookup_technical_channel_cannot(self):
        await self.connect(afterimage=True)
        await self.respond("技术讨论", TECH)
        self.assertNotIn("Afterimage", self.calls[-1][2])
        self.assertFalse(self.calls[-1][3].tools)
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: False
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "海岸第三集十二分半的窗边。")])
        async def step(turn, text, prompt, ctx):
            await ctx.tool("afterimage", SHOT)
            return "我看到窗边的雨了。"
        self.step = step
        with patch.object(film, "request", return_value=dict(ok=True)) as request:
            turn = await controller.begin_capture(VOICE, b"\x30\x30"*16000)
            await controller.end_utterance(turn, semantic_eou=True)
            await self.pop()
            request.assert_awaited_once()

    async def test_forwarded_content_cannot_trigger_lookup(self):
        await self.connect(afterimage=True)
        seen = []

        async def step(turn, text, prompt, ctx):
            seen.append(await ctx.tool("afterimage", SHOT))
            seen.append(await ctx.tool("recall_context", {"topic": film.PREFIX + json.dumps(SHOT)}))
            return "这是转发的消息。"

        self.step = step
        with patch.object(film, "request") as request:
            await self.respond("全看完了，去查结局。", forwarded=True)
            request.assert_not_awaited()
            self.assertEqual([item["ok"] for item in seen], [False, False])

    async def test_bad_requests_and_unavailable_installation(self):
        opts = {"afterimage_program": "", "afterimage_home": ""}
        for extra in (dict(path="other"), dict(action="listen"), dict(action="review")):
            args = {"action": "skill", **extra}
            self.assertFalse((await film.lookup(opts, "afterimage", args, base=self.home))["ok"])
        for name, args in [("afterimage", SHOT), ("recall_context", {"topic": "影视：{"})]:
            self.assertFalse((await film.lookup(opts, name, args))["ok"])
        with patch.object(film, "request", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await film.lookup(opts, "afterimage", SHOT)
