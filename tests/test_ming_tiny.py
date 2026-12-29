"""Contract, protocol, resampler and streaming lifecycle tests for the voice-ming-tiny plugin."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, nullcontext, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
from itertools import product
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave
import weakref

import numpy as np
from scipy.signal import resample_poly

from tools import check_plugin
from voice import plugins, worker
from voice.engines import Engines, Speech
from voice.models import CaptureSource, EventKind, PlaybackSink, SpeechPiece, TurnEnvelope
from voice.tts_skill import protocol_for, skill_for, skill_tool_response
from voice.voice_protocol import VoiceProtocolParser

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "extensions" / "ming_tiny"
TURN = TurnEnvelope("ming-test", 11, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.NONE)


def stage_plugin(target: Path) -> None:
    """Install voice-ming-tiny metadata + package into a temporary site-packages dir offline."""
    meta = tomllib.loads((PLUGIN_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    project = meta["project"]
    dist = target / f"voice_ming_tiny-{project['version']}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: {project['name']}\nVersion: {project['version']}\n", encoding="utf-8")
    entries = []
    for group, mapping in project["entry-points"].items():
        entries.append(f"[{group}]")
        entries.extend(f"{k} = {v}" for k, v in mapping.items())
    (dist / "entry_points.txt").write_text("\n".join(entries), encoding="utf-8")
    shutil.copytree(PLUGIN_DIR / "voice_ming_tiny", target / "voice_ming_tiny")


class _FakeMingServer:
    """Loopback fake Ming-3.0-tts-tiny server for deterministic offline tests."""

    def __init__(self, *, slow_stream: bool = False) -> None:
        self.slow_stream = slow_stream
        self.requests: list[dict] = []
        self.cancelled_ids: list[str] = []
        self._cancel_event = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _send_json(self, code, data):
                body = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    self._send_json(200, {"ok": True, "ready": True, "sample_rate": 44100})
                    return
                self._send_json(404, {"ok": False})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/cancel":
                    outer.cancelled_ids.append(payload.get("request_id", ""))
                    outer._cancel_event.set()
                    self._send_json(200, {"ok": True, "cancelled": True})
                    return
                if self.path == "/shutdown":
                    self._send_json(200, {"ok": True})
                    return
                if self.path == "/synthesize":
                    outer.requests.append(payload)
                    t = np.arange(4410, dtype=np.float32) / 44100.0
                    pcm = (np.sin(2 * np.pi * 440.0 * t) * 16000.0).astype("<i2").tobytes()
                    buf = BytesIO()
                    with wave.open(buf, "wb") as wf:
                        wf.setparams((1, 2, 44100, 0, "NONE", ""))
                        wf.writeframes(pcm)
                    data = buf.getvalue()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path == "/synthesize_stream":
                    outer.requests.append(payload)
                    outer._cancel_event.clear()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("X-Sample-Rate", "44100")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    total = 22050  # 0.5s at 44.1 kHz
                    t = np.arange(total, dtype=np.float32) / 44100.0
                    pcm = (np.sin(2 * np.pi * 440.0 * t) * 16000.0).astype("<i2").tobytes()
                    step = 7056  # ~80ms chunks
                    try:
                        for i in range(0, len(pcm), step):
                            if outer._cancel_event.is_set():
                                break
                            chunk = pcm[i:i + step]
                            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                            self.wfile.flush()
                            if outer.slow_stream:
                                outer._cancel_event.wait(0.25)
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                self._send_json(404, {"ok": False})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)


class MingTinyPluginTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        stage_plugin(cls.site)
        cls.enterClassContext(patch.object(sys, "path", [str(cls.site), *sys.path]))
        for mod in list(sys.modules):
            if mod == "voice_ming_tiny" or mod.startswith("voice_ming_tiny."):
                sys.modules.pop(mod, None)
        importlib.invalidate_caches()

    def setUp(self):
        self.bank = Engines()
        self.addAsyncCleanup(self.bank.close)

    def test_discovery_and_lightweight_import(self):
        script = """
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from voice import plugins
assert 'ming-tiny' in plugins.names('tts')
engine = plugins.load('tts', 'ming-tiny')
fields = engine.fields()
assert any(f['key'] == 'model' for f in fields)
proto = engine.tts_protocol()
assert proto['direction_mode'] == 'free'
assert len(proto['cues']) == 14
skill_path = engine.tts_skill()
assert skill_path.is_file()
engine.configure({'external': True, 'mode': 'freeform'})
assert engine._build_payload('Test')['text'] == 'Test'
for heavy in ('torch', 'numpy', 'scipy'):
    assert heavy not in sys.modules, heavy
"""
        subprocess.run([sys.executable, "-B", "-I", "-S", "-c", script, str(ROOT), str(self.site)], check=True)

    def test_contract_and_settings_dialog(self):
        from PySide6.QtWidgets import QApplication
        from voice.preferences import OptionsDialog

        report = check_plugin.check_contract("tts", "ming-tiny")
        self.assertEqual(report["methods"], ["stream_turn"])
        with self.assertRaisesRegex(ValueError, "流式合成"):
            worker.synthesize("ming-tiny", "test", 100, 0)
        for key in ("model", "upstream_dir", "python_executable", "ref_audio", "mode", "cfg_scale", "temperature"):
            self.assertIn(key, report["fields"])
        self.assertEqual(report["tts_protocol"]["direction_mode"], "free")
        self.assertEqual(report["tts_protocol"]["engine"], "ming-tiny")
        self.assertIn("[Sigh]", report["tts_protocol"]["cues"])
        self.assertIn("[Question-huh]", report["tts_protocol"]["cues"])
        self.assertEqual(len(report["tts_protocol"]["cues"]), 14)
        self.assertTrue(report["tts_skill_revision"])
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            app = QApplication.instance() or QApplication([])
            schema = plugins.describe("tts", "ming-tiny")
            dialog = OptionsDialog(None, "tts", "ming-tiny", {"cfg_scale": 1.65, "flow_steps": 16}, schema=schema)
            try:
                self.assertTrue(dialog.save.isEnabled())
                self.assertEqual(dialog.options()["idle_minutes"], 0)
                dialog.fields["idle_minutes"].setValue(15)
                opts = dialog.options()
                self.assertEqual(opts["idle_minutes"], 15)
                self.assertAlmostEqual(opts["cfg_scale"], 1.65, places=2)
                self.assertEqual(opts["flow_steps"], 16)
            finally:
                dialog.close()
            app.processEvents()

    def test_native_tts_skill_and_protocol_parsing(self):
        from voice_ming_tiny import MING_NATIVE_CUES, MingTiny
        from voice_ming_tiny.protocol import DEFAULT_EN_STYLE, DEFAULT_ZH_STYLE, format_instruction, normalize_text, select_reference

        proto = protocol_for(MingTiny)
        self.assertEqual(proto.engine, "ming-tiny")
        self.assertEqual(proto.direction_mode, "free")
        self.assertEqual(proto.cues, MING_NATIVE_CUES)

        skill = skill_for(MingTiny)
        self.assertIsNotNone(skill)
        assert skill is not None
        self.assertIn("Ming-3.0-tts-tiny", skill.body)
        for tag in MING_NATIVE_CUES:
            self.assertIn(tag, skill.body)

        full = skill_tool_response(proto, skill)
        self.assertTrue(full["ok"])
        self.assertEqual(full["engine"], "ming-tiny")
        self.assertEqual(full["revision"], skill.revision)
        self.assertIn("Ming-3.0-tts-tiny", full["skill"])
        unchanged = skill_tool_response(proto, skill, known=skill.revision)
        self.assertTrue(unchanged["ok"])
        self.assertTrue(unchanged["unchanged"])
        self.assertNotIn("skill", unchanged)

        # Native cues and free-form directions pass through without cross-engine translation.
        parser = VoiceProtocolParser(protocol=proto)
        pieces = list(parser.feed(
            "<!-- tone: 语气轻柔放松，像在身边小声安慰 | 2 -->"
            "<!-- cue: [Sigh] -->好吧，我就知道。"
            "<!-- cue: [Laughter] -->你这个人啊<!-- cue: [Question-huh] -->怎么总这样？"
            "<!-- direction: warm and amused -->Really?<!-- cue: [笑] -->"
        ).pieces)
        pieces.extend(parser.finish().pieces)
        self.assertEqual(len(pieces), 2)
        self.assertEqual(pieces[0].direction, "语气轻柔放松，像在身边小声安慰")
        self.assertIn("[Sigh]", pieces[0].text)
        self.assertIn("[Laughter]", pieces[0].text)
        self.assertIn("[Question-huh]", pieces[0].text)
        self.assertEqual(pieces[1].direction, "warm and amused")
        self.assertEqual(pieces[1].text, "Really?")
        self.assertNotIn("[笑]", pieces[1].text)

        self.assertEqual(normalize_text("[Sigh]   好吧， \t [Laughter] 真有你的。"), "[Sigh]好吧，[Laughter]真有你的。")
        self.assertEqual(normalize_text("[Laughter]   Hello   world!"), "[Laughter] Hello world!")
        self.assertEqual(normalize_text("居然是我感冒了。 [Laughter]"), "居然是我感冒了。")
        self.assertEqual(normalize_text("居然是我感冒了， [Laughter] 真是的。"), "居然是我感冒了，[Laughter]真是的。")

        opts = {
            "ref_language": "auto",
            "ref_audio": "zh.wav",
            "ref_text": "中文",
            "ref_audio_en": "en.wav",
            "ref_text_en": "English",
        }
        self.assertEqual(select_reference(opts, "[Sigh] 好吧。"), ("zh.wav", "中文", "Chinese"))
        self.assertEqual(select_reference(opts, "[Sigh] Hello world!"), ("en.wav", "English", "English"))
        self.assertEqual(select_reference({**opts, "ref_language": "zh"}, "Hello"), ("zh.wav", "中文", "Chinese"))

        from voice_ming_tiny.protocol import select_speaker_reference
        self.assertEqual(select_speaker_reference(opts, "Chinese", "zh.wav"), "zh.wav")
        self.assertEqual(
            select_speaker_reference({**opts, "speaker_ref_audio": "spk_zh.wav"}, "Chinese", "zh.wav"),
            "spk_zh.wav",
        )
        self.assertEqual(
            select_speaker_reference({**opts, "speaker_ref_audio": "spk_zh.wav"}, "English", "en.wav"),
            "en.wav",
        )

        inst_free = format_instruction("语气轻柔放松，像在深夜轻声聊天", instruction_language="zh")
        self.assertEqual(inst_free, "Speaking instruction: Speak in this style: 语气轻柔放松，像在深夜轻声聊天")
        inst_en_free = format_instruction("warm and playful", instruction_language="en", custom_style="slow pace")
        self.assertEqual(inst_en_free, "Speaking instruction: Speak in this style: warm and playful slow pace")
        self.assertIn(DEFAULT_ZH_STYLE, format_instruction(None, instruction_language="zh") or "")
        self.assertIn(DEFAULT_EN_STYLE, format_instruction(None, instruction_language="en") or "")

    async def test_stream_respects_parsed_tone_scope(self):
        from voice_ming_tiny.protocol import format_instruction

        fake = _FakeMingServer()
        self.addCleanup(fake.close)
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": {
            "external": True, "port": fake.port, "mode": "freeform", "custom_style": "calm",
        }})
        speech = Speech(self.bank, engine, lambda: 1.0)
        self.addAsyncCleanup(speech.close)
        for tone, opening in (("whisper", "第一句。"), ("whisper | 2", "第一句。第二句。")):
            with self.subTest(tone=tone):
                parser = VoiceProtocolParser(protocol=speech.protocol)
                pieces = list(parser.feed(f"<!-- tone: {tone} -->第一句。第二句。第三句。").pieces)
                pieces.extend(parser.finish().pieces)
                self.assertEqual(pieces[0].text, opening)
                self.assertEqual([p.direction for p in pieces], ["whisper", None])

                async def rest():
                    for piece in pieces[1:]:
                        yield piece

                fake.requests.clear()
                events = [e async for e in speech.stream_turn(TURN, pieces[0], rest(), direction=pieces[0].direction)]
                self.assertEqual(events[-1].kind, EventKind.TTS_DONE)
                self.assertEqual([r["text"] for r in fake.requests], [p.text for p in pieces])
                self.assertEqual([r["instruction"] for r in fake.requests],
                                 [format_instruction(p.direction, custom_style="calm") for p in pieces])

    async def test_only_native_cues_are_silent_and_consume_first_direction(self):
        from voice_ming_tiny import MING_NATIVE_CUES
        from voice_ming_tiny.protocol import is_cue_only, normalize_text

        fake = _FakeMingServer()
        self.addCleanup(fake.close)
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": {
            "external": True, "port": fake.port, "mode": "freeform",
        }})
        for tag in MING_NATIVE_CUES:
            self.assertTrue(is_cue_only(f"{tag}， [Sigh]！"))

        async def rest():
            yield SpeechPiece("[OK]")
            yield SpeechPiece("[NASA]")
            yield SpeechPiece("[Sigh] [NASA]", direction="lively")

        events = [e async for e in engine.stream_turn(TURN, SpeechPiece("[Laughter]"), rest(), direction="whisper")]
        self.assertEqual(sum(e.kind == EventKind.PIECE_DONE for e in events), 4)
        self.assertEqual([r["text"] for r in fake.requests], ["[OK]", "[NASA]", "[Sigh] [NASA]"])
        self.assertNotIn("whisper", fake.requests[0]["instruction"])
        self.assertIn("lively", fake.requests[-1]["instruction"])
        self.assertEqual(normalize_text("看 [NASA] 说明"), "看 [NASA] 说明")
        self.assertFalse(is_cue_only("[Question-not-native]"))

    async def test_managed_server_exit_reloads_same_selection(self):
        from voice_ming_tiny.client import MingServerClient

        spec = {"name": "ming-tiny", "options": {
            "model": str(self.site), "upstream_dir": str(self.site),
            "python_executable": sys.executable, "mode": "freeform",
        }}
        first, second = Mock(), Mock()
        first.poll.return_value = second.poll.return_value = None
        other = Engines(shared=self.bank)
        self.addAsyncCleanup(other.close)
        with patch.dict(os.environ, LOCALAPPDATA=str(self.site)), \
                patch("voice_ming_tiny.client.socket") as network, \
                patch("voice.win_process.WindowsJob"), \
                patch("voice_ming_tiny.client.subprocess.Popen", side_effect=[first, second]) as launch, \
                patch.object(MingServerClient, "_health", return_value={"ready": True}):
            network.socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            try:
                engine = await self.bank.get("tts", spec)
                self.assertIs(await self.bank.get("tts", spec), engine)
                self.assertIs(await other.get("tts", spec), engine)
                first.poll.return_value = 9
                replacement = await self.bank.get("tts", spec)
                self.assertIsNot(replacement, engine)
                # The other session still has the dead instance, whose port may
                # already belong to the replacement process.
                with patch("voice_ming_tiny.client.http.client.HTTPConnection") as connect:
                    with self.assertRaisesRegex(RuntimeError, "重新加载"):
                        list(engine.client.stream_pcm24k({}))
                    with self.assertRaisesRegex(RuntimeError, "重新加载"):
                        engine.client.synthesize_wav({})
                    connect.assert_not_called()
                self.assertIs(await other.get("tts", spec), replacement)
                self.assertIsNone(engine.client)
                self.assertIs(await self.bank.get("tts", spec), replacement)
                self.assertEqual(launch.call_count, 2)
            finally:
                first.poll.return_value = second.poll.return_value = 0
                await other.close()
                await self.bank.close()

    def test_log_paths_follow_voice_profile_and_explicit_override(self):
        from voice_ming_tiny.client import MingServerClient

        root = self.site / "VoiceFramework" / "MingTiny"
        with patch.dict(os.environ, LOCALAPPDATA=str(self.site)), patch("voice.environment.profile_name") as profile:
            for name in ("", "alpha", "beta"):
                profile.return_value = name
                directory = root / f"Voice-{name}" if name else root
                self.assertEqual(MingServerClient().log_path, directory / "ming_server.log")
            custom = self.site / "custom.log"
            self.assertEqual(MingServerClient(log_path=custom).log_path, custom)

    def test_early_reply_sends_status_before_bounded_discard_without_parsing(self):
        from voice_ming_tiny.server import make_handler

        handler = make_handler(Mock(), threading.Event())
        for length, drained in (("2", 2), ("invalid", 0), ("-1", 0), ("9999999", 0)):
            with self.subTest(length=length):
                request = object.__new__(handler)
                request.headers = {"Content-Length": length, "Origin": "https://example.invalid"}
                request.rfile = BytesIO(b"{}")
                request.connection = Mock()
                request._read_json = Mock(side_effect=AssertionError("unexpected JSON decode"))
                sent = []
                request._send_json = lambda status, data: sent.append((status, request.rfile.tell()))
                request.do_POST()
                self.assertEqual(sent, [(403, 0)])
                self.assertEqual(request.rfile.tell(), drained)
                if drained:
                    self.assertLessEqual(request.connection.settimeout.call_args.args[0], .25)
                else:
                    request.connection.settimeout.assert_not_called()

    def test_managed_child_uses_private_startup_and_exits_with_its_owner(self):
        import http.client
        import socket
        from voice_ming_tiny import client

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Run the real server entry point in a real job, with only inference
        # replaced. Never import a model or use a shared service port.
        (root / "server.py").write_text(f"""
import os, sys
sys.path.insert(0, {str(self.site)!r})
from voice_ming_tiny import server
def load(self):
    assert self.warmup_ref_text == "测试逐字稿"
    assert self.warmup_ref_audio.endswith("reference.wav")
    assert self.warmup_speaker_audio.endswith("speaker.wav")
    assert self.warmup_instruction == "测试表达"
    assert self.warmup_mode == "freeform"
    assert self.warmup_target_language == "English"
    assert "VOICE_CHAT_API_KEY" not in os.environ and "VOICE_DISCORD_TOKEN" not in os.environ
    self.ready = True
def stream(self, payload, cancel):
    yield bytes(4410 * 2)
server.MingRunner.load = load
server.MingRunner.stream_pcm44k = stream
raise SystemExit(server.main())
""", encoding="utf-8")
        source = root / "reference.wav"
        source.touch()
        speaker = root / "speaker.wav"
        speaker.touch()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        api = client.MingServerClient(model_dir=str(root), upstream_dir=str(root), port=port,
                                      python_executable=sys.executable, log_path=root / "server.log",
                                      warmup_ref_audio=str(source), warmup_ref_text="测试逐字稿",
                                      warmup_speaker_audio=str(speaker), warmup_instruction="测试表达",
                                      warmup_mode="freeform", warmup_target_language="English")
        self.addCleanup(api.stop)
        with patch.object(client, "__file__", str(root / "client.py")), \
                patch.object(client, "STARTUP_TIMEOUT_SEC", 15), \
                patch.dict(os.environ, VOICE_CHAT_API_KEY="test-only", VOICE_DISCORD_TOKEN="test-only"):
            api.start()
            child, old_token = api._proc, api._token
            self.assertTrue(api.is_running())
            self.assertIn("startup=ready elapsed=", api.log_path.read_text(encoding="utf-8"))
            for private in ("测试逐字稿", "reference.wav", "speaker.wav", "测试表达", old_token):
                self.assertNotIn(private, str(child.args))
                self.assertNotIn(private, api.log_path.read_text(encoding="utf-8"))
            self.assertNotIn(old_token, str(api._health()))
            self.assertTrue(api.synthesize_wav({"text": "hello"}).startswith(b"RIFF"))
            self.assertTrue(b"".join(api.stream_pcm24k({"text": "hello"})))
            for path, extra in (("/shutdown", {}), ("/synthesize", {}), ("/cancel", {}),
                                ("/shutdown", {"Origin": "https://example.invalid",
                                               "Authorization": "Bearer " + old_token})):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("POST", path, b"{}", {"Content-Type": "application/json", **extra})
                    self.assertEqual(conn.getresponse().status, 403)
                finally:
                    conn.close()
            api.stop()
            self.assertEqual(child.wait(3), 0)
            api.start()
            self.assertNotEqual(api._token, old_token)
            with patch.object(api, "_instance", "different"):
                with self.assertRaisesRegex(RuntimeError, "不属于"):
                    api._health()
            with patch.object(api, "_token", old_token):
                with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                    api.synthesize_wav({"text": "hello"})
            api._job.close()
            self.assertIsInstance(api._proc.wait(3), int)
            self.assertFalse(api.is_running())

    def test_failed_process_adoption_kills_child_without_sending_any_requests(self):
        from voice_ming_tiny.client import MingServerClient

        api = MingServerClient(model_dir=str(self.site), upstream_dir=str(self.site),
                               python_executable=sys.executable, log_path=self.site / "failed.log")
        child = Mock()
        child.poll.return_value = None
        with patch("voice.win_process.WindowsJob") as job, \
                patch("voice_ming_tiny.client.socket") as network, \
                patch("voice_ming_tiny.client.subprocess.Popen", return_value=child), \
                patch("voice_ming_tiny.client.http.client.HTTPConnection") as connect:
            network.socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            job.return_value.adopt_suspended.side_effect = OSError("adoption failed")
            with self.assertRaisesRegex(RuntimeError, "无法启动"):
                api.start()
            child.kill.assert_called_once()
            child.stdin.close.assert_called_once()
            child.stdin.write.assert_not_called()
            job.return_value.close.assert_called_once()
            connect.assert_not_called()
            self.assertIsNone(api._proc)
            self.assertIsNone(api._log_file)

    def test_real_launcher_warmup_failure_allows_immediate_same_port_retry(self):
        import socket
        from voice_ming_tiny.client import MingServerClient

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "torch.py").write_text("from types import SimpleNamespace\ncuda = SimpleNamespace(is_available=lambda: True)")
        (root / "quant_manifest.json").write_text("{}")
        (root / "quant_runtime.py").write_text(
            "from types import SimpleNamespace as N\n"
            "def load_quantized_ming_tiny(path, **opts): return N(engine=N(model=object()), sample_rate=44100)")
        (root / "ming_tiny").mkdir()
        (root / "ming_tiny/__init__.py").touch()
        (root / "ming_tiny/inference.py").write_text("raise ImportError('private failure')")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        api = MingServerClient(model_dir=str(root), upstream_dir=str(root), python_executable=sys.executable,
                               log_path=root / "retry.log", port=port)
        self.addCleanup(api.stop)
        with patch("voice_ming_tiny.client.STARTUP_TIMEOUT_SEC", 15):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500.*准备预热"):
                api.start()
            self.assertIsNone(api._proc)
            self.assertFalse(api.is_running())
            api.device = "cpu"
            api.start()
            self.assertTrue(api.is_running())
        api.stop()
        log = api.log_path.read_text()
        self.assertIn("startup=failed", log)
        self.assertIn("startup=ready", log)
        self.assertNotIn("private failure", log)

    def test_job_timeout_preserves_ownership_and_old_host_can_still_stop(self):
        from voice_ming_tiny.client import MingServerClient

        api = MingServerClient()
        proc, job = Mock(), Mock()
        proc.poll.return_value = 1
        api._proc, api._job = proc, job
        job.terminate_and_wait.side_effect = [TimeoutError(), None]
        with self.assertRaises(TimeoutError):
            api.stop()
        self.assertIs(api._job, job)
        job.close.assert_not_called()
        api.stop()
        self.assertEqual(job.terminate_and_wait.call_count, 2)
        job.close.assert_called_once()
        self.assertIsNone(api._job)
        proc.poll.return_value = None
        old = SimpleNamespace(close=Mock())
        api._job, api._proc = old, proc
        api.stop()
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()
        old.close.assert_called_once()

    def test_failed_forced_stop_still_verifies_the_child_on_retry(self):
        from voice_ming_tiny.client import MingServerClient

        api = MingServerClient(log_path=self.site / "stop.log")
        proc = api._proc = Mock()
        job = api._job = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("ming", 3), 0]
        with self.assertRaises(subprocess.TimeoutExpired):
            api.stop()
        self.assertIs(api._proc, proc)
        job.close.assert_called_once()
        api.stop()
        self.assertEqual(proc.wait.call_count, 2)
        self.assertIsNone(api._proc)

    def test_cancel_while_checking_port_does_not_launch_a_server(self):
        from voice_ming_tiny.client import MingServerClient

        api = MingServerClient(model_dir=str(self.site), upstream_dir=str(self.site),
                               python_executable=sys.executable, log_path=self.site / "cancelled.log")
        cancelled = threading.Event()
        with patch("voice_ming_tiny.client.socket") as network, \
                patch("voice_ming_tiny.client.subprocess.Popen") as launch:
            probe = network.socket.return_value.__enter__.return_value
            probe.connect_ex.side_effect = lambda _: cancelled.set() or 1
            with self.assertRaisesRegex(RuntimeError, "已取消"):
                api.start(cancelled=cancelled.is_set)
            self.assertLess(probe.settimeout.call_args.args[0], 1)
            launch.assert_not_called()
            self.assertIsNone(api._job)
            self.assertIsNone(api._log_file)

    async def test_managed_reload_waits_for_failed_close_without_touching_other_owners(self):
        from voice_ming_tiny import MingTiny
        from voice_ming_tiny.client import MingServerClient

        peer = Engines(shared=self.bank)
        self.addAsyncCleanup(peer.close)
        managed = dict(name="ming-tiny", options=dict(
            model=str(self.site), upstream_dir=str(self.site), python_executable=sys.executable, mode="freeform"))
        external = dict(name="ming-tiny", options=dict(mode="freeform", external=True))
        starts = []

        def start(client, **kwargs):
            starts.append(client)
            client._ready = True
            if not client.external:
                client._proc = Mock()
                client._proc.poll.return_value = None

        self.enterContext(patch.object(MingServerClient, "start", start))
        self.enterContext(patch.object(MingServerClient, "_control"))
        self.enterContext(patch("voice.plugins.load", side_effect=lambda *_: MingTiny()))
        old = await self.bank.get("tts", managed)
        self.assertIs(await peer.get("tts", managed), old)
        proc = old.client._proc
        self.assertFalse(await self.bank.unload("tts"))
        proc.wait.assert_not_called()
        proc.wait.side_effect = [subprocess.TimeoutExpired("ming", 5), subprocess.TimeoutExpired("ming", 3),
                                 subprocess.TimeoutExpired("ming", 3), 0]
        with self.assertRaises(subprocess.TimeoutExpired):
            await peer.unload("tts")
        self.assertTrue(self.bank.release_pending("tts"))
        self.assertIsNone(await self.bank.get("tts", managed, warm_only=True))
        remote = await peer.get("tts", external)
        self.assertTrue(remote.is_running())
        self.assertEqual(proc.wait.call_count, 2)
        with self.assertRaises(subprocess.TimeoutExpired):
            await self.bank.get("tts", managed)
        self.assertEqual(len(starts), 2)
        self.assertIs(old.client._proc, proc)
        replacement = await self.bank.get("tts", managed)
        self.assertEqual(proc.wait.call_count, 4)
        self.assertIsNone(old.client)
        self.assertFalse(self.bank.release_pending("tts"))
        self.assertIsNot(replacement, old)
        self.assertTrue(replacement.is_running() and remote.is_running())
        self.assertEqual(len(starts), 3)

    def test_busy_port_still_refuses_managed_start(self):
        import socket
        from voice_ming_tiny.client import MingServerClient

        with socket.socket() as server, patch("voice_ming_tiny.client.subprocess.Popen") as launch:
            server.bind(("127.0.0.1", 0))
            server.listen()
            api = MingServerClient(model_dir=str(self.site), upstream_dir=str(self.site),
                                   python_executable=sys.executable, port=server.getsockname()[1])
            with self.assertRaisesRegex(RuntimeError, "端口.*已被占用"):
                api.start()
            launch.assert_not_called()

    def test_managed_progress_cancellation_and_same_port_retry(self):
        from voice_ming_tiny.client import MingServerClient

        client = MingServerClient(model_dir=str(self.site), upstream_dir=str(self.site),
                                  python_executable=sys.executable, log_path=self.site / "progress.log")
        first, second = Mock(), Mock()
        first.poll.return_value = second.poll.return_value = None
        stopped = threading.Event()
        stages = []

        def health(**kwargs):
            stages.append(client.startup_stage)
            if len(stages) == 1:
                return {"ready": False, "stage": "weights"}
            if len(stages) == 2:
                return {"ready": False, "stage": "private error text"}
            if len(stages) == 3:
                stopped.set()
            return {"ready": True}

        with patch("voice_ming_tiny.client.socket") as network, patch("voice.win_process.WindowsJob"), \
                patch("voice_ming_tiny.client.subprocess.Popen", side_effect=[first, second]), \
                patch.object(client, "_health", side_effect=health), patch.object(client, "_control"), \
                patch("voice_ming_tiny.client.time.sleep"):
            network.socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "取消"):
                client.start(cancelled=stopped.is_set)
            self.assertFalse(client.is_running())
            self.assertIsNone(client._proc)
            first.kill.assert_called_once()
            first.wait.assert_called_once()
            client.start()
            self.assertTrue(client.is_running())
            self.assertEqual(stages, ["启动服务", "加载模型", "加载模型", "启动服务"])
            client.stop()
        log = client.log_path.read_text()
        self.assertIn("startup=cancelled", log)
        self.assertIn("startup=ready", log)
        self.assertNotIn("private", log)

    async def test_unload_wakes_pending_health_read_without_stopping_external_service(self):
        from voice_ming_tiny import MingTiny
        from voice_ming_tiny.client import MingServerClient

        started, disconnected = asyncio.Event(), asyncio.Event()
        requests = []

        async def slow(reader, writer):
            requests.append(await reader.readline())
            started.set()
            await reader.read()
            writer.close()
            disconnected.set()

        async with await asyncio.start_server(slow, "127.0.0.1", 0) as listener:
            tts = MingTiny()
            tts.client = MingServerClient(external=True, port=listener.sockets[0].getsockname()[1])
            loading = asyncio.create_task(tts.start())
            await asyncio.wait_for(started.wait(), 2)
            loading.cancel()
            done, _ = await asyncio.wait([loading], timeout=1.5)
            self.assertTrue(done and loading.cancelled())
            await asyncio.wait_for(disconnected.wait(), 1)
            await tts.close()
            self.assertEqual(requests, [b"GET /health HTTP/1.1\r\n"])
            self.assertTrue(listener.is_serving())

    def test_startup_errors_never_echo_old_or_current_log_content(self):
        from voice_ming_tiny.client import MingServerClient

        log = self.site / "startup.log"
        client = MingServerClient(model_dir=str(self.site), upstream_dir=str(self.site),
                                  python_executable=sys.executable, log_path=log)
        self.addCleanup(client.stop)

        def launch(*args, stdout, **kwargs):
            stdout.write(b"new-secret C:/private/model\n")
            stdout.flush()
            return Mock(poll=Mock(return_value=17))

        with patch("voice_ming_tiny.client.socket") as network, \
                patch("voice.win_process.WindowsJob"), \
                patch("voice_ming_tiny.client.subprocess.Popen", side_effect=launch):
            network.socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            for timeout, error, diagnosis in ((240, RuntimeError, "17"), (0, TimeoutError, "超时")):
                with self.subTest(timeout=timeout), patch("voice_ming_tiny.client.STARTUP_TIMEOUT_SEC", timeout):
                    log.write_bytes(b"old-secret C:/private/audio\n")
                    with self.assertRaises(error) as caught:
                        client.start()
                    message = str(caught.exception)
                    self.assertNotIn("secret", message)
                    self.assertNotIn("private", message)
                    self.assertIn(diagnosis, message)
                    self.assertIsNone(client._log_file)

    def test_service_errors_report_only_known_diagnostics(self):
        from voice_ming_tiny.client import MingServerClient
        from voice_ming_tiny.server import _error_code

        client = MingServerClient(external=True)
        with patch("voice_ming_tiny.client.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 500
            for error in ("FileNotFoundError: C:/private/secret.wav", "token=secret", ["secret"]):
                response.read.return_value = json.dumps({"error": error}).encode()
                for request in (client.start, lambda: list(client.stream_pcm24k({})), lambda: client.synthesize_wav({})):
                    with self.subTest(error=error), self.assertRaisesRegex(RuntimeError, "HTTP 500") as caught:
                        request()
                    self.assertNotIn("secret", str(caught.exception))
                    self.assertNotIn("private", str(caught.exception))
            code = _error_code(ModuleNotFoundError("secret"))
            response.read.return_value = json.dumps({"error": code}).encode()
            with self.assertRaisesRegex(RuntimeError, "依赖"):
                client.start()

    def test_warmup_uses_selected_language_acoustic_prompt_speaker_and_style(self):
        from voice_ming_tiny import MingTiny

        engine = MingTiny()
        for language, expected in (("auto", "zh"), ("en", "en")):
            engine.configure(dict(
                external=True, mode="hybrid", ref_language=language, custom_style="轻声问候",
                ref_audio="zh.wav", ref_text="中文", speaker_ref_audio="speaker-zh.wav",
                ref_audio_en="en.wav", ref_text_en="English", speaker_ref_audio_en="speaker-en.wav",
            ))
            self.assertEqual(engine.client.warmup_ref_audio, f"{expected}.wav")
            self.assertEqual(engine.client.warmup_speaker_audio, f"speaker-{expected}.wav")
            self.assertEqual(engine.client.warmup_instruction, engine._build_payload("你好。")["instruction"])
            self.assertEqual(engine.client.warmup_target_language, "Chinese" if expected == "zh" else "English")
            self.assertEqual(engine.client.warmup_mode, "hybrid")

    def test_preload_respects_mode_even_with_transcribed_reference(self):
        from voice_ming_tiny.server import MingRunner

        prompt = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ref.wav"
        prompt.touch()
        for mode in ("paralinguistic", "freeform", "hybrid"):
            runner = MingRunner("m", "u", warmup_ref_audio=str(prompt), warmup_ref_text="hello",
                                warmup_mode=mode, warmup_target_language="English")
            runner._torch = Mock()
            runner.stream_pcm44k = Mock(return_value=())
            runner._warmup()
            payload = runner.stream_pcm44k.call_args.args[0]
            self.assertEqual(payload["mode"], mode)
            self.assertEqual(payload["target_language"], "English")
            self.assertEqual(payload["text"], "Hello.")
            self.assertEqual(payload["stream_chunk_steps"], 6)
            self.assertGreater(payload["min_decode_steps"], 6)
            runner._torch.cuda.synchronize.assert_called_once()

    def test_warmup_survives_removal_of_separate_speaker_reference(self):
        from voice_ming_tiny.server import MingRunner

        with tempfile.TemporaryDirectory() as temp:
            prompt = Path(temp) / "prompt.wav"
            prompt.touch()
            runner = MingRunner("m", "u", warmup_ref_audio=str(prompt), warmup_ref_text="样音",
                                warmup_speaker_audio=str(Path(temp) / "removed.wav"))
            runner._torch = Mock()
            runner._torch.cuda.is_available.return_value = False
            runner.stream_pcm44k = Mock(return_value=())
            runner._warmup()
            payload = runner.stream_pcm44k.call_args.args[0]
            self.assertEqual(payload["ref_audio"], str(prompt))
            self.assertEqual(payload["speaker_ref_audio"], "")

    def test_missing_clone_audio_fails_before_launch_and_during_load(self):
        from voice_ming_tiny.client import MingServerClient
        from voice_ming_tiny.server import MingRunner

        options = dict(model_dir=str(self.site), upstream_dir=str(self.site), warmup_mode="hybrid",
                       warmup_ref_audio=str(self.site / "missing.wav"), warmup_ref_text="示例")
        client = MingServerClient(**options, python_executable=sys.executable)
        with patch("voice_ming_tiny.client.subprocess.Popen") as launch:
            with self.assertRaisesRegex(FileNotFoundError, "参考音频"):
                client.start()
            launch.assert_not_called()
        runner = MingRunner(**options)
        with self.assertRaises(FileNotFoundError):
            runner._warmup()

    def test_short_http_chunk_reaches_resampler_before_next_inference_block(self):
        from voice_ming_tiny.client import MingServerClient
        from voice_ming_tiny.server import MingRunner, make_handler

        runner = MingRunner("m", "u")
        runner.ready = True
        release = threading.Event()
        second = threading.Event()
        # Split one sample across a short first HTTP chunk and its successor.
        pcm = np.arange(17640, dtype="<i2").tobytes()

        def stream(payload, cancelled):
            yield pcm[:7055]
            release.wait(2)
            second.set()
            yield pcm[7055:]

        runner.stream_pcm44k = stream
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(runner, threading.Event()))
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        client = MingServerClient(port=srv.server_address[1], external=True)
        audio = client.stream_pcm24k({"text": "hello"})
        try:
            first = next(audio)
            self.assertTrue(first)
            self.assertFalse(second.is_set(), "client waited across the first HTTP chunk")
            release.set()
            whole = first + b"".join(audio)
            expected = resample_poly(np.frombuffer(pcm, dtype="<i2").astype(np.float64), 80, 147)
            actual = np.frombuffer(whole, dtype="<i2")
            np.testing.assert_allclose(actual, expected, atol=1)
        finally:
            release.set()
            audio.close()
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_first_stream_in_fresh_worker_does_not_import_scipy(self):
        from voice.environment import audio_environment

        fake = _FakeMingServer()
        self.addCleanup(fake.close)
        # Use a fresh interpreter so an earlier audio test cannot hide the
        # first scipy.signal import behind its module cache.
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from voice_ming_tiny.client import MingServerClient
api = MingServerClient(external=True, port=int(sys.argv[2]), log_path='unused')
assert 'numpy' not in sys.modules and 'scipy' not in sys.modules
audio = api.stream_pcm24k({'text': 'hello'})
assert len(next(audio)) > 0
assert 'scipy' not in sys.modules
assert b''.join(audio)
assert 'scipy' not in sys.modules
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.site), str(fake.port)],
                       env=audio_environment(), check=True, timeout=15)

    def test_resampler_matches_scipy_through_every_phase_and_tail(self):
        from voice_ming_tiny.protocol import ContinuousResampler

        rng = np.random.default_rng(451)
        for rate, up, down in ((44100, 80, 147), (48000, 1, 2), (24000, 1, 1)):
            for size in (1, 17, 146, 147, 148, 293, 294, 295, 44100):
                with self.subTest(rate=rate, size=size):
                    x = rng.integers(-32768, 32768, size=size) / 32768.0
                    x[0], x[-1] = -1.0, 32767 / 32768
                    expected = resample_poly(x, up, down).astype(np.float32)
                    resampler = ContinuousResampler(rate)
                    parts = []
                    pos = 0
                    while pos < size:
                        end = pos + int(rng.integers(1, 300))
                        parts.append(resampler.process(x[pos:end]))
                        pos = end
                    parts.append(resampler.process(x[:0], final=True))
                    actual = np.concatenate(parts)
                    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-7)
                    np.testing.assert_array_equal(np.rint(actual * 32768), np.rint(expected * 32768))

    def test_continuous_resampler_matches_whole_signal(self):
        from voice_ming_tiny.protocol import ContinuousResampler

        rng = np.random.default_rng(7)
        t = np.arange(44100, dtype=np.float64) / 44100.0
        signal = (0.5 * np.sin(2 * np.pi * 523.25 * t) + 0.2 * rng.standard_normal(t.size)).astype(np.float32)
        expected = resample_poly(signal.astype(np.float64), 80, 147).astype(np.float32)

        shared = ContinuousResampler()
        self.assertFalse(shared._h.flags.writeable)
        for chunk_sizes in ([3528, 3528, 3528], [1000, 4777, 2333, 8192]):
            resampler = ContinuousResampler(44100, 24000)
            self.assertIs(shared._h, resampler._h)
            out_parts = []
            pos = 0
            idx = 0
            while pos < signal.size:
                step = chunk_sizes[idx % len(chunk_sizes)]
                idx += 1
                part = resampler.process(signal[pos:pos + step], final=False)
                self.assertIsNone(resampler._ring.base)
                if part.size:
                    out_parts.append(part)
                pos += step
            tail = resampler.process(np.zeros(0, dtype=np.float32), final=True)
            if tail.size:
                out_parts.append(tail)
            actual = np.concatenate(out_parts)
            self.assertEqual(actual.size, expected.size)
            # Interior samples match resample_poly tightly without boundary clicks.
            max_err = float(np.max(np.abs(actual[20:-20] - expected[20:-20])))
            self.assertLess(max_err, 2e-4)

    def test_compile_fallback_releases_failed_model_before_reload(self):
        from voice_ming_tiny.server import MingRunner

        runner = MingRunner("m", "u")
        released = []
        runner._torch = SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: released.append(ref() is None)))
        ref = None
        attempts = []

        class Model:
            pass

        def load(path, *, compile_flow, **options):
            nonlocal ref
            attempts.append(compile_flow)
            model = Model()
            if compile_flow:
                ref = weakref.ref(model)
                model.cycle = model
                raise RuntimeError("private details")
            self.assertIsNone(ref())
            return model

        with redirect_stderr(StringIO()) as log:
            self.assertIsInstance(runner._load_quantized(load), Model)
        self.assertNotIn("private details", log.getvalue())
        self.assertEqual(attempts, [True, False])
        self.assertEqual(released, [True])
        with self.assertRaises(ValueError):
            runner._load_quantized(Mock(side_effect=ValueError()))

    def test_known_resource_or_file_errors_do_not_load_the_entire_model_twice(self):
        from voice_ming_tiny.server import MingRunner

        for failure in (FileNotFoundError, PermissionError, MemoryError, type("OutOfMemoryError", (RuntimeError,), {})):
            runner = MingRunner("m", "u")
            loader = Mock(side_effect=failure())
            with self.assertRaises(failure):
                runner._load_quantized(loader)
            loader.assert_called_once()

    def test_failed_and_empty_cuda_warmups_never_advertise_ready(self):
        from voice_ming_tiny.server import MingRunner

        torch = Mock()
        torch.cuda.is_available.return_value = True
        tts = SimpleNamespace(engine=SimpleNamespace(model=object()), sample_rate=44100)
        api = SimpleNamespace(MingTinyTTS=SimpleNamespace(from_pretrained=lambda *a, **k: tts))
        with patch.dict(sys.modules, {"torch": torch, "ming_tiny.api": api}), patch.dict(os.environ), \
                patch.object(sys, "path", sys.path.copy()), redirect_stderr(StringIO()):
            for chunks, ready in ((RuntimeError("failed"), False), ([], False), ([b"pcm"], True)):
                runner = MingRunner(str(self.site), str(self.site))
                runner.stream_pcm44k = Mock(side_effect=[chunks])
                if ready:
                    runner.load()
                else:
                    with self.assertRaises(RuntimeError):
                        runner.load()
                self.assertEqual(runner.ready, ready)
                self.assertEqual(runner.stage, "ready" if ready else "warmup")

    def test_legacy_tuning_cache_reuses_only_matching_choices(self):
        from voice_ming_tiny import tuning

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, TRITON_CACHE_DIR=str(root), FLA_CACHE_RESULTS="1"))
        gpu = SimpleNamespace(name="example", major=1, minor=2, multi_processor_count=3)
        torch = SimpleNamespace(__version__="sample", version=SimpleNamespace(cuda="test"),
                                cuda=SimpleNamespace(get_device_properties=lambda device: gpu))
        triton = SimpleNamespace(__version__="3.3.1")
        self.enterContext(patch.dict(sys.modules, {
            "triton": triton, "fla": SimpleNamespace(__version__="test"),
            "triton.compiler.compiler": SimpleNamespace(triton_key=lambda: "compiler"),
        }))
        configs = [SimpleNamespace(all_kwargs=lambda n=n: {"BLOCK": n}) for n in (32, 64)]
        key = (64, True, "torch.float16")
        tuner = SimpleNamespace(fn=SimpleNamespace(cache_key="kernel"), keys=["N", "FLAG"], configs=configs,
                                cache={key: configs[1], ("private prompt",): configs[0]})
        self.enterContext(patch.object(tuning, "_tuners", return_value=[("fla.test", tuner)]))
        self.assertEqual(tuning.warmup_choices(torch, "cuda", save=True), 1)
        path, = root.iterdir()
        self.assertNotIn("private prompt", path.read_text())
        tuner.cache.clear()
        self.assertEqual(tuning.warmup_choices(torch, "cuda"), 1)
        self.assertIs(tuner.cache[key], configs[1])
        tuner.cache.clear()
        for obj, field, value in ((tuner.fn, "cache_key", "changed"), (gpu, "major", 4),
                                  (tuner, "configs", configs[::-1]), (triton, "__version__", "3.4.0")):
            with patch.object(obj, field, value):
                self.assertEqual(tuning.warmup_choices(torch, "cuda"), 0)
        with patch.dict(os.environ, FLA_CACHE_RESULTS="0"):
            self.assertEqual(tuning.warmup_choices(torch, "cuda"), 0)
        path.write_bytes(b"partial")
        self.assertEqual(tuning.warmup_choices(torch, "cuda"), 0)
        self.assertEqual(tuner.cache, {})
        self.assertEqual(tuning._restore([("fla.test", tuner)], {
            "fla.test": (tuning._signature(tuner), [(list(key), -1), (list(key), 2)])
        }), 0)
        tuner.cache[key] = configs[0]
        path.write_bytes(b"x" * (tuning._MAX_BYTES + 1))
        self.assertFalse(tuning._read(path))
        with patch.object(tuning.os, "replace", side_effect=PermissionError()):
            self.assertEqual(tuning.warmup_choices(torch, "cuda", save=True), 0)
        self.assertEqual(list(root.iterdir()), [path])
        self.assertEqual(path.stat().st_size, tuning._MAX_BYTES + 1)
        self.assertEqual(tuning.warmup_choices(torch, "cuda", save=True), 1)
        tuner.cache.clear()
        self.assertEqual(tuning.warmup_choices(torch, "cuda"), 1)
        self.assertIs(tuner.cache[key], configs[0])
        with patch.dict(sys.modules, {"triton.compiler.compiler": None}):
            self.assertEqual(tuning.warmup_choices(torch, "cuda"), 0)

    def test_external_ready_acknowledgement_cannot_commit_after_cancel(self):
        from voice_ming_tiny.client import MingServerClient

        client = MingServerClient(external=True)
        stopped = threading.Event()
        with patch.object(client, "_health", side_effect=lambda **kw: stopped.set() or {"ready": True}):
            with self.assertRaisesRegex(RuntimeError, "取消"):
                client.start(cancelled=stopped.is_set)
        self.assertFalse(client.is_running())
        with patch.object(client, "_health", return_value={"ready": True}):
            client.start()
        self.assertTrue(client.is_running())
        client.stop()

    def test_reference_caches_are_bounded_and_do_not_retain_waveforms(self):
        from voice_ming_tiny.server import MingRunner

        runner = MingRunner("m", "u")
        modified = {}
        runner._ref_key = lambda path: (path, modified.get(path, 0))
        waveforms = []

        def waveform(path):
            wav = np.zeros((1, 44100), np.float32)
            waveforms.append(weakref.ref(wav))
            return wav

        runner.engine = SimpleNamespace(extract_prompt_waveform=waveform)
        runner.model = SimpleNamespace(
            parameters=lambda: iter([SimpleNamespace(device="cpu")]),
            audio=SimpleNamespace(encode_latent=lambda *a, **kw: (np.ones((1, 4, 5)), None)),
        )
        runner._torch = SimpleNamespace(
            long="long", Generator=lambda **kw: SimpleNamespace(manual_seed=lambda seed: None),
            tensor=lambda x, **kw: x, isfinite=np.isfinite,
        )
        for cache, prepare in ((runner._spk_cache, lambda path: object()), (runner._latent_cache, runner._encode_prompt)):
            modified.clear()
            first = runner._reference(cache, "0", prepare)
            for i in range(1, 8):
                runner._reference(cache, str(i), prepare)
            self.assertIs(runner._reference(cache, "0", prepare), first)
            runner._reference(cache, "8", prepare)
            self.assertEqual(len(cache), 8)
            self.assertNotIn("1", cache)
            self.assertIs(runner._reference(cache, "0", prepare), first)
            modified["0"] = 1
            self.assertIsNot(runner._reference(cache, "0", prepare), first)
            self.assertEqual(len(cache), 8)

        def fail(*args, **kwargs):
            raise ValueError

        runner.model.audio.encode_latent = fail
        with self.assertRaises(ValueError):
            runner._reference(runner._latent_cache, "bad", runner._encode_prompt)
        self.assertNotIn("bad", runner._latent_cache)
        self.assertEqual(len(waveforms), 11)
        self.assertTrue(all(ref() is None for ref in waveforms))

    def test_preloaded_reference_is_rechecked_on_reuse(self):
        from voice_ming_tiny.server import MingRunner

        runner = MingRunner("m", "u")
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "speaker.wav"
        path.touch()
        previous = path.stat().st_mtime_ns
        prepare = Mock(side_effect=lambda name: object())
        for cache in (runner._spk_cache, runner._latent_cache):
            value = runner._reference(cache, str(path), prepare)
            self.assertIs(value, runner._reference(cache, str(path), prepare))
        os.utime(path, ns=(previous, previous + 2_000_000_000))
        for cache in (runner._spk_cache, runner._latent_cache):
            old = next(iter(cache.values()))[1]
            self.assertIsNot(old, runner._reference(cache, str(path), prepare))
            self.assertEqual(len(cache), 1)
        self.assertEqual(prepare.call_count, 4)

    async def test_stream_turn_synthesize_cancel_and_recovery(self):
        fake = _FakeMingServer()
        self.addCleanup(fake.close)

        # Invalid configuration must raise cleanly and not break subsequent switches.
        with self.assertRaises(ValueError):
            await self.bank.get("tts", {"name": "ming-tiny", "options": {}})

        options = {
            "external": True,
            "port": fake.port,
            "mode": "hybrid",
            "ref_audio": "dummy_zh.wav",
            "ref_text": "参考中文。",
            "cfg_scale": 2.0,
            "temperature": 0.22,
            "flow_steps": 12,
        }
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": options})
        speech = Speech(self.bank, engine, lambda: 1.0)
        self.addAsyncCleanup(speech.close)

        async def rest():
            yield SpeechPiece("你这个人啊， [Laughter] 真有你的。", index=1, direction="带点调侃，自然笑开")
            yield SpeechPiece("[Laughter]", index=2)

        pcm_bytes = 0
        done = False
        async with aclosing(
            speech.stream_turn(
                TURN,
                SpeechPiece("[Sigh] 好吧。", index=0, direction="略带无奈，轻声收尾"),
                rest(),
            )
        ) as events:
            async for event in events:
                if event.kind == EventKind.PCM:
                    pcm_bytes += len(event.pcm)
                elif event.kind == EventKind.TTS_DONE:
                    done = True

        self.assertTrue(done)
        self.assertGreater(pcm_bytes, 20000)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(fake.requests[0]["text"], "[Sigh]好吧。")
        self.assertIn("略带无奈，轻声收尾", fake.requests[0]["instruction"])
        self.assertEqual(fake.requests[1]["text"], "你这个人啊，[Laughter]真有你的。")
        self.assertIn("带点调侃，自然笑开", fake.requests[1]["instruction"])

        # Switching to another engine (built-in windows) still works cleanly after Ming.
        win_engine = await self.bank.get("tts", {"name": "windows", "options": {}})
        self.assertIsNotNone(win_engine)

    async def test_modes_ref_validation_and_seed_semantics(self):
        fake = _FakeMingServer()
        self.addCleanup(fake.close)

        # Clone modes must reject missing reference transcript instead of silently degrading.
        for mode in ("hybrid", "paralinguistic"):
            with self.assertRaisesRegex(ValueError, "逐字稿"):
                await self.bank.get("tts", {"name": "ming-tiny", "options": {
                    "external": True, "port": fake.port, "mode": mode, "ref_audio": "zh.wav", "ref_text": "",
                }})
            with self.assertRaisesRegex(ValueError, "逐字稿"):
                await self.bank.get("tts", {"name": "ming-tiny", "options": {
                    "external": True, "port": fake.port, "mode": mode,
                    "ref_audio": "zh.wav", "ref_text": "中文", "ref_audio_en": "en.wav", "ref_text_en": "",
                }})

        # Paralinguistic mode omits instruction while preserving native cues and exact seed semantics.
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": {
            "external": True, "port": fake.port, "mode": "paralinguistic",
            "ref_audio": "zh.wav", "ref_text": "参考中文。", "seed": 1234,
        }})
        speech = Speech(self.bank, engine, lambda: 1.0)
        self.addAsyncCleanup(speech.close)

        async def empty():
            if False:
                yield

        async with aclosing(speech.stream_turn(
            TURN, SpeechPiece("[Sigh] 好吧。", index=0, direction="轻柔放松", cue_seed=7), empty()
        )) as events:
            async for _ in events:
                pass
        self.assertIsNone(fake.requests[-1]["instruction"])
        self.assertEqual(fake.requests[-1]["seed"], 7)

        # Freeform mode works without ref_text and passes free-form direction directly.
        free_engine = await self.bank.get("tts", {"name": "ming-tiny", "options": {
            "external": True, "port": fake.port, "mode": "freeform", "seed": 2026,
        }})
        free_speech = Speech(self.bank, free_engine, lambda: 1.0)
        self.addAsyncCleanup(free_speech.close)
        async with aclosing(free_speech.stream_turn(
            TURN, SpeechPiece("[Laughter] Hello!", index=0, direction="warm and playful"), empty()
        )) as events:
            async for _ in events:
                pass
        self.assertIn("warm and playful", free_engine._build_payload("hi", direction="warm and playful")["instruction"])
        self.assertEqual(fake.requests[-1]["seed"], 2026)

    async def test_cancel_mid_stream_and_between_pieces_recovers(self):
        fake = _FakeMingServer(slow_stream=True)
        self.addCleanup(fake.close)

        options = {
            "external": True,
            "port": fake.port,
            "mode": "hybrid",
            "ref_audio": "dummy_zh.wav",
            "ref_text": "参考中文。",
        }
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": options})
        speech = Speech(self.bank, engine, lambda: 1.0)
        self.addAsyncCleanup(speech.close)

        async def empty():
            if False:
                yield

        got_pcm = False
        cancelled = False
        async with aclosing(speech.stream_turn(TURN, SpeechPiece("第一句长文本测试。", index=0), empty())) as events:
            async for event in events:
                if event.kind == EventKind.PCM and not cancelled:
                    got_pcm = True
                    cancelled = True
                    self.assertTrue(await speech.cancel_and_retire(TURN.playback_gen_id))
                    break

        self.assertTrue(got_pcm)
        self.assertTrue(fake.cancelled_ids)

        # Cancel while waiting on anext(rest) must exit promptly and return True.
        fake.slow_stream = False
        stall = asyncio.Event()

        async def stalled_rest():
            await stall.wait()
            yield SpeechPiece("永远不该到达。", index=1)

        turn2 = TurnEnvelope("ming-test", 12, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.NONE)
        seen_piece_done = asyncio.Event()
        exited = asyncio.Event()

        async def consume():
            async with aclosing(
                speech.stream_turn(turn2, SpeechPiece("第一句完成。", index=0), stalled_rest())
            ) as events:
                async for event in events:
                    if event.kind == EventKind.PIECE_DONE:
                        seen_piece_done.set()
            exited.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(seen_piece_done.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        self.assertTrue(await speech.cancel_and_retire(turn2.playback_gen_id))
        await asyncio.wait_for(exited.wait(), timeout=2.0)
        await task

        # Also verify direct plugin stream_turn + cancel_and_retire while awaiting anext(rest).
        direct_turn = TurnEnvelope("ming-test", 120, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.NONE)
        direct_done = asyncio.Event()
        direct_exited = asyncio.Event()

        async def consume_direct():
            async with aclosing(
                engine.stream_turn(direct_turn, SpeechPiece("直接取消测试。", index=0), stalled_rest())
            ) as events:
                async for event in events:
                    if event.kind == EventKind.PIECE_DONE:
                        direct_done.set()
            direct_exited.set()

        direct_task = asyncio.create_task(consume_direct())
        await asyncio.wait_for(direct_done.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        self.assertTrue(await engine.cancel_and_retire(direct_turn.playback_gen_id))
        await asyncio.wait_for(direct_exited.wait(), timeout=2.0)
        await direct_task

        # Subsequent synthesis still succeeds cleanly after both cancellations.
        turn3 = TurnEnvelope("ming-test", 13, CaptureSource.DESKTOP_TEXT, "demo", "", PlaybackSink.NONE)
        done = False
        async with aclosing(speech.stream_turn(turn3, SpeechPiece("恢复测试。", index=0), empty())) as events:
            async for event in events:
                if event.kind == EventKind.TTS_DONE:
                    done = True
        self.assertTrue(done)

    async def test_cancel_discards_audio_already_in_flight(self):
        from voice_ming_tiny import MingTiny

        engine = MingTiny()
        engine.configure({"external": True, "mode": "freeform"})
        reading = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def stream(*args, **kwargs):
            loop.call_soon_threadsafe(reading.set)
            release.wait(3)
            yield bytes(480)

        async def empty():
            if False:
                yield

        engine.client.stream_pcm24k = stream
        async with aclosing(engine.stream_turn(TURN, SpeechPiece("hello", index=0), empty())) as events:
            self.assertEqual((await anext(events)).kind, EventKind.SPEAKING)
            pending = asyncio.create_task(anext(events, None))
            try:
                await asyncio.wait_for(reading.wait(), 2)
                self.assertTrue(await engine.cancel_and_retire(TURN.playback_gen_id))
            finally:
                release.set()
            self.assertIsNone(await pending)
        self.assertFalse(engine._active_stops)

    async def test_server_stream_error_responses_and_recovery(self):
        import socket
        from voice_ming_tiny.server import make_handler

        class _StubRunner:
            ready = True
            load_error = None
            sample_rate = 44100
            compile_flow = False

            def __init__(self):
                self.behavior = "fail_first"

            def register_cancel(self, req_id):
                return threading.Event()

            def unregister_cancel(self, req_id):
                pass

            def cancel(self, req_id=None):
                return False

            def stream_pcm44k(self, payload, cancel_event):
                if self.behavior == "fail_first":
                    raise RuntimeError("boom before first chunk")
                t = np.arange(4410, dtype=np.float32) / 44100.0
                pcm = (np.sin(2 * np.pi * 440.0 * t) * 16000.0).astype("<i2").tobytes()
                yield pcm
                if self.behavior == "fail_mid":
                    raise RuntimeError("boom mid stream")
                if self.behavior == "partial_sample":
                    yield b"x"

        runner = _StubRunner()
        shutdown = threading.Event()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(runner, shutdown))
        srv.daemon_threads = True
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), th.join(timeout=2.0)))

        def raw_post(body_dict):
            body = json.dumps(body_dict).encode("utf-8")
            req = (
                f"POST /synthesize_stream HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii") + body
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.sendall(req)
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
            return b"".join(chunks)

        # 1. Pre-audio failure produces exactly one clean HTTP 500 JSON response (never 200 + 500).
        runner.behavior = "fail_first"
        raw_err = raw_post({"text": "hello"})
        self.assertEqual(raw_err.count(b"HTTP/1.1 "), 1)
        self.assertTrue(raw_err.startswith(b"HTTP/1.1 500"))
        self.assertEqual(json.loads(raw_err.split(b"\r\n\r\n", 1)[1]), {"ok": False, "error": "RuntimeError"})
        self.assertNotIn(b"boom before first chunk", raw_err)

        # 2. Mid-stream failure must not append a second HTTP 500 status line or a terminating 0-chunk.
        runner.behavior = "fail_mid"
        raw_mid = raw_post({"text": "hello"})
        self.assertEqual(raw_mid.count(b"HTTP/1.1 "), 1)
        self.assertTrue(raw_mid.startswith(b"HTTP/1.1 200"))
        self.assertNotIn(b"HTTP/1.1 500", raw_mid)
        self.assertFalse(raw_mid.endswith(b"0\r\n\r\n"))

        # 3. Client surfaces both errors cleanly and recovers on subsequent good synthesis.
        engine = await self.bank.get("tts", {"name": "ming-tiny", "options": {
            "external": True, "port": port, "mode": "freeform",
        }})
        speech = Speech(self.bank, engine, lambda: 1.0)
        self.addAsyncCleanup(speech.close)

        async def empty():
            if False:
                yield

        runner.behavior = "fail_first"
        with self.assertRaisesRegex(RuntimeError, "合成失败 HTTP 500") as caught:
            async with aclosing(speech.stream_turn(TURN, SpeechPiece("fail1", index=0), empty())) as events:
                async for _ in events:
                    pass
        self.assertNotIn("boom before first chunk", str(caught.exception))

        runner.behavior = "fail_mid"
        with self.assertRaises(Exception):
            async with aclosing(speech.stream_turn(TURN, SpeechPiece("fail2", index=0), empty())) as events:
                async for _ in events:
                    pass

        runner.behavior = "partial_sample"
        with self.assertRaisesRegex(ValueError, "不完整的 PCM"):
            list(engine.client.stream_pcm24k({"text": "partial"}))
        self.assertIsNone(engine.client._active_conn)

        runner.behavior = "ok"
        done = False
        async with aclosing(speech.stream_turn(TURN, SpeechPiece("ok", index=0), empty())) as events:
            async for ev in events:
                if ev.kind == EventKind.TTS_DONE:
                    done = True
        self.assertTrue(done)

    def test_server_stream_chunk_always_flushes_last_chunk(self):
        # Steps, minimum, maximum, requested width. Include stops on both
        # sides of each opening block, the hard limit and steady refills.
        cases = (
            (1, 1, 20, 6), (4, 1, 20, 6), (6, 1, 20, 6), (7, 1, 20, 6),
            (12, 1, 20, 6), (13, 1, 20, 6), (12, 13, 12, 6), (13, 13, 20, 6),
            (58, 13, 80, 6), (17, 13, 20, 3), (16, 13, 20, 1), (18, 13, 20, 0),
        )
        abort_tail = ("fail_tail", "cancel_tail")
        for device, alignment, lm in product(("cpu", "cuda"), ("new", "old"), ("reference", "mtp", "unknown")):
            for case in cases:
                with self.subTest(device=device, alignment=alignment, lm=lm, case=case):
                    self._check_decode(device, alignment, lm, *case)
            with self.subTest(device=device, alignment=alignment, lm=lm, recovery=True):
                self._check_decode(device, alignment, lm, 16, 13, 16, 6,
                                   prior_runs=("preload",) if device == "cuda" else ())
                self._check_decode(device, alignment, lm, 17, 13, 17, 6, prior_runs=("cancel_first",))
                self._check_decode(device, alignment, lm, 16, 13, 20, 0, prior_runs=abort_tail)
            if device == "cuda":
                for cap in (7, 12, 22):
                    with self.subTest(alignment=alignment, lm=lm, overloaded=cap):
                        self._check_decode(device, alignment, lm, cap, 13, cap, 6, overloaded=True,
                                           prior_runs=abort_tail if cap == 7 else ())

    def _check_decode(self, device_type, alignment, lm, total_steps, minimum, maximum, chunk_size,
                      *, overloaded=False, prior_runs=()):
        from voice_ming_tiny.server import MingRunner

        class _FakeTensor:
            def __init__(self, shape, val=0.0):
                self.shape = shape
                self.dtype = "f32"
                self.device = SimpleNamespace(type=device_type)
                self.ndim = len(shape)
                self._val = val

            def to(self, *args, **kwargs):
                return self

            def unsqueeze(self, dim):
                return _FakeTensor((1, *self.shape))

            def copy_(self, other):
                return self

            def clone(self):
                return self

            def zero_(self):
                return self

            def float(self):
                return self

            detach = cpu = squeeze = float

            def numpy(self):
                return np.ones(self.shape[-1], np.float32) * 0.1

            def item(self):
                return self._val

            def softmax(self, dim=-1):
                return self

            def __getitem__(self, item):
                if isinstance(item, tuple) and len(item) == 3 and item[0] == 0:
                    return _FakeTensor((1,), self._val)
                return self

            def __setitem__(self, key, value):
                pass

        runner = MingRunner("m", "u")
        cancel = threading.Event()
        decode_calls = []
        decoded_at = []
        step_counter = [0]
        stop_probes = []
        forwards = []
        active = weakref.WeakSet()
        caches = weakref.WeakSet()

        class _FakeFlow:
            def sample(self, *args, **kwargs):
                step_counter[0] += 1
                step = _FakeTensor((1, 1, 4))
                active.add(step)
                return step

        class _FakeLM:
            num_nextn_predict_layers = int(lm == "mtp")

            def get_decoder(self):
                return self._decode

            def _decode(self, **kwargs):
                forwards.append(kwargs["output_hidden_states"])
                kv = _FakeTensor((1,))
                caches.add(kv)
                return SimpleNamespace(
                    last_hidden_state=_FakeTensor((1, 1, 8)),
                    past_key_values=kv,
                )

            def __call__(self, **kwargs):
                out = self._decode(**kwargs)
                return SimpleNamespace(hidden_states=[out.last_hidden_state], past_key_values=out.past_key_values)

        class _UnknownLM(_FakeLM):
            pass

        class _FakeModel:
            config = SimpleNamespace(tts_config={
                "patch_size": 1, "history_size": 1, "latent_dim": 4,
                "prompt_format": "chat", "sampling_contract": "native", "decode_alignment": "new",
            })
            flowloss = _FakeFlow()
            model = _UnknownLM() if lm == "unknown" else _FakeLM()

            def parameters(self):
                return iter([_FakeTensor((1,))])

            def build_tts_prompt_ids(self, *args, **kwargs):
                return _FakeTensor((1, 4)), None

            def get_input_embeddings(self):
                return lambda ids: _FakeTensor((1, 4, 8))

            def stop_head(self, hidden):
                stop_probes.append(step_counter[0])
                return _FakeTensor((1, 1, 2), 1.0 if step_counter[0] >= total_steps else 0.0)

            def linear_proj_audio(self, sampled):
                return _FakeTensor((1, 1, 8))

        runner.model = _FakeModel()
        runner.engine = SimpleNamespace(tokenizer=object())
        runner._torch = SimpleNamespace(
            inference_mode=nullcontext,
            autocast=lambda **kw: nullcontext(),
            cuda=SimpleNamespace(is_available=lambda: device_type == "cuda", synchronize=Mock()),
            zeros=lambda *s, **kw: _FakeTensor(s),
            arange=lambda a, b, **kw: _FakeTensor((b - a,)),
            cat=lambda items, dim=1: _FakeTensor((1, len(items), 4)),
            long="long",
            float32="f32",
        )

        def finish_decode():
            if scenario == "cancel_tail":
                cancel.set()
            elif scenario == "fail_tail":
                raise RuntimeError("decoder failed")

        def _fake_decode(chunk_latents, *, kv, state, last_chunk, autocast_ctx):
            self.assertGreater(chunk_size, 0)
            decode_calls.append((chunk_latents.shape[1], last_chunk))
            self.assertLessEqual(len(active), 1)
            self.assertEqual(len(caches), 0 if last_chunk else 1)
            decoded_at.append(step_counter[0])
            if last_chunk:
                finish_decode()
            if len(decode_calls) == 1 and not last_chunk:
                # The streaming upsampler needs the next block for lookahead.
                return np.empty(0, np.float32), state, kv
            return np.full(441, len(decode_calls) / 32768, np.float32), state, kv

        def _whole(chunk_latents):
            self.assertEqual(chunk_size, 0)
            self.assertFalse(caches)
            self.assertLessEqual(len(active), 1)
            self.assertEqual(chunk_latents.shape[1], total_steps)
            finish_decode()
            return _FakeTensor((1, total_steps * 441))

        runner.model.audio = SimpleNamespace(infer_from_latent=_whole)
        runner._decode_vae_chunk = _fake_decode

        fake_inf = SimpleNamespace(seed_everything=lambda s: None)
        fake_pc = SimpleNamespace(
            BASE_PROTOCOL="base",
            NATIVE_FP32_SAMPLING="native",
            OLD_SHIFT_DECODE_ALIGNMENT="old",
            decode_alignment=lambda cfg: alignment,
            prompt_format=lambda cfg: "chat",
            sampling_contract=lambda cfg: "native",
        )
        clock = SimpleNamespace(perf_counter=lambda: step_counter[0] * (0.15 if overloaded else 0.04))
        with patch("voice_ming_tiny.server.time", clock), patch.dict(sys.modules, {
            "ming_tiny": SimpleNamespace(),
            "ming_tiny.inference": fake_inf,
            "ming_tiny.prompt_contract": fake_pc,
            "ming_tiny.modeling_bailing_moe_v3": SimpleNamespace(BailingMoeV3ForCausalLM=_FakeLM),
        }):
            # Also verify server rejects hybrid missing ref_text
            with self.assertRaisesRegex(ValueError, "逐字稿"):
                list(runner.stream_pcm44k(
                    {"text": "hi", "mode": "hybrid", "ref_audio": "a.wav", "ref_text": ""},
                    threading.Event(),
                ))
            payload = {"text": "hi", "mode": "freeform", "stream_chunk_steps": chunk_size,
                       "min_decode_steps": minimum, "max_decode_steps": maximum}
            for scenario in prior_runs:
                if scenario == "preload":
                    with redirect_stderr(StringIO()):
                        runner._warmup()
                    runner._torch.cuda.synchronize.assert_called_once()
                    self.assertEqual(decoded_at[:2], [4, 6])
                    self.assertTrue(decode_calls[-1][1])
                elif scenario == "cancel_first":
                    stream = runner.stream_pcm44k(payload, cancel)
                    self.assertTrue(next(stream))
                    cancel.set()
                    self.assertEqual(list(stream), [])
                    self.assertEqual(step_counter[0], 6 if device_type == "cuda" else 12)
                elif scenario == "fail_tail":
                    with self.assertRaisesRegex(RuntimeError, "decoder failed"):
                        next(runner.stream_pcm44k(payload, cancel))
                else:
                    self.assertEqual(list(runner.stream_pcm44k(payload, cancel)), [])
                self.assertFalse(caches)
                self.assertFalse(active)
                self.assertFalse(runner._gpu_lock.locked())
                cancel.clear()
                decode_calls.clear()
                decoded_at.clear()
                step_counter[0] = 0
                forwards.clear()
                stop_probes.clear()
            scenario = None
            stream = runner.stream_pcm44k(payload, cancel)
            first = next(stream)
            self.assertTrue(first)
            if device_type == "cuda" and chunk_size == 6 and minimum == 13:
                self.assertEqual(decoded_at[:2], [4, 6])
                self.assertEqual(step_counter[0], min(total_steps, 12) if overloaded else 6)
            chunks = [first, *stream]

        expected_forwards = min(maximum, total_steps + int(alignment == "new"))
        self.assertEqual(forwards, [lm != "reference"] * expected_forwards)
        self.assertEqual(stop_probes, list(range(minimum, expected_forwards + int(alignment == "old"))))
        self.assertFalse(caches)
        self.assertFalse(active)
        self.assertFalse(runner._gpu_lock.locked())
        if not chunk_size:
            self.assertEqual(chunks, [first])
            self.assertEqual(len(first), total_steps * 441 * 2)
            self.assertEqual(decode_calls, [])
            return

        self.assertEqual(sum(n for n, _ in decode_calls), total_steps)
        self.assertTrue(decode_calls[-1][1], decode_calls)
        self.assertTrue(all(not last for _, last in decode_calls[:-1]), decode_calls)
        self.assertTrue(all(n > 0 for n, _ in decode_calls))
        if chunk_size != 6 or device_type == "cpu":
            self.assertTrue(all(n == chunk_size for n, _ in decode_calls[:-1]))
        elif total_steps == 58:
            self.assertEqual(decode_calls[-3:-1], [(6, False), (6, False)])
        if overloaded:
            self.assertEqual(len(first), 2 * 441 * 2)
            self.assertTrue(all(n == 6 for n, _ in decode_calls[2:-1]))
        # Each decoder output carries its call number. Check that withheld
        # opening samples arrive once, in order, including on an early stop.
        expected = [1] if len(decode_calls) == 1 else range(2, len(decode_calls) + 1)
        np.testing.assert_array_equal(np.frombuffer(b"".join(chunks), "<i2"), np.repeat(list(expected), 441))


if __name__ == "__main__":
    unittest.main()
