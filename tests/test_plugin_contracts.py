"""Exercise real package discovery without network access, devices or live channels."""
import asyncio
import base64
from contextlib import aclosing
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from tools import check_plugin
from voice import plugins
from voice.audio import wav_bytes
from voice.capture import transcribe_file
from voice.channel import ChannelOutput
from voice.discord import Discord
from voice.engines import Driver, Engines, Speech
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, StreamEvent, TurnEnvelope
from voice.runtime import Runtime

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "voice_demo"
TURN = TurnEnvelope("demo", 37, CaptureSource.DESKTOP_TEXT, "demo", "channel", PlaybackSink.NONE)


async def pieces(*values):
    for index, text in enumerate(values, start=1):
        yield SpeechPiece(text, index=index)


def install_demo(target):
    # Distribution tests can use a wheel produced by the real build backend. The normal
    # test suite needs neither setuptools nor an index: stage its metadata from TOML.
    if wheel := os.environ.get("VOICE_TEST_DEMO_WHEEL"):
        subprocess.run([
            sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
            "install", "--no-deps", "--no-index", "--no-compile", "--no-cache-dir",
            "--target", str(target), str(Path(wheel).resolve(strict=True)),
        ], check=True, capture_output=True)
        return
    metadata = tomllib.loads((DEMO / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata["project"]
    dist = target / f"voice_demo_plugins-{project['version']}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: {project['name']}\nVersion: {project['version']}\n", encoding="utf-8")
    entries = []
    for group, names in project["entry-points"].items():
        entries.append(f"[{group}]")
        entries.extend(f"{key} = {value}" for key, value in names.items())
    (dist / "entry_points.txt").write_text("\n".join(entries), encoding="utf-8")
    for module in metadata["tool"]["setuptools"]["py-modules"]:
        shutil.copyfile(DEMO / f"{module}.py", target / f"{module}.py")


class DemoPackageTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        install_demo(cls.site)
        cls.enterClassContext(patch.object(sys, "path", [str(cls.site), *sys.path]))
        old = sys.modules.pop("voice_demo", None)
        if old is not None:
            cls.addClassCleanup(sys.modules.__setitem__, "voice_demo", old)
        cls.addClassCleanup(sys.modules.pop, "voice_demo", None)
        importlib.invalidate_caches()

    def setUp(self):
        self.bank = Engines()
        self.addAsyncCleanup(self.bank.close)

    def test_discovery_before_install_and_after_removal(self):
        # -S omits any copy already installed by a developer in their own environment.
        source = """
import sys
sys.path.insert(0, sys.argv[1])
from voice import plugins
def discover():
    return sorted(n for kind in plugins.BUILTINS for n in plugins.names(kind) if n.startswith('demo-'))
assert not discover()
sys.path.insert(0, sys.argv[2])
assert discover() == ['demo-count', 'demo-loopback', 'demo-piper', 'demo-zipformer']
assert 'voice_demo' not in sys.modules
plugins.load('tts', 'demo-piper')
assert 'sherpa_onnx' not in sys.modules
sys.path.pop(0)
assert not discover()
assert 'windows' in plugins.names('tts')
try:
    plugins.load('agent', 'demo-count')
except ValueError:
    pass
else:
    raise AssertionError('removed plugin still available')
"""
        subprocess.run([sys.executable, "-B", "-I", "-S", "-c", source, str(ROOT), str(self.site)], check=True)

    def test_contracts_and_settings_form(self):
        from PySide6.QtWidgets import QApplication
        from voice.preferences import OptionsDialog

        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            app = QApplication.instance() or QApplication([])
            for kind, name, method, key, value in [
                ("asr", "demo-zipformer", "transcribe_chunk", "threads", 3),
                ("tts", "demo-piper", "synthesize", "lexicon", "lexicon.txt"),
                ("agent", "demo-count", "stream_turn", "include_spaces", True),
                ("channel", "demo-loopback", "events", "sample", "Voice 123"),
            ]:
                with self.subTest(kind=kind):
                    report = check_plugin.check_contract(kind, name)
                    self.assertEqual(report["methods"][0], method)
                    self.assertIn(key, report["fields"])
                    schema = plugins.describe(kind, name)
                    dialog = OptionsDialog(None, kind, name, {key: value}, schema=schema)
                    try:
                        self.assertTrue(dialog.save.isEnabled())
                        self.assertEqual(dialog.options()[key], value)
                    finally:
                        dialog.close()
            app.processEvents()

    def test_panel_and_worker_exchange_only_local_text(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from voice.desktop import VoicePanel
        from voice.preferences import option_key

        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(self.site)):
            app = QApplication.instance() or QApplication([])
            settings = QSettings(str(self.site / "demo.ini"), QSettings.Format.IniFormat)
            engines = dict(asr="demo-zipformer", tts="demo-piper", agent="demo-count", channel="demo-loopback")
            for kind, name in engines.items():
                settings.setValue(kind, name)
            settings.setValue("muted", True)
            settings.setValue(option_key("channel", engines["channel"]), json.dumps({"sample": "Voice 123"}))
            panel = VoicePanel(settings)

            def wait_for(condition):
                deadline = time.monotonic() + 10
                while not condition():
                    app.processEvents()
                    self.assertLess(time.monotonic(), deadline, panel.notice.text())
                    time.sleep(0.005)

            try:
                for kind, name in engines.items():
                    self.assertEqual(panel.spec(kind)["name"], name)
                panel.show_page("chat")
                panel.connect_channel.click()
                wait_for(lambda: "共 8 个字符。其中有 3 个数字。" in panel.channel_messages.toPlainText())
                self.assertIn("Voice 123", panel.channel_messages.toPlainText())
                panel.connect_channel.click()
                wait_for(lambda: panel.service.bridge is None)
                self.assertTrue(panel.channel.isEnabled())
            finally:
                panel.shutdown()
                panel.close()

    def test_standalone_checker_and_worker_describe(self):
        def run(*args):
            return subprocess.run([sys.executable, "-B", "-X", "utf8", *args], cwd=ROOT,
                                  env=dict(os.environ, PYTHONPATH=str(self.site)),
                                  capture_output=True, encoding="utf-8", timeout=30)

        result = run("-m", "voice.runtime", "--describe", "tts", "demo-piper")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["fields"][0]["key"], "model")
        tool = str(ROOT / "tools" / "check_plugin.py")
        result = run(tool, "agent", "demo-count", "--text", "Voice 123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["sample"]["chunks"], 2)
        self.assertNotIn("Voice 123", result.stdout)
        self.assertNotEqual(run(tool, "channel", "demo-loopback", "--text", "skip").returncode, 0)
        self.assertNotEqual(run(tool, "asr", "missing-demo-engine").returncode, 0)

    async def test_configuration_failure_then_switch_and_unload(self):
        for kind, name in [("tts", "demo-piper"), ("asr", "demo-zipformer")]:
            with self.assertRaisesRegex(ValueError, "模型目录"):
                await self.bank.get(kind, dict(name=name))
            self.assertNotIn(kind, self.bank.slots)
        engine = await self.bank.get("tts", dict(name="windows"))
        self.assertIs(engine, await self.bank.get("tts", dict(name="windows")))
        spec = dict(name="demo-loopback", options=dict(sample="a"))
        first = await self.bank.get("channel", spec)
        self.assertIs(first, await self.bank.get("channel", spec))
        next_channel = await self.bank.get("channel", dict(name="demo-loopback", options=dict(sample="b")))
        self.assertTrue(first.closed.is_set())
        self.assertEqual(next_channel.sample, "b")
        await self.bank.unload("channel")
        self.assertTrue(next_channel.closed.is_set())
        self.assertNotIn("channel", self.bank.slots)

    async def test_agent_uses_original_text_and_updates_settings(self):
        for include, count in [(False, 8), (True, 9)]:
            engine = await self.bank.get("agent", dict(name="demo-count", options=dict(include_spaces=include)))
            stream = Driver(engine).stream_turn(TURN, "Voice 123", prompt="long protocol prompt")
            self.assertEqual([part async for part in stream], [f"共 {count} 个字符。", "其中有 3 个数字。"])

    async def test_in_memory_channel_reply_disconnect_and_receive_only(self):
        from voice_demo import Loopback

        events = []
        host = Runtime(events.append, microphone=Mock(side_effect=AssertionError),
                       output=Mock(side_effect=AssertionError))
        self.addAsyncCleanup(host.close)
        received = asyncio.Event()
        original = Loopback.deliver

        async def record(channel, text):
            await original(channel, text)
            received.set()

        request = dict(action="connect", id="demo", channel=dict(name="demo-loopback", options=dict(sample="Voice 123")),
                       agent=dict(name="demo-count"), asr={}, tts={})
        with patch.object(Loopback, "deliver", record):
            await host.receive(request)
            await asyncio.wait_for(received.wait(), 10)
            channel = host.bridge.channel
            bridge_bank = host.bridge.bank
            self.assertEqual(channel.received, ["共 8 个字符。其中有 3 个数字。"])
            await host.receive(dict(action="stop", id="demo"))
            self.assertTrue(channel.closed.is_set())
            self.assertFalse(channel.received)
            self.assertNotIn("channel", bridge_bank.slots)
            self.assertEqual(events[-1]["event"], "stopped")
            received.clear()
            await host.execute(dict(action="deliver", text="local only", channel=request["channel"]))
            self.assertTrue(received.is_set())
            received.clear()
            transcript = asyncio.Event()
            host.send = lambda event: transcript.set() if event["event"] == "transcript" else None
            await host.receive(dict(request, agent={}, id="reader"))
            await asyncio.wait_for(transcript.wait(), 10)
            await host.receive(dict(action="stop", id="reader"))
            self.assertFalse(received.is_set())

    @unittest.skipUnless(os.environ.get("VOICE_TEST_DEMO_MODELS"), "set VOICE_TEST_DEMO_MODELS to offline English models")
    async def test_piper_to_zipformer_without_audio_devices(self):
        root = Path(os.environ["VOICE_TEST_DEMO_MODELS"])
        tts = dict(name="demo-piper", options=dict(model=str(root / "vits-piper-en_US-lessac-medium"),
                                                   repeatable=True))
        asr = dict(name="demo-zipformer", options=dict(model=str(root / "sherpa-onnx-zipformer-small-en-2023-06-26")))
        speaker = await self.bank.get("tts", tts)
        decoder = await self.bank.get("asr", asr)
        speech = Speech(self.bank, speaker, lambda: 1.0)
        piece = SpeechPiece("The quick brown fox jumps over the lazy dog.", index=0)
        events = [e async for e in speech.stream_turn(TURN, piece, pieces())]
        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
        pcm = b"".join(e.pcm for e in events if e.kind == EventKind.PCM)
        self.assertTrue(any(pcm))
        data = wav_bytes(pcm, 24000)
        text = await transcribe_file(self.bank, decoder, data, lambda _: None)
        self.assertIn("quick brown fox", text.casefold())
        self.assertIn("lazy dog", text.casefold())
        # The reference voice alone should not change when comparing audio pipelines.
        repeated = [e async for e in speech.stream_turn(TURN, piece, pieces())]
        self.assertEqual(pcm, b"".join(e.pcm for e in repeated if e.kind == EventKind.PCM))
        self.assertIs(decoder, await self.bank.get("asr", asr))
        await self.bank.get("tts", dict(name="windows"))
        self.assertIsNone(speaker.model)
        await self.bank.unload("asr")
        self.assertIsNone(decoder.model)


class ContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_failure_releases_resources_and_allows_retry(self):
        bank = Engines()
        self.addAsyncCleanup(bank.close)
        broken = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("unavailable")), close=AsyncMock())
        replacement = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        with patch.object(plugins, "load", side_effect=[broken, replacement]):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                await bank.get("asr", dict(name="local"))
            broken.close.assert_awaited_once()
            self.assertIs(await bank.get("asr", dict(name="local")), replacement)
            await bank.unload("asr")
            replacement.close.assert_awaited_once()

    def test_checker_rejects_invalid_fields_and_incompatible_signatures(self):
        for fields in [[{}], [{"key": "x"}, {"key": "x"}],
                       [{"key": "x", "type": "choice", "choices": ["a"]}]]:
            with self.assertRaises(ValueError):
                check_plugin.check_fields(fields)

        async def not_a_stream(piece):
            return b""

        for broken in [SimpleNamespace(synthesize=lambda text: b""), SimpleNamespace(stream_pcm=not_a_stream)]:
            with patch.object(plugins, "load", return_value=broken), self.assertRaises(TypeError):
                check_plugin.check_contract("tts", "bad")

    async def test_v1_and_stream_reply_fallbacks(self):
        bank = Engines()
        pcm = bytes(3200)
        decoder = SimpleNamespace(transcribe=Mock(return_value="  sample  "))
        self.assertEqual(await bank.decode(decoder, pcm), [("", "sample")])
        decoder.transcribe.assert_called_once_with(wav_bytes(pcm))
        agent = SimpleNamespace(reply=AsyncMock(return_value="answer"))
        self.assertEqual([d async for d in Driver(agent).stream_turn(TURN, "hello")], ["answer"])

        async def stream_reply(prompt):
            yield prompt
            yield "!"

        agent.stream_reply = stream_reply
        stream = Driver(agent).stream_turn(TURN, "hello", prompt="formatted")
        self.assertEqual([d async for d in stream], ["formatted", "!"])
        agent.reply.assert_awaited_once_with("hello")
        tts = SimpleNamespace(synthesize=Mock(return_value=wav_bytes(pcm)))
        with patch.object(plugins, "load", return_value=tts):
            sample = await check_plugin.check_sample("tts", "demo", {}, text="hello")
        self.assertEqual(sample["sample_rate"], 24000)
        self.assertGreater(sample["samples"], 0)
        tts.synthesize.assert_called_once_with("hello", volume=100, rate=0)

    async def test_pcm_packets_and_recovery_after_truncated_packet(self):
        async def stream_pcm(piece):
            if piece.text == "broken":
                yield b"x"
            yield bytes(4800)
            yield bytes(2400)

        speech = Speech(Engines(), SimpleNamespace(stream_pcm=stream_pcm), lambda: 1.0)
        with self.assertRaisesRegex(ValueError, "PCM"):
            _ = [e async for e in speech.stream_turn(TURN, SpeechPiece("broken"), pieces())]
        events = [e async for e in speech.stream_turn(TURN, SpeechPiece("a", index=0), pieces("b"))]
        done = [e.piece for e in events if e.kind == EventKind.PIECE_DONE]
        self.assertEqual([(p.start_byte, p.end_byte) for p in done], [(0, 7200), (7200, 14400)])
        self.assertEqual(events[-1].kind, EventKind.TTS_DONE)

    async def test_stream_cancellation_retires_native_generation_and_closes_generator(self):
        closed = asyncio.Event()

        async def stream_turn(turn, first, rest, *, direction=None):
            try:
                yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=first)
                yield StreamEvent.for_turn(turn, EventKind.PCM, pcm=bytes(4800))
            finally:
                closed.set()

        engine = SimpleNamespace(stream_turn=stream_turn, cancel_and_retire=AsyncMock(return_value=True))
        speech = Speech(Engines(), engine, lambda: 1.0)
        async with aclosing(speech.stream_turn(TURN, SpeechPiece("hello"), pieces())) as events:
            self.assertEqual((await anext(events)).playback_gen_id, TURN.playback_gen_id)
            self.assertTrue(await speech.cancel_and_retire(TURN.playback_gen_id))
            self.assertIsNone(await anext(events, None))
        engine.cancel_and_retire.assert_awaited_once_with(1)
        self.assertTrue(closed.is_set())

    async def test_discord_pcm_is_independent_of_tts_refill_sizes_at_playback_speed(self):
        t = np.arange(24000 * 2 + 137) / 24000
        samples = (10000 * np.sin(2 * np.pi * (170 * t + 12 * t**2))
                   + 4000 * np.sin(2 * np.pi * 9000 * t)).astype("<i2")

        async def render(parts):
            async def stream_pcm(piece):
                for part in parts:
                    yield part.tobytes()

            lines = []
            discord = Discord()
            discord.child = SimpleNamespace(stdin=SimpleNamespace(write=lines.append, drain=AsyncMock()))
            discord.ready.set()
            output = ChannelOutput(SimpleNamespace(emit=Mock(), volume=0.8), discord)
            output.start()
            self.addAsyncCleanup(output.close)
            speech = Speech(Engines(), SimpleNamespace(stream_pcm=stream_pcm), lambda: 1.1)
            async for event in speech.stream_turn(TURN, SpeechPiece("hello"), pieces()):
                if event.kind == EventKind.PCM:
                    output.write_pcm(TURN, event.pcm)
            output.finish_audio(TURN)
            await asyncio.wait_for(output.queue.join(), 3)
            messages = [json.loads(line) for line in lines]
            self.assertEqual(messages[-1]["type"], "end")
            return b"".join(base64.b64decode(m["pcm"], validate=True) for m in messages[:-1])

        reference = await render([samples])
        # A four-step opening followed by shorter refills, plus a tiny final filter tail.
        cuts = np.cumsum([4, 2, 2, 2, 2, 3, 3, 3, 4]) * 1920 - 10
        fragmented = await render(np.split(samples, [*cuts, len(samples) - 10]))
        self.assertEqual(fragmented, reference)
        frames = np.frombuffer(fragmented, dtype="<i2").reshape(-1, 2)
        self.assertAlmostEqual(len(frames), 2 * len(samples) / 1.1, delta=1920)
        np.testing.assert_array_equal(frames[:, 0], frames[:, 1])
        self.assertAlmostEqual(int(np.max(np.abs(frames[::2, 0]))), 14000 * 0.8, delta=100)

    async def test_channel_audio_and_stale_feedback_use_in_memory_transport(self):
        outgoing = []

        async def send_event(event):
            outgoing.append(event)

        output = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), SimpleNamespace(send_event=send_event))
        output.controller = SimpleNamespace(handle_event=AsyncMock())
        output.start()
        self.addAsyncCleanup(output.close)
        output.write_pcm(TURN, bytes(4800))
        output.pause(TURN)
        output.resume(TURN)
        output.finish_audio(TURN)
        await asyncio.wait_for(output.queue.join(), 3)
        self.assertEqual([e["type"] for e in outgoing], ["pcm", "pause", "resume", "pcm", "end"])
        self.assertEqual(len(outgoing[0]["pcm"]) + len(outgoing[3]["pcm"]), 19200)
        await output.feedback(dict(type="drained", gen=36, ms=100))
        output.controller.handle_event.assert_not_called()
        await output.feedback(dict(type="drained", gen=37, ms=100))
        self.assertEqual(output.controller.handle_event.await_args.args[0].kind, EventKind.PLAYBACK_DONE)
