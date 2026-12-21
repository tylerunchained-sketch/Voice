"""Portable distribution self-check. No desktop integration, capture, playback or login."""
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from package_plugins import build_env, manager_window


def check(module):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtCore import QEventLoop, QSettings, QTimer
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    if module == "package_plugins":
        manager = manager_window()
        manager.close()
        return

    for dependency in ("PySide6.QtNetwork", "comtypes", "httpx", "numpy", "psutil", "scipy.signal", "sherpa_onnx",
                       "sounddevice", "websockets", "win32gui", "win32clipboard"):
        import_module(dependency)
    from opencc import OpenCC
    from pypinyin import lazy_pinyin
    from voice.desktop import VoicePanel
    from voice.service import interpreter
    from voice.t3_integration import _automation
    from voice.model_ui import ModelDialog
    from voice.windows import SystemVoice

    runtime = Path(sys.executable).resolve().parent
    if not sys.flags.isolated or not sys.flags.no_site or Path(interpreter()) != runtime / "python.exe":
        raise RuntimeError("unexpected interpreter")
    if any(not Path(entry).resolve().is_relative_to(runtime.parent) for entry in sys.path):
        raise RuntimeError("unexpected import path")
    if lazy_pinyin("语音") != ["yu", "yin"] or OpenCC("t2s").convert("語音") != "语音":
        raise RuntimeError("Chinese dictionary data failed to load")
    automation, uia = _automation()
    if not automation or not uia.UIA_EditControlTypeId:
        raise RuntimeError("UI Automation unavailable")
    del automation
    with tempfile.TemporaryDirectory() as temp:
        panel = VoicePanel(QSettings(str(Path(temp) / "check.ini"), QSettings.Format.IniFormat))
        model_dialog = ModelDialog(panel)
        model_dialog.reject()
        loop = QEventLoop()
        terminal = []

        def receive(message):
            if message.get("event") in ("done", "error", "stopped"):
                terminal.append(message)
                loop.quit()

        try:
            panel.service.result.connect(receive)
            panel.service.request("load", kind="tts", tts={"name": "windows", "options": {}})
            QTimer.singleShot(30000, loop, loop.quit)
            loop.exec()
            if not terminal or terminal[-1]["event"] != "done":
                raise RuntimeError(f"runtime check failed: {terminal}")
        finally:
            panel.shutdown()
            panel.close()
            app.processEvents()
        data = SystemVoice().synthesize("Voice", volume=90, rate=0)
        if not data.startswith(b"RIFF") or len(data) <= 44:
            raise RuntimeError("SAPI failed to return in-memory audio")
        bridge = runtime.parent / "app" / "voice" / "bridge"
        subprocess.run(
            [bridge / "node.exe", "-e", (
                "for(const m of ['discord.js', '@discordjs/voice', '@snazzah/davey',"
                " 'opusscript', 'prism-media', './bridge.cjs']) require(m);"
            )],
            check=True, timeout=30, cwd=bridge, env=build_env(temp, bridge),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


if __name__ == "__main__":
    check(sys.argv[1])
