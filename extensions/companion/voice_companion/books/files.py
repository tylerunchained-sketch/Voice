"""Read one explicitly chosen directory. The parser gets bytes, never a book path."""
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _BasicInfo(ctypes.Structure):
        _fields_ = [(field, ctypes.c_int64) for field in ("created", "accessed", "written", "changed")]
        _fields_ += [("attributes", wintypes.DWORD)]

    _windows = ctypes.WinDLL("kernel32", use_last_error=True)
    _windows.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _windows.CreateFileW.restype = wintypes.HANDLE
    _windows.GetFileInformationByHandleEx.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                      wintypes.DWORD)
    _windows.CloseHandle.argtypes = (wintypes.HANDLE,)


LIMIT = 32 << 20
IMAGES = frozenset(".png .jpg .jpeg .webp .gif .bmp .tif .tiff".split())
TYPES = IMAGES | frozenset((
    ".txt .md .markdown .rst .tex .log .csv .tsv .json .jsonl .xml .html .htm .srt .vtt "
    ".yaml .yml .toml .py .js .ts .css .java .c .cpp .h .rs .go .sql .pdf .docx .pptx "
    ".xlsx .odt .ods .odp .epub"
).split())
_BINARY = frozenset((
    ".exe .dll .com .sys .msi .lnk .url .zip .7z .rar .iso .bin .pyd .pyc .sqlite .sqlite3 .db "
    ".mp4 .m4v .mov .avi .mkv .webm .mp3 .aac .m4a .wav .flac .ogg .opus .wma"
).split())


def _safe(info, *, folder=False, ancestor=False):
    flags = getattr(info, "st_file_attributes", 0)
    if flags & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
        return False
    # Windows stores the default application data and Temp under a hidden ancestor.
    if not ancestor and flags & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM):
        return False
    return stat.S_ISDIR(info.st_mode) if folder else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= LIMIT)


def check_directory(root: Path, *, create=False):
    if (not root.is_absolute() or root.drive.startswith("\\") or root == root.parent or ".." in root.parts
            or any(p.casefold() in (".codex", ".t3") for p in root.parts)):
        raise ValueError("Invalid library directory")
    if os.name == "nt":
        # Reject remote mapped drives as well as UNC paths, before listing anything.
        if _windows.GetDriveTypeW(root.anchor) not in (2, 3, 5, 6):
            raise ValueError("Local volumes only")
    for directory in (*reversed(root.parents), root):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            if not create or directory == directory.parent:
                raise
            directory.mkdir(exist_ok=True)
            info = directory.lstat()
        if not _safe(info, folder=True, ancestor=directory != root):
            raise ValueError("Invalid library directory")
    if root.resolve(strict=True) != root:
        raise ValueError("Invalid library directory")


def _read(path, info, size):
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _safe(opened) or not os.path.samestat(info, opened):
            raise ValueError("Changed file")
        return stream.read(size)


def _change_time(path, info):
    # Windows st_ctime currently reports creation time. An editor can restore
    # mtime while replacing text of equal length. Use the NTFS change timestamp
    # so a subsequent listing never silently resumes with that old offset.
    if os.name != "nt":
        return info.st_ctime_ns
    # Query attributes only, share read/write/delete, open existing, no link traversal.
    handle = _windows.CreateFileW(str(path), 0, 7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        basic = _BasicInfo()
        if not _windows.GetFileInformationByHandleEx(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            raise ctypes.WinError(ctypes.get_last_error())
        return basic.changed
    finally:
        _windows.CloseHandle(handle)


@dataclass(frozen=True)
class Entry:
    path: Path
    token: str
    source_token: str

    @property
    def book(self):
        return self.token[:20]

    @property
    def title(self):
        return self.path.name

    @property
    def suffix(self):
        return self.path.suffix.lower()

    def read(self):
        check_directory(self.path.parent)
        entry, info = _entry(self.path.parent, self.title)
        if entry != self:
            raise ValueError("Changed book")
        raw = _read(self.path, info, LIMIT + 1)
        if len(raw) != info.st_size or identify(self.path.parent, self.title) != self:
            raise ValueError("Changed book")
        return raw

    def current(self, checksum):
        try:
            return sha256(self.read()).hexdigest() == checksum
        except (OSError, ValueError):
            return False


def _entry(root, name):
    relative = Path(name)
    ext = relative.suffix.lower()
    if (relative.anchor or relative.name != name or not 0 < len(name) <= 256
            or not name.isprintable() or ":" in name or ext in _BINARY
            or name.startswith((".", "~")) or name.endswith((" ", "."))):
        raise ValueError("Invalid reading item")
    path = root / name
    info = path.lstat()
    if not _safe(info) or path.resolve(strict=True) != path:
        raise ValueError("Unavailable reading item")
    if ext not in TYPES:
        sample = _read(path, info, 4096)
        if (sample.startswith((b"MZ", b"PK\x03\x04", b"%PDF-", b"\x7fELF"))
                or not sample.startswith((b"\xff\xfe", b"\xfe\xff"))
                and any(b < 32 and b not in (9, 10, 12, 13) for b in sample)):
            raise ValueError("Not plain text")
    # Preserve the format of existing local file references.
    stamp = [str(root), name, info.st_ino, info.st_size, info.st_mtime_ns]
    source_token = sha256(json.dumps(stamp).encode()).hexdigest()
    stamp.append(_change_time(path, info))
    return Entry(path, sha256(json.dumps(stamp).encode()).hexdigest(), source_token), info


def identify(root, name):
    check_directory(root)
    return _entry(root, name)[0]


def inventory(root, *, select=None):
    check_directory(root)
    for name in sorted(os.listdir(root)):
        if select is not None and not select(name):
            continue
        try:
            yield _entry(root, name)[0]
        except OSError:
            # A skipped candidate would invalidate a claim of unique quotation.
            if select is not None:
                raise
        except ValueError:
            continue


def parse(entry, raw, args, *, timeout=18):
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    script = Path(__file__).with_name("extract.py")
    command = [str(python), "-I", "-B", "-X", "utf8", str(script), entry.suffix]
    # A plugin installed in a dedicated package directory may carry its own
    # dependencies. Pass only that import root, never inherit PYTHONPATH.
    package = "pypdfium2" if entry.suffix == ".pdf" else "PIL" if entry.suffix in IMAGES else None
    if package:
        spec = find_spec(package)
        if spec and spec.origin:
            command.append(str(Path(spec.origin).resolve().parent.parent))
    result = subprocess.run(
        command, input=json.dumps(args).encode() + b"\n" + raw, cwd=script.parent,
        env={k: os.environ[k] for k in ("SystemRoot", "TMP", "TEMP") if k in os.environ},
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or len(result.stdout) > 8_100_000:
        raise ValueError("Unreadable item")
    return json.loads(result.stdout)
