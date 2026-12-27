"""Opt-in Windows model tests. No real input, output, channels, global hotkeys, or online model."""
import asyncio
from contextlib import aclosing
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import numpy as np
from PySide6.QtCore import QSettings

from voice.asr_chunks import format_segments
from voice.audio import read_wav, wav_bytes
from voice.breeze_protocol import BREEZE_PROTOCOL
from voice.breeze_ws import ClientConnection
from voice.capture import recognize
from voice.dictation import Dictation
from voice.engines import Speech
from voice.environment import KEYS
from voice.models import CHAT_TONES, CaptureSource, EventKind, PlaybackSink, TurnEnvelope, VoiceState
from voice.preferences import specification
from voice.runtime import Runtime
from voice.t3_integration import CLI
from voice.voice_protocol import VoiceProtocolParser

from test_dictation import BROWSER, DRAFT, MAIN, SIDE
from turn_fixtures import eventually


def parts(cue):
    text = f"<!-- tone: 忍笑 2 -->今天阳光真好。<!-- cue: [{cue}] -->我们一起去海边散步。"
    parser = VoiceProtocolParser(protocol=BREEZE_PROTOCOL)
    deltas = [parser.feed(text[i:i + 3]) for i in range(0, len(text), 3)]
    deltas.append(parser.finish())
    return "".join(d.visible for d in deltas), [p for d in deltas for p in d.pieces]


@unittest.skipUnless(os.environ.get("VOICE_TEST_SPEECH_PAIR") and os.environ.get("VOICE_TEST_CODEX"),
                     "set VOICE_TEST_SPEECH_PAIR and VOICE_TEST_CODEX for the local accelerated model test")
class LocalPair(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        source = Path(os.environ["VOICE_TEST_SPEECH_PAIR"]).resolve(strict=True)
        self.exe = str(Path(os.environ["VOICE_TEST_CODEX"]).resolve(strict=True))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = QSettings(str(source), QSettings.Format.IniFormat)
        config.setFallbacksEnabled(False)
        self.asr = specification(config, "asr", "omni_30b")
        self.tts = specification(config, "tts", "breeze")
        self.assertFalse(self.tts["options"].get("external"))
        self.assertTrue(self.tts["options"].get("ref_audio") and self.tts["options"].get("ref_text"))
        for spec in (self.asr, self.tts):
            # Work in an isolated executable directory even if the installation normally logs to its cwd.
            path = Path(spec["options"]["executable"])
            self.assertTrue(path.is_absolute() and path.is_file())
            folder = self.home / spec["name"]
            folder.mkdir()
            for file in path.parent.iterdir():
                if file == path or file.suffix.lower() == ".dll":
                    shutil.copyfile(file, folder / file.name)
            spec["options"]["executable"] = str(folder / path.name)
        self.enterContext(patch.dict(os.environ, {key: str(self.home) for key in (
            "HOME", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "USERPROFILE")}))
        for key in KEYS:
            os.environ.pop(key, None)
        self.runtime = Runtime(lambda event: None)
        self.runtime.volume, self.runtime.speed = .70, 1.15
        self.addAsyncCleanup(self.runtime.close)
        self.bank = self.runtime.bank
        async with asyncio.TaskGroup() as warm:
            a = warm.create_task(self.bank.get("asr", self.asr))
            b = warm.create_task(self.bank.get("tts", self.tts))
        self.recognizer, self.speaker = a.result(), b.result()
        self.assertTrue(self.speaker.ws)
        self.speech = Speech(self.bank, self.speaker, lambda: self.runtime.speed)
        self.addAsyncCleanup(self.speech.close)
        self.wire = []
        send = ClientConnection.send

        async def observe(socket, value, *args, **kwargs):
            if isinstance(value, str):
                event = json.loads(value)
                if event["type"] == "start":
                    self.assertTrue(event["voice_id"] and event["voice_id"] == self.speaker.ws.voice_id)
                    for name in ("cfg_scale", "temperature", "top_k", "top_p"):
                        self.assertEqual(event[name], self.tts["options"][name])
                self.wire.append({k: event[k] for k in ("type", "instruction", "seed", "text") if k in event})
            return await send(socket, value, *args, **kwargs)

        self.enterContext(patch.object(ClientConnection, "send", new=observe))

    async def generate(self, index, cue, *, interrupt=False):
        async def rest():
            if interrupt:
                yield parts("长叹")[1][0]

        turn = TurnEnvelope("sample-" + str(index), index, CaptureSource.DESKTOP_TEXT, "local", "", PlaybackSink.PC)
        visible, (first,) = parts(cue)
        self.assertEqual(visible, "今天阳光真好。我们一起去海边散步。")
        self.wire.clear()
        audio = bytearray()
        done = False
        boundaries = []
        events = self.speech.stream_turn(turn, first, rest(), direction=first.direction)
        async with asyncio.timeout(120), aclosing(events):
            async for e in events:
                if e.kind == EventKind.PCM:
                    if interrupt:
                        self.assertFalse(audio)
                        self.assertTrue(await self.speech.cancel_and_retire(index))
                    audio.extend(e.pcm)
                elif e.kind == EventKind.PIECE_DONE:
                    boundaries.append((e.piece.start_byte, e.piece.end_byte))
                elif e.kind == EventKind.TTS_DONE:
                    done = True
        self.assertTrue(audio)
        self.assertIs(done, not interrupt)
        self.assertEqual(self.wire[0]["instruction"], CHAT_TONES["忍笑"])
        self.assertEqual(self.wire[0]["seed"], 43 if cue in ("调侃笑", "长叹") else 42)
        if not interrupt:
            self.assertEqual(boundaries, [(0, len(audio))])
            self.assertEqual([e["text"] for e in self.wire if e["type"] == "flush"], [first.text])
        return read_wav(wav_bytes(audio, 24000))

    async def test_channel_to_speech_with_a_local_codex_service_and_a_verified_dictation_sink(self):
        await self.generate(1, "笑", interrupt=True)
        waveforms = {}
        for index, cue in enumerate(("笑", "调侃笑", "叹气", "短叹", "长叹"), 2):
            pcm = waveforms[cue] = await self.generate(index, cue)
            segments = await self.bank.decode(self.recognizer, pcm)
            plain = format_segments(segments, include_cues=False)
            self.assertTrue("阳光" in plain and "散步" in plain)
        self.assertTrue(waveforms["笑"] != waveforms["调侃笑"])
        self.assertTrue(waveforms["短叹"] != waveforms["长叹"])
        # Use a single real recognition across both consumers. Independent Omni calls
        # can assign different emotion labels and punctuation even for identical PCM.
        pcm = waveforms["调侃笑"]
        transcribe = self.recognizer.transcribe_chunk
        result = await transcribe(pcm, "")
        consumers = []

        async def same_recognition(data, context):
            if data == pcm:
                consumers.append(context)
                return result.copy()
            return await transcribe(data, context)

        with patch.object(self.recognizer, "transcribe_chunk", new=same_recognition):
            await self.route(pcm, result)
        self.assertEqual(len(consumers), 2)

    async def route(self, pcm, segments):
        tagged, plain = format_segments(segments), format_segments(segments, include_cues=False)
        self.assertTrue(tagged != plain, "This run did not produce any ASR cues")

        async def samples():
            yield pcm

        typed = await recognize(self.bank, self.recognizer, samples(), lambda text: None)
        self.assertTrue(typed == plain)
        sink = self.home / "receiver.py"
        sink.write_text(
            'import sys,json\n'
            'assert sys.argv[1:] == ["thread","send","--json","test","-"]\n'
            f'assert sys.stdin.buffer.read() == {plain.encode("utf8")!r}\n'
            'print(json.dumps({"delivery":"queued","threadId":"test","runId":"fixture"}))\n',
            encoding="utf8")
        for target in (MAIN, SIDE, DRAFT, BROWSER):
            inserted = []
            delivery = Dictation(target, direct=True, cli=CLI(command_prefix=[sys.executable, str(sink)]),
                                 focus=lambda _: target, environment=lambda: "local",
                                 insert=lambda text, window: inserted.append(text))
            self.assertEqual(delivery.deliver(typed, target).status, "sent" if target == MAIN else "inserted")
            self.assertEqual(inserted, [] if target == MAIN else [plain])
        await self.channel(pcm, tagged, plain)

    async def channel(self, pcm, tagged, plain):
        from companion_fixtures import DISCORD, LocalDiscord, VOICE
        from tools.check_codex import environment, script
        from voice import plugins
        from voice_companion import Companion

        class Receiver(LocalDiscord):
            def configure(self, options):
                super().configure(options)
                self.voice_enabled = self.voice_active = self.can_speak = self.echo = True

        receiver = Receiver()
        original = plugins.load

        def select(kind, name):
            if kind == "channel":
                return receiver
            if kind == "extension":
                return Companion()
            return original(kind, name)

        temp = self.home / "client"
        temp.mkdir()
        answer = "<!-- tone: 忍笑 2 -->海边风很大。<!-- cue: [调侃笑] -->记得带上外套。"
        messages, stereo = [], bytearray()
        self.wire.clear()
        with script([answer]) as (port, requests):
            cwd, home, env = environment(temp, port)
            agent = dict(provider="codex", model="gpt-5", cwd=str(cwd), executable=self.exe)
            opts = dict(directory=str(self.home / "companion"), enabled=True, name="伙伴",
                        workspace=str(cwd), codex_home=str(home), review=False)
            config = dict(id=1, action="connect", agent=dict(name="cli", options=agent),
                          channel=dict(name="discord", options=dict(DISCORD, mode="both", voice=VOICE)),
                          asr=self.asr, tts=self.tts, extensions=dict(companion=opts))
            with (patch.dict(os.environ, env, clear=True), patch("voice.plugins.load", side_effect=select),
                  patch("voice.conversation.Conversation._start_frontend", new=AsyncMock())):
                try:
                    await self.runtime.receive(config)
                    await eventually(lambda: self.runtime.bridge and self.runtime.bridge._controllable, timeout=15)
                    bridge = self.runtime.bridge
                    self.assertIs(bridge.asr, self.recognizer)
                    self.assertIs(bridge.tts, self.speaker)
                    controller = bridge.controller
                    turn = await controller.begin_capture(CaptureSource.DISCORD_VOICE, pcm)
                    self.assertTrue(await controller.end_utterance(turn, semantic_eou=True))
                    async with asyncio.timeout(50):
                        while True:
                            event = await receiver.sent.get()
                            if event["type"] == "pcm":
                                stereo.extend(event["pcm"])
                                await receiver.received.put(dict(type="cursor", gen=turn.playback_gen_id,
                                                                 ms=len(stereo)/192))
                            if event["type"] == "text":
                                messages.append(event["text"])
                                if "confirm" in event:
                                    await receiver.received.put(receiver.receipt(event))
                            if event["type"] == "end":
                                break
                    await receiver.received.put(dict(type="drained", gen=turn.playback_gen_id, ms=len(stereo)/192))
                    await eventually(lambda: controller.state == VoiceState.IDLE)
                    submitted = [part.get("text", "") for req in requests for item in req["input"]
                                 if item.get("role") == "user" for part in item["content"] if isinstance(part, dict)]
                    self.assertTrue(any(tagged in text for text in submitted))
                    self.assertEqual(messages[0], "🎙️ " + plain)
                    self.assertEqual(messages[-1], "海边风很大。记得带上外套。")
                    self.assertEqual(self.wire[0]["seed"], 43)
                    self.assertEqual(self.wire[0]["instruction"], CHAT_TONES["忍笑"])
                    self.assertEqual([e["text"] for e in self.wire if e["type"] == "flush"],
                                     ["海边风很大。[笑]记得带上外套。"])
                    frames = np.frombuffer(stereo, dtype="<i2").reshape(-1, 2)
                    self.assertTrue(np.array_equal(frames[:, 0], frames[:, 1]))
                    wav = wav_bytes(frames[:, 0].copy().tobytes(), 48000)
                    reply = format_segments(await self.bank.decode(self.recognizer, read_wav(wav)), include_cues=False)
                    self.assertTrue("海边" in reply and "外套" in reply)
                finally:
                    await self.runtime.close_bridge()
