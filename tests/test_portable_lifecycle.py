"""Optional Windows release test. Only the disposable copy gets desktop substitutes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid
from zipfile import ZipFile


def isolate_desktop(package, profile):
    (package / "Voice.profile").write_text(profile, encoding="ascii")
    (package / "Voice.home").write_text("parent-v1", encoding="ascii")
    modules = package / "app/voice"
    # SingleInstance's mutex is shared even by different profiles. Give BOTH
    # entry points private names before running anything from this archive.
    windows = modules / "win_process.py"
    source = windows.read_text(encoding="utf-8")
    for name in (r"Local\VoiceFrameworkDesktopMutex_v1", r"Local\VoiceFrameworkPanelRaise_v1"):
        if source.count(name) != 1:
            raise ValueError("Review single-instance isolation before running this package")
        source = source.replace(name, name + "_" + profile)
    windows.write_text(source, encoding="utf-8")

    # Exercise the real enable_desktop and Qt event loop without registering
    # hotkeys, showing a native tray icon or starting audio/channel workers.
    with (modules / "desktop.py").open("a", encoding="utf-8") as stream:
        stream.write("""
from . import background

class TestTray(background.QSystemTrayIcon):
    visible = False
    isSystemTrayAvailable = staticmethod(lambda: True)

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def isVisible(self):
        return self.visible

def forbidden(*args, **kwargs):
    Path(__file__).with_name("worker-started").touch()
    raise AssertionError("Unexpected audio, channel or conversation worker")

class ObservedPanel(VoicePanel):
    def showEvent(self, event):
        Path(__file__).with_name("panel-shown").touch()
        super().showEvent(event)

VoicePanel = ObservedPanel
_tray_available = lambda *args: True
background.QSystemTrayIcon = TestTray
background.Shortcuts.start = lambda *args, **kwargs: None
background.T3ReplyWatcher.start = forbidden
Service.start = forbidden
""")

    # Act like a pre-lifecycle panel only while the test marker exists.
    control = modules / "control.py"
    source = control.read_text(encoding="utf-8")
    read = "request = json.loads(bytes(peer.readLine()))"
    if source.count(read) != 1:
        raise ValueError("Review legacy panel fixture")
    control.write_text(source.replace(read, read + '''
            marker = Path(__file__).with_name("legacy")
            if marker.exists():
                with marker.open("a", encoding="ascii") as log:
                    print(request.get("action"), request.get("lifecycle"), file=log)
                self._reply(peer, dict(ok=True, result=dict(running=True, revision="old",
                            sessions={}, instance=self.panel.control_id)))
                return'''), encoding="utf-8")
    return modules / "legacy"


@unittest.skipUnless(os.name == "nt" and os.environ.get("VOICE_TEST_ARCHIVE"),
                     "set VOICE_TEST_ARCHIVE to the Windows release ZIP")
class PortableLifecycleTests(unittest.TestCase):
    def test_background_lifecycle(self):
        from tools.package import sha
        from tools.package_plugins import build_env
        from voice.win_process import CREATE_SUSPENDED, WindowsJob

        archive = Path(os.environ["VOICE_TEST_ARCHIVE"]).resolve(strict=True)
        self.assertEqual(sha(archive), archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split()[0])
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="voice-life-")))
        with ZipFile(archive) as bundle:
            bundle.extractall(home / "测试 安装")
        package = home / "测试 安装/Voice"
        self.assertIn("VoiceCtl.exe app status", (package / "AGENTS.md").read_text(encoding="utf-8"))
        profile = "life-" + uuid.uuid4().hex
        legacy = isolate_desktop(package, profile)
        env = build_env(home, package / "runtime")
        env["QT_QPA_PLATFORM"] = "offscreen"
        job = WindowsJob()
        self.addCleanup(job.close)
        self.addCleanup(job.terminate_and_wait, 10)

        def run(*args, code=0):
            # Own launcher descendants before the CLI can start the desktop.
            with subprocess.Popen([package / "VoiceCtl.exe", *args], cwd=home, env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  creationflags=subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED) as proc:
                try:
                    job.adopt_suspended(proc.pid)
                    out, err = proc.communicate(timeout=50)
                except BaseException:
                    proc.kill()
                    raise
            self.assertEqual(proc.returncode, code, (args, out[-512:], err[-512:]))
            data = json.loads(out)
            self.assertIs(data["ok"], code == 0, data)
            return data

        def app(action, *args, error=None):
            data = run("app", action, *args, code=int(error is not None))
            if error:
                self.assertEqual(data["error"], error, data)
            else:
                self.assertEqual(data["action"], action, data)
            return data

        def current():
            state = app("status")
            self.assertIs(state["running"], True)
            self.assertIs(state["panel_visible"], False)
            self.assertIs(state["recording"], False)
            self.assertIs(state["busy"], False)
            self.assertEqual(state["blockers"], [])
            self.assertTrue(state["instance"])
            return state["instance"]

        clean = run("list")
        self.assertEqual(clean["profile"], profile)
        for kind in ("asr", "tts", "channel", "agent"):
            self.assertFalse(clean["selected"][kind])
        self.assertIs(app("status")["running"], False)
        started = app("start", "--without-tts")
        first = current()
        self.assertEqual(started["instance"], first)
        self.assertIs(started["changed"], True)
        self.assertIs(app("start")["changed"], False)
        self.assertEqual(current(), first)
        for action in ("stop", "restart"):
            plan = app(action, "--dry-run", "--instance", first)
            self.assertIs(plan["dry_run"], True)
            self.assertIs(plan["changed"], False)
            self.assertEqual(current(), first)

            legacy.touch()
            app(action, error="unsupported")
            requests = legacy.read_text(encoding="ascii").splitlines()
            self.assertEqual(set(requests), {"status status"})
            legacy.unlink()
            self.assertEqual(current(), first)

        restarted = app("restart", "--instance", first, "--wait-idle", "2")
        second = current()
        self.assertNotEqual(second, first)
        self.assertEqual(restarted["instance"], second)
        app("stop", "--instance", first, error="instance_changed")
        self.assertEqual(current(), second)
        self.assertIs(app("stop", "--instance", second)["changed"], True)
        stopped = app("status")
        self.assertIs(stopped["running"], False)
        self.assertIsNone(stopped["instance"])
        self.assertIs(app("stop")["changed"], False)
        self.assertFalse(legacy.with_name("panel-shown").exists())
        self.assertFalse(legacy.with_name("worker-started").exists())
