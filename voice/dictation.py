"""Right Alt dictation routing. No text insertion or sending for incomplete recordings."""
from dataclasses import dataclass
import threading
from typing import Callable

from .text_input import paste_text, type_unicode
from .t3_integration import (
    BeforeSend, CLI, ForegroundWindow, Target, UnknownDelivery, is_t3_process, local_environment_id,
    read_foreground_window, resolve_foreground, same_foreground,
)

CAPTURE_SECONDS = 300
HELD = "输入位置已变化，已保留转录，可直接复制。"
LIMIT_NOTE = "已到 5 分钟，转录已保留，未自动发送。"


@dataclass(frozen=True)
class Receipt:
    status: str
    note: str
    target: Target | None = None
    retryable: bool = False


class Dictation:
    """A single recording. Capture both focus edges before recognition completes."""

    def __init__(self, start: ForegroundWindow | None, *, direct: bool, cli: CLI,
                 focus: Callable = read_foreground_window, environment: Callable = local_environment_id,
                 insert: Callable | None = None, paste=False):
        self.start = start
        self.direct = direct
        self.cli = cli
        self.focus = focus
        self.environment = environment
        self.insert = insert or type_unicode
        self.paste = paste
        self.end = None
        self.text = ""
        self.receipt = None
        self.last_diag = {}
        self._lock = threading.Lock()
        self.cancelled = threading.Event()

    def _current(self):
        if self.cancelled.is_set():
            self.last_diag["focus_fail"] = "cancelled"
            return False
        if not self.start:
            self.last_diag["focus_fail"] = "missing_start"
            return False
        if not self.end:
            self.last_diag["focus_fail"] = "missing_end"
            return False
        if not same_foreground(self.end, self.start):
            self.last_diag["focus_fail"] = "end_mismatch"
            return False
        current = self.focus(self.start.hwnd)
        if not same_foreground(current, self.start):
            self.last_diag["focus_fail"] = "dispatch_mismatch"
            self.last_diag["current_proc"] = current.process_name if current else ""
            return False
        if self.cancelled.is_set():
            self.last_diag["focus_fail"] = "cancelled"
            return False
        self.last_diag.pop("focus_fail", None)
        return True

    def deliver(self, text: str, end: ForegroundWindow | None, *, limited=False):
        with self._lock:
            if self.receipt:
                return self.receipt
            self.text, self.end = text, end
            self.last_diag = {
                "direct": self.direct,
                "paste": self.paste,
                "limited": bool(limited),
                "start_proc": self.start.process_name if self.start else "",
                "end_proc": end.process_name if end else "",
                "composer": self.start.composer if self.start else "",
                "has_url": bool(self.start and self.start.url),
                "has_editor": bool(self.start and self.start.editor_id),
            }
            # If an unexpected exception follows dispatch, repeat callbacks must never type or send.
            self.receipt = Receipt("unknown", "投递结果未知，请先查看原对话或输入框。")
            if limited:
                self.receipt = Receipt("limit", LIMIT_NOTE)
            elif not text.strip():
                self.receipt = Receipt("empty", "没有识别到文字")
            elif not self._current():
                self.receipt = Receipt("held", HELD)
            elif self.direct and is_t3_process(self.start.process_name):
                route = resolve_foreground(self.start, self.environment())
                self.last_diag["route_status"] = route.status
                self.last_diag["route_via"] = route.via
                if not self.start.editor_id or not self.start.url:
                    self.last_diag["reason"] = "missing_t3_identity"
                    self.receipt = Receipt("held", HELD)
                elif route.status == "draft_paste":
                    self.receipt = self._type("已填入 Side Chat" if self.start.composer == "side" else "已填入草稿")
                elif route.status == "accepted" and self.start.composer == "main":
                    self.receipt = self._send(route.target)
                else:
                    self.last_diag["reason"] = "unclaimed_t3_route"
                    self.receipt = Receipt("held", "无法确认当前 T3 对话，已保留转录。")
            else:
                self.receipt = self._type("已输入")
            self.last_diag["status"] = self.receipt.status
            return self.receipt

    def _type(self, note):
        if not self._current():
            return Receipt("held", HELD)
        try:
            if self.paste:
                paste_text(self.text, self.start.hwnd, self._current, self.insert)
            else:
                self.insert(self.text, self.start.hwnd)
        except OSError:
            self.last_diag["type_error"] = "paste_failed" if self.paste else "type_failed"
            return Receipt("held", "Windows 未能完整输入，请核对输入框，转录已保留。")
        return Receipt("inserted", note)

    def _send(self, target, *, manual=False):
        # A retry button takes focus itself. An explicit retry is bound to the original
        # verified local thread, never to whichever window is now in front.
        if (self.cancelled.is_set() or (not manual and not self._current())
                or resolve_foreground(self.start, self.environment()).target != target):
            return Receipt("held", HELD, target)
        try:
            status = self.cli.send(target, self.text)
        except BeforeSend as error:
            return Receipt("failed", str(error), target, retryable=True)
        except (OSError, UnknownDelivery, RuntimeError):
            return Receipt("unknown", "投递结果未知，请先查看目标 T3 对话再决定是否重发。", target)
        return Receipt("sent", "已排队发往 T3" if status == "queued" else "已发往 T3", target)

    def retry(self):
        with self._lock:
            if self.receipt and self.receipt.retryable:
                target = self.receipt.target
                self.receipt = Receipt("unknown", "投递结果未知，请先查看目标 T3 对话。", target)
                self.receipt = self._send(target, manual=True)
            return self.receipt
