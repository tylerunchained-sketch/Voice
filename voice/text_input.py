"""Optional paste for editors that don't handle Windows Unicode input events."""
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
import struct
import time


class _Keyboard(C.Structure):
    _fields_ = [("vk", W.WORD), ("scan", W.WORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("extra", C.c_size_t)]


class _Input(C.Structure):
    # The keyboard payload occupies the same union as a larger MOUSEINPUT.
    _fields_ = [("kind", W.DWORD), ("key", _Keyboard), ("padding", C.c_byte * 8)]


def _send(batch, hwnd):
    api = C.WinDLL("user32", use_last_error=True)
    api.GetForegroundWindow.restype = W.HWND
    api.SendInput.argtypes = [W.UINT, C.POINTER(_Input), C.c_int]
    api.SendInput.restype = W.UINT
    if not hwnd or api.GetForegroundWindow() != hwnd:
        raise OSError("输入位置已变化")
    if api.SendInput(len(batch), batch, C.sizeof(_Input)) != len(batch):
        raise C.WinError(C.get_last_error())


def type_unicode(text, hwnd):
    """Use VK_PACKET. A line break is text, never a virtual Return key."""
    data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-16-le")
    units = memoryview(data).cast("H")
    batch = (_Input * (len(units) * 2))()
    for index, unit in enumerate(units):
        batch[2 * index] = _Input(1, _Keyboard(0, unit, 4))
        batch[2 * index + 1] = _Input(1, _Keyboard(0, unit, 6))
    _send(batch, hwnd)


def _paste_shortcut(hwnd):
    batch = (_Input * 4)(*(
        _Input(1, _Keyboard(key, 0, flags)) for key, flags in ((17, 0), (86, 0), (86, 2), (17, 2))
    ))
    _send(batch, hwnd)


@contextmanager
def _clipboard(clipboard, owner):
    clipboard.OpenClipboard(owner)
    try:
        yield
    finally:
        clipboard.CloseClipboard()


def _write_text(clipboard, text, exclude):
    clipboard.EmptyClipboard()
    if text is not None:
        if exclude:
            clipboard.SetClipboardData(exclude, struct.pack("<I", 1))
        clipboard.SetClipboardText(text, 13)  # CF_UNICODETEXT


def _stage(clipboard, owner, text):
    # Avoid destroying non-text data and delayed formats such as copied files,
    # rich text or an application's private paste records. Use VK_PACKET instead.
    exclude = clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
    with _clipboard(clipboard, owner):
        fmt = clipboard.EnumClipboardFormats(0)
        formats = set()
        while fmt:
            if fmt not in (1, 7, 13, 16):  # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE
                return None
            formats.add(fmt)
            fmt = clipboard.EnumClipboardFormats(fmt)
        if formats and 13 not in formats:
            return None
        previous = clipboard.GetClipboardData(13) if formats else None
        try:
            _write_text(clipboard, text, exclude)
        except Exception:
            _write_text(clipboard, previous, None)
            raise
        return previous, clipboard.GetClipboardSequenceNumber()


def _restore(clipboard, owner, previous, stamp):
    # A user copy made while the target processed Ctrl+V always wins.
    for _ in range(10):
        try:
            with _clipboard(clipboard, owner):
                if clipboard.GetClipboardSequenceNumber() == stamp:
                    _write_text(clipboard, previous, None)
                return
        except Exception:
            time.sleep(0.02)
    raise OSError("未能还原剪贴板，请核对已输入的文字")


def paste_text(text, hwnd, still_current, fallback):
    import win32clipboard as clipboard
    import win32gui

    owner = None
    try:
        owner = win32gui.CreateWindow("STATIC", "", 0, 0, 0, 0, 0, -3, 0, 0, None)
        staged = _stage(clipboard, owner, text)
        if staged is None:
            if not still_current():
                raise OSError("输入位置已变化")
            return fallback(text, hwnd)
        previous, stamp = staged
        try:
            if not still_current() or clipboard.GetClipboardSequenceNumber() != stamp:
                raise OSError("输入位置或剪贴板已变化")
            _paste_shortcut(hwnd)
            time.sleep(0.15)
        finally:
            _restore(clipboard, owner, previous, stamp)
    except Exception as error:
        raise OSError("粘贴未能确认，请核对输入框") from error
    finally:
        if owner:
            win32gui.DestroyWindow(owner)
