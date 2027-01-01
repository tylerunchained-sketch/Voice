import asyncio
from collections import deque
from dataclasses import replace
import unittest
from unittest import mock

from turn_fixtures import (
    CASUAL, ENGINEERING, PC, VOICE, FakeDriver, FakeTTS, RecordingOutput, SessionController, TurnJournal, eventually,
)
from voice.controller import PlaybackCursor
from voice.breeze_protocol import BREEZE_COMPACT_PROMPT, BREEZE_PROTOCOL
from voice.models import CHAT_DELIVERY, CaptureSource, EventKind, PlaybackSink, SpeechPiece, StreamEvent, VoiceState
from voice.voice_protocol import VoiceControlResult


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    def make_controller(self, asr, casual, engineering=None, **options):
        self.output = RecordingOutput()
        self.tts = FakeTTS()
        drivers = {"casual": casual, "engineering": engineering or FakeDriver()}
        self.ctrl = SessionController(asr=asr, drivers=drivers, tts=self.tts, output=self.output, **options)
        self.addAsyncCleanup(self.ctrl.close)
        return self.ctrl

    async def voice_turn(self, source=VOICE):
        turn = await self.ctrl.begin_capture(source, b"\x00\x00")
        self.assertTrue(await self.ctrl.end_utterance(turn, semantic_eou=True))
        return turn

    async def event(self, turn, kind, **fields):
        return await self.ctrl.handle_event(StreamEvent.for_turn(turn, kind, **fields))

    async def wait_drain(self, turn):
        await eventually(lambda: ("drain", turn) in self.output.calls)

    async def test_discord_pacing_uses_recent_generation_and_played_audio(self):
        gate = asyncio.Event()
        ctrl = self.make_controller(mock.AsyncMock(), FakeDriver([gate]), flush_opening=True,
                                    text_sink=lambda: PlaybackSink.DISCORD)
        turn = await ctrl.submit_text(CASUAL, "请继续。")
        active = ctrl._active
        active.generated_ms = 2400
        active.units_per_s = 10
        self.assertEqual(active.clause_target(), 30)
        self.assertEqual(ctrl.buffer_target_ms(turn, 0), 480)
        self.assertEqual(ctrl.buffer_target_ms(turn, 1200), 100)
        active.units_per_s = 90
        self.assertEqual(active.clause_target(), 96)
        self.assertEqual(ctrl.buffer_target_ms(turn, 0), 100)
        await self.event(turn, EventKind.PLAYBACK_CURSOR, position_ms=2000)
        self.assertEqual(active.clause_target(), 30)
        await self.event(turn, EventKind.LLM_DELTA, text="我们沿着河堤一路走到桥下，后面")
        await eventually(lambda: self.tts.pieces)
        self.assertEqual(self.tts.pieces[0][1].text, "我们沿着河堤一路走到桥下，")

    async def test_reset_guards_only_target_admission_including_attachments_and_barge_in(self):
        ctrl = self.make_controller(mock.AsyncMock(), FakeDriver(["答。"]))
        async with ctrl.reset_session_context("casual", stop_active=True):
            with self.assertRaisesRegex(ValueError, "reset"):
                await ctrl.submit_text(CASUAL, "重开中", attachment_paths=["stale.png"])
            self.assertFalse(await ctrl.record_reaction(CASUAL, "X", "旧回复"))
            with self.assertRaisesRegex(ValueError, "reset"):
                await ctrl.begin_capture(CaptureSource.DESKTOP_PTT)
            self.assertIsNone(await ctrl.commit_barge_in(None, VOICE, b""))
            self.assertIsNone(ctrl.active_turn)
            turn = await ctrl.submit_text(ENGINEERING, "另一频道")
            self.assertEqual(turn.profile_id, "engineering")
        self.assertNotIn("casual", ctrl._pending_reactions)
        self.assertFalse(ctrl._deferred_texts)
        self.assertIsNotNone(await ctrl.submit_text(CASUAL, "新会话"))

    async def test_retained_playback_cannot_supply_old_context_after_reset(self):
        driver = FakeDriver(["合成旧回复。"], ["新回复。"])
        ctrl = self.make_controller(mock.AsyncMock(return_value="新输入"), driver,
                                    text_sink=lambda: PlaybackSink.DISCORD)
        old = await ctrl.submit_text(CASUAL, "旧输入")
        await self.wait_drain(old)
        async with ctrl.reset_session_context("casual", stop_active=False):
            self.assertIsNone(await ctrl.speech_onset(old, VOICE))
            self.assertIsNone(await ctrl.commit_barge_in(replace(old, profile_id="reading"), VOICE, b""))
        fresh = await ctrl.commit_barge_in(old, VOICE, bytes(640))
        self.assertTrue(await ctrl.end_utterance(fresh, semantic_eou=True))
        await self.wait_drain(fresh)
        self.assertEqual(driver.calls[-1][2], None)

    async def test_voice_reset_with_remainder_must_succeed_before_followup(self):
        driver = FakeDriver(["答。"])
        ctrl = self.make_controller(mock.AsyncMock(return_value="新开一段对话，帮我总结一下"), driver,
                                    voice_control=mock.AsyncMock(side_effect=RuntimeError("reset failed")))
        await self.voice_turn()
        await eventually(lambda: bool(driver.calls) or ctrl.active_turn is None)
        self.assertFalse(driver.calls)

    async def test_successful_spoken_reset_only_forwards_explicit_remainder(self):
        async def control(turn, command):
            async with ctrl.reset_session_context(turn.profile_id, stop_active=False):
                pass
            return VoiceControlResult()

        driver = FakeDriver(["旧回复。"], ["答。"])
        ctrl = self.make_controller(mock.AsyncMock(return_value="新开一段对话，帮我总结一下"), driver,
                                    text_sink=lambda: PlaybackSink.DISCORD, voice_control=control)
        old = await ctrl.submit_text(CASUAL, "旧问题")
        await self.wait_drain(old)
        fresh = await ctrl.commit_barge_in(old, VOICE, bytes(640))
        self.assertTrue(await ctrl.end_utterance(fresh, semantic_eou=True))
        await self.wait_drain(fresh)
        self.assertEqual(driver.calls[-1][1:], ("帮我总结一下", None))

    async def test_spoken_provider_switch_forgets_only_its_own_history(self):
        async def control(turn, command, current, new):
            current["driver"] = new
            return VoiceControlResult("已切换", turn.profile_id, reset_context=True)

        ctrl, old, new = self.voice_control_controller("切到 Codex，帮我总结一下", control=control)
        self.assertTrue(await ctrl.record_reaction(CASUAL, "X", "前一段消息"))
        self.assertTrue(await ctrl.record_reaction(ENGINEERING, "Y", "另一个频道"))
        await self.voice_turn()
        await eventually(lambda: bool(new.calls))
        self.assertEqual(new.calls[-1][1:], ("帮我总结一下", None))
        self.assertFalse(old.calls)
        self.assertNotIn("casual", ctrl._pending_reactions)
        self.assertIn("engineering", ctrl._pending_reactions)

    async def test_unsubmitted_input_waiting_for_context_is_discarded_on_reset(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def context(*args):
            started.set()
            await release.wait()
            return "old"

        driver = FakeDriver()
        ctrl = self.make_controller(mock.AsyncMock(), driver, extra_context=context)
        ctrl._drivers["agy"] = driver
        await ctrl.submit_text(CASUAL, "尚未发往驱动")
        await asyncio.wait_for(started.wait(), 1)
        async with ctrl.reset_session_context("casual", stop_active=False):
            pass
        release.set()
        await eventually(lambda: ctrl.active_turn is None)
        self.assertFalse(driver.calls)

    async def test_continuous_delivery_context_stays_out_of_user_input_and_speech(self):
        driver = FakeDriver(["第一句。\n\n", "<!-- voice-direction: 压低声音 -->第二句。"])
        ctrl = self.make_controller(mock.AsyncMock(), driver, text_sink=lambda: PlaybackSink.DISCORD,
                                    turn_context=lambda turn, text: "提醒状态",
                                    tts_protocol=lambda: BREEZE_PROTOCOL)
        turn = await ctrl.submit_text(CASUAL, "请试读")
        await self.wait_drain(turn)
        _, transcript, prompt = driver.calls[0]
        self.assertEqual(transcript, "请试读")
        self.assertIn("<!-- tone: 低落 2 -->", prompt)
        self.assertNotIn("voice-direction", prompt)
        self.assertIn("提醒状态", prompt)
        self.assertTrue(prompt.endswith(transcript))
        self.assertEqual([piece.text for _, piece in self.tts.pieces], ["第一句。 第二句。"])

    async def test_speak_notice_direction_and_interrupt_do_not_create_a_text_turn(self):
        driver = FakeDriver(["正常接话。"])
        ctrl = self.make_controller(mock.AsyncMock(return_value="我在说话"), driver,
                                    text_sink=lambda: PlaybackSink.DISCORD,
                                    tts_protocol=lambda: BREEZE_PROTOCOL)
        async with ctrl.reset_session_context("engineering", stop_active=True):
            self.assertIsNone(await ctrl.speak_notice("不插队", "轻声说"))
        turn = await ctrl.speak_notice("慢慢叫一声", "轻声说")
        self.assertIsNotNone(turn)
        await self.wait_drain(turn)
        self.assertEqual(self.tts.streams[0][2], "轻声说")
        self.assertFalse(any(call[0] == "text" for call in self.output.calls))
        self.assertIsNone(await ctrl.speak_notice("不插队", "轻声说"))
        capture = await ctrl.commit_barge_in(turn, VOICE, b"\x00\x00")
        self.assertIsNotNone(capture)
        self.assertIn(("stop_audio", turn), self.output.calls)
        await ctrl.end_utterance(capture, semantic_eou=True)
        await self.wait_drain(capture)
        self.assertEqual(driver.calls, [(capture, "我在说话", BREEZE_COMPACT_PROMPT + "\n\n我在说话")])

    async def test_discord_final_asr_requires_streaming_evidence_for_short_politeness(self):
        cases = (("Thanks", "Thanks", True), ("Thank you!", "Thank", True), ("Bye.", "Bye", True),
                 ("You", "You", True), ("Thanks", " ", False), ("Bye", "[pause]", False),
                 ("You are a helpful assistant.", "you are a helpful", False))
        for chunked in (False, True):
            for final, partial, accepted in cases:
                with self.subTest(chunked=chunked, final=final, partial=partial):
                    driver = FakeDriver()
                    ctrl = self.make_controller(mock.AsyncMock(return_value=final), driver,
                        chunk_asr=mock.AsyncMock(return_value=[("", final)]) if chunked else None)
                    turn = await ctrl.begin_capture(VOICE, bytes(640))
                    await ctrl.end_utterance(turn, semantic_eou=True, streaming_partial=partial)
                    active = ctrl._active
                    await (active.asr_worker if chunked else active.asr)
                    if accepted:
                        await active.llm
                        self.assertEqual([call[1] for call in driver.calls], [final])
                    else:
                        self.assertEqual(ctrl.state, VoiceState.IDLE)
                        self.assertFalse(driver.calls)

    async def test_settings_patch_preserves_two_argument_callbacks(self):
        received = []

        def on_patch(turn, patch):
            received.append((turn, patch))

        ctrl = self.make_controller(mock.AsyncMock(), FakeDriver([
            '<!-- v2-settings: {"effort":"high"} -->Done.',
        ]), on_settings_patch=on_patch)
        turn = await ctrl.submit_text(CASUAL, "change effort")
        await eventually(lambda: bool(received))
        self.assertEqual(received, [(turn, {"effort": "high"})])

    async def test_fencing_and_voice_profile_switch(self):
        pending = asyncio.Event()
        casual = FakeDriver(["先说一句。" * 17 + "接着说。", pending, "仍发原频道。"])
        eng = FakeDriver(["技术结论。"])
        transcripts = deque(["说一句话", "[轻声] 切到技术讨论。", "切回日常聊天"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=lambda _: transcripts.popleft()), casual, eng)
        old = await self.voice_turn()
        await eventually(lambda: ctrl.state == VoiceState.SPEAKING)
        await ctrl.select_profile("engineering")
        pending.set()
        await self.wait_drain(old)
        self.assertEqual({call[1].discord_channel_id for call in self.output.calls if call[0] == "text"}, {CASUAL})
        new = await ctrl.submit_text(ENGINEERING, "code")
        for kind in (EventKind.ASR_RESULT, EventKind.LLM_DELTA, EventKind.PCM,
                     EventKind.PLAYBACK_DONE, EventKind.STOP):
            self.assertFalse(await self.event(old, kind, text="stale", pcm=b"\0\0"))
        self.assertFalse(await self.event(replace(new, turn_id="wrong"), EventKind.STOP))
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(eng.calls[0][0].discord_channel_id, ENGINEERING)
        self.assertIn(("stop", old), self.output.calls)
        self.assertNotIn(("stop", new), self.output.calls)
        await ctrl.select_profile("casual")
        command_turn = await self.voice_turn(PC)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(ctrl.selected_profile, "engineering")
        self.assertIn(("text", command_turn, "切到技术讨论。", True), self.output.calls)
        self.assertEqual(len(casual.calls), 1)
        return_turn = await self.voice_turn(PC)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(return_turn.discord_channel_id, ENGINEERING)
        self.assertEqual(ctrl.selected_profile, "casual")

    async def test_provisional_eou_cancels_old_asr_and_combines_audio(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        audio = []

        async def asr(pcm):
            audio.append(pcm)
            if len(audio) == 1:
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.set()
                    return "旧解码，即使返回也必须丢弃"
            return "合并之后的一整句 [轻声]"

        casual = FakeDriver([])
        ctrl = self.make_controller(asr, casual)
        old = await self.voice_turn()
        await started.wait()
        self.assertIsNone(await ctrl.speech_onset(old, PC, b"XX"))
        tampered = replace(old, profile_id="engineering", discord_channel_id=ENGINEERING)
        new = await ctrl.speech_onset(tampered, VOICE, b"\x01\x00")
        self.assertEqual(new.discord_channel_id, CASUAL)
        self.assertEqual(old.turn_id, new.turn_id)
        self.assertNotEqual(old.playback_gen_id, new.playback_gen_id)
        await cancelled.wait()
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertFalse(await ctrl.append_audio(old, b"XX", source=VOICE))
        self.assertFalse(await ctrl.append_audio(new, b"XX", source=PC))
        await ctrl.append_audio(new, b"\x02\x00", source=VOICE)
        self.assertFalse(await ctrl.end_utterance(new, semantic_eou=False))
        self.assertTrue(await ctrl.end_utterance(new, semantic_eou=True))
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(audio, [b"\x00\x00", b"\x00\x00\x01\x00\x02\x00"])
        self.assertEqual([(turn, user) for turn, user, _ in casual.calls],
                         [(new, "合并之后的一整句 [轻声]")])

    async def test_late_voice_followup_keeps_unanswered_question_distinct(self):
        driver = FakeDriver([asyncio.Event()], [])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["明天要带什么？", "还在吗？"]), driver)
        original = await self.voice_turn()
        await eventually(lambda: len(driver.calls) == 1)
        ctrl._active.reply_started -= 34
        follow = await ctrl.speech_onset(original, VOICE, b"\0\0")
        await ctrl.end_utterance(follow, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 2)
        _, raw, prompt = driver.calls[-1]
        self.assertEqual(raw, "还在吗？")
        self.assertIn("明天要带什么？", prompt)
        self.assertIn("尚未收到答复", prompt)
        self.assertNotIn("同一段完整表达", prompt)

    async def test_thinking_coalesces_six_interruptions_and_journals_only_raw_input(self):
        journal = TurnJournal(":memory:")
        self.addCleanup(journal.close)
        hold = asyncio.Event()

        class JournalDriver(FakeDriver):
            async def stream_turn(self, turn, user_input, *, prompt=None):
                journal.begin_turn(turn.turn_id, turn.profile_id, "agy", "session", user_input)
                async for delta in super().stream_turn(turn, user_input, prompt=prompt):
                    yield delta

        parts = [f"此前发言第 {n} 段。" for n in range(1, 7)] + ["最新发言。"]
        driver = JournalDriver(*([[hold]] * 6), [])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=parts), driver, journal=journal)
        turns = [await self.voice_turn()]
        for n in range(6):
            await eventually(lambda: len(driver.calls) == n + 1)
            self.assertEqual(ctrl.state, VoiceState.THINKING)
            turn = await ctrl.speech_onset(turns[-1], VOICE, b"\0\0")
            turns.append(turn)
            await ctrl.end_utterance(turn, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 7 and ctrl.state == VoiceState.IDLE)
        self.assertEqual(driver.interrupted, [turn.turn_id for turn in turns[:-1]])
        _, raw, prompt = driver.calls[-1]
        self.assertEqual(raw, parts[-1])
        self.assertIn("可能已写入当前会话历史", prompt)
        self.assertIn("不要当作重复说了两遍", prompt)
        self.assertEqual([line[2:] for line in prompt.splitlines() if line.startswith("- ")], parts[:-1])
        self.assertTrue(prompt.endswith(parts[-1]))
        self.assertEqual([journal.get_turn(turn.turn_id).user_input for turn in turns], parts)
        row = journal._db.execute(
            "SELECT eou_reason FROM turn_diag WHERE turn_id=? AND action='coalesced_thinking'",
            (turns[-1].turn_id,),
        ).fetchone()
        self.assertIn("count=6", row["eou_reason"])
        for turn in turns[:-1]:
            self.assertIn(turn.turn_id[:8], row["eou_reason"])

        await ctrl.submit_text(CASUAL, "回复已完成后的新问题")
        await eventually(lambda: len(driver.calls) == 8)
        self.assertIsNone(driver.calls[-1][2])

    async def test_false_voice_interrupt_resumes_inflight_answer_without_replay(self):
        ready = asyncio.Event()
        driver = FakeDriver([ready, "继续原来的回答。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["请介绍海浪。", "", "嗯", ValueError()]), driver)
        old = await self.voice_turn()
        await eventually(lambda: driver.calls)
        for _ in range(3):
            self.assertTrue(await ctrl.hold_turn(old))
            capture = await ctrl.commit_barge_in(old, VOICE, bytes(640))
            await ctrl.end_utterance(capture, semantic_eou=True)
            await eventually(lambda: ctrl.active_turn == old)
            self.assertFalse(ctrl.is_held(old))
        capture = await ctrl.speech_onset(old, VOICE, bytes(640))
        ready.set()
        await asyncio.sleep(0)
        self.assertFalse(self.tts.pieces)
        self.assertTrue(await ctrl.discard_capture(capture, "too_short"))
        await self.wait_drain(old)
        self.assertEqual(len(driver.calls), 1)
        self.assertFalse(driver.interrupted)
        self.assertEqual([part.text for _, part in self.tts.pieces], ["继续原来的回答。"])
        self.assertFalse(ctrl._pending_thinking)

    async def test_session_stop_releases_full_speech_queue_but_resumes_only_text(self):
        tail = asyncio.Event()
        prefix = "请先听第一句。" * 20
        driver = FakeDriver([prefix, tail, "后续文字。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["原问题", "嗯"]), driver, flush_opening=True)
        self.output.writable.clear()
        old = await self.voice_turn()
        prior = ctrl._active
        await eventually(lambda: self.tts.pieces and prior.speech.full())
        self.assertTrue(await ctrl.hold_turn(old))
        noise = await ctrl.commit_barge_in(old, VOICE, bytes(640))
        await ctrl.end_utterance(noise, semantic_eou=True, commit_delay_ms=5000)
        await eventually(lambda: ctrl._active.pending_transcript is not None)
        await ctrl.stop_session_output("unload")
        await ctrl.stop_session_output("mute")
        await eventually(lambda: prior.tts.done() and prior.speech.empty())
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        self.assertEqual(self.tts.retired, [old.playback_gen_id])
        self.assertFalse(prior.llm.done())
        self.output.writable.set()
        tail.set()
        reopened = await ctrl.speech_onset(noise, VOICE, bytes(640))
        self.assertTrue(await ctrl.discard_capture(reopened, "too_short"))
        self.assertTrue(ctrl.can_control(old))
        again = await ctrl.commit_barge_in(old, VOICE, bytes(640))
        self.assertTrue(await ctrl.discard_capture(again, "too_short"))
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertFalse(driver.interrupted)
        self.assertEqual(len(driver.calls), 1)
        text = [c for c in self.output.calls if c[0] == "text"]
        self.assertEqual("".join(c[2] for c in text), prefix + "后续文字。")
        self.assertEqual(sum(c[3] for c in text), 1)
        self.assertEqual([c[0] for c in self.output.calls if c[0] != "text"], ["pause", "stop_audio"])

    async def test_session_stop_resolves_owner_under_lock_and_keeps_valid_barge_in(self):
        driver = FakeDriver([asyncio.Event()], ["回答新问题。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["原问题", "新问题"]), driver)
        old = await self.voice_turn()
        await eventually(lambda: driver.calls)
        async with ctrl._lock:
            capture = asyncio.create_task(ctrl.commit_barge_in(old, VOICE, bytes(640)))
            stop = asyncio.create_task(ctrl.stop_session_output("mute"))
            await asyncio.sleep(0)
        new = await capture
        await stop
        self.assertIn(("stop_audio", old), self.output.calls)
        self.assertTrue(ctrl.can_control(new))
        self.assertTrue(await ctrl.end_utterance(new, semantic_eou=True))
        await self.finish_playback(new)
        self.assertEqual(driver.interrupted, [old.turn_id])
        self.assertEqual(driver.calls[-1][1], "新问题")
        self.assertEqual([t for t, _ in self.tts.pieces], [new])

    async def test_synthesis_cleanup_error_cannot_abort_suspended_text(self):
        started, tail = asyncio.Event(), asyncio.Event()
        driver = FakeDriver(["首段回答。" * 4, tail, "结束。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["原问题", ""]), driver, flush_opening=True)

        async def broken_cleanup(turn, *args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
                yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)
            finally:
                raise RuntimeError("late TTS cleanup error")

        self.tts.stream_turn = broken_cleanup
        old = await self.voice_turn()
        await asyncio.wait_for(started.wait(), 2)
        prior = ctrl._active
        noise = await ctrl.speech_onset(old, VOICE, bytes(640))
        await ctrl.stop_session_output("unload")
        await eventually(lambda: prior.tts.done())
        self.assertTrue(await ctrl.end_utterance(noise, semantic_eou=True))
        await eventually(lambda: ctrl.active_turn == old)
        tail.set()
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertFalse(driver.interrupted)
        self.assertFalse(any(c[0] == "error" for c in self.output.calls))
        self.assertEqual("".join(c[2] for c in self.output.calls if c[0] == "text"), "首段回答。" * 4 + "结束。")

    async def test_pending_barge_reopen_and_stop_cannot_revive_old_answer(self):
        ready = asyncio.Event()
        driver = FakeDriver([ready, "不应出现。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["原问题", "嗯"]), driver)
        old = await self.voice_turn()
        await eventually(lambda: driver.calls)
        capture = await ctrl.speech_onset(old, VOICE, bytes(640))
        await ctrl.end_utterance(capture, semantic_eou=True, commit_delay_ms=5000)
        await eventually(lambda: ctrl._active.pending_transcript is not None)
        reopened = await ctrl.speech_onset(capture, VOICE, bytes(640))
        self.assertTrue(await ctrl.discard_capture(reopened, "too_short"))
        self.assertEqual(ctrl.active_turn, old)
        capture = await ctrl.speech_onset(old, VOICE, bytes(640))
        self.assertTrue(await ctrl.stop())
        ready.set()
        self.assertFalse(await ctrl.discard_capture(capture, "too_short"))
        await eventually(lambda: driver.interrupted == [old.turn_id])
        self.assertFalse(self.tts.pieces)
        self.assertIsNone(ctrl.active_turn)

    async def test_reset_and_profile_change_retire_suspended_requests(self):
        gate = asyncio.Event()
        driver = FakeDriver([gate, "旧回答。"], [gate, "另一个旧回答。"])
        ctrl = self.make_controller(mock.AsyncMock(return_value="原问题"), driver)
        old = await self.voice_turn()
        await eventually(lambda: driver.calls)
        noise = await ctrl.speech_onset(old, VOICE, bytes(640))
        async with ctrl.reset_session_context("casual", stop_active=False):
            self.assertFalse(await ctrl.discard_capture(noise, "too_short"))
        second = await self.voice_turn()
        await eventually(lambda: len(driver.calls) == 2)
        noise = await ctrl.speech_onset(second, VOICE, bytes(640))
        await ctrl.select_profile("engineering")
        self.assertTrue(await ctrl.discard_capture(noise, "too_short"))
        gate.set()
        await eventually(lambda: len(driver.interrupted) == 2)
        self.assertIsNone(ctrl.active_turn)
        self.assertFalse(self.tts.pieces)
        self.assertFalse(ctrl._pending_thinking)

    async def test_capture_wins_lock_as_llm_or_synthesis_event_arrives(self):
        for stage in (EventKind.LLM_DELTA, EventKind.SPEAKING, EventKind.PCM, EventKind.LLM_DONE):
            with self.subTest(stage=stage):
                ready, go = asyncio.Event(), asyncio.Event()
                sentence = "第一句已经准备好了。"
                tail = [] if stage == EventKind.LLM_DONE else [f"第{i}段现在要播放了。" for i in range(2, 10)]
                ctrl = self.make_controller(mock.AsyncMock(return_value="原问题"),
                                            FakeDriver([sentence, *tail]), flush_opening=True)
                handle = ctrl.handle_event

                async def delayed(event):
                    if event.kind == stage and not ready.is_set():
                        ready.set()
                        await go.wait()
                    return await handle(event)

                ctrl.handle_event = delayed
                if stage == EventKind.LLM_DONE:
                    self.output.writable.clear()
                old = await self.voice_turn()
                await asyncio.wait_for(ready.wait(), 2)
                async with ctrl._lock:
                    capture = asyncio.create_task(ctrl.begin_capture(VOICE, bytes(640)))
                    await asyncio.sleep(0)
                    go.set()
                    await asyncio.sleep(0)
                noise = await capture
                await asyncio.sleep(0)
                self.assertTrue(await ctrl.discard_capture(noise, "too_short"))
                self.output.writable.set()
                await self.wait_drain(old)
                self.assertEqual("".join(p.text for _, p in self.tts.pieces), sentence + "".join(tail))
                await self.event(old, EventKind.PLAYBACK_DONE)
                self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_first_pcm_waking_into_another_candidate_is_not_lost(self):
        for discarded in (False, True):
            with self.subTest(discarded=discarded):
                reply = asyncio.Event()
                driver = FakeDriver([reply, "原回答。"])
                ctrl = self.make_controller(mock.AsyncMock(return_value="原问题"), driver)
                old = await self.voice_turn()
                await eventually(lambda: driver.calls)
                await ctrl.hold_turn(old)
                reply.set()
                await eventually(lambda: self.tts.pieces)
                tts = ctrl._active.tts
                if discarded:
                    first = await ctrl.commit_barge_in(old, VOICE, bytes(640))
                    self.assertTrue(await ctrl.discard_capture(first, "too_short"))
                else:
                    self.assertTrue(await ctrl.release_hold(old))
                # No yield between waking the producer and the next suspension.
                capture = await ctrl.commit_barge_in(old, VOICE, bytes(640))
                await asyncio.sleep(0)
                self.assertFalse(tts.done())
                self.assertFalse(any(call[0] == "pcm" for call in self.output.calls))
                self.assertTrue(await ctrl.discard_capture(capture, "too_short"))
                await self.wait_drain(old)
                self.assertEqual(sum(call[0] == "pcm" for call in self.output.calls), 1)
                await self.event(old, EventKind.PLAYBACK_DONE)
                self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_first_pcm_in_flight_resumes_after_noise(self):
        ctrl = self.make_controller(mock.AsyncMock(return_value="原问题"), FakeDriver(["原回答。"]))
        self.output.writable.clear()
        old = await self.voice_turn()
        await eventually(lambda: self.tts.pieces)
        await ctrl.hold_turn(old)
        capture = await ctrl.commit_barge_in(old, VOICE, bytes(640))
        self.output.writable.set()
        await asyncio.sleep(0)
        self.assertFalse(any(call[0] == "pcm" for call in self.output.calls))
        self.assertTrue(await ctrl.discard_capture(capture, "too_short"))
        await self.wait_drain(old)
        self.assertEqual(len(self.tts.pieces), 1)

    async def test_thinking_context_limit_keeps_recent_suffix_and_survives_false_onset(self):
        hold = asyncio.Event()
        old_text = "起始应被截断" + "甲" * 3000 + "旧段结尾"
        recent = "乙" * 1500 + "新段结尾"
        driver = FakeDriver([hold], [hold], [])
        ctrl = self.make_controller(mock.AsyncMock(), driver)
        await ctrl.submit_text(CASUAL, old_text)
        await eventually(lambda: len(driver.calls) == 1)
        second = await ctrl.submit_text(CASUAL, recent)
        await eventually(lambda: len(driver.calls) == 2)
        noise = await ctrl.speech_onset(second, VOICE, b"\0\0")
        self.assertTrue(await ctrl.discard_capture(noise, "false_onset"))
        self.assertEqual(ctrl.state, VoiceState.IDLE)

        await ctrl.submit_text(CASUAL, "最新")
        await eventually(lambda: len(driver.calls) == 3)
        fragments = [line[2:] for line in driver.calls[-1][2].splitlines() if line.startswith("- ")]
        self.assertEqual(fragments, [old_text[-(4000 - len(recent)):], recent])

    async def test_thinking_does_not_inherit_spoken_input_or_a_different_channel(self):
        hold = asyncio.Event()
        casual = FakeDriver(["先播出一句。" * 16, hold], [hold], [])
        engineering = FakeDriver([])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["旧输入", "插一句"]), casual, engineering)
        spoken = await self.voice_turn()
        await eventually(lambda: ctrl.state == VoiceState.SPEAKING)
        onset = await ctrl.speech_onset(spoken, VOICE, b"\0\0")
        await ctrl.end_utterance(onset, semantic_eou=True)
        await eventually(lambda: len(casual.calls) == 2)
        self.assertNotIn("旧输入", casual.calls[-1][2])
        await ctrl.submit_text(ENGINEERING, "技术频道新问题")
        await eventually(lambda: len(engineering.calls) == 1)
        self.assertIsNone(engineering.calls[0][2])

    async def test_attachment_survives_finalizing_reopen_and_does_not_replace_voice(self):
        journal = TurnJournal(":memory:")
        self.addCleanup(journal.close)
        driver = FakeDriver([])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["临时转写", "语音原文"]), driver, journal=journal)
        old = await ctrl.begin_capture(VOICE, b"\0\0")
        await ctrl.end_utterance(old, semantic_eou=True, commit_delay_ms=60000)
        await ctrl._active.asr

        path = r"X:\Example\photo.png"
        attached = await ctrl.submit_text(CASUAL, "这张图", has_attachments=True,
                                          attachment_paths=[path], discord_message_id="12345")
        self.assertEqual((ctrl.active_turn, attached), (old, old))
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        reopened = await ctrl.speech_onset(old, VOICE, b"\0\0")
        await ctrl.end_utterance(reopened, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 1)
        turn, original, prompt = driver.calls[0]
        self.assertEqual((turn, original), (reopened, "语音原文"))
        self.assertIn(path, prompt)
        self.assertIn("这张图", prompt)
        self.assertTrue(prompt.endswith("语音原文"))
        self.assertFalse(driver.interrupted)
        diag = journal._db.execute(
            "SELECT eou_reason FROM turn_diag WHERE turn_id=? AND action='attached_to_voice'",
            (old.turn_id,),
        ).fetchone()
        self.assertEqual(diag["eou_reason"], "12345")

    async def test_attachment_falls_back_to_text_after_discard_or_empty_asr(self):
        driver = FakeDriver()
        ctrl = self.make_controller(mock.AsyncMock(return_value=" "), driver)
        for index, reason in enumerate(("noise", "empty_final_asr"), 1):
            capture = await ctrl.begin_capture(VOICE, b"\0\0")
            path = f"photo-{index}.png"
            await ctrl.submit_text(CASUAL, reason, attachment_paths=[path])
            self.assertEqual(ctrl.active_turn, capture)
            if reason == "noise":
                self.assertTrue(await ctrl.discard_capture(capture, reason))
            else:
                await ctrl.end_utterance(capture, semantic_eou=True)
            await eventually(lambda: len(driver.calls) == index and ctrl.state == VoiceState.IDLE)
            text_turn, raw, prompt = driver.calls[-1]
            self.assertEqual((text_turn.capture_source, raw), (CaptureSource.DISCORD_TEXT, reason))
            self.assertIn(path, prompt)
            self.assertTrue(prompt.endswith(reason))

    async def test_same_channel_plain_text_preempts_grace_and_carries_attached_image(self):
        driver = FakeDriver()
        ctrl = self.make_controller(mock.AsyncMock(return_value="不应提交的临时语音"), driver)
        voice = await ctrl.begin_capture(VOICE, b"\0\0")
        await ctrl.submit_text(CASUAL, "附图", attachment_paths=["image.png"])
        await ctrl.end_utterance(voice, semantic_eou=True, commit_delay_ms=60000)
        active = ctrl._active
        await active.asr
        text = await ctrl.submit_text(CASUAL, "手动发出的纯文字")
        await eventually(lambda: len(driver.calls) == 1)
        self.assertTrue(active.commit_task.cancelled())
        self.assertIsNone(active.pending_transcript)
        self.assertEqual(driver.calls[0][:2], (text, "手动发出的纯文字"))
        self.assertIn("image.png", driver.calls[0][2])
        self.assertNotIn("不应提交的临时语音", driver.calls[0][2])

    async def test_thinking_merges_voice_and_attachment_in_both_orders(self):
        hold = asyncio.Event()
        asr = mock.AsyncMock(side_effect=["最初的语音问题", "图发完后的口头追问"])
        driver = FakeDriver([hold], [hold], [])
        ctrl = self.make_controller(asr, driver)
        voice = await self.voice_turn()
        await eventually(lambda: len(driver.calls) == 1)
        path = r"X:\Example\diagram.png"
        text = f"[用户通过 Discord 发送了本地附件，可用 read_file 查看：{path}]\n相关的图片"
        attachment = await ctrl.submit_text(CASUAL, text, has_attachments=True, attachment_paths=[path])
        await eventually(lambda: len(driver.calls) == 2)
        self.assertIn("最初的语音问题", driver.calls[-1][2])
        self.assertIn("相关的图片", driver.calls[-1][2])
        self.assertEqual(driver.calls[-1][2].count(path), 1)

        followup = await ctrl.speech_onset(attachment, VOICE, b"\0\0")
        await ctrl.end_utterance(followup, semantic_eou=True)
        await eventually(lambda: len(driver.calls) == 3)
        self.assertEqual(driver.interrupted, [voice.turn_id, attachment.turn_id])
        _, raw, prompt = driver.calls[-1]
        self.assertEqual(raw, "图发完后的口头追问")
        self.assertIn("最初的语音问题", prompt)
        self.assertIn("相关的图片", prompt)
        self.assertEqual(prompt.count(path), 1)
        self.assertTrue(prompt.endswith(raw))

    async def test_other_channel_text_waits_for_recording_and_dispatches_in_order(self):
        casual, engineering = FakeDriver(["语音回复。"]), FakeDriver([], [])
        ctrl = self.make_controller(mock.AsyncMock(return_value="原频道语音"), casual, engineering)
        turn = await ctrl.begin_capture(VOICE, b"\0\0")
        self.assertIsNone(await ctrl.submit_text(ENGINEERING, "跨频道第一条"))
        await ctrl.end_utterance(turn, semantic_eou=True, commit_delay_ms=60000)
        await ctrl._active.asr
        self.assertIsNone(await ctrl.submit_text(ENGINEERING, "跨频道第二条"))
        self.assertEqual(ctrl.active_turn, turn)
        self.assertEqual(ctrl.state, VoiceState.FINALIZING_ASR)
        self.assertFalse(engineering.calls)

        reopened = await ctrl.speech_onset(turn, VOICE, b"\0\0")
        await ctrl.end_utterance(reopened, semantic_eou=True)
        await self.wait_drain(reopened)
        self.assertFalse(engineering.calls)
        await self.event(reopened, EventKind.PLAYBACK_DONE)
        await eventually(lambda: len(engineering.calls) == 2)
        self.assertEqual([call[1] for call in engineering.calls], ["跨频道第一条", "跨频道第二条"])
        self.assertFalse(casual.interrupted)
        self.assertNotIn(("stop", reopened), self.output.calls)

    async def test_three_bucket_cursor_speed_guard_actual_bounds_and_prompt(self):
        cursor = PlaybackCursor(speed=2, guard_ms=100)
        for text in ("a", "b", "c"):
            piece = cursor.register(SpeechPiece(text))
            cursor.record(replace(piece, start_byte=piece.index * 48_000, end_byte=(piece.index + 1) * 48_000))
        cursor.output_bounds(0, 0, 420)
        cursor.advance(525)
        self.assertEqual((cursor.snapshot().confirmed_spoken, cursor.snapshot().possibly_heard,
                          cursor.snapshot().unspoken_tail), ("a", "b", "c"))
        cursor.advance(525, uncertain=True)
        self.assertEqual(cursor.snapshot().confirmed_spoken, "")
        self.assertTrue(cursor.snapshot().uncertain)

        casual = FakeDriver(["完全听见。\n~~~\n~~~\n刚听到一部分。\n~~~\n~~~\n还没来得及播。"], [])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["第一轮", "[叹气] 用户插话"]),
                                    casual, playback_speed=2, discord_guard_ms=100)
        old = await self.voice_turn()
        await self.wait_drain(old)
        await ctrl.select_profile("engineering")
        await self.event(old, EventKind.PLAYBACK_CURSOR, position_ms=720)
        new = await ctrl.speech_onset(old, VOICE, b"\x00\x00")
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertIn(("stop", old), self.output.calls)
        self.assertFalse(await self.event(old, EventKind.PLAYBACK_CURSOR, position_ms=5000))
        await ctrl.end_utterance(new, semantic_eou=True)
        await eventually(lambda: len(casual.calls) == 2)
        _, transcript, prompt = casual.calls[-1]
        self.assertEqual(transcript, "[叹气] 用户插话")
        self.assertIn("confirmed_spoken（已确认播出的片段）：完全听见。", prompt)
        self.assertIn("possibly_heard（可能听到或未听全的片段）：刚听到一部分。", prompt)
        self.assertIn("unspoken_tail（确定尚未播出的片段）：还没来得及播。", prompt)
        self.assertTrue(prompt.endswith(transcript))

    async def test_reclaim_spent_before_pcm_pauses_immediately_and_yields(self):
        hold = asyncio.Event()
        casual = FakeDriver(["前一句。<!-- core -->关键结论。<!-- /core -->", hold], [])
        asr = mock.AsyncMock(side_effect=["第一轮", "用户插话说完", "继续说完"])
        ctrl = self.make_controller(asr, casual)
        old = await self.voice_turn()
        await eventually(lambda: len([c for c in self.output.calls if c[0] == "pcm"]) >= 2)
        new = await ctrl.speech_onset(old, VOICE, b"\x00\x00")
        self.assertFalse(await ctrl.end_utterance(new, semantic_eou=False))
        self.assertEqual(ctrl.reclaim_attempts, 0)
        self.assertEqual(len(self.tts.streams), 1)
        spent_at_write = []
        self.output.on_write = lambda turn: spent_at_write.append((turn, ctrl.reclaim_attempts))
        await ctrl.end_utterance(new, semantic_eou=True)
        await self.wait_drain(new)
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)
        self.assertEqual(spent_at_write, [(new, 1)])
        self.assertEqual(self.tts.streams[-1][1].text, "关键结论。")
        self.assertTrue(await ctrl.hold_turn(new))
        self.assertEqual(self.output.calls[-1], ("pause", new))
        self.assertTrue(await self.event(new, EventKind.PLAYBACK_DONE))
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)
        # No sink drain callback can complete this reclaim until VAD resolves.
        await ctrl.select_profile("engineering")
        reopened = await ctrl.commit_barge_in(new, VOICE, b"\x00\x00")
        self.assertEqual(reopened.profile_id, new.profile_id)
        self.assertEqual(self.output.calls[-1], ("stop", new))
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl.reclaim_attempts, 1)
        self.assertFalse(await self.event(new, EventKind.PCM, pcm=b"\0\0"))
        await ctrl.end_utterance(reopened, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(len(self.tts.streams), 2)
        self.assertIn("关键结论。", casual.calls[-1][2])
        self.assertIn("[用户先前的插话]\n用户插话说完", casual.calls[-1][2])
        self.assertIn("[核心点拉回的播放情况]", casual.calls[-1][2])

    async def test_reclaim_false_onset_resumes_and_drain_rotates_generation(self):
        casual = FakeDriver(["<!-- core -->核心。<!-- /core -->"], ["正常接话。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["first", "second"]), casual)
        old = await self.voice_turn()
        await self.wait_drain(old)
        reclaim = await ctrl.speech_onset(old, VOICE, b"\x00\x00")
        await ctrl.end_utterance(reclaim, semantic_eou=True)
        await self.wait_drain(reclaim)
        self.assertTrue(await ctrl.hold_turn(reclaim))
        await self.event(reclaim, EventKind.PLAYBACK_DONE)
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)
        self.assertTrue(await ctrl.release_hold(reclaim))
        reply = ctrl.active_turn
        self.assertEqual(reclaim.turn_id, reply.turn_id)
        self.assertGreater(reply.playback_gen_id, reclaim.playback_gen_id)
        self.assertIn(("resume", reclaim), self.output.calls)
        self.assertFalse(await self.event(reclaim, EventKind.STOP))
        await self.wait_drain(reply)
        await self.event(reply, EventKind.PLAYBACK_DONE)
        self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_session_stop_during_capture_drops_old_core_but_keeps_new_reply(self):
        driver = FakeDriver(["<!-- core -->原来的重点。<!-- /core -->"], ["新的回答。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["原问题", "新问题"]), driver)
        old = await self.voice_turn()
        await self.wait_drain(old)
        capture = await ctrl.speech_onset(old, VOICE, bytes(640))
        await ctrl.stop_session_output("mute")
        self.assertTrue(await ctrl.end_utterance(capture, semantic_eou=True))
        await self.finish_playback(capture)
        self.assertEqual([piece.text for _, piece in self.tts.pieces], ["原来的重点。", "新的回答。"])
        self.assertIn("原来的重点。", driver.calls[-1][2])

    async def test_reclaim_preserves_order_direction_and_pending_core_pieces(self):
        heard = "已经完整听到。"
        registered = ["只听了一半。", "还有一层意思。", "这里得说具体。", "这点容易忽略。", "还有最后一段。"]
        pending = "还在流式解析的核心内容"
        raw = "".join(f"<!-- core -->{text}<!-- /core -->" for text in (heard, *registered))
        raw += f"<!-- voice-direction: 句尾放轻。 --><!-- core -->{pending}"
        casual = FakeDriver([raw, asyncio.Event()], [])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["第一轮", "用户插话"]), casual,
                                    tts_protocol=lambda: BREEZE_PROTOCOL)
        old = await self.voice_turn()
        await eventually(lambda: len(self.tts.pieces) == len(registered) + 1)
        self.assertEqual([piece.text for _, piece in self.tts.pieces], [heard, *registered])
        await self.event(old, EventKind.PLAYBACK_CURSOR, position_ms=1500)

        reclaim = await ctrl.speech_onset(old, VOICE, b"\x00\x00")
        self.assertTrue(await ctrl.end_utterance(reclaim, semantic_eou=True))
        await self.wait_drain(reclaim)
        self.assertEqual(ctrl.state, VoiceState.RECLAIMING)
        self.assertEqual([piece for turn, piece in self.tts.pieces if turn == reclaim], [
            SpeechPiece(text, core_point=True, index=index, direction=CHAT_DELIVERY)
            for index, text in enumerate((*registered, pending))
        ])
        self.assertEqual(self.tts.streams[-1][2], CHAT_DELIVERY)

    async def test_late_pcm_waiting_for_sink_space_is_refenced(self):
        hold = asyncio.Event()
        ctrl = self.make_controller(mock.AsyncMock(return_value="用户"), FakeDriver([hold]))
        old = await self.voice_turn()
        await eventually(lambda: ctrl.state == VoiceState.THINKING)
        self.output.writable.clear()
        late = asyncio.create_task(self.event(old, EventKind.PCM, pcm=b"\0\0"))
        await asyncio.sleep(0)
        await ctrl.speech_onset(old, VOICE)
        self.output.writable.set()
        self.assertFalse(await late)
        self.assertFalse(any(call[0] == "pcm" for call in self.output.calls))

    async def test_thinking_hold_fences_first_pcm_already_waiting_for_sink(self):
        driver_gate = asyncio.Event()
        ctrl = self.make_controller(mock.AsyncMock(return_value="用户"), FakeDriver([driver_gate]))
        turn = await self.voice_turn()
        await eventually(lambda: ctrl.state == VoiceState.THINKING)
        self.output.writable.clear()
        pcm = asyncio.create_task(self.event(turn, EventKind.PCM, pcm=b"\x01\x02"))
        await asyncio.sleep(0)
        self.assertTrue(await ctrl.hold_turn(turn))
        self.assertFalse(await ctrl.hold_turn(turn))
        self.output.writable.set()
        await asyncio.sleep(0)
        self.assertFalse(pcm.done())
        self.assertEqual(ctrl.state, VoiceState.THINKING)
        self.assertTrue(await ctrl.release_hold(turn))
        self.assertTrue(await asyncio.wait_for(pcm, 1))
        self.assertEqual(self.output.calls[-3:], [
            ("pause", turn), ("resume", turn), ("pcm", turn, b"\x01\x02"),
        ])

    async def test_held_playback_done_can_commit_without_starting_deferred_text(self):
        ctrl = self.make_controller(mock.AsyncMock(return_value="用户"), FakeDriver(["旧回复。"]))
        old = await self.voice_turn()
        await self.wait_drain(old)
        self.assertTrue(await ctrl.hold_turn(old))
        self.assertIsNone(await ctrl.submit_text(ENGINEERING, "稍后再答"))
        self.assertTrue(await self.event(old, EventKind.PLAYBACK_DONE))
        self.assertEqual(ctrl.active_turn, old)
        new = await ctrl.commit_barge_in(old, VOICE, b"\x11\x22")
        self.assertEqual(ctrl.active_turn, new)
        self.assertEqual(ctrl.state, VoiceState.LISTENING)
        self.assertEqual(ctrl._active.audio, b"\x11\x22")
        self.assertIsNone(ctrl._active.interruption)
        self.assertNotIn(("stop", old), self.output.calls)
        self.assertEqual(len(ctrl._deferred_texts), 1)

    async def test_hold_watchdog_releases_finished_text_without_audio(self):
        driver_gate = asyncio.Event()
        ctrl = self.make_controller(mock.AsyncMock(), FakeDriver([driver_gate, "文字回复。"]))
        old = await ctrl.submit_text(CASUAL, "文字问题")
        self.assertEqual(ctrl.interaction_seq, 1)
        with mock.patch("voice.controller.HOLD_WATCHDOG_S", 0.05):
            self.assertTrue(await ctrl.hold_turn(old))
            watchdog = ctrl._active.hold_watchdog
            driver_gate.set()
            await asyncio.wait_for(ctrl._active.llm, 1)
            self.assertTrue(ctrl.is_held(old))
            self.assertEqual(ctrl.active_turn, old)
            await asyncio.wait_for(watchdog, 1)
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertIn(("resume", old), self.output.calls)
        self.assertFalse(await ctrl.release_hold(old))

    async def test_stopped_audio_does_not_count_as_delivery_while_llm_is_running(self):
        gate = asyncio.Event()
        driver = FakeDriver(["正在说。" * 24, gate])
        ctrl = self.make_controller(mock.AsyncMock(), driver, text_sink=lambda: PlaybackSink.DISCORD)
        old = await ctrl.submit_text(CASUAL, "原问题")
        await eventually(lambda: ctrl.state == VoiceState.SPEAKING)
        self.assertTrue(await ctrl.hold_turn(old))
        watch = ctrl._active.hold_watchdog
        self.assertTrue(await ctrl.stop_discord_audio(old, "test"))
        await asyncio.gather(watch, return_exceptions=True)
        self.assertTrue(watch.cancelled())
        self.assertFalse(ctrl.is_held(old))
        self.assertFalse(ctrl._active.finished_text)
        new = await ctrl.commit_barge_in(old, VOICE, bytes(2))
        self.assertEqual(ctrl.active_turn, new)
        self.assertIn(("stop", old), self.output.calls)
        await eventually(lambda: old.turn_id in driver.interrupted)

    async def finish_playback(self, turn):
        await self.wait_drain(turn)
        await self.event(turn, EventKind.PLAYBACK_DONE)
        await eventually(lambda: self.ctrl.state == VoiceState.IDLE)

    def voice_control_controller(self, transcript, *, control, old=None, new=None, **options):
        old = old or FakeDriver(["旧模型回答。"])
        new = new or FakeDriver(["新模型回答。"])
        current = {"driver": old}

        async def apply(turn, command):
            result = await control(turn, command, current, new)
            return result

        ctrl = self.make_controller(
            mock.AsyncMock(return_value=transcript), old,
            driver_for_profile=lambda pid: current["driver"] if pid == "casual" else options.get("eng", old),
            voice_control=apply,
        )
        return ctrl, old, new

    async def test_spoken_switch_applies_before_the_remainder_is_answered(self):
        order = []

        async def control(turn, command, current, new):
            order.append(("apply", dict(command.settings_patch), command.remainder))
            await asyncio.sleep(0.02)
            current["driver"] = new
            order.append("applied")
            return VoiceControlResult("已切到 Claude Opus 5.5。")

        ctrl, old, new = self.voice_control_controller("[认真] 切到 Opus 5.5，帮我想这个。", control=control)
        turn = await self.voice_turn(PC)
        # The driver is bound when capture starts, but the reply must come from the new one.
        self.assertIs(ctrl._active.driver, old)
        await eventually(lambda: bool(new.calls))
        self.assertFalse(old.calls)
        self.assertEqual(order[0], ("apply", {"provider": "claude", "model": "claude-opus-5-5"}, "[认真] 帮我想这个。"))
        self.assertEqual(order[1], "applied")
        self.assertEqual(new.calls[0][0], turn)
        self.assertEqual(new.calls[0][1], "[认真] 帮我想这个。")
        self.assertNotIn(("text", turn, "已切到 Claude Opus 5.5。", True), self.output.calls)
        await self.finish_playback(turn)

    async def test_pure_spoken_command_acknowledges_only_after_it_is_in_effect(self):
        gate = asyncio.Event()
        applied = []

        async def control(turn, command, current, new):
            await gate.wait()
            applied.append(dict(command.settings_patch))
            return VoiceControlResult("已切到低思考快速模式。")

        ctrl, old, new = self.voice_control_controller("切回第一次考。", control=control)
        turn = await self.voice_turn(PC)
        await eventually(lambda: ctrl.state == VoiceState.THINKING and ctrl._active.llm is not None)
        await asyncio.sleep(0.02)
        self.assertFalse(any(call[0] == "text" and call[1] == turn for call in self.output.calls
                             if call[2] != "切回第一次考。"))
        self.assertFalse(ctrl._active.can_coalesce)
        gate.set()
        await eventually(lambda: ("text", turn, "已切到低思考快速模式。", True) in self.output.calls)
        await self.finish_playback(turn)
        self.assertEqual(applied, [{"effort": "low"}])
        self.assertFalse(old.calls or new.calls)
        self.assertEqual(len(self.tts.pieces), 1)
        self.assertEqual(self.tts.pieces[0][1].text, "已切到低思考快速模式。")

    async def test_session_stop_keeps_pending_voice_command_and_silences_late_ack(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def control(turn, command, current, new):
            started.set()
            await finish.wait()
            self.ctrl.settle_control(turn)
            return VoiceControlResult("已应用。")

        ctrl, old, new = self.voice_control_controller("切回第一次考。", control=control)
        turn = await self.voice_turn()
        await asyncio.wait_for(started.wait(), 2)
        await ctrl.stop_session_output("mute")
        finish.set()
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertIn(("text", turn, "已应用。", True), self.output.calls)
        self.assertFalse(self.tts.streams or old.calls or new.calls)

    async def test_ordinary_sentences_are_sent_unchanged_without_any_settings_change(self):
        for text in ("我已经给 cloud 充了个会员", "我觉得 Opus 5.5 审美很好。", "这是我第一次考驾照",
                     "那个 opnsense 路由器", "换 cloud，然后帮我查一下备份"):
            with self.subTest(text=text):
                calls = []

                async def control(turn, command, current, new):
                    calls.append(command)
                    return VoiceControlResult("不应该发生。")

                ctrl, old, new = self.voice_control_controller(text, control=control)
                turn = await self.voice_turn(PC)
                await eventually(lambda: bool(old.calls))
                self.assertEqual(old.calls[0][1], text)
                self.assertFalse(calls)
                self.assertFalse(new.calls)
                await self.finish_playback(turn)

    async def test_failed_switch_still_answers_the_remainder_and_reports_pure_failures(self):
        async def broken(turn, command, current, new):
            raise ValueError("Provider unavailable")

        ctrl, old, new = self.voice_control_controller("切到 Opus 5.5，帮我想这个。", control=broken)
        await self.voice_turn(PC)
        await eventually(lambda: bool(old.calls))
        self.assertEqual(old.calls[0][1], "帮我想这个。")

        ctrl, old, new = self.voice_control_controller("切到 Opus 5.5。", control=broken)
        turn = await self.voice_turn(PC)
        await eventually(lambda: any(call[0] == "error" for call in self.output.calls))
        error = next(call for call in self.output.calls if call[0] == "error")
        self.assertEqual(error[1], turn)
        self.assertIn("Provider unavailable", error[2])
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertFalse(old.calls)

    async def test_spoken_profile_switch_rebinds_the_turn_envelope_and_driver(self):
        eng = FakeDriver(["技术回答。"])

        async def control(turn, command, current, new):
            current["driver"] = new
            return VoiceControlResult("", "engineering")

        ctrl, old, new = self.voice_control_controller(
            "切到技术讨论，帮我看看这个。", control=control, eng=eng,
        )
        turn = await self.voice_turn(PC)
        await eventually(lambda: bool(eng.calls) or bool(new.calls))
        calls = eng.calls or new.calls
        bound = calls[0][0]
        self.assertEqual((bound.profile_id, bound.discord_channel_id), ("engineering", ENGINEERING))
        self.assertEqual((bound.turn_id, bound.playback_gen_id), (turn.turn_id, turn.playback_gen_id))
        self.assertEqual(calls[0][1], "帮我看看这个。")

    async def test_stop_during_a_pending_switch_cancels_the_reply(self):
        gate, finished = asyncio.Event(), asyncio.Event()

        async def control(turn, command, current, new):
            try:
                await gate.wait()
            finally:
                finished.set()
            return VoiceControlResult("好。")

        ctrl, old, new = self.voice_control_controller("切到低思考。", control=control)
        await self.voice_turn(PC)
        await eventually(lambda: ctrl.state == VoiceState.THINKING)
        self.assertTrue(await ctrl.stop())
        await asyncio.sleep(0.02)
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertTrue(finished.is_set())
        gate.set()
        await asyncio.sleep(0.02)
        self.assertEqual(ctrl.state, VoiceState.IDLE)
        self.assertFalse(old.calls or new.calls)

    async def test_muting_before_interruption_skips_core_and_answers_in_text(self):
        enabled = True
        agent = FakeDriver(["<!-- core -->重点。<!-- /core -->"], ["已恢复。"])
        ctrl = self.make_controller(mock.AsyncMock(side_effect=["first", "second"]),
                                    agent, speech_available=lambda: enabled)
        old = await self.voice_turn()
        await self.wait_drain(old)
        enabled = False
        new = await ctrl.speech_onset(old, VOICE, bytes(2))
        await ctrl.end_utterance(new, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertEqual(len(self.tts.streams), 1)
        self.assertEqual(agent.calls[-1][1], "second")

    async def test_early_audio_eof_releases_backpressure_and_next_reply(self):
        driver = FakeDriver(["<!-- core -->测试。<!-- /core -->" * 30], ["第二次。"])
        ctrl = self.make_controller(mock.AsyncMock(), driver)
        good = self.tts.stream_turn

        async def broken(turn, *args, **kwargs):
            yield StreamEvent.for_turn(turn, EventKind.QUEUED)

        self.tts.stream_turn = broken
        old = await ctrl.submit_desktop("读一长段")
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertTrue(any(call[:2] == ("error", old) for call in self.output.calls))
        self.tts.stream_turn = good
        new = await ctrl.submit_desktop("新问题")
        await self.wait_drain(new)
        self.assertTrue(await self.event(new, EventKind.PLAYBACK_DONE))
        self.assertEqual(ctrl.state, VoiceState.IDLE)

    async def test_nested_reset_and_desktop_timeout_never_send(self):
        agent = FakeDriver()
        ctrl = self.make_controller(mock.AsyncMock(return_value="晚到的文字"), agent)
        async with ctrl.reset_session_context("casual", stop_active=True):
            async with ctrl.reset_session_context("casual", stop_active=True):
                pass
            with self.assertRaisesRegex(ValueError, "reset"):
                await ctrl.submit_text(CASUAL, "仍在重开")
        self.output.hold_desktop_transcript = mock.Mock()
        turn = await ctrl.begin_capture(PC, bytes(2))
        await ctrl.end_utterance(turn, semantic_eou=True, capture_limit=True)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.output.hold_desktop_transcript.assert_called_once_with(turn, "晚到的文字")
        self.assertFalse(agent.calls)

    async def test_early_done_does_not_leave_blocked_producer(self):
        agent = FakeDriver(["<!-- core -->长文本。<!-- /core -->" * 30], ["新消息。"])
        ctrl = self.make_controller(mock.AsyncMock(), agent)
        normal = self.tts.stream_turn

        async def truncated(turn, first, rest, **kwargs):
            yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

        self.tts.stream_turn = truncated
        old = await ctrl.submit_desktop("测试提前结束")
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertTrue(any(call[:2] == ("error", old) for call in self.output.calls))
        self.tts.stream_turn = normal
        new = await ctrl.submit_desktop("再来")
        await self.wait_drain(new)
        self.assertTrue(await self.event(new, EventKind.PLAYBACK_DONE))

    async def test_disabling_speech_during_capture_keeps_text(self):
        enabled = True
        ctrl = self.make_controller(mock.AsyncMock(return_value="问题"), FakeDriver(["答案。"]),
                                    speech_available=lambda: enabled)
        turn = await ctrl.begin_capture(VOICE, bytes(320))
        enabled = False
        await ctrl.end_utterance(turn, semantic_eou=True)
        await eventually(lambda: ctrl.state == VoiceState.IDLE)
        self.assertFalse(self.tts.streams)
        self.assertTrue(any(c[:3] == ("text", turn, "答案。") for c in self.output.calls))
