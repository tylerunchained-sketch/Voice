"""Windows shortcuts. Only the right Alt key is consumed, and only while dictation is enabled."""
import ctypes as C
from ctypes import wintypes as W
import threading

from PySide6.QtCore import QObject, Signal

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
VK_RMENU = 0xA5
VK_OEM_3 = 0xC0
MOD_ALT = 1
MOD_NOREPEAT = 0x4000
WH_KEYBOARD_LL = 13
LLKHF_UP = 0x80
LLKHF_INJECTED = 0x10
STOP_ID = 0x4F03
HOOK = C.WINFUNCTYPE(C.c_ssize_t, C.c_int, W.WPARAM, W.LPARAM)


class RightAlt:
    """Debounce hardware repeat. Toggle by default, with an optional hold gesture."""

    def __init__(self, callback, hold=False):
        self.callback = callback
        self.hold = hold
        self.down = False

    def transition(self, pressed):
        if pressed != self.down:
            self.down = pressed
            if self.hold:
                self.callback("start" if pressed else "stop")
            elif pressed:
                self.callback("toggle")


class Shortcuts(QObject):
    stop = Signal()
    dictate = Signal(str)
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None
        self._thread_id = None
        self._ready = threading.Event()
        self._closing = threading.Event()

    def start(self, *, dictation, hold=False, stop=True):
        self.close()
        if not (dictation or stop):
            return
        self._closing.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, args=(dictation, hold, stop),
                                        name="Voice shortcuts", daemon=True)
        self._thread.start()

    def _run(self, dictation, hold, stop):
        api = C.WinDLL("user32", use_last_error=True)
        api.SetWindowsHookExW.argtypes = [C.c_int, HOOK, W.HINSTANCE, W.DWORD]
        api.SetWindowsHookExW.restype = W.HANDLE
        api.CallNextHookEx.argtypes = [W.HANDLE, C.c_int, W.WPARAM, W.LPARAM]
        api.CallNextHookEx.restype = C.c_ssize_t
        api.UnhookWindowsHookEx.argtypes = [W.HANDLE]
        key = RightAlt(self.dictate.emit, hold)

        @HOOK
        def right_alt(code, message, data):
            if code == 0 and C.c_uint32.from_address(data).value == VK_RMENU:
                flags = C.c_uint32.from_address(data + 8).value
                if not flags & LLKHF_INJECTED and (key.down or not flags & LLKHF_UP):
                    key.transition(not bool(flags & LLKHF_UP))
                    return 1
            return api.CallNextHookEx(None, code, message, data)

        msg = W.MSG()
        api.PeekMessageW(C.byref(msg), None, 0, 0, 0)
        self._thread_id = C.windll.kernel32.GetCurrentThreadId()
        registered = stop and api.RegisterHotKey(None, STOP_ID, MOD_ALT | MOD_NOREPEAT, VK_OEM_3)
        hook = None
        try:
            if stop and not registered:
                self.error.emit("Alt + 反引号已被占用。仍可在面板按 Esc 停止。")
            if dictation:
                hook = api.SetWindowsHookExW(WH_KEYBOARD_LL, right_alt, None, 0)
                if not hook:
                    self.error.emit("未能启用右 Alt 听写，请检查 Windows 快捷键设置。")
            self._ready.set()
            while not self._closing.is_set() and api.GetMessageW(C.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == STOP_ID:
                    self.stop.emit()
        finally:
            if hook:
                api.UnhookWindowsHookEx(hook)
            if registered:
                api.UnregisterHotKey(None, STOP_ID)
            self._ready.set()

    def close(self):
        self._closing.set()
        if self._thread and self._thread.is_alive():
            if self._ready.wait(1) and self._thread_id:
                post = C.WinDLL("user32", use_last_error=True).PostThreadMessageW
                post.argtypes = [W.DWORD, W.UINT, W.WPARAM, W.LPARAM]
                post(self._thread_id, WM_QUIT, 0, 0)
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                raise RuntimeError("无法退出快捷键线程")
        self._thread = None
        self._thread_id = None
