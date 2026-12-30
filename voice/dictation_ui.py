"""UI coordinator for rapid dictations. Capture window identity before scheduling UI Automation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
import time
import uuid

from PySide6.QtCore import QObject, QTimer, Signal, Qt

from .dictation import CAPTURE_SECONDS, Dictation, Receipt
from .dictation_log import DictationLogger
from .preferences import read_json
from .t3_integration import CLI, local_environment_id, read_foreground_window
from .widgets import ProcessingIndicator, RecordingIndicator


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
    partial: str = ""
    limited: bool = False
    dispatched: bool = False
    retrying: bool = False
    superseded_held: set = field(default_factory=set)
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
        self.processing = ProcessingIndicator()
        settings = getattr(panel, "settings", None)
        settings_path = settings.fileName() if settings is not None and hasattr(settings, "fileName") else None
        self.log = DictationLogger(settings_path)
        self.timer = QTimer(self, singleShot=True, interval=CAPTURE_SECONDS * 1000)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(lambda: self.release(limited=True))
        self.probes = ThreadPoolExecutor(2, "Voice focus")
        self.delivery = ThreadPoolExecutor(1, "Voice dictation")
        self._last_delivery = None
        self._closed = False
        self.sessions = {}
        self.recording = self.latest = self._retry_item = None
        self.finished.connect(self._finish)

    def _sync_processing(self):
        if self._closed or self.recording is not None or not self.sessions:
            self.processing.end()
        else:
            self.processing.show_pending(len(self.sessions))

    def _can_display(self, item):
        return (self.latest is item or self.latest is None
                or (not self.latest.dispatched and not self.latest.text and not self.latest.partial))

    def _has_retryable(self):
        item = self._retry_item
        return bool(item and item.key not in self.sessions and item.router
                    and item.router.receipt and item.router.receipt.retryable)

    def can_retry_key(self, key):
        return bool(key and self._has_retryable() and self._retry_item.key == key)

    def clear_retry(self):
        self._retry_item = None

    def clear_unseen_held(self):
        if self.latest is not None:
            self.latest.superseded_held.clear()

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
        if (self.panel.action == "unload" and self.panel._loading_kind == "asr"
                or getattr(self.panel, "_unload_after_stop", None) == "asr"):
            self.notice.emit("识别模型正在卸载，完成后再按右 Alt 即可听写。")
            return
        spec = self.panel.spec("asr")
        if not spec["name"]:
            self.notice.emit("请先在设置里选择语音识别引擎")
            return
        if self.panel.action in ("live", "record"):
            self.notice.emit("麦克风正在使用中")
            return
        key = uuid.uuid4().hex
        had_pending = bool(self.sessions)
        item = Session(key, self._snapshot(), self.panel.direct.isChecked(), threading.Event())
        item.options = read_json(self.panel.settings, "dictation", {})
        item.launcher = self.panel.settings.value("t3/launcher", "")
        self.recording = self.latest = self.sessions[key] = item
        self.processing.end()
        self.indicator.begin(item.started, hold=self.panel.hold.isChecked())
        self.timer.start()
        self.update.emit("", "录音中…（上一条仍在识别）" if had_pending else "录音中…", self._has_retryable())
        self.log.record("gesture_start", id=key[:8], asr=spec.get("name"), direct=item.direct,
                        pending=len(self.sessions))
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
        elapsed = time.perf_counter() - item.started
        limited = limited or elapsed >= CAPTURE_SECONDS
        item.end = self._snapshot() if not limited else None
        item.limited = limited
        self.recording = None
        self.timer.stop()
        self.indicator.end()
        self._sync_processing()
        if self.latest is item:
            self.update.emit("", "正在识别…", self._has_retryable())
        self.log.record("release", id=item.key[:8], duration_s=round(elapsed, 2), limited=limited,
                        pending=len(self.sessions))
        self.service.end_dictation(item.key, limited=limited)
        self.changed.emit()

    def handle(self, message):
        item = self.sessions.get(message["id"])
        if self._closed or not item or item.cancel.is_set() or item.dispatched:
            return
        event = message["event"]
        if event == "recording":
            self.log.record("recording_started", id=item.key[:8])
        elif event == "partial":
            text = message["text"]
            if text:
                item.partial = text
            self.log.record("partial", id=item.key[:8], text_len=len(text))
            if self._can_display(item):
                if text and self._retry_item is not None and self._retry_item is not item:
                    self._retry_item = None
                note = "识别中…" if self.latest is item else "上一条识别中…"
                self.update.emit(text, note, self._has_retryable() if not text else False)
        elif event == "transcript":
            item.text = message["text"]
            item.dispatched = True
            item.limited |= bool(message.get("limited"))
            self.log.record("transcript", id=item.key[:8], text_len=len(item.text),
                            limited=item.limited, incomplete=bool(message.get("incomplete")))
            if self.recording is item:
                self.release(limited=True)
            if message.get("incomplete"):
                self._finish(item, Receipt("held", "录音丢帧，转录可能不完整，未自动发送。"))
            else:
                if self._can_display(item):
                    if item.text and self._retry_item is not None and self._retry_item is not item:
                        self._retry_item = None
                    note = "正在核对输入位置…" if self.latest is item else "正在核对上一条输入位置…"
                    self.update.emit(item.text, note, False)
                self._last_delivery = self.delivery.submit(self._deliver, item, item.launcher)
        elif event in ("error", "stopped"):
            item.text = message.get("partial") or item.partial
            self.log.record("runtime_terminal", id=item.key[:8], kind=event,
                            has_partial=bool(item.text), partial_len=len(item.text))
            if self.recording is item:
                self.recording = None
                self.timer.stop()
                self.indicator.end()
            self._finish(item, Receipt("error", message.get("text") or "已取消听写"))

    def _deliver(self, item, launcher, *, retry=False):
        t0 = time.perf_counter()
        try:
            if retry:
                item.router.cli = CLI(launcher, item.cancel)
                result = item.router.retry()
                self.log.record("deliver_result", id=item.key[:8], elapsed_ms=round((time.perf_counter() - t0) * 1000),
                                text_len=len(item.text), status=result.status, retrying=True)
            else:
                start = end = None
                start_err = end_err = ""
                try:
                    start = item.start.result(timeout=2) if item.start else None
                except Exception as exc:
                    start_err = type(exc).__name__
                try:
                    end = item.end.result(timeout=2) if item.end else None
                except Exception as exc:
                    end_err = type(exc).__name__
                if start_err or end_err:
                    self.log.record("snapshot_error", id=item.key[:8], start_err=start_err, end_err=end_err)
                if item.options and item.text.strip():
                    from .dictation_text import process

                    try:
                        corrected = process(item.text, item.options, start.process_name if start else "")
                        if not corrected.strip():
                            raise ValueError("规则处理后没有文字")
                        item.text = corrected
                    except Exception as error:
                        self.log.record("correction_error", id=item.key[:8], error_code=type(error).__name__)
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
                self.log.record("deliver_result", id=item.key[:8], elapsed_ms=round((time.perf_counter() - t0) * 1000),
                                text_len=len(item.text), **item.router.last_diag)
        except Exception as exc:
            result = item.router.receipt if item.router else None
            if result is None:
                result = Receipt("held", "无法确认输入位置，转录已保留。")
            self.log.record("deliver_exception", id=item.key[:8], error_code=type(exc).__name__, status=result.status)
        if not item.cancel.is_set():
            self.finished.emit(item, result)

    def _finish(self, item, result):
        if self._closed or self.sessions.get(item.key) is not item:
            return
        self.sessions.pop(item.key)
        was_retry = item.retrying
        item.retrying = False
        self._sync_processing()
        self.log.record("finish", id=item.key[:8], status=result.status, text_len=len(item.text),
                        is_latest=(self.latest is item), retrying=was_retry, pending=len(self.sessions))
        if not item.cancel.is_set():
            if result.status == "sent" and self.panel.background and self.panel.background.watcher:
                self.panel.background.watcher.refresh()
            if item.text:
                if was_retry:
                    updater = getattr(self.panel, "update_recent", None)
                    if callable(updater):
                        updater(item.key, result.note)
                else:
                    self.panel.remember(item.text, result.note)
                    tagger = getattr(self.panel, "tag_recent", None)
                    if callable(tagger):
                        tagger(item.key)
            undelivered = result.status in ("error", "unknown", "failed", "held", "limit")
            if not undelivered:
                for pending in self.sessions.values():
                    pending.superseded_held.discard(item.key)
                if self.latest is not None:
                    self.latest.superseded_held.discard(item.key)
            if self.latest is item:
                note = result.note
                if item.superseded_held:
                    note = f"{note} · 上一条未自动输入的转录已在「历史」保留"
                    item.superseded_held.clear()
                self._retry_item = item if result.retryable else None
                self.update.emit(item.text, note, result.retryable)
                if undelivered:
                    self.notice.emit(note)
            else:
                can_display = self._can_display(item)
                if can_display:
                    self._retry_item = item if result.retryable else None
                    prefix = "上一条重试：" if was_retry else "上一条："
                    self.update.emit(item.text, f"{prefix}{result.note}", result.retryable)
                elif self._retry_item is item and not result.retryable:
                    self._retry_item = None
                if was_retry and not can_display:
                    self.notice.emit(f"上一条重试结果：{result.note}")
                elif undelivered:
                    if item.text:
                        if self.latest is not None and self.latest.key in self.sessions:
                            self.latest.superseded_held.add(item.key)
                        self.notice.emit(f"上一条转录未自动输入（已在「历史」保留）：{result.note}")
                    else:
                        self.notice.emit(f"上一条听写失败：{result.note}")
        self.changed.emit()

    def retry(self):
        item = self._retry_item
        if (not self._closed and item and item.key not in self.sessions and item.router
                and item.router.receipt and item.router.receipt.retryable):
            item.retrying = True
            self.sessions[item.key] = item
            if self._can_display(item):
                self.update.emit(item.text, "正在重试…", False)
            self._sync_processing()
            self._last_delivery = self.delivery.submit(
                self._deliver, item, self.panel.settings.value("t3/launcher", ""), retry=True)
            self.changed.emit()

    @property
    def delivering(self):
        # Cancellation clears sessions immediately. The single FIFO worker may still be typing.
        return self._last_delivery is not None and not self._last_delivery.done()

    def cancel(self):
        self.timer.stop()
        self.indicator.end()
        self.processing.end()
        for item in tuple(self.sessions.values()):
            item.cancel.set()
            item.retrying = False
            self.service.end_dictation(item.key, cancel=True)
        self.sessions.clear()
        self.latest = self.recording = self._retry_item = None
        if not self._closed:
            self.changed.emit()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.log.close()
        self.cancel()
        self.indicator.close()
        self.processing.close()
        self.probes.shutdown(wait=False, cancel_futures=True)
        self.delivery.shutdown(wait=False, cancel_futures=True)
