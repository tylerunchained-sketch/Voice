import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from voice import plugins, worker
from voice.desktop import VoicePanel, apply_app_theme


def silent_wav():
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(bytes(3200))
    return output.getvalue()


class CoreTests(unittest.TestCase):
    def test_discovery_does_not_import_plugins(self):
        entry = Mock()
        entry.name = "sample"
        with patch.object(plugins, "_installed", return_value=[entry]):
            self.assertIn("sample", plugins.names("asr"))
            entry.load.assert_not_called()
            self.assertIs(plugins.load("asr", "sample"), entry.load.return_value.return_value)

    def test_duplicates_do_not_pick_arbitrary_engine(self):
        entry = Mock()
        entry.name = "sample"
        with patch.object(plugins, "_installed", return_value=[entry, entry]):
            with self.assertRaisesRegex(ValueError, "重名"):
                plugins.load("tts", "sample")
            entry.load.assert_not_called()

    def test_synthesis_validates_plugin_output(self):
        with patch.object(plugins, "load") as load:
            load.return_value.synthesize.return_value = silent_wav()
            data = worker.synthesize("test", "hello", 90, -1)
            load.return_value.synthesize.assert_called_once_with("hello", volume=90, rate=-1)
            with self.assertRaises(ValueError):
                worker.validate_wav(data[:-4])
            with self.assertRaises(ValueError):
                worker.synthesize("test", "  ", 90, 0)

    @unittest.skipUnless(sys.platform == "win32", "Windows SAPI required")
    def test_windows_speech_to_memory(self):
        with patch("winsound.PlaySound") as play:
            worker.process(dict(action="read", name="windows", text="Hello Voice", volume=85, rate=0))
        play.assert_called_once()
        data = play.call_args.args[0]
        worker.validate_wav(data)
        with wave.open(BytesIO(data), "rb") as audio:
            self.assertEqual(audio.getframerate(), 16000)
            self.assertTrue(any(audio.readframes(audio.getnframes())))


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_app_theme(cls.app)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = QSettings(str(self.root / "test.ini"), QSettings.Format.IniFormat)
        self.panel = VoicePanel(self.settings)
        self.addCleanup(self.panel.close)
        self.panel.show()
        self.app.processEvents()

    def test_mute_and_navigation(self):
        panel = self.panel
        self.assertFalse(panel.nav.buttons["reader"].isVisible())
        panel._enable_tts(panel.tts.findData("windows"))
        panel.nav.buttons["reader"].click()
        self.assertEqual(panel.pages.currentIndex(), 1)
        self.assertFalse(panel.read.isEnabled())
        panel.text.setPlainText("测试")
        self.assertTrue(panel.read.isEnabled())
        panel.mute.click()
        panel.read_aloud()
        self.assertIsNone(panel.worker)
        self.assertFalse(panel.read.isEnabled())
        panel.mute.click()
        self.assertTrue(panel.read.isEnabled())

    def test_transcription_and_recovery(self):
        # A separate Python package, visible to the worker through standard metadata.
        meta = self.root / "sample-1.dist-info"
        meta.mkdir()
        (meta / "METADATA").write_text("Name: sample\nVersion: 1\n")
        (meta / "entry_points.txt").write_text("[voice.v1.asr]\ntest-local = sample:ASR\n")
        (self.root / "sample.py").write_text(
            "class ASR:\n    def transcribe(self, wav):\n"
            "        assert wav[:4] == b'RIFF'\n        return 'hello world'\n")
        path = self.root / "sample.wav"
        path.write_bytes(silent_wav())
        panel = self.panel
        with patch.dict(os.environ, PYTHONPATH=str(self.root)):
            for name in ("test-local", "no-such-engine"):
                panel.start(dict(action="transcribe", name=name, path=str(path)))
                self.assertTrue(panel.worker.waitForFinished(5000))
                self.assertIsNone(panel.worker)
                self.assertEqual(panel.transcript.toPlainText(), "hello world")
                self.assertTrue(panel.tts.isEnabled())
            self.assertIn("no-such-engine", panel.notice.text())

    def test_stop_cancels_pending_worker(self):
        panel = self.panel
        panel.start(dict(action="transcribe", name="missing", path="missing"))
        panel.stop()
        self.app.processEvents()
        self.assertIsNone(panel.worker)
        self.assertEqual(panel.notice.text(), "已停止")
        self.assertTrue(panel.tts.isEnabled())
