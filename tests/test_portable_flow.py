"""Optional release test with an isolated copy of the actual Windows application and a public ASR model."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from zipfile import ZipFile


@unittest.skipUnless(os.environ.get("VOICE_TEST_ARCHIVE"), "set VOICE_TEST_ARCHIVE to the Windows release ZIP")
class PortableTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN"), "set VOICE_TEST_QWEN to an extracted model")
    def test_packaged_voice_panel_and_real_worker(self):
        self.run_package("--scenario", os.environ["VOICE_TEST_QWEN"],
                         long_test=os.environ.get("VOICE_TEST_WALL_CLOCK") == "1")

    @unittest.skipUnless(os.environ.get("VOICE_TEST_QWEN_ARCHIVE"), "set VOICE_TEST_QWEN_ARCHIVE to a model archive")
    def test_import_model_in_portable_app_then_reopen(self):
        self.run_package("--import-model", os.environ["VOICE_TEST_QWEN_ARCHIVE"])

    @unittest.skipUnless(os.environ.get("VOICE_TEST_DEMO_MODELS") and os.environ.get("VOICE_TEST_DEMO_WHEEL"),
                         "set VOICE_TEST_DEMO_MODELS and VOICE_TEST_DEMO_WHEEL")
    def test_agent_adds_both_external_engines_from_a_clean_copy(self):
        from tools.package import sha
        from tools.package_plugins import build_env
        archive = Path(os.environ["VOICE_TEST_ARCHIVE"]).resolve(strict=True)
        self.assertEqual(sha(archive), archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split()[0])
        source = Path(os.environ["VOICE_TEST_DEMO_MODELS"]).resolve(strict=True)
        wheel = Path(os.environ["VOICE_TEST_DEMO_WHEEL"]).resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="voice-plugins-") as tmp:
            home = Path(tmp)
            with ZipFile(archive) as bundle:
                bundle.extractall(home / "新装 Voice")
            target = home / "新装 Voice" / "Voice"
            (target / "Voice.profile").write_text("portable-plugins", encoding="ascii")
            env = build_env(home, target / "runtime")
            env["QT_QPA_PLATFORM"] = "offscreen"

            def run(*args, fail=False):
                result = subprocess.run([target / "VoiceCtl.exe", *args], cwd=home, env=env, timeout=120,
                                        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, int(fail), (args, result.stdout[-512:], result.stderr[-512:]))
                data = json.loads(result.stdout)
                self.assertIs(data["ok"], not fail, data)
                return data

            clean = run("list")
            self.assertEqual(clean["profile"], "portable-plugins")
            self.assertEqual(clean["selected"]["tts"], "")
            plan = run("guide", "--asr", "Qwen3-ASR", "--tts", "MeloTTS")
            self.assertEqual(plan["guide_version"], 1)
            self.assertEqual(plan["plans"]["asr"]["group"], "asr.qwen3_asr")
            self.assertEqual(plan["plans"]["tts"]["group"], "tts.vits")
            result = subprocess.run(
                [target / "runtime/python.exe", "-B", "-X", "utf8", Path(__file__).resolve(),
                 "--live-guide", source], cwd=home, env=env, timeout=150, capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(result.returncode, 0, result.stderr[-1200:])
            self.assertEqual(clean["selected"], run("list")["selected"])
            self.assertNotIn("tts.demo-piper", clean["groups"])
            self.assertNotIn("asr.demo-zipformer", clean["groups"])
            run("plugins", "install", wheel, "--offline")
            engines = run("catalog")["engines"]
            undo = []
            for kind, name, folder in (
                ("asr", "demo-zipformer", "sherpa-onnx-zipformer-small-en-2023-06-26"),
                ("tts", "demo-piper", "vits-piper-en_US-lessac-medium"),
            ):
                group = kind + "." + name
                self.assertIn(group, engines)
                self.assertEqual(run("schema", group)["fields"]["model"]["type"], "directory")
                args = ("setup", group, "--from", source / folder, "--language", "en")
                before = run(*args, "--dry-run")
                self.assertFalse(before["saved"])
                self.assertEqual(run("list")["selected"][kind], clean["selected"][kind])
                result = run(*args, "--if-revision", before["revision"])
                self.assertTrue(result["saved"])
                undo.append(result["undo_id"])
                self.assertEqual(run("list")["selected"][kind], name)
                check = run("verify", kind, "--language", "en")["verification"]
                if kind == "tts":
                    self.assertGreater(check["samples"], 1600)
                    self.assertGreater(check["peak"], 0)
                else:
                    self.assertIn("FOX", check["transcript"].upper())
                    self.assertEqual(run("list")["selected"]["tts"], "")
                run("setup", group, "--from", home, fail=True)
                self.assertEqual(run("get", group, "model")["values"]["model"], str(source / folder))
            for key in reversed(undo):
                run("undo", key)
            self.assertEqual(clean["selected"], run("list")["selected"])
            run("plugins", "rollback")
            self.assertEqual(clean["groups"], run("list")["groups"])

    def test_offline_companion_activation_removal_and_restore_preserve_real_reading_progress(self):
        from tools.package import sha
        from tools.package_plugins import build_env

        archive = Path(os.environ["VOICE_TEST_ARCHIVE"]).resolve(strict=True)
        self.assertEqual(sha(archive), archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split()[0])
        with tempfile.TemporaryDirectory(prefix="voice-books-") as tmp:
            home = Path(tmp)
            with ZipFile(archive) as package:
                package.extractall(home / "自选扩展")
            target = home / "自选扩展" / "Voice"
            (target / "Voice.profile").write_text("portable-books", encoding="ascii")
            env = build_env(home, target / "runtime")
            env["QT_QPA_PLATFORM"] = "offscreen"

            def run(*args, data=None, fail=False):
                result = subprocess.run([target / "VoiceCtl.exe", *args], cwd=home, env=env, timeout=90,
                                        input=json.dumps(data, ensure_ascii=False).encode() if data is not None else b"",
                                        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, int(fail), (args, result.stdout[-512:], result.stderr[-512:]))
                value = json.loads(result.stdout)
                self.assertIs(value["ok"], not fail, value)
                return value

            def manage(operation, **data):
                return run("extension", "companion", operation, "--data", "-", data=data)["result"]

            def check_panel(installed):
                # Reopen the actual packaged panel in a fresh interpreter after each registry change.
                self.assertIs(run("guide")["companion"]["installed"], installed)
                result = subprocess.run([
                    target / "runtime/python.exe", "-B", "-X", "utf8", "-c",
                    "from PySide6.QtWidgets import QApplication; "
                    "from voice.configuration import user_settings; from voice.desktop import VoicePanel; "
                    "app = QApplication([]); p = VoicePanel(user_settings()); p.show_page('settings'); p.show(); "
                    "app.processEvents(); assert p.asr.isVisible() and not p.tts.isVisible(); "
                    f"assert bool(hasattr(p,'film_link') and p.film_link.isVisible()) == {installed}; "
                    "p.shutdown(); p.close()",
                ], cwd=home, env=env, timeout=40, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, result.stderr[-1200:])

            group = "extension.companion"
            self.assertNotIn(group, run("list")["groups"])
            check_panel(False)
            self.assertFalse((target / "addons/companion").exists())
            catalog = run("plugins", "list")["standalone"]["companion"]
            addon = archive.with_name(catalog["filename"])
            self.assertEqual(sha(addon), catalog["sha256"])
            run("plugins", "install", "companion", "--offline", fail=True)
            run("plugins", "install", addon, "--offline")
            check_panel(True)
            self.assertFalse(run("get", group, "enabled")["values"]["enabled"])
            fields = run("schema", group)["fields"]
            self.assertIn("profile_topics", fields)
            self.assertIn("add-reminder", manage("help"))
            channel = dict(guild="111000000000000000", user="111000000000000001",
                           channel="111000000000000002", profiles="reading=111000000000000003")
            run("apply", "-", data={group: {"enabled": True, "name": "海风", "timezone": "Europe/London"},
                                    "channel.discord": channel})
            ws = manage("init")
            self.assertTrue(ws["enabled"] and ws["mapped"])
            shelf = Path(ws["books"]).resolve()
            self.assertTrue(shelf.is_relative_to(home.resolve()))
            book = "第一段。" + "潮" * 3496 + "下一段是晴天。"
            (shelf / "航海故事.txt").write_text(book, encoding="utf8")
            entry, = manage("books", query="航海")["books"]
            self.assertEqual(manage("read", action="select", book=entry["book"])["status"], "selected")
            self.assertEqual(manage("read", action="continue")["text"], book[:3500])
            run("set", group, "enabled=false")
            self.assertFalse(manage("status")["enabled"])
            run("plugins", "remove", "voice-companion")
            check_panel(False)
            self.assertNotIn(group, run("list")["groups"])
            run("extension", "companion", "status", fail=True)
            run("plugins", "rollback")
            check_panel(True)
            self.assertFalse(manage("status")["enabled"])
            run("set", group, "enabled=true")
            self.assertEqual(manage("read", action="continue")["text"], book[3500:])
            self.assertEqual(run("get", group, "name")["values"]["name"], "海风")
            self.assertEqual((shelf / "航海故事.txt").read_text(encoding="utf8"), book)

    def run_package(self, scenario, path, *, long_test=False):
        from tools.package import sha
        from tools.package_plugins import build_env

        archive = Path(os.environ["VOICE_TEST_ARCHIVE"]).resolve(strict=True)
        model = Path(path).resolve(strict=True)
        digest = archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split()[0]
        self.assertEqual(sha(archive), digest)
        with tempfile.TemporaryDirectory(prefix="voice-portable-test-") as root:
            home = Path(root)
            testdir = home / "只用发行包 Voice"
            with ZipFile(archive) as bundle:
                bundle.extractall(testdir)
            runtime = testdir / "Voice" / "runtime"
            env = build_env(home, runtime)
            env["QT_QPA_PLATFORM"] = "offscreen"
            if long_test:
                env["VOICE_TEST_WALL_CLOCK"] = "1"
            timeout = 510 if long_test else (330 if scenario == "--import-model" else 150)
            # Use the packaged interpreter. The only non-distribution file it runs is this test.
            result = subprocess.run(
                [runtime / "python.exe", "-B", "-X", "utf8", Path(__file__).resolve(),
                 scenario, home, model], cwd=home, env=env, timeout=timeout,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 77:
                self.skipTest("requires an English or Chinese system voice")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("PORTABLE_FLOW_OK", result.stdout)
            if long_test:
                for line in result.stdout.splitlines():
                    if line.startswith("WALL_CLOCK_OK"):
                        print(line, flush=True)
                self.assertIn("WALL_CLOCK_OK", result.stdout)


def emulate_client(home):
    assert sys.argv[3:] == ["thread", "send", "--json", "test", "-"]
    body = sys.stdin.buffer.read().decode("utf8")
    with (home / "received.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(body) + "\n")
    print(json.dumps(dict(threadId="test", runId="unit-test", delivery="queued")))


def emulate_device(home):
    import asyncio
    import sounddevice as sd

    # Stand in only for PortAudio hardware. Run the real capture queue, decoding, routing and Qt pipe.
    class Device:
        def __init__(self, **options):
            assert options["samplerate"] == 16000 and options["channels"] == 1
            self.callback = options["callback"]
            self.timer = None

        def start(self):
            data = (home / "in.pcm").read_bytes()
            if (home / "long.test").exists():
                block = (data + bytes(32000 * 10))[:32000 * 10]
                loop = asyncio.get_running_loop()
                started = loop.time()
                offset = 0

                def feed():
                    nonlocal offset
                    pos = offset % len(block)
                    chunk = block[pos:pos + 3200]
                    self.callback(chunk, len(chunk) // 2, None, None)
                    offset += len(chunk)
                    self.timer = loop.call_at(started + (offset + 3200) / 32000, feed)

                self.timer = loop.call_later(0.1, feed)
                return
            for pos in range(0, len(data), 1024):
                block = data[pos:pos + 1024]
                self.callback(block, len(block) // 2, None, None)

        def stop(self):
            if self.timer:
                self.timer.cancel()
                self.timer = None

        def close(self):
            pass

    sd.RawInputStream = Device
    sd.InputStream = sd.OutputStream = sd.RawOutputStream = None
    from voice.runtime import serve
    asyncio.run(serve())


def prepare_from_archive(app, home, archive):
    """Take the same offline setup path as a new user, with only the file picker substituted."""
    from unittest.mock import patch

    from PySide6.QtCore import QSettings, QTimer
    from PySide6.QtWidgets import QFileDialog

    from voice.desktop import VoicePanel
    from voice.model_source import MODEL_DIR
    from voice.model_ui import ModelDialog

    location = home / "离线模型 Voice"
    panel = VoicePanel(QSettings(str(home / "test.ini"), QSettings.Format.IniFormat))
    progress = []

    def choose():
        dialog = app.activeModalWidget()
        if isinstance(dialog, ModelDialog):
            QTimer.singleShot(180000, dialog, dialog.reject)
            dialog.location.setText(str(location))
            dialog.local.click()
            if dialog.worker:
                dialog.worker.progress.connect(lambda stage, *_: progress.append(stage))

    try:
        panel.show()
        app.processEvents()
        assert not panel.tts.currentData() and not panel.nav.buttons["reader"].isVisible()
        assert not panel.playback_card.isVisible() and not hasattr(panel, "film_link")
        panel.show_page("settings")
        assert panel.asr.isVisible() and not panel.tts.isVisible()
        panel.show_page("home")
        assert panel.quick_asr.isVisible() and not panel.asr.currentData()
        assert panel.hotkey.isChecked() and not panel.hold.isChecked() and not panel.direct.isChecked()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(archive), "")):
            QTimer.singleShot(0, choose)
            panel.quick_asr.click()
        deadline = time.monotonic() + 60
        while panel.action:
            app.processEvents()
            assert time.monotonic() < deadline, panel.notice.text()
            time.sleep(0.005)
        assert "正在解压模型" in progress
        assert panel.asr.currentData() == "qwen3_asr" and "右 Alt" in panel.notice.text(), panel.notice.text()
        assert Path(panel.spec("asr")["options"]["model"]) == location / MODEL_DIR
    finally:
        panel.shutdown()
        panel.close()
    return location / MODEL_DIR


def scenario(home, model, *, install=False):
    from concurrent.futures import Future
    from dataclasses import replace
    from unittest.mock import patch

    from PySide6.QtCore import QProcess, QSettings
    from PySide6.QtWidgets import QApplication

    import voice
    from voice.audio import read_wav
    from voice.desktop import VoicePanel, apply_app_theme
    from voice.hotkeys import RightAlt
    from voice.t3_integration import ForegroundWindow
    from voice.windows import SystemVoice

    root = Path(sys.executable).resolve().parent.parent
    assert Path(voice.__file__).resolve().parent == root / "app/voice"
    assert sys.flags.isolated and all(Path(path).resolve().is_relative_to(root) for path in sys.path)

    app = QApplication([])
    apply_app_theme(app)
    speaker = SystemVoice()
    tokens = speaker.fields()[0]["choices"]
    pick = next(((v, "现在是语音输入测试。", "语音输入测试") for name, v in tokens if "Chinese" in name),
                next(((v, "We will meet at the train station.", "station") for name, v in tokens
                      if "English" in name), None))
    if not pick:
        sys.exit(77)
    voice_id, sample, ending = pick
    speaker.configure({"voice": voice_id})
    data = speaker.synthesize(sample, volume=95, rate=0)
    wave_file = home / "example.wav"
    wave_file.write_bytes(data)
    (home / "in.pcm").write_bytes(read_wav(data))
    launcher = home / "test-only.cmd"
    os.environ.update(VOICE_STUB_PYTHON=sys.executable, VOICE_STUB_PATH=__file__, VOICE_STUB_HOME=str(home))
    launcher.write_bytes(b'@echo off\r\n@"%VOICE_STUB_PYTHON%" -B -X utf8 "%VOICE_STUB_PATH%" '
                         b'--client "%VOICE_STUB_HOME%" %*\r\n')
    if install:
        model = prepare_from_archive(app, home, model)
    settings = QSettings(str(home / "test.ini"), QSettings.Format.IniFormat)
    settings.setValue("t3/launcher", str(launcher))
    settings.setValue("direct", True)
    panel = VoicePanel(settings)

    def wait_for(predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while not predicate():
            app.processEvents()
            if time.monotonic() >= deadline:
                raise AssertionError((panel.notice.text(), panel.transcript_note.text()))
            time.sleep(0.003)

    class TestWorker(QProcess):
        def start(self, program, args):
            assert args == ["-B", "-m", "voice.runtime"]
            return super().start(program, ["-B", "-X", "utf8", __file__, "--device", str(home)])

    try:
        panel.show()
        app.processEvents()
        if install:
            assert panel.service.process is None and not panel.quick_asr.isVisible()
            assert panel.hotkey.isChecked() and not panel.hold.isChecked()
            assert Path(panel.spec("asr")["options"]["model"]) == model
        else:
            panel._pending_model = model
            panel._load_pending_model()
            wait_for(lambda: panel.action is None)
        assert panel.asr.currentData() == "qwen3_asr", panel.notice.text()
        assert not panel.tts.currentData() and not panel.mute.isVisible()
        # First run with absolutely no patches in the native worker.
        panel._request("transcribe", path=str(wave_file))
        wait_for(lambda: panel.action is None)
        baseline = panel.transcript.toPlainText()
        assert ending in baseline.casefold(), (panel.notice.text(), baseline)
        panel.service.close()
        panel.hide()
        main = ForegroundWindow(77, 80, "T3 Code.exe", "Example", "t3code://app/#/local/test", "main", (9,))
        windows = [main, replace(main, composer="side"), replace(main, url="t3code://app/#/draft/other"),
                   ForegroundWindow(44, 33, "editor.exe", "Example", editor_id=(1,)), main, main]

        def snapshot():
            value = Future()
            value.set_result(current)
            return value

        started = []
        panel.service.result.connect(lambda m: started.append(m["id"]) if m["event"] == "recording" else None)
        key = RightAlt(panel.dictation.gesture)
        with patch("voice.service.QProcess", TestWorker), patch.object(panel.dictation, "_snapshot", snapshot), \
                patch("voice.dictation_ui.read_foreground_window", side_effect=lambda *a, **kw: current), \
                patch("voice.dictation_ui.local_environment_id", return_value="local"), \
                patch("voice.dictation.type_unicode") as insert:
            worker = None
            for index, current in enumerate(windows):
                key.transition(True)
                key.transition(True)
                key.transition(False)
                item = panel.dictation.recording
                assert item and panel.dictation.indicator.isVisible() and not panel.isVisible()
                wait_for(lambda: item.key in started)
                worker = worker or panel.service.process
                assert panel.service.process is worker
                if index == 4:
                    current = replace(main, editor_id=(11,))
                if index == 5:
                    panel.dictation.timer.timeout.emit()
                else:
                    key.transition(True)
                    key.transition(False)
                assert not panel.dictation.indicator.isVisible()
                wait_for(lambda: not panel.dictation.sessions)
                assert panel.transcript.toPlainText() == baseline
                expected = ["已排队发往 T3", "已填入 Side Chat", "已填入草稿", "已输入", "已保留转录", "5 分钟"][index]
                assert expected in panel.transcript_note.text(), (expected, panel.transcript_note.text())
            if os.environ.get("VOICE_TEST_WALL_CLOCK") == "1":
                (home / "long.test").touch()
                current = main
                boundary = time.monotonic()
                key.transition(True)
                key.transition(False)
                item = panel.dictation.recording
                wait_for(lambda: item.key in started)
                wait_for(lambda: time.monotonic() - boundary >= 60, 65)
                assert "01:00" in panel.dictation.indicator.text() or "00:59" in panel.dictation.indicator.text()
                wait_for(lambda: panel.dictation.recording is None, 250)
                elapsed = time.monotonic() - boundary
                assert 299.9 <= elapsed <= 303, elapsed
                wait_for(lambda: not panel.dictation.sessions)
                assert not panel.dictation.indicator.isVisible()
                assert "5 分钟" in panel.transcript_note.text(), panel.transcript_note.text()
                retained = panel.transcript.toPlainText()
                assert retained and ending in retained.casefold()
                print("WALL_CLOCK_OK", round(elapsed, 2), "seconds,", len(retained), "characters", flush=True)
            assert insert.call_count == 3
            assert [call.args[0] for call in insert.call_args_list] == [baseline] * 3
            assert [call.args[1] for call in insert.call_args_list] == [77, 77, 44]
        records = (home / "received.jsonl").read_text(encoding="utf-8").splitlines()
        assert list(map(json.loads, records)) == [baseline]
        panel.shutdown()
        settings.sync()
        assert baseline not in (home / "test.ini").read_text(encoding="utf8")
    finally:
        panel.shutdown()
        panel.close()
    print("PORTABLE_FLOW_OK")


def live_guide(source):
    """Follow the real VoiceCtl argv output from outside the application directory."""
    from PySide6.QtWidgets import QApplication
    from voice import configuration
    from voice.control import panel_controller
    from voice.desktop import VoicePanel

    app = QApplication([])
    settings = configuration.user_settings()
    cli = Path(sys.executable).resolve().parent.parent / "VoiceCtl.exe"

    def run(*args):
        with tempfile.TemporaryFile() as output:
            with subprocess.Popen([cli, *args], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE,
                                  creationflags=subprocess.CREATE_NO_WINDOW) as child:
                deadline = time.monotonic() + 65
                while child.poll() is None:
                    app.processEvents()
                    if time.monotonic() >= deadline:
                        child.kill()
                        raise TimeoutError(args)
                    time.sleep(.003)
                output.seek(0)
                result = json.loads(output.read())
                assert child.returncode == 0 and result["ok"], (args, result)
                app.processEvents()
                return result

    with panel_controller(settings) as host:
        assert host and host.available
        panel = host.panel = VoicePanel(settings)
        try:
            panel.show()
            app.processEvents()
            assert run("status")["running"] and not panel.nav.buttons["reader"].isVisible()
            plans = run("guide", "--asr", "Zipformer", "--asr-dir",
                        source / "sherpa-onnx-zipformer-small-en-2023-06-26",
                        "--tts", "Piper", "--tts-dir", source / "vits-piper-en_US-lessac-medium")["plans"]
            undo = []
            for kind in ("asr", "tts"):
                plan = plans[kind]
                assert plan["status"] == "planned", plan
                preview = run(*plan["dry_run"])
                assert not preview["saved"] and not preview.get("missing"), preview
                result = run(*plan["setup"], "--if-revision", preview["revision"])
                assert result["saved"] and result["running"] and result["applied"] == "ready", result
                undo.append(result["undo_id"])
                check = run(*plan["verify"])["verification"]
                assert panel.record.isEnabled() and panel.asr.currentData() == "transducer"
                if kind == "asr":
                    assert "FOX" in check["transcript"].upper(), check
                    assert not panel.nav.buttons["reader"].isVisible() and not panel.tts.currentData()
                else:
                    assert check["samples"] > 1600 and check["peak"] > 0, check
                    assert panel.nav.buttons["reader"].isVisible() and panel.tts.currentData() == "vits"
            panel.show_page("reader")
            panel.text.setPlainText("draft")
            run("undo", undo.pop())
            assert panel.record.isVisible() and not panel.nav.buttons["reader"].isVisible()
            assert panel.text.toPlainText() == "draft"
            run("undo", undo.pop())
            assert panel.quick_asr.isVisible()
        finally:
            panel.shutdown()
            panel.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--client"]:
        emulate_client(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["--device"]:
        emulate_device(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["--live-guide"]:
        live_guide(Path(sys.argv[2]))
    elif sys.argv[1:2] in (["--scenario"], ["--import-model"]):
        scenario(Path(sys.argv[2]), Path(sys.argv[3]), install=sys.argv[1] == "--import-model")
    else:
        unittest.main()
