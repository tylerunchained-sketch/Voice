"""Generated wheels and a local speech interface fixture. No downloads or model weights."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import wave
from zipfile import ZipFile

from voice.probe import _expression
from voice.settings_cli import _parser, execute
from voice.tts_skill import protocol_from_dict
from voice.tts_plugin import MissingFields


def fixture():
    # Service contract for this test only. POST /say accepts phrase, optional delivery,
    # speaker and locale. It interprets [laugh] and [breath] inline. Response is PCM WAV.
    return dict(format=1, engine="studio-probe", version="1.0.0", source="local test service /say v1",
                requirements="Test server only, no weights",
                protocol=dict(direction_mode="presets", tone_presets={"轻声": "softly", "兴奋": "excited"},
                              cues=["[laugh]", "[breath]"]),
                http=dict(text="phrase", direction="delivery", audio="wav", options=["speaker"],
                          constants={"locale": "zh"}))


@contextmanager
def service():
    received = []
    pcm = b"\x00\x20\x00\xe0" * 2400
    out = BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(307 if self.path == "/redirect" else 200)
            self.send_header("Content-Type", "audio/wav" if self.path != "/pcm" else "Audio/PCM ; rate=24000")
            if self.path == "/pcm":
                self.send_header("Content-Encoding", "Identity")
            if self.path == "/redirect":
                self.send_header("Location", "/say")
            self.end_headers()
            self.wfile.write({"/say": out.getvalue(), "/pcm": pcm}.get(self.path, b"broken"))

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join()


class BuilderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "tts.json"
        self.parser = _parser()

    def call(self, action, *args):
        return execute(None, self.parser.parse_args(["tts-plugin", action, str(self.file), *map(str, args)]))

    def write(self, spec):
        self.file.write_text(json.dumps(spec), encoding="utf-8")

    def test_draft_and_build_do_not_overwrite_or_collect_neighbouring_files(self):
        draft = self.call("init")
        with self.assertRaises(FileExistsError):
            self.call("init")
        with self.assertRaises(MissingFields) as caught:
            self.call("check")
        self.assertEqual(caught.exception.missing, draft["missing"])
        (self.root / "unrelated.wav").write_bytes(b"unrelated")
        self.write(fixture())
        built = self.call("build", "--out", self.root)
        with self.assertRaises(FileExistsError):
            self.call("build", "--out", self.root)
        with ZipFile(built["wheel"]) as wheel:
            package = "voice_tts_studio_probe/"
            self.assertFalse(any(n.endswith((".wav", "tts.json")) for n in wheel.namelist()))
            self.assertEqual(json.loads(wheel.read(package + "protocol.json")), built["protocol"])
            self.assertIn(built["protocol"]["compact_prompt"], wheel.read(package + "SKILL.md").decode())
            self.assertIn("voice.v1.tts", wheel.read("voice_tts_studio_probe-1.0.0.dist-info/entry_points.txt").decode())

    def test_rejects_missing_contradictory_or_unsafe_mappings(self):
        for section, patch in (
            ("", dict(engine="windows")), ("", dict(engine="../escape")), ("", dict(version="1\nx")),
            ("protocol", dict(direction_mode="none")), ("protocol", dict(tone_presets={})),
            ("protocol", dict(tone_presets={"bad name": "x"})), ("protocol", dict(cues=["a", "A"])),
            ("protocol", dict(cues=["-->"])), ("protocol", dict(cues=["x" * 2010])),
            ("http", dict(direction="")), ("http", dict(direction="phrase")), ("http", dict(audio="mp3")),
            ("http", dict(options=["api_key"])), ("http", dict(constants={"speaker": 1})),
            ("http", dict(extra="unmapped")),
        ):
            spec = fixture()
            (spec[section] if section else spec).update(patch)
            self.write(spec)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.call("build", "--out", self.root)
        self.assertFalse(list(self.root.glob("*.whl")))

    def test_plain_and_free_prompts_match_the_actual_parser(self):
        for mode in ("free", "none"):
            spec = fixture()
            spec["protocol"] = dict(direction_mode=mode, cues=[])
            if mode == "free":
                spec["protocol"].update(max_direction_chars=4)
            else:
                del spec["http"]["direction"]
            self.write(spec)
            checked = self.call("check")
            protocol = protocol_from_dict(checked["protocol"])
            piece, details = _expression(protocol, checked["sample"])
            self.assertEqual(details["visible"], "你好。")
            self.assertEqual(piece.direction, "轻柔" if mode == "free" else None)
            self.assertNotIn("cue:", checked["skill"])
            with self.assertRaises(ValueError):
                _expression(protocol, "<!-- tone: 不支持的五个字 -->Hi.")
            with self.assertRaises(ValueError):
                _expression(protocol, "<!-- cue: [laugh] -->Hi.")

    def test_check_and_build_reject_invalid_generated_probe_before_writing_wheel(self):
        for text in ("你好。世界。", "Hello! How are you?", "---", "..."):
            self.write(dict(fixture(), sample_text=text))
            for op, args in (("check", ()), ("build", ("--out", self.root))):
                with self.subTest(text=text, op=op), self.assertRaisesRegex(ValueError, "sample_text"):
                    self.call(op, *args)
        self.assertFalse(list(self.root.glob("*.whl")))

    def test_breeze_expression_probe_validates_mapped_cues(self):
        from voice.breeze_protocol import BREEZE_PROTOCOL
        for alias, tag in (("[调侃笑]", "[笑]"), ("[短叹]", "[叹气]"), ("[长叹]", "[叹气]")):
            with self.subTest(alias=alias):
                piece, details = _expression(BREEZE_PROTOCOL, f"<!-- cue: {alias} -->算了。")
                self.assertEqual(details["visible"], "算了。")
                self.assertIn(tag, piece.text)
                self.assertNotIn(alias, details["spoken"])

    def test_sdk_is_checked_without_importing_it(self):
        spec = fixture()
        del spec["http"]
        self.write(spec)
        adapter = self.root / "local.py"
        adapter.write_text("class Adapter: pass\n", encoding="utf8")
        with self.assertRaises(ValueError):
            self.call("check", "--adapter", adapter)
        adapter.write_text("raise AssertionError('must not run')\nclass Adapter:\n"
                           "    async def stream_pcm(self, piece):\n        yield piece.text.encode()\n", encoding="utf8")
        built = self.call("build", "--adapter", adapter, "--out", self.root)
        self.assertIsNone(built["required_options"])


@unittest.skipUnless(os.getenv("VOICE_TEST_TTS_RUNTIME"), "set VOICE_TEST_TTS_RUNTIME to the portable runtime zip")
class PortableBuilderTests(unittest.TestCase):
    def test_clean_portable_lifecycle(self):
        from tools.package import sha, stage_application
        from tools.package_plugins import build_env

        archive = Path(os.environ["VOICE_TEST_TTS_RUNTIME"]).resolve(strict=True)
        self.assertEqual(sha(archive), archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split()[0])
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = home / "干净 副本" / "Voice"
        # Exercise exactly the current staging manifest with a clean runtime and real launcher.
        with ZipFile(archive) as package:
            for name in package.namelist():
                if name.startswith("Voice/runtime/") or name == "Voice/VoiceCtl.exe":
                    package.extract(name, target.parent)
        stage_application(target)
        (target / "Voice.profile").write_text("tts-wheel-test", encoding="ascii")
        env = build_env(home, target / "runtime")
        base, received = self.enterContext(service())

        def ctl(*args, fail=False):
            proc = subprocess.run([target / "VoiceCtl.exe", *args], cwd=home, env=env, capture_output=True,
                                  timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(proc.returncode, int(fail), (args, proc.stdout.decode()[-700:], proc.stderr[-350:]))
            data = json.loads(proc.stdout)
            self.assertIs(data["ok"], not fail)
            return data

        before = ctl("list")
        self.assertEqual(before["profile"], "tts-wheel-test")
        self.assertNotIn("tts_plugin", ctl("guide", "--asr", "unregistered"))
        guide = ctl("guide", "--tts", "studio-probe")
        self.assertEqual(guide["plans"]["tts"]["status"], "unknown")
        author = guide["tts_plugin"]
        self.assertTrue((target / author["docs"]).is_file())
        draft = ctl(*author["init"])
        self.assertEqual(ctl(*author["check"], fail=True)["missing"], draft["missing"])
        Path(draft["spec"]).write_text(json.dumps(fixture()), encoding="utf-8")
        preview = ctl(*author["check"])
        built = ctl(*author["build"])
        self.assertEqual(sha(Path(built["wheel"])), built["sha256"])
        ctl(*built["install"])
        installed = ctl(*built["guide"])
        self.assertEqual(installed["plans"]["tts"]["group"], "tts.studio-probe")
        skill = ctl(*installed["tts_skill"]["after_setup"])
        self.assertEqual(skill["skill"], preview["skill"])
        self.assertEqual(skill["protocol"]["cues"], ["[laugh]", "[breath]"])
        check = subprocess.run([target / "runtime/python.exe", "-B", "-X", "utf8", target / "tools/check_plugin.py",
                                "tts", built["engine"]], cwd=home, env=env, capture_output=True, timeout=45,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(check.returncode, 0, check.stderr[-400:])
        self.assertEqual(json.loads(check.stdout)["tts_protocol"], skill["protocol"])
        self.assertTrue(ctl(*built["tts_skill"], "--known", skill["revision"])["unchanged"])
        self.assertEqual(set(ctl(*built["schema"])["fields"]), {"endpoint", "speaker"})
        self.assertEqual(ctl("setup", "tts.studio-probe", "--dry-run")["missing"], ["endpoint", "speaker"])
        options = home / "options.json"
        for url in ("http://example.invalid:9000", base + "/redirect", base + "/invalid"):
            options.write_text(json.dumps(dict(endpoint=url, speaker="a")), encoding="utf-8")
            ctl(*built["setup"], fail=True)
            self.assertEqual(before["selected"], ctl("list")["selected"])
        self.assertEqual(len(received), 2)
        options.write_text(json.dumps(dict(endpoint=base + "/say", speaker="a")), encoding="utf-8")
        dry = ctl(*built["dry_run"])
        receipt = ctl(*built["probe"])["verification"]
        self.assertEqual(receipt["visible"], "你好。")
        self.assertEqual(receipt["direction"], "softly")
        self.assertEqual(receipt["spoken"], "[laugh] 你好。")
        self.assertEqual(received[-1], dict(phrase="[laugh] 你好。", delivery="softly", speaker="a", locale="zh"))
        self.assertEqual(receipt["sample_rate"], 24000)
        self.assertGreater(receipt["samples"], 4800)
        self.assertGreater(receipt["peak"], 0)
        self.assertEqual(before["selected"], ctl("list")["selected"])
        saved = ctl(*built["setup"], "--if-revision", dry["revision"])
        self.assertNotIn("delivery", received[-1])
        self.assertEqual(ctl("tts-skill")["entry_point"], "studio-probe")
        ctl("verify", "tts", "--expression", "<!-- tone: 兴奋 --><!-- cue: [breath] -->好。")
        self.assertEqual(received[-1]["delivery"], "excited")
        self.assertEqual(received[-1]["phrase"], "[breath] 好。")
        ctl("verify", "tts", "--expression", "<!-- cue: [unsupported] -->好。", fail=True)
        self.assertEqual(len(received), 5)
        bad = home / Path(built["wheel"]).name
        bad.write_bytes(b"invalid wheel")
        ctl("plugins", "install", bad, "--offline", fail=True)
        self.assertEqual(ctl("tts-skill")["revision"], skill["revision"])
        ctl(*built["verify"])
        ctl("setup", "tts.studio-probe", "--option", "endpoint=" + base + "/invalid", fail=True)
        self.assertEqual(ctl("get", "tts.studio-probe", "endpoint")["values"]["endpoint"], base + "/say")
        free = fixture()
        free.update(engine="free-probe", sample_text="Hello.", free_example="speak softly",
                    usage="Use short English directions.")
        free["protocol"] = dict(direction_mode="free", max_direction_chars=30, cues=["[laugh]"])
        Path(draft["spec"]).write_text(json.dumps(free), encoding="utf8")
        other = ctl(*author["build"])
        ctl(*other["install"])
        self.assertIn(free["usage"], ctl(*other["tts_skill"])["skill"])
        self.assertEqual(ctl(*other["probe"])["verification"]["visible"], "Hello.")
        self.assertEqual(received[-1]["delivery"], free["free_example"])
        self.assertEqual(received[-1]["phrase"], "[laugh] Hello.")
        ctl(*other["remove"])
        plain = ctl("tts-plugin", "build", target / author["example"], "--out", home / "plain")
        source = Path(__file__).resolve().parents[1] / author["example"]
        rebuilt = execute(None, _parser().parse_args(
            ["tts-plugin", "build", str(source), "--out", str(home / "source")]))
        self.assertEqual(plain["sha256"], rebuilt["sha256"])
        ctl(*plain["install"])
        self.assertEqual(ctl(*plain["tts_skill"])["protocol"]["direction_mode"], "none")
        chosen = ctl("setup", "tts.kokoro-http", "--option", "endpoint=" + base + "/pcm",
                     "--option", "voice=af_bella", "--text", "Hello.")
        self.assertEqual(received[-1], dict(model="kokoro", input="Hello.", voice="af_bella", response_format="pcm"))
        self.assertEqual(ctl("tts-skill")["entry_point"], "kokoro-http")
        ctl("undo", chosen["undo_id"])
        self.assertEqual(ctl("tts-skill")["entry_point"], "studio-probe")
        ctl("undo", saved["undo_id"])
        ctl(*plain["remove"])
        ctl(*built["remove"])
        self.assertEqual(ctl("list")["groups"], before["groups"])
        ctl(*built["rollback"])
        self.assertEqual(ctl(*built["tts_skill"])["revision"], skill["revision"])
        ctl(*built["remove"])
        self.assertEqual(ctl("list")["selected"], before["selected"])

        # Real Windows speech through a hand-written adapter. Memory only, no output device.
        sdk = home / "adapter.py"
        sdk.write_text(
            "import asyncio\n"
            "class Adapter:\n"
            "    async def stream_pcm(self, piece):\n"
            "        from voice.windows import SystemVoice\n"
            "        from voice.audio import read_wav\n"
            "        wav = await asyncio.to_thread(SystemVoice().synthesize, piece.text, volume=100, rate=0)\n"
            "        yield read_wav(wav, 24000)\n", encoding="utf-8")
        spec = dict(format=1, engine="sapi-probe", version="1.0.0", source="Windows SAPI via SystemVoice",
                    requirements="Installed system voice", sample_text="This is a test.",
                    protocol=dict(direction_mode="none", cues=[]))
        Path(draft["spec"]).write_text(json.dumps(spec), encoding="utf8")
        custom = ctl(*author["build"], "--adapter", sdk)
        ctl(*custom["install"])
        options.write_text("{}", encoding="utf8")
        sample = ctl(*custom["probe"])["verification"]
        self.assertGreater(sample["peak"], 0)
        self.assertGreater(sample["samples"], 2400)
        ctl(*custom["remove"])
        self.assertEqual(ctl("list")["groups"], before["groups"])
