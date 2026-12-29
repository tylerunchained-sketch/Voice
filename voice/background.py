"""Notification area, optional desktop shortcuts and project-specific T3 narration."""
from concurrent.futures import Future
from threading import Lock

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .hotkeys import Shortcuts
from .t3_activity import T3Activity
from .t3_replies import T3ReplyWatcher, project_key


class Background(QObject):
    speak = Signal(str, int, object, object)
    activity_error = Signal(object, bool)

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.shortcuts = Shortcuts(self)
        self.shortcuts.stop.connect(panel.stop)
        self.shortcuts.dictate.connect(panel.dictation.gesture)
        self.shortcuts.error.connect(panel._notify)
        self.tray = QSystemTrayIcon(panel.windowIcon(), self)
        menu = QMenu(panel)
        menu.addAction("打开 / 隐藏面板", self.toggle)
        self.stop_action = menu.addAction("停止播报", panel.stop)
        menu.addAction("切换 T3 直聊", panel.direct.click)
        self.mute_action = menu.addAction("切换静音", panel.mute.click)
        menu.addAction("重启 Discord 语音桥", panel.restart_bridge)
        menu.addSeparator()
        menu.addAction("退出 Voice", QApplication.instance().quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.toggle() if reason == QSystemTrayIcon.ActivationReason.Trigger else None
        )
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self._lock = Lock()
        self.watcher = None
        self.generation = 0
        self.available = False
        self.speak.connect(self._read)
        self.activity_error.connect(self._activity_status)
        self._shortcuts = None
        self.projects = ()
        self.automatic = False
        self._launcher = None
        self.configure()

    def toggle(self):
        if self.panel.isVisible() and not self.panel.isMinimized():
            self.panel.hide()
        else:
            self.panel.raise_panel()

    def configure(self):
        panel = self.panel
        speech = bool(panel.tts.currentData())
        self.stop_action.setVisible(speech)
        self.mute_action.setVisible(speech)
        keys = (bool(panel.asr.currentData() and panel.hotkey.isChecked()), panel.hold.isChecked(),
                speech and panel.global_stop.isChecked())
        self.tray.setToolTip("Voice (Alt + 反引号停止播报)" if keys[2] else "Voice")
        if keys != self._shortcuts:
            self._shortcuts = keys
            self.shortcuts.start(dictation=keys[0], hold=keys[1], stop=keys[2])
            if keys[0]:
                panel.service.start()
        automatic = speech and panel.settings.value("t3/reply_mode") == "auto"
        projects = tuple(name for name, enabled in panel.projects.items() if enabled) if speech and not automatic else ()
        launcher = panel.settings.value("t3/launcher", "") if not automatic else None
        self.narrate = panel.narration.isChecked()
        changed = self.projects != projects
        self.projects = projects
        if self.watcher and (automatic != self.automatic or not (projects or automatic) or launcher != self._launcher):
            self.clear()
            self.watcher.close()
            self.watcher = None
            if self.automatic:
                panel.reply_error.hide()
        self.automatic = automatic
        self._launcher = launcher
        if (automatic or projects) and not self.watcher:
            watcher = T3ReplyWatcher(lambda: self.projects, launcher=launcher, narrate=lambda: self.narrate,
                                     ready=lambda: self.available, speak=self._offer, include_project=True,
                                     generation=self.generation,
                                     activity=T3Activity() if automatic else None,
                                     report=lambda failed: self.activity_error.emit(watcher, failed))
            self.watcher = watcher
            self.watcher.start()
        elif changed and self.watcher:
            self.watcher.refresh()

    def _activity_status(self, watcher, failed):
        if self.watcher is watcher:
            self.panel.reply_error.setVisible(failed)

    def _offer(self, text, final, project=None, generation=None):
        # Only acknowledge a reply when the GUI actually accepts playback. A recording
        # can start in between the watcher checking readiness and Qt handling its signal.
        with self._lock:
            if generation is None:
                generation = self.generation
            elif generation != self.generation:
                return {"status": "cleared"}
            if not self.available:
                return {"status": "busy"}
        accepted = Future()
        self.speak.emit(text, generation, accepted, (project, final))
        try:
            return accepted.result(timeout=0.5)
        except TimeoutError:
            if accepted.cancel():
                return {"status": "busy"}
            return accepted.result()

    def _read(self, text, generation, accepted, source):
        project, final = source
        if not accepted.set_running_or_notify_cancel():
            return
        status = "busy"
        try:
            if (generation != self.generation or (not final and not self.narrate)
                    or (project is not None and not (self.automatic and project == "")
                        and not any(project_key(p) == project for p in self.projects))):
                status = "cleared"
            elif self.available:
                status = "skipped"
                self.panel._read(text)
                if self.panel.action == "read":
                    status = "queued"
        except Exception:
            status = "failed"
        finally:
            accepted.set_result({"status": status})

    def clear(self):
        with self._lock:
            self.generation += 1
        if self.watcher:
            self.watcher.clear_pending()

    def close(self):
        self.available = False
        self.clear()
        self.shortcuts.close()
        self.tray.hide()
        if self.watcher:
            self.watcher.close()
            self.watcher = None
