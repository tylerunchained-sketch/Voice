"""One recognition result, every consumer. All adapters terminate inside this process."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from test_channel import Transport, request
from test_dictation import MAIN, SIDE, DRAFT, BROWSER
from test_long_form_asr import speech_pcm
from turn_fixtures import FakeDriver, FakeTTS, RecordingOutput, SessionController, VOICE, eventually
from voice.breeze import Breeze
from voice.capture import recognize
from voice.desktop import VoicePanel
from voice.dictation import Dictation
from voice.engines import Engines
from voice.models import CHAT_TONES, VoiceState
from voice.runtime import Runtime
from voice.t3_integration import BeforeSend, CLI, Target
from voice.voice_protocol import CONTINUOUS_DELIVERY_CONTEXT, VoiceControlResult

SEGMENTS = [("低声", "请保留 [INFO] 和 items[0]，"), ("轻笑", "我知道了。")]
PCM = speech_pcm(16000)
PLAIN = "请保留 [INFO] 和 items[0]，我知道了。"
TAGGED = "[低声] 请保留 [INFO] 和 items[0]， [轻笑] 我知道了。"


class Recognizer:
    def transcribe_chunk(self, audio, context):
        if audio != PCM:
            raise AssertionError("unexpected audio")
        return SEGMENTS


class Agent:
    def __init__(self):
        self.received = []

    async def stream_turn(self, turn, user_input, *, prompt):
        self.received.append((user_input, prompt))
        for delta in ("<!-- ton", "e: 忍笑 2 -->你还真信了？<!-- c", "ue: [调侃笑] -->我就随口一说。"):
            yield delta


class Routes(unittest.IsolatedAsyncioTestCase):
    async def test_same_recognition_to_main_side_draft_plain_retry_and_copy(self):
        async def frames():
            yield PCM

        bank = Engines()
        self.addAsyncCleanup(bank.close)
        text = await recognize(bank, Recognizer(), frames(), self.fail)
        self.assertEqual(text, PLAIN)
        for target in (MAIN, SIDE, DRAFT, BROWSER):
            insert, client = Mock(), Mock()
            client.send.side_effect = [BeforeSend("not started"), "queued"]
            delivery = Dictation(target, direct=True, cli=client, focus=lambda _: target,
                                 environment=lambda: "local", insert=insert)
            receipt = delivery.deliver(text, target)
            if target == MAIN:
                self.assertTrue(receipt.retryable)
                self.assertEqual(delivery.retry().status, "sent")
                self.assertEqual(client.send.call_args_list, [call(Target(None, "test"), PLAIN)] * 2)
                insert.assert_not_called()
            else:
                self.assertEqual(receipt.status, "inserted")
                client.send.assert_not_called()
                insert.assert_called_once_with(PLAIN, target.hwnd)

        with tempfile.TemporaryDirectory() as temp:
            sink = Path(temp) / "recipient.py"
            sink.write_text(
                'import json,sys\n'
                'assert sys.argv[1:] == ["thread", "send", "--json", "test", "-"]\n'
                f'assert sys.stdin.buffer.read() == {PLAIN.encode("utf8")!r}\n'
                'print(json.dumps({"delivery":"queued","threadId":"test","runId":"fixture"}))\n',
                encoding="utf8")
            delivery = Dictation(MAIN, direct=True, cli=CLI(command_prefix=[sys.executable, str(sink)]),
                                 focus=lambda _: MAIN, environment=lambda: "local", insert=self.fail)
            self.assertEqual(delivery.deliver(text, MAIN).status, "sent")
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as temp, patch("voice.desktop.QApplication.clipboard") as clipboard:
            settings = QSettings(str(Path(temp) / "panel.ini"), QSettings.Format.IniFormat)
            panel = VoicePanel(settings)
            try:
                panel._dictation_update(text, "已保留转录", False)
                panel.copy.click()
                clipboard.return_value.setText.assert_called_once_with(PLAIN)
            finally:
                panel.shutdown()
                panel.close()
                app.processEvents()

    async def test_real_channel_controller_and_breeze_wire(self):
        sent, observed, events = [], [], []
        bridge = Transport()
        bridge.voice_enabled = bridge.echo = bridge.partial_replies = True
        runtime, agent = Runtime(events.append), Agent()

        async def websocket(socket):
            await socket.send(json.dumps(dict(type="ready", sample_rate=24000, format="s16le")))
            with suppress(ConnectionClosed):
                async for raw in socket:
                    item = json.loads(raw)
                    observed.append(item)
                    if item["type"] == "start":
                        await socket.send(json.dumps(dict(type="started", voice_id=item["voice_id"])))
                    elif item["type"] == "flush":
                        await socket.send(json.dumps(dict(type="speaking", text=item["text"])))
                        await socket.send(b"\x01\x20" * 4800)
                    elif item["type"] == "end":
                        await socket.send('{"type":"done"}')

        async with serve(websocket, "127.0.0.1", 0) as listener:
            params = request()
            params.update(asr=dict(name="test"), tts=dict(name="breeze", options=dict(
                external=True, ws_port=listener.sockets[0].getsockname()[1], ref_audio="test.wav",
                ref_text="录音参考", cfg_scale=1.08, temperature=0.71, top_k=37, top_p=0.95, seed=42)))
            options = dict(channel=bridge, tts=Breeze(), asr=Recognizer(), agent=agent)
            with (patch("voice.plugins.load", side_effect=lambda kind, name: options[kind]),
                  patch("voice.conversation.Conversation._start_frontend", new=AsyncMock()),
                  patch("voice.breeze_client.BreezeTTSClient.start"),
                  patch("voice.breeze_client.BreezeTTSClient.ensure_voice", return_value="actual-ref") as register):
                try:
                    await runtime.receive(params)
                    await eventually(lambda: runtime.bridge and runtime.bridge._controllable)
                    ctrl = runtime.bridge.controller
                    turn = await ctrl.begin_capture(VOICE, PCM)
                    self.assertTrue(await ctrl.end_utterance(turn, semantic_eou=True))
                    async with asyncio.timeout(5):
                        while not any(e["type"] == "end" for e in sent):
                            sent.append(await bridge.sent.get())
                    await bridge.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=200))
                    await eventually(lambda: ctrl.state == VoiceState.IDLE)
                    register.assert_called_with("test.wav", "录音参考")
                finally:
                    await runtime.close()
        self.assertEqual(len(agent.received), 1)
        received_input, received_prompt = agent.received[0]
        self.assertEqual(received_input, TAGGED)
        self.assertIn(CONTINUOUS_DELIVERY_CONTEXT, received_prompt)
        self.assertIn("语音输入上下文", received_prompt)
        self.assertIn("并非用户亲手输入", received_prompt)
        self.assertTrue(received_prompt.endswith("\n\n" + TAGGED))
        self.assertIn(PLAIN, [e["text"] for e in events if e["event"] == "transcript"])
        messages = [e["text"] for e in sent if e["type"] == "text"]
        self.assertEqual(messages[0], "🎙️ " + PLAIN)
        self.assertEqual(messages[-1], "你还真信了？我就随口一说。")
        for text in messages:
            for private in ("[低声]", "[轻笑]", "语音输入上下文", "tone:", "cue:", "[笑]", "<!--"):
                self.assertNotIn(private, text)
        start = next(e for e in observed if e["type"] == "start")
        self.assertEqual(start["instruction"], CHAT_TONES["忍笑"])
        self.assertEqual(start["voice_id"], "actual-ref")
        self.assertEqual((start["seed"], start["cfg_scale"], start["top_k"], start["temperature"], start["top_p"]),
                         (43, 1.08, 37, 0.71, 0.95))
        self.assertEqual([e["text"] for e in observed if e["type"] == "flush"],
                         ["你还真信了？[笑]我就随口一说。"])
        self.assertTrue(any(any(e["pcm"]) for e in sent if e["type"] == "pcm"))

    async def test_spoken_command_preserves_only_the_remainder_and_its_cues(self):
        output = RecordingOutput()
        output.publish_user_text = Mock()
        driver, control, context = FakeDriver(), AsyncMock(return_value=VoiceControlResult()), AsyncMock(return_value="")
        ctrl = SessionController(chunk_asr=AsyncMock(return_value=[
            ("认真", "切到高思考，"), ("轻声", "请保留 [INFO] 和 items[0]，"), ("轻笑", "我知道了。")]),
            drivers={"casual": driver}, tts=FakeTTS(), output=output, voice_control=control, extra_context=context)
        self.addAsyncCleanup(ctrl.close)
        turn = await ctrl.begin_capture(VOICE, PCM)
        await ctrl.end_utterance(turn, semantic_eou=True)
        await eventually(lambda: driver.calls)
        output.publish_user_text.assert_called_once_with(turn, "切到高思考，" + PLAIN)
        self.assertEqual(driver.calls[0][1], TAGGED.replace("低声", "轻声"))
        context.assert_awaited_once_with(turn, PLAIN)
        control.assert_awaited_once()
