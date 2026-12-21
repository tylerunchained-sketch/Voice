"""UI coordinator for rapid dictations. Capture window identity before scheduling UI Automation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
import time
import uuid

from PySide6.QtCore import QObject, QTimer, Signal, Qt

from .dictation import CAPTURE_SECONDS, Dictation, Receipt
from .preferences import read_json
from .t3_integration import CLI, local_environment_id, read_foreground_window
from .widgets import RecordingIndicator


@dataclass
class Session:
    key: str
    start: object
    direct: bool
    cancel: threading.Event
    started: float = field(default_factory=time.perf_counter)
    options: dict | None = None
    launcher: str = ""
    end: object = None
    text: str = ""
    limited: bool = False
    dispatched: bool = False
    router: Dictation | None = None


class DictationUI(QObject):
    changed = Signal()
    update = Signal(str, str, bool)
    finished = Signal(object, object)
    notice = Signal(str)

    def __init__(self, panel, service):
        super().__init__(panel)
        self.panel = panel
        self.service = service
        self.indicator = RecordingIndicator()
        self.timer = QTimer(self, singleShot=True, interval=CAPTURE_SECONDS * 1000)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(lambda: self.release(limited=True))
        self.probes = ThreadPoolExecutor(2, "Voice focus")
        self.delivery = ThreadPoolExecutor(1, "Voice dictation")
        self._closed = False
        self.sessions = {}
        self.recording = self.latest = None
        self.finished.connect(self._finish)

    def _snapshot(self):
        import win32gui

        hwnd = win32gui.GetForegroundWindow()
        direct = self.recording.direct if self.recording else self.panel.direct.isChecked()
        return self.probes.submit(read_foreground_window, hwnd, require_composer=direct) if hwnd else None

    def gesture(self, action):
        if self._closed:
            return
        if self.recording:
            if action in ("toggle", "stop"):
                self.release()
            return
        if action == "stop":
            return
        spec = self.panel.spec("asr")
        if not spec["name"]:
            self.notice.emit("请先在设置里选择语音识别引擎")
            return
        if self.panel.action in ("live", "record"):
            self.notice.emit("麦克风正在使用中")
            return
        key = uuid.uuid4().hex
        item = Session(key, self._snapshot(), self.panel.direct.isChecked(), threading.Event())
        item.options = read_json(self.panel.settings, "dictation", {})
        item.launcher = self.panel.settings.value("t3/launcher", "")
        self.recording = self.latest = self.sessions[key] = item
        self.indicator.begin(item.started, hold=self.panel.hold.isChecked())
        self.timer.start()
        self.changed.emit()
        if self.panel.action == "read":
            if self.panel.background:
                self.panel.background.clear()
            self.service.stop()
        self.service.dictate(key, asr=spec, input=self.panel.input_device())

    def release(self, limited=False):
        item = self.recording
        if item is None:
            return
        limited = limited or time.perf_counter() - item.started >= CAPTURE_SECONDS
        item.end = self._snapshot() if not limited else None
        item.limited = limited
        self.recording = None
        self.timer.stop()
        self.indicator.end()
        self.service.end_dictation(item.key, limited=limited)
        self.changed.emit()

    def handle(self, message):
        item = self.sessions.get(message["id"])
        if self._closed or not item or item.cancel.is_set() or item.dispatched:
            return
        event = message["event"]
        if event == "partial":
            if self.latest is item:
                self.update.emit(message["text"], "识别中…", False)
        elif event == "transcript":
            item.text = message["text"]
            item.dispatched = True
            item.limited |= bool(message.get("limited"))
            if self.recording is item:
                self.release(limited=True)
            if message.get("incomplete"):
                self._finish(item, Receipt("held", "录音丢帧，转录可能不完整，未自动发送。"))
            else:
                if self.latest is item:
                    self.update.emit(item.text, "正在核对输入位置…", False)
                self.delivery.submit(self._deliver, item, item.launcher)
        elif event in ("error", "stopped"):
            item.text = message.get("partial", "")
            if self.recording is item:
                self.recording = None
                self.timer.stop()
                self.indicator.end()
            self._finish(item, Receipt("error", message.get("text") or "已取消听写"))

    def _deliver(self, item, launcher, *, retry=False):
        try:
            if retry:
                item.router.cli = CLI(launcher, item.cancel)
                result = item.router.retry()
            else:
                try:
                    start = item.start.result(timeout=2) if item.start else None
                    end = item.end.result(timeout=2) if item.end else None
                except Exception:
                    start = end = None
                if item.options and item.text.strip():
                    from .dictation_text import process

                    try:
                        corrected = process(item.text, item.options, start.process_name if start else "")
                        if not corrected.strip():
                            raise ValueError("规则处理后没有文字")
                        item.text = corrected
                    except Exception as error:
                        if not item.cancel.is_set():
                            self.finished.emit(item, Receipt("held", f"文字校正失败，已保留原文。{error}"))
                        return
                options = item.options or {}
                lines = options.get("paste_apps")
                apps = {app.strip().casefold() for app in lines.splitlines() if app.strip()} if isinstance(lines, str) else set()
                paste = bool(options.get("paste") or (start and start.process_name.casefold() in apps))
                item.router = Dictation(start, direct=item.direct, cli=CLI(launcher, item.cancel), paste=paste,
                                        focus=lambda hwnd: read_foreground_window(hwnd, require_composer=item.direct),
                                        environment=local_environment_id)
                item.router.cancelled = item.cancel
                result = item.router.deliver(item.text, end, limited=item.limited)
        except Exception:
            result = item.router.receipt if item.router else None
            if result is None:
                result = Receipt("held", "无法确认输入位置，转录已保留。")
        if not item.cancel.is_set():
            self.finished.emit(item, result)

    def _finish(self, item, result):
        if self._closed or self.sessions.get(item.key) is not item:
            return
        self.sessions.pop(item.key)
        if not item.cancel.is_set():
            if result.status == "sent" and self.panel.background and self.panel.background.watcher:
                self.panel.background.watcher.refresh()
            if self.latest is item:
                self.update.emit(item.text, result.note, result.retryable)
                if result.status in ("error", "unknown", "failed", "held", "limit"):
                    self.notice.emit(result.note)
            if item.text:
                self.panel.remember(item.text, result.note)
        self.changed.emit()

    def retry(self):
        item = self.latest
        if (not self._closed and item and item.key not in self.sessions and item.router
                and item.router.receipt and item.router.receipt.retryable):
            self.sessions[item.key] = item
            self.update.emit(item.text, "正在重试…", False)
            self.delivery.submit(self._deliver, item, self.panel.settings.value("t3/launcher", ""), retry=True)
            self.changed.emit()

    def cancel(self):
        self.timer.stop()
        self.indicator.end()
        for item in tuple(self.sessions.values()):
            item.cancel.set()
            self.service.end_dictation(item.key, cancel=True)
        self.sessions.clear()
        self.latest = self.recording = None
        if not self._closed:
            self.changed.emit()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()
        self.indicator.close()
        self.probes.shutdown(wait=False, cancel_futures=True)
        self.delivery.shutdown(wait=False, cancel_futures=True)
