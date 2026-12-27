"""Single-frame local input. A timed binding never authorizes a background capture."""
from .clock import zone
import base64
import ctypes
import os
from ctypes import wintypes
from io import BytesIO
import time
from datetime import datetime


from hashlib import sha256


THUMB_SIZE = (32, 32)
SIMILAR_MEAN_DIFF = 2.5
SIMILAR_PIXEL_DELTA = 12
SIMILAR_CHANGED_RATIO = 0.03


def local_time_text(t):
    return datetime.fromtimestamp(t, zone()).strftime("%Y-%m-%d %H:%M:%S %Z")


def image_thumb(image):
    """Build a tiny 32x32 grayscale fingerprint directly from a PIL Image."""
    from PIL import Image

    resampling = getattr(Image, "Resampling", Image).BILINEAR
    with image.convert("L").resize(THUMB_SIZE, resampling) as small:
        return small.tobytes()


class CapturedFrame(str):
    """Keep capture time and lightweight similarity signature attached in memory."""
    def __new__(cls, data, at, thumb=None):
        frame = super().__new__(cls, data)
        frame.captured_at = at
        frame.thumb = thumb
        frame.digest = sha256(data.encode("ascii")).hexdigest()
        return frame


def frame_signature(frame):
    """Return (sha256_digest, grayscale_thumb_or_None) for fast perceptual deduplication."""
    digest = getattr(frame, "digest", None) or sha256(str(frame).encode("ascii")).hexdigest()
    thumb = getattr(frame, "thumb", None)
    if thumb is None and isinstance(frame, str) and frame.startswith("data:image/") and "," in frame:
        try:
            from PIL import Image

            raw = base64.b64decode(frame.split(",", 1)[1], validate=True)
            with Image.open(BytesIO(raw)) as img:
                thumb = image_thumb(img)
            if isinstance(frame, CapturedFrame):
                frame.thumb = thumb
        except Exception:
            thumb = None
    return digest, thumb


def frames_similar(first, second):
    """Return True when two frames are identical or visually unchanged."""
    if not first or not second:
        return False
    digest_a, thumb_a = first
    digest_b, thumb_b = second
    if digest_a and digest_a == digest_b:
        return True
    if not thumb_a or not thumb_b or len(thumb_a) != len(thumb_b):
        return False
    total = 0
    changed = 0
    for a, b in zip(thumb_a, thumb_b):
        diff = a - b if a >= b else b - a
        total += diff
        if diff >= SIMILAR_PIXEL_DELTA:
            changed += 1
    size = len(thumb_a)
    return (total / size) <= SIMILAR_MEAN_DIFF and (changed / size) <= SIMILAR_CHANGED_RATIO


def frame_time(frame):
    at = getattr(frame, "captured_at", None)
    return f"截图时间 {local_time_text(at)}。" if at is not None else ""


def frame_times(frames):
    if not frames:
        return ""
    if len(frames) == 1:
        return frame_time(frames[0])
    parts = []
    for index, frame in enumerate(frames, 1):
        at = getattr(frame, "captured_at", None)
        if at is not None:
            parts.append(f"第 {index} 张 {local_time_text(at)}")
    return ("各张截图时间：" + "；".join(parts) + "。") if parts else ""


def foreground():
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetForegroundWindow.restype = wintypes.HWND
    api.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    handle = api.GetForegroundWindow()
    pid = wintypes.DWORD()
    if not handle or not api.GetWindowThreadProcessId(handle, ctypes.byref(pid)) or not pid.value:
        raise ValueError("No foreground window")
    return handle, pid.value


def normal_desktop():
    """Fail closed if Windows has switched to the lock or elevation desktop."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.OpenInputDesktop.restype = wintypes.HANDLE
    user.OpenInputDesktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    user.CloseDesktop.argtypes = (wintypes.HANDLE,)
    user.GetUserObjectInformationW.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    desktop = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not desktop:
        return False
    try:
        name = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD()
        return bool(user.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(size))
                    and name.value.casefold() == "default")
    finally:
        user.CloseDesktop(desktop)


def window_exists(target):
    """Check the bound HWND even while another application owns the foreground."""
    handle, owner = target
    user = ctypes.WinDLL("user32", use_last_error=True)
    pid = wintypes.DWORD()
    return bool(user.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(pid))
                and pid.value == owner)


def window_title(hwnd):
    """Best-effort short window title for state reporting; never raises."""
    try:
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        user.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        handle = wintypes.HWND(hwnd)
        length = user.GetWindowTextLengthW(handle)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(min(length, 120) + 1)
        written = user.GetWindowTextW(handle, buf, len(buf))
        return " ".join(buf.value[:written].split())[:80]
    except Exception:
        return ""


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


def maximized_foreground():
    """Accept a maximized or borderless full-monitor window, never scan other windows."""
    target = foreground()
    hwnd = wintypes.HWND(target[0])
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetDesktopWindow.restype = user.GetShellWindow.restype = wintypes.HWND
    if (target[0] in (user.GetDesktopWindow(), user.GetShellWindow())
            or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd)):
        return None
    if not user.IsZoomed(hwnd):
        user.MonitorFromWindow.restype = wintypes.HANDLE
        monitor = user.MonitorFromWindow(hwnd, 0)
        info = _MonitorInfo()
        info.size = ctypes.sizeof(info)
        rect = wintypes.RECT()
        if (not monitor or not user.GetMonitorInfoW(wintypes.HANDLE(monitor), ctypes.byref(info))
                or not user.GetWindowRect(hwnd, ctypes.byref(rect))):
            return None
        # Accept borderless fullscreen windows even with 1px DPI rounding or negative DWM borders.
        if (rect.left > info.screen.left + 1 or rect.top > info.screen.top + 1
                or rect.right < info.screen.right - 1 or rect.bottom < info.screen.bottom - 1):
            return None
    return target if foreground() == target else None


def client_image(module, target):
    """Ask the specific application to render only its client area. Never crop desktop pixels."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    ptr, uint, integer = ctypes.c_void_p, ctypes.c_uint, ctypes.c_int

    def api(lib, name, result, *args):
        func = getattr(lib, name)
        func.restype, func.argtypes = result, args
        return func

    hwnd, _pid = target
    rect = wintypes.RECT()
    if (foreground() != target or api(user, "GetWindow", ptr, ptr, uint)(hwnd, 4)
            or api(user, "GetLastActivePopup", ptr, ptr)(hwnd) != hwnd
            or api(user, "IsIconic", integer, ptr)(hwnd)
            or api(user, "IsHungAppWindow", integer, ptr)(hwnd)
            or not api(user, "GetClientRect", integer, ptr, ptr)(hwnd, ctypes.byref(rect))):
        raise ValueError("Foreground unavailable")
    w, h = rect.right, rect.bottom
    if not (0 < w <= 8192 and 0 < h <= 8192 and w*h <= 20_000_000):
        raise ValueError("Invalid client bounds")
    dc = api(gdi, "CreateCompatibleDC", ptr, ptr)(None)
    if not dc:
        raise ValueError("No drawing context")
    bitmap = previous = None
    try:
        # Top-down 32-bit BI_RGB DIB, owned by this process.
        import struct
        info = ctypes.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0))
        pixels = ptr()
        bitmap = api(gdi, "CreateDIBSection", ptr, ptr, ptr, uint, ptr, ptr, uint)(
            dc, info, 0, ctypes.byref(pixels), None, 0)
        if not bitmap or not pixels:
            raise ValueError("No bitmap")
        select = api(gdi, "SelectObject", ptr, ptr, ptr)
        previous = select(dc, bitmap)
        if (not previous or foreground() != target
                or not api(user, "PrintWindow", integer, ptr, ptr, uint)(hwnd, dc, 3)
                or not api(gdi, "GdiFlush", integer)() or foreground() != target
                or api(user, "GetLastActivePopup", ptr, ptr)(hwnd) != hwnd):
            raise ValueError("Window unavailable")
        image = module.Image.frombytes("RGB", (w, h), ctypes.string_at(pixels, w*h*4), "raw", "BGRX")
        if all(low == high for low, high in image.getextrema()):
            image.close()
            raise ValueError("Blank frame")
        return image
    finally:
        if previous:
            select(dc, previous)
        if bitmap:
            api(gdi, "DeleteObject", integer, ptr)(bitmap)
        api(gdi, "DeleteDC", integer, ptr)(dc)


def take_frame(module, mode, target):
    """Encode directly in memory. Never prune or reuse the legacy screenshot buffer."""
    module._enable_dpi_awareness()
    if mode == "window":
        image = client_image(module, target)
    elif mode in ("full", "primary") and target is None:
        if not normal_desktop():
            raise ValueError("Desktop unavailable")
        image = module.ImageGrab.grab(all_screens=False)
    else:
        raise ValueError("Invalid capture")
    captured_at = time.time()
    with image, BytesIO() as stream:
        if mode in ("primary", "full") and not normal_desktop():
            raise ValueError("Desktop changed")
        if target and foreground() != target:
            raise ValueError("View changed")
        image.thumbnail((module.MAX_EDGE_PX, module.MAX_EDGE_PX))
        thumb = image_thumb(image)
        with image.convert("RGB") as rgb:
            rgb.save(stream, format="JPEG", quality=module.JPEG_QUALITY)
        return CapturedFrame("data:image/jpeg;base64," + base64.b64encode(stream.getvalue()).decode("ascii"),
                             captured_at, thumb=thumb)


class GameWindow:
    def __init__(self):
        self.clear()

    def clear(self):
        self.target = self.source = None
        self.deadline = 0
        self.remaining = 0

    def bind(self, source, minutes):
        self.clear()
        if not 1 <= minutes <= 10:
            raise ValueError("Time limit")
        self.target = foreground()
        self.source = source
        self.deadline = time.monotonic() + minutes * 60
        self.remaining = 6

    def check(self, source):
        if (not self.target or source != self.source or time.monotonic() >= self.deadline
                or self.target != foreground()):
            self.clear()
            raise ValueError("Window binding expired")
        return self.target

    def request(self, source):
        if self.remaining <= 0:
            self.clear()
            raise ValueError("Frame limit")
        self.remaining -= 1
        return self.check(source)


def uploaded_images(paths, folder):
    """Only structured downloads from this channel session may supply image data."""
    import re
    from pathlib import Path
    from PIL import Image, ImageOps

    if not folder:
        return []
    root = Path(folder).resolve(strict=True)
    frames = []
    for raw in dict.fromkeys(paths):
        path = Path(raw)
        if (path.parent != root or not re.fullmatch(r"[a-f0-9]{32}_[^:]+", path.name)
                or path.suffix.casefold() not in {".png", ".jpeg", ".jpg", ".webp"}):
            continue
        try:
            if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
                continue
            with path.open("rb") as file, Image.open(file, formats=("PNG", "JPEG", "WEBP")) as image:
                if os.fstat(file.fileno()).st_nlink != 1 or not os.path.samestat(os.fstat(file.fileno()), path.stat()):
                    continue
                with ImageOps.exif_transpose(image) as upright, BytesIO() as stream:
                    with upright.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB") as pixels:
                        pixels.info.clear()
                        pixels.save(stream, format="PNG")
                    frames.append("data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii"))
        except (OSError, ValueError, RuntimeError, Image.DecompressionBombError):
            continue
    return frames
