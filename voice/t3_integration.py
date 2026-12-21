"""T3 CLI transport, desktop delivery verification and background discovery."""

from contextlib import closing
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event, Lock, Thread
import time
from urllib.parse import unquote, urlsplit

from .environment import plain_environment
from .win_process import CREATE_NO_WINDOW, CREATE_SUSPENDED, WindowsJob


class BeforeSend(RuntimeError):
    """No message was dispatched to T3."""


class UnknownDelivery(RuntimeError):
    """The CLI started, but T3 did not confirm delivery."""


_ID = re.compile(r"[A-Za-z0-9_%][A-Za-z0-9._:%-]{0,255}", re.ASCII)
_DELIVERY = ("started", "queued", "steered", "restarted")


def valid_id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


@dataclass(frozen=True)
class Target:
    project: str | None
    thread_id: str


@dataclass(frozen=True)
class ForegroundWindow:
    hwnd: int | None = None
    pid: int | None = None
    process_name: str = ""
    window_title: str = ""
    url: str = ""
    composer: str = ""
    editor_id: tuple[int, ...] = ()


@dataclass(frozen=True)
class FollowTarget:
    status: str
    via: str
    target: Target | None = None
    title: str = ""


def is_t3_process(name):
    return name.casefold().removesuffix(".exe") in {"t3 code", "t3 code (beta)"}


def local_environment_id():
    try:
        home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
        value = (home / "userdata" / "environment-id").read_text(encoding="utf-8").strip()
        return value if valid_id(value) else None
    except (OSError, ValueError):
        return None


def parse_t3_url(url, local_id):
    if not url:
        return FollowTarget("unclaimed", "uia_unavailable")
    try:
        parts = urlsplit(url)
    except ValueError:
        return FollowTarget("unclaimed", "non_thread_page")
    if (parts.scheme, parts.netloc, parts.path) != ("t3code", "app", "/"):
        return FollowTarget("unclaimed", "non_thread_page")
    route = parts.fragment.partition("?")[0].removeprefix("/").split("/")
    if len(route) != 2 or not all(valid_id(unquote(segment)) for segment in route):
        return FollowTarget("unclaimed", "non_thread_page")
    environment, identifier = map(unquote, route)
    if environment == "draft":
        return FollowTarget("draft_paste", "uia_draft")
    if environment in {"settings", "linked", "workflows", "usage", "about", "threads"}:
        return FollowTarget("unclaimed", "non_thread_page")
    if not local_id or environment != local_id:
        return FollowTarget("unclaimed", "nonlocal_environment")
    return FollowTarget("accepted", "uia", Target(None, identifier))


def _composer_kind(classes, ancestors):
    """Both T3 editors are TipTap. Only the main chat is directly inside the workspace."""
    if "composer-tiptap" not in classes.split():
        return ""
    tokens = [set(name.split()) for name in ancestors]
    if not any("group/composer-stack" in row for row in tokens):
        return ""
    chat = {"flex", "min-h-0", "min-w-0", "flex-1", "overflow-hidden", "bg-background"}
    roots = [i for i, row in enumerate(tokens) if chat <= row and "surface-grain" not in row]
    if not roots or roots[-1] + 1 >= len(tokens) or "surface-grain" not in tokens[roots[-1] + 1]:
        return ""
    if len(roots) > 1:
        return "side"
    if any("self-stretch" in row and "shrink-0" in row for row in tokens):
        return ""
    return "main"


def _automation():
    import comtypes.client as client
    client.gen_dir = None  # Portable builds do not need a writable installation.
    uia = client.GetModule("UIAutomationCore.dll")
    return client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation), uia


def _focused_composer(hwnd):
    """Read the document URL and editor identity, never the draft contents."""
    import comtypes
    comtypes.CoInitialize()
    try:
        return _composer_identity(hwnd)
    except Exception:
        return None
    finally:
        comtypes.CoUninitialize()


def _composer_identity(hwnd):
    auto, uia = _automation()
    edit = auto.GetFocusedElement()
    if not edit or edit.CurrentControlType != uia.UIA_EditControlTypeId or not edit.CurrentIsEnabled:
        return None
    editor_id = tuple(edit.GetRuntimeId())
    classes = edit.CurrentClassName or ""
    parents = []
    node = edit
    url = ""
    walker = auto.RawViewWalker
    for _ in range(48):
        node = walker.GetParentElement(node)
        if not node:
            break
        if node.CurrentNativeWindowHandle == hwnd:
            kind = _composer_kind(classes, parents)
            if url and kind and editor_id and edit.CurrentHasKeyboardFocus:
                return url, kind, editor_id
            break
        if node.CurrentControlType == uia.UIA_DocumentControlTypeId:
            if url:
                break
            url = node.GetCurrentPropertyValue(uia.UIA_ValueValuePropertyId)
            if not isinstance(url, str) or not url.startswith("t3code://app/"):
                break
        elif not url:
            parents.append(node.CurrentClassName or "")
    return None


def _focused_identity():
    auto, _ = _automation()
    edit = auto.GetFocusedElement()
    if edit and edit.CurrentHasKeyboardFocus:
        return tuple(edit.GetRuntimeId())
    return ()


def _ordinary_focus(hwnd):
    """Identify standard edits and browser controls without reading text or clipboard data."""
    import comtypes
    comtypes.CoInitialize()
    try:
        # Drop all COM pointers while the worker's apartment is still active.
        return _focused_identity() or (hwnd,)
    except Exception:
        return (hwnd,)
    finally:
        comtypes.CoUninitialize()


def read_foreground_window(hwnd=None, *, read_composer=_focused_composer, require_composer=True):
    try:
        import psutil
        import win32gui
        import win32process

        handle = win32gui.GetForegroundWindow()
        if not handle or (hwnd and hwnd != handle):
            return None
        _, pid = win32process.GetWindowThreadProcessId(handle)
        title = win32gui.GetWindowText(handle)
        process_name = psutil.Process(pid).name()
    except Exception:
        return None

    url, composer, editor_id = "", "", ()
    if is_t3_process(process_name):
        try:
            focus = read_composer(handle)
        except Exception:
            focus = None
        if win32gui.GetForegroundWindow() != handle:
            return None
        if focus:
            url, composer, editor_id = focus
        elif require_composer:
            return None
    if not editor_id:
        editor_id = _ordinary_focus(handle)
        if win32gui.GetForegroundWindow() != handle:
            return None
    return ForegroundWindow(handle, pid, process_name, title, url, composer, editor_id)


def same_foreground(actual, expected):
    return actual is not None and (
        not expected or (
            (not expected.hwnd or actual.hwnd == expected.hwnd)
            and (not expected.pid or actual.pid == expected.pid)
            and (not expected.process_name or actual.process_name.casefold() == expected.process_name.casefold())
            and (not expected.window_title or actual.window_title == expected.window_title
                 or (is_t3_process(actual.process_name) and expected.hwnd and expected.pid
                     and actual.url and actual.editor_id))
            and (not expected.url or actual.url == expected.url)
            and (not expected.composer or actual.composer == expected.composer)
            and (not expected.editor_id or actual.editor_id == expected.editor_id)
        )
    )


def resolve_foreground(window, local_id, listings=()):
    if window is None:
        return FollowTarget("unclaimed", "window_changed")
    if not is_t3_process(window.process_name):
        return FollowTarget("unclaimed", "non_t3_window")
    route = parse_t3_url(window.url, local_id)
    if window.composer == "side":
        if route.status == "accepted" and window.editor_id:
            return FollowTarget("draft_paste", "uia_side")
        return FollowTarget("unclaimed", "unverified_side")
    if route.via != "uia_unavailable" or not local_id:
        return route

    matches = {}
    for project, threads in listings:
        for thread in threads:
            full_title = thread.window_title or f"{Path(project).name} / {thread.title}"
            if full_title == window.window_title:
                if thread.environment_id and thread.environment_id != local_id:
                    return FollowTarget("unclaimed", "nonlocal_environment")
                matches[thread.id] = thread
    if len(matches) == 1:
        thread = next(iter(matches.values()))
        return FollowTarget("accepted", "window_title", Target(None, thread.id), thread.title)
    return FollowTarget("unclaimed", "ambiguous_title" if matches else "no_title_match")


@dataclass(frozen=True)
class ThreadInfo:
    id: str
    title: str
    activity: str
    status: str = ""
    environment_id: str = ""
    window_title: str = ""
    latest_run_id: str = ""
    parent_id: str = ""
    provider: str = ""
    created_by: str = ""

    @classmethod
    def read(cls, row):
        nested = row.get("thread")
        fields = {**row, **nested} if isinstance(nested, dict) else row
        thread_id = fields.get("id") or fields.get("threadId") or ""
        activity = next((fields[key] for key in ("lastActivityAt", "activityAt", "updatedAt", "createdAt")
                         if fields.get(key)), "")
        return cls(thread_id, str(fields.get("title") or fields.get("name") or "未命名对话"),
                   str(activity), str(fields.get("status") or ""),
                   str(fields.get("environmentId") or ""), str(fields.get("windowTitle") or ""),
                   str(fields.get("latestRunId") or ""), str(fields.get("parentThreadId") or ""),
                   str(fields.get("providerInstanceId") or ""), str(fields.get("createdBy") or ""))


class CLI:
    def __init__(self, launcher=None, cancel=None, *, timeout=12, command_prefix=None):
        self.launcher = launcher
        self.cancel = cancel if cancel is not None else Event()
        self.timeout = timeout
        self.command_prefix = command_prefix

    def _command(self, args, environment):
        if self.command_prefix:
            return [*self.command_prefix, *args], None
        launcher = (Path(self.launcher).expanduser() if self.launcher else
                    Path.home() / ".t3" / "bin" / "t3.cmd").resolve()
        if not launcher.is_file():
            raise BeforeSend("未找到 T3 Code CLI，请先打开 T3 Code。")
        if launcher.suffix.lower() == ".exe":
            return [str(launcher), *args], None
        if launcher.suffix.lower() != ".cmd" or any(ch in str(launcher) for ch in ('"', "\r", "\n")):
            raise BeforeSend("T3 Code CLI 必须是有效的 .cmd 或 .exe 文件。")
        cmd = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
        environment["VOICE_T3_LAUNCHER"] = str(launcher)
        # The shell expands each variable once, with delayed expansion disabled.
        rendered = []
        for index, arg in enumerate(args):
            variable = f"VOICE_T3_ARG_{index}"
            environment[variable] = arg
            rendered.append(f'"%{variable}%"')
        shell = subprocess.list2cmdline([str(cmd)])
        return f'{shell} /D /V:OFF /S /C ""%VOICE_T3_LAUNCHER%" ' + " ".join(rendered) + '"', str(cmd)

    def _run(self, args, project, text=None):
        if self.cancel.is_set():
            raise BeforeSend("Voice 正在关闭。")
        try:
            cwd = Path(project or Path.home()).resolve(strict=True)
            if not cwd.is_dir():
                raise OSError("Not a directory")
            payload = text.encode("utf-8") if text is not None else b""
            environment = plain_environment()
            command, executable = self._command(args, environment)
        except (OSError, ValueError) as exc:
            raise BeforeSend("T3 Code 项目目录、启动器或消息无效。") from exc

        # Files keep multiline stdin byte-exact and let cancellation bound the wait
        # even when a launcher descendant is still holding redirected handles.
        process = None
        try:
            with closing(WindowsJob()) as job, tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout:
                stdin.write(payload)
                stdin.seek(0)
                if self.cancel.is_set():
                    raise BeforeSend("Voice 正在关闭。")
                with subprocess.Popen(
                    command, executable=executable, cwd=cwd, env=environment,
                    stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED,
                ) as process:
                    try:
                        job.adopt_suspended(process.pid)
                    except BaseException as error:
                        process.kill()
                        raise BeforeSend("无法接管 T3 Code CLI，请检查启动器。") from error
                    deadline = time.monotonic() + self.timeout
                    while process.poll() is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or self.cancel.wait(min(0.1, remaining)):
                            job.close()
                            raise UnknownDelivery("T3 Code CLI 等待超时或已取消。")
                    try:
                        if process.returncode:
                            raise UnknownDelivery(f"T3 Code CLI 退出（{process.returncode}）。")
                        stdout.seek(0)
                        return json.loads(stdout.read().decode("utf-8-sig"))
                    except (OSError, ValueError) as exc:
                        raise UnknownDelivery("T3 Code CLI 未返回有效 JSON。") from exc
        except OSError as exc:
            if process is not None:
                raise UnknownDelivery("与 T3 Code CLI 通信失败。") from exc
            raise BeforeSend("无法启动 T3 Code CLI。") from exc

    def _listing(self, project):
        return self._run(["thread", "list", "--project", ".", "--json"], project)

    def list(self, project):
        response = self._listing(project)
        rows = response.get("threads") if isinstance(response, dict) else response
        if not isinstance(rows, list):
            raise RuntimeError("T3 Code 未返回对话列表。")
        return [thread for row in rows if isinstance(row, dict)
                and valid_id((thread := ThreadInfo.read(row)).id)]

    def show(self, project, thread_id, messages=20):
        """Read a thread's state and its latest messages; never sends anything."""
        if not valid_id(thread_id):
            raise RuntimeError("T3 对话 ID 无效。")
        response = self._run(["thread", "show", "--json", "--messages", str(int(messages)), thread_id], project)
        if not isinstance(response, dict) or not isinstance(response.get("thread"), dict):
            raise RuntimeError("T3 Code 未返回对话内容。")
        if not isinstance(response.get("messages"), list):
            raise RuntimeError("T3 Code 未返回对话消息。")
        return response

    def send(self, target, text):
        return self.send_receipt(target, text)["delivery"]

    def send_receipt(self, target, text):
        if not valid_id(target.thread_id):
            raise BeforeSend("请选择一个可用的 T3 Code 对话。")
        result = self._run(["thread", "send", "--json", target.thread_id, "-"], target.project, text)
        if (not isinstance(result, dict) or result.get("threadId") != target.thread_id
                or not valid_id(result.get("runId")) or result.get("delivery") not in _DELIVERY):
            raise UnknownDelivery("T3 Code 未确认投递。")
        return result


def resolve(threads, pinned):
    if pinned and pinned != "auto":
        return next((thread for thread in threads if thread.id == pinned), None)
    return max(threads, key=lambda thread: thread.activity, default=None)


class T3ThreadMonitor:
    def __init__(self, preferences, *, cli_factory=CLI, interval=4.5, recent_projects=None, on_listing=None):
        self.preferences = preferences
        self.cli_factory = cli_factory
        self.interval = interval
        self.recent_projects = recent_projects
        self.on_listing = on_listing
        self._lock = Lock()
        self._cancel = Event()
        self._refresh = Event()
        self._generation = 0
        self._listing = None
        self._listed_at = 0.0
        self._recent_listings = {}
        self._attempted = {}
        self._thread = Thread(target=self._run, name="Voice T3 discovery", daemon=True)

    def start(self):
        self._thread.start()

    def refresh(self, reset=False):
        if reset:
            with self._lock:
                self._generation += 1
                self._listing = None
        self._refresh.set()

    def listing(self, project, launcher):
        with self._lock:
            listing = self._listing
        if listing is None or listing[:2] != (project, launcher):
            return (), ""
        return listing[2:]

    def cached_listings(self, launcher):
        with self._lock:
            listings = self._recent_listings.copy()
            if self._listing and self._listing[1] == launcher and not self._listing[3]:
                listings[self._listing[0]] = (launcher, self._listing[2], self._listed_at)
        now = time.monotonic()
        return [(project, threads) for project, (cached_launcher, threads, fetched) in listings.items()
                if project and cached_launcher == launcher and now - fetched < 120]

    def _run(self):
        while not self._cancel.is_set():
            self._refresh.clear()
            with self._lock:
                generation = self._generation
            project, launcher = self.preferences()
            threads, error = (), ""
            if project:
                try:
                    threads = tuple(self.cli_factory(launcher, self._cancel).list(project))
                except (OSError, RuntimeError) as exc:
                    error = str(exc)
            if self.preferences() == (project, launcher):
                with self._lock:
                    if generation == self._generation and not self._cancel.is_set():
                        self._listing = (project, launcher, threads, error)
                        self._listed_at = time.monotonic()
                        if self.recent_projects and project and not error:
                            self._recent_listings[project] = (launcher, threads, self._listed_at)
            if project and not error:
                self._notify(project, threads)
            if self.recent_projects and not self._cancel.is_set():
                self._refresh_recent(project, launcher, generation)
            self._refresh.wait(self.interval)

    def _refresh_recent(self, current, launcher, generation):
        projects = set(self.recent_projects()) - {None, current}
        with self._lock:
            self._recent_listings = {
                path: listing for path, listing in self._recent_listings.items()
                if path in projects or path == current
            }
            self._attempted = {p: at for p, at in self._attempted.items() if p in projects}

            def last_fetched(path):
                entry = self._recent_listings.get(path)
                success = entry[2] if entry and entry[0] == launcher else float("-inf")
                attempt = self._attempted.get(path)
                return max(success, attempt[1]) if attempt and attempt[0] == launcher else success

            project = min(projects, key=last_fetched, default=None)
            if project is None or time.monotonic() - last_fetched(project) < 25:
                return
            self._attempted[project] = (launcher, time.monotonic())
        try:
            threads = tuple(self.cli_factory(launcher, self._cancel).list(project))
        except (OSError, RuntimeError):
            threads = None
        with self._lock:
            if threads is not None and generation == self._generation and not self._cancel.is_set():
                self._recent_listings[project] = (launcher, threads, time.monotonic())
        if threads is not None:
            self._notify(project, threads)

    def _notify(self, project, threads):
        if self.on_listing is None or self._cancel.is_set():
            return
        try:
            self.on_listing(project, threads)
        except Exception:
            logging.getLogger(__name__).exception("T3 listing observer failed")

    def close(self):
        self._cancel.set()
        self._refresh.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
