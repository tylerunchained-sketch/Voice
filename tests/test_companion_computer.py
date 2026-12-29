"""All paths and channels are synthetic. Never launch a live app."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from companion_fixtures import DISCORD, READING, TECH, LocalAgent, SessionTest
from turn_fixtures import FakeTTS, VOICE, eventually
from voice_companion import computer
from voice_companion.settings import Bindings, digest, normalize


def code(**changes):
    return Bindings(normalize({}), dict(discord={**DISCORD, **changes})).computer_code


async def call(ctx, action="diagnostics", **kw):
    return await ctx.tool("recall_context", {"topic": computer.PREFIX + json.dumps(dict(action=action, **kw))})


class AccessTests(SessionTest):
    async def test_waiting_and_compaction_are_drafts_never_spoken_or_recorded_as_answers(self):
        await self.connect(daily_astra_544k=True)
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请讲讲海浪。")])
        gate = asyncio.Event()

        async def delayed(*_):
            await gate.wait()
            return "潮水来了。"

        async def draft():
            async with asyncio.timeout(3):
                while True:
                    event = await self.transport.sent.get()
                    if event.get("progress"):
                        self.assertFalse(event["final"])
                        self.assertNotIn("confirm", event)
                        self.assertEqual(event["gen"], turn.playback_gen_id)
                        return event["text"]

        self.step = delayed
        with patch("voice.controller.REPLY_NOTICE_S", 0.03):
            turn = await controller.begin_capture(VOICE, bytes(32000))
            await controller.end_utterance(turn, semantic_eou=True)
            self.assertIn("还在处理", await draft())
        await eventually(lambda: self.calls)
        ctx = self.calls[0][3]
        self.assertEqual(ctx.model_window, ("gpt-6.3-astra", 544000))
        ctx.progress("compacting")
        self.assertIn("正在压缩", await draft())
        ctx.progress("resuming")
        self.assertIn("已压缩", await draft())
        self.assertFalse(self.bridge.tts.pieces)
        gate.set()
        message = await self.pop()
        self.assertEqual(message["gen"], turn.playback_gen_id)
        self.assertEqual(message["text"], "潮水来了。")
        await eventually(lambda: self.bridge.tts.pieces)
        self.assertEqual([p.text for _, p in self.bridge.tts.pieces], [message["text"]])
        ctx.progress("compacting")
        self.assertFalse(any(x.get("progress") for x in self.transport.sent._queue))

    async def test_voice_tool_request_waits_for_noise_decision_and_is_not_replayed(self):
        from voice.agent_protocol import invoke_tool
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请查看最近的延迟。")])
        gate, started = asyncio.Event(), asyncio.Event()
        results = []

        async def delayed(turn, text, prompt, ctx):
            await gate.wait()
            started.set()
            results.append(await invoke_tool(ctx, "recall_context",
                           {"topic": computer.PREFIX + json.dumps({"action": "diagnostics"})}))
            return "已经看过了。"

        self.step = delayed
        turn = await controller.begin_capture(VOICE, bytes(32000))
        await controller.end_utterance(turn, semantic_eou=True)
        await eventually(lambda: self.calls)
        await controller.hold_turn(turn)
        noise = await controller.commit_barge_in(turn, VOICE, bytes(640))
        gate.set()
        await asyncio.wait_for(started.wait(), 3)
        self.assertFalse(results)
        self.assertTrue(await controller.discard_capture(noise, "too_short"))
        message = await self.pop()
        self.assertEqual(message["text"], "已经看过了。")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(self.calls[0][3].metrics["barge_resumed"], 1)

    async def test_read_open_code_cannot_enable_older_write_capable_release(self):
        binding = Bindings(normalize({}), dict(discord=DISCORD))
        writable = digest(["local-computer-v1", binding.audience, binding.daily, "", DISCORD["mode"]])
        self.assertNotEqual(writable, binding.computer_code)
        await self.connect(computer_binding=writable)
        self.assertFalse(self.ext.binding.computer_enabled)

    async def test_voice_changes_log_only_fixed_codes_with_diagnostics_enabled(self):
        await self.connect()
        event = dict(type="voice", active=False, voiceReason="receiver_retry", message="private")
        self.host.receive(event)
        self.assertEqual(self.ws.journal.connection.execute("SELECT count(*) FROM turn_diag").fetchone()[0], 0)
        await self.disconnect()
        await self.connect(computer_binding=code())
        self.host.receive(event)
        self.host.receive(dict(event, voiceReason="private"))
        self.host.receive(dict(type="voice", active=False, voiceReason="transport_lost",
                               voiceDetail="ready:no_dave", message="private"))
        self.host.receive(dict(type="voice", active=False, voiceReason="gateway_lost",
                               voiceDetail="private free text", message="private"))
        rows = self.ws.journal.connection.execute("SELECT action,eou_reason,partial_text FROM turn_diag")
        self.assertEqual([tuple(row) for row in rows], [
            ("receiver_retry", None, None),
            ("transport_lost", "ready:no_dave", None),
            ("gateway_lost", None, None),
        ])

    async def test_voice_metrics_counts_watch_frames_in_image_inputs(self):
        import time as _time
        from voice_companion.daily_view import CapturedFrame

        await self.connect(computer_binding=code(), view=True, screen_watch=True)
        self.transport.voice_active = True
        screen = self.ext.screen
        controller = self.host.controller
        frame = CapturedFrame("data:image/jpeg;base64,c2FtcGxl", _time.time())
        with (patch("voice_companion.view.daily_view.normal_desktop", return_value=True),
              patch("voice_companion.view.daily_view.window_exists", return_value=True),
              patch("voice_companion.view.daily_view.maximized_foreground", return_value=(10, 20)),
              patch("voice_companion.view._identity", return_value=((10, 20), 12, Path("game.exe"))),
              patch("voice_companion.view._capture", return_value=frame)):
            self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "开启游戏模式")])

            async def open_game(_, user, prompt, ctx):
                await ctx.tool("voice_view", dict(action="game", minutes=0, speech=user))
                return "游戏模式开了。"

            self.step = open_game
            screen.interact(DISCORD["channel"], True)
            t1 = await controller.begin_capture(VOICE, b"\x30\x30" * 16000)
            await controller.end_utterance(t1, semantic_eou=True)
            msg1 = await self.pop()
            await self.transport.received.put(self.transport.receipt(msg1))
            await eventually(lambda: not self.host.turns and screen.watch is not None)

            self.step = None
            self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "这句是什么意思？")])
            t2 = await controller.begin_capture(VOICE, b"\x30\x30" * 16000)
            await controller.end_utterance(t2, semantic_eou=True)
            msg2 = await self.pop()
            await self.transport.received.put(self.transport.receipt(msg2))
            await eventually(lambda: not self.host.turns)
        trace = computer.diagnostics(self.ws.journal, self.ws.binding.slot("home"), "", 0)["turns"][0]["metrics"]
        self.assertEqual(trace["image_inputs"], 1)

    async def test_each_reviewed_sentence_reaches_tts_before_slow_tail_once(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请继续介绍。")])
        gate = asyncio.Event()
        shown = asyncio.Event()

        async def slow(agent, turn, user_input, *, prompt, interaction):
            interaction.thread("local-slow")
            yield "海面起风了。接下来"
            await eventually(lambda: len(self.bridge.tts.pieces) == 1)
            yield "有一艘船。船上"
            shown.set()
            await gate.wait()
            yield "亮着灯。"

        with patch.object(LocalAgent, "stream_context", slow):
            turn = await controller.begin_capture(VOICE, b"\x30\x30"*16000)
            await controller.end_utterance(turn, semantic_eou=True)
            await asyncio.wait_for(shown.wait(), timeout=3)
            self.assertTrue(controller._active.interaction.dialogue.opening)
            await eventually(lambda: len(self.bridge.tts.pieces) == 2)
            self.assertFalse(controller._active.finished_text)
            self.assertTrue(controller._active.started_speaking)
            gate.set()
            message = await self.pop()
            await eventually(lambda: len(self.bridge.tts.pieces) == 3)
            self.assertEqual(message["text"], "海面起风了。接下来有一艘船。船上亮着灯。")
            self.assertEqual([p.text for _, p in self.bridge.tts.pieces],
                             ["海面起风了。", "接下来有一艘船。", "船上亮着灯。"])

    async def test_breeze_flush_and_paced_gaps_reach_voice_metrics(self):
        from websockets.asyncio.server import serve
        from voice.breeze_ws import BreezeWSClient
        from voice.engines import Engines, Speech
        from voice.speech_pacing import SENTENCE_PAUSE_MS

        spoken = []

        async def server(socket):
            await socket.send('{"type":"ready","sample_rate":24000,"format":"s16le"}')
            async for raw in socket:
                item = json.loads(raw)
                if item["type"] == "start":
                    await socket.send('{"type":"started","voice_id":"fixture"}')
                elif item["type"] == "flush":
                    spoken.append(item["text"])
                    await socket.send(json.dumps(dict(type="speaking", text=item["text"])))
                    await socket.send(b"\x10\x10" * 4800)
                elif item["type"] == "end":
                    await socket.send('{"type":"done"}')
                    return

        listener = await self.enterAsyncContext(serve(server, "127.0.0.1", 0))
        http = SimpleNamespace(ws_port=listener.sockets[0].getsockname()[1], ensure_voice=lambda *_: "fixture")
        client = BreezeWSClient(http, "", "")
        self.addAsyncCleanup(client.close)
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = Speech(bank, client, lambda: 1)
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请继续介绍。")])
        phrase = "我们先看看常用的几种编程语言，"
        mixed = "第一种要介绍的语言是 Python，"

        async def reply(agent, turn, user_input, *, prompt, interaction):
            interaction.thread("local-breeze")
            yield phrase
            await eventually(lambda: controller._active.started_speaking)
            yield mixed
            await eventually(lambda: len(spoken) == 2)
            yield "先看一个例子。再试着改一改。"

        with patch.object(LocalAgent, "stream_context", reply):
            turn = await controller.begin_capture(VOICE, bytes(32000))
            await controller.end_utterance(turn, semantic_eou=True)
            message = await self.pop()
            await eventually(lambda: controller._active.finished_audio)
        self.assertEqual(spoken, [phrase, mixed, "先看一个例子。", "再试着改一改。"])
        self.assertEqual(message["text"], "".join(spoken))
        trace = controller._active.interaction.metrics
        self.assertLessEqual(trace["tts_start_ms"], trace["first_submit_ms"])
        self.assertLessEqual(trace["first_submit_ms"], trace["first_frame_ms"])
        self.assertLessEqual(trace["first_frame_ms"], trace["agent_done_ms"])
        self.assertEqual(trace["piece_gap_ms"][-1], SENTENCE_PAUSE_MS)

    async def test_voice_trace_separates_recognition_synthesis_and_bridge(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请介绍一下这本书。")])
        turn = await controller.begin_capture(VOICE, b"\x30\x30"*16000)
        await controller.end_utterance(turn, semantic_eou=True, silence_ms=560, eou_reason="complete_clause")
        message = await self.pop()
        await self.transport.received.put(self.transport.receipt(message))
        await eventually(lambda: self.calls[-1][3].metrics.get("tts_pieces") == 1)
        await self.transport.received.put(dict(type="cursor", gen=turn.playback_gen_id, ms=0))
        await self.transport.received.put(dict(type="cursor", gen=turn.playback_gen_id, ms=20,
                                               started=True, underruns=0))
        await self.transport.received.put(dict(type="cursor", gen=turn.playback_gen_id, ms=500,
                                               gapMs=160, underruns=1))
        await self.transport.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=1000))
        await eventually(lambda: not self.host.turns)
        trace = computer.diagnostics(self.ws.journal, self.ws.binding.slot("home"), "", 0)["turns"][0]["metrics"]
        self.assertEqual(trace["sent_audio_ms"], 1000)
        self.assertEqual(trace["piece_audio_ms"], [1000])
        self.assertIsInstance(trace["asr_final_ms"], int)
        self.assertEqual(trace["eou_reason"], "complete_clause")
        self.assertEqual(trace["endpoint_ms"], 560)
        self.assertFalse(trace["asr_preview_used"])
        self.assertEqual(trace["asr_wait_ms"], trace["asr_final_ms"])
        self.assertGreaterEqual(trace["voice_to_input_ms"], 560)
        self.assertEqual(trace["voice_to_playback_ms"], trace["voice_to_input_ms"] + trace["playback_start_ms"])
        self.assertLessEqual(trace["tts_start_ms"], trace["first_pcm_ms"])
        self.assertLessEqual(trace["first_frame_ms"], trace["first_pcm_ms"])
        self.assertLessEqual(trace["first_pcm_ms"], trace["playback_start_ms"])
        self.assertEqual(trace["buffer_underruns"], 1)
        self.assertEqual(trace["refill_gap_ms"], [160])
        self.assertLessEqual(trace["first_pcm_ms"], trace["drained_ms"])

    async def test_interruption_tracks_reviewed_and_partial_tail_without_replaying_cancelled_speech(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请继续介绍。")])

        async def slow(agent, turn, user_input, *, prompt, interaction):
            interaction.thread("local-interrupt")
            yield "海面起风了。船上亮着灯。接下来"
            await asyncio.Event().wait()

        with patch.object(LocalAgent, "stream_context", slow):
            turn = await controller.begin_capture(VOICE, bytes(32000))
            await controller.end_utterance(turn, semantic_eou=True)
            await eventually(lambda: len(self.bridge.tts.pieces) == 2)
            await self.transport.received.put(dict(type="cursor", gen=turn.playback_gen_id, ms=1400))
            await eventually(lambda: controller._active.cursor.position_ms == 1400)
            await controller.begin_capture(VOICE, bytes(32000))
            cursor = controller._active.interruption.cursor
            self.assertEqual(cursor.confirmed_spoken, "海面起风了。")
            self.assertEqual(cursor.possibly_heard, "船上亮着灯。")
            self.assertEqual(cursor.unspoken_tail, "接下来")
            await eventually(lambda: turn.playback_gen_id in self.bridge.tts.retired)
            self.assertEqual(len(self.bridge.tts.pieces), 2)

    async def test_interruption_between_review_and_registration_preserves_whole_sentence(self):
        await self.connect(computer_binding=code())
        self.transport.voice_active = True
        controller = self.host.controller
        controller._speech_available = lambda: True
        controller._tts = self.bridge.tts = FakeTTS()
        self.bridge.asr = SimpleNamespace(transcribe_chunk=lambda *_: [("", "请继续介绍。")])
        go = asyncio.Event()
        second = "码头上的灯都亮起来了，大家正往岸边走。"

        async def slow(agent, turn, user_input, *, prompt, interaction):
            interaction.thread("local-boundary")
            yield "海面起风了。码头"
            await go.wait()
            yield second[2:] + "接下来"
            await asyncio.Event().wait()

        with patch.object(LocalAgent, "stream_context", slow):
            turn = await controller.begin_capture(VOICE, bytes(32000))
            await controller.end_utterance(turn, semantic_eou=True)
            await eventually(lambda: controller._active.started_speaking)
            async with controller._lock:
                capture = asyncio.create_task(controller.begin_capture(VOICE, bytes(32000)))
                await asyncio.sleep(0)
                go.set()
                await asyncio.sleep(0)
                self.assertIn(second, controller._active.interaction.dialogue.opening)
            await capture
            snapshot = controller._active.interruption.cursor
            self.assertEqual(snapshot.unspoken_tail.replace(" ", ""), "海面起风了。" + second + "接下来")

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
