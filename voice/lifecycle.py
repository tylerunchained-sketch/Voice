"""Local desktop lifecycle client. All IPC uses the legacy read-only status verb."""
import _winapi
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib
import uuid

from PySide6.QtCore import QLockFile

from . import configuration, plugins
from .config_store import lock_for, sync
from .control import _address, _send, NotConnected
from .environment import plain_environment


ROOT = Path(__file__).resolve().parents[1]
START_TIMEOUT = EXIT_TIMEOUT = 15
RPC_TIMEOUT = 4
PUBLIC = ("running", "instance", "version", "blockers", "busy", "panel_visible",
          "recording", "channel_state", "channel", "asr", "tts")


def owner_id(settings):
    # Distinguish unpacked copies even if they share the default INI.
    paths = (ROOT, Path(settings.fileName()).resolve())
    return hashlib.sha256(b"\0".join(os.fsencode(os.path.normcase(path)) for path in paths)).hexdigest()


def version():
    try:
        if (ROOT / "pyproject.toml").is_file():
            value = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
        else:
            value = json.loads((ROOT.parent / "THIRD_PARTY.json").read_text(encoding="utf8"))["Voice"]["version"]
        if re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?", value):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "unknown"


class Refused(Exception):
    """A public reason code, never an exception message from a worker or the OS."""


def _offline(settings):
    sync(settings)
    engines = configuration.values(settings, "engines")

    def selected(kind):
        value = engines[kind]
        return value if value and value in plugins.names(kind) else ""

    def model(kind):
        return dict(engine=selected(kind), state="stopped", unloaded=False)

    return dict(running=False, instance=None, version=version(), panel_visible=False, busy=False, blockers=[],
                recording=False, channel=selected("channel"), channel_state="disconnected",
                asr=model("asr"), tts=model("tts"))


def _rpc(name, owner, operation, deadline, **fields):
    request = dict(action="status", lifecycle=operation, owner=owner, deadline=deadline - .25, **fields)
    result = _send(name, request, deadline=deadline)
    if not isinstance(result, dict) or result.get("lifecycle") != 1:
        raise Refused("unsupported")
    if result.get("error"):
        errors = ("instance_changed", "other_installation", "operation_in_progress", "temporary_credentials",
                  "no_tray", "lock_error")
        raise Refused(result["error"] if result["error"] in errors else "control_unavailable")
    if result["owner"] != owner:
        raise Refused("other_installation")
    result["endpoint"] = name
    return result


def _query(settings, owner, deadline):
    lock = lock_for(settings)
    while True:
        acquired = lock.tryLock(0)
        if not acquired and lock.error() != QLockFile.LockError.LockFailedError:
            raise Refused("lock_error")
        try:
            try:
                name = _address(settings).read_text(encoding="ascii")
            except FileNotFoundError:
                name = ""
            if re.fullmatch(r"voice-config-[0-9a-f]{32}", name):
                try:
                    state = _rpc(name, owner, "status", deadline)
                    if acquired or lock.getLockInfo()[0] != state["pid"]:
                        raise Refused("lock_error")
                    return state
                except NotConnected:
                    pass  # Stale after a crash, or the writer is still starting.
            if acquired:
                return _offline(settings)
        finally:
            if acquired:
                lock.unlock()
        if time.monotonic() >= deadline:
            raise Refused("control_unavailable")
        time.sleep(.08)


def _launch_command():
    runtime = Path(sys.executable).resolve().parent
    if runtime.name.casefold() == "runtime":
        launcher = ROOT.parent / "Voice.exe"
        if runtime.parent != ROOT.parent or not launcher.is_file():
            raise Refused("start_failed")
        return ROOT.parent, [launcher, "--background"]
    return ROOT, [sys.executable, "-B", "-X", "utf8", "-m", "voice", "--background"]


def _start(settings, owner, without_tts):
    env = plain_environment()
    env["VOICE_EXPECTED_OWNER"] = owner
    env["VOICE_START_TOKEN"] = uuid.uuid4().hex  # A venv may interpose its own redirector process.
    if without_tts:
        env["VOICE_START_WITHOUT_TTS"] = "1"
    cwd, command = _launch_command()
    deadline = time.monotonic() + START_TIMEOUT
    env["VOICE_START_DEADLINE"] = str(deadline)
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as error:
        raise Refused("start_failed") from error
    while time.monotonic() < deadline:
        try:
            code = process.wait(timeout=.12)
        except subprocess.TimeoutExpired:
            try:
                state = _query(settings, owner, deadline)
            except (OSError, Refused) as error:
                # The pipe can open before the panel finishes starting. If it
                # closes early, prefer the launcher's precise reason for exit.
                if isinstance(error, Refused) and str(error) != "control_unavailable":
                    raise
                try:
                    code = process.wait(timeout=min(.4, max(0, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise Refused("start_timeout") from error
                    raise error
            else:
                if not state["running"]:
                    continue
                if state["start_token"] != env["VOICE_START_TOKEN"] or cwd != ROOT and state["launcher"] != process.pid:
                    raise Refused("instance_changed")
                return state
        raise Refused({10: "instance_conflict", 11: "other_installation", 12: "no_tray",
                       13: "lock_error", 14: "start_timeout"}.get(code, "start_failed"))
    raise Refused("start_timeout")


def _pin(stack, state):
    # Pin the GUI and its optional Voice.exe wrapper before requesting exit.
    # Waiting on handles cannot accidentally observe a later reuse of a PID.
    handles = []
    for pid in (state["pid"], state["launcher"]):
        if pid is not None:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x1000, False, pid)
            stack.callback(_winapi.CloseHandle, handle)
            if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_TIMEOUT:
                raise Refused("instance_changed")
            handles.append(handle)
    return handles


def _stop(settings, owner, state, args):
    instance = state["instance"]
    if state["busy"] and not args.wait_idle:
        return state
    until = time.monotonic() + args.wait_idle
    with ExitStack() as stack:
        handles = [] if args.dry_run else _pin(stack, state)
        while True:
            if state["instance"] != instance:
                raise Refused("instance_changed")
            if not state["busy"]:
                state = _rpc(state["endpoint"], owner, args.operation, time.monotonic() + RPC_TIMEOUT,
                             instance=instance, dry_run=args.dry_run)
                if state["instance"] != instance:
                    raise Refused("instance_changed")
                if not state["busy"]:
                    break
            remaining = until - time.monotonic()
            if remaining <= 0:
                return state
            time.sleep(min(.4, remaining))
            now = time.monotonic()
            if now >= until:
                return state
            try:
                fresh = _query(settings, owner, min(until, now + RPC_TIMEOUT))
            except (OSError, Refused) as error:
                # A final status read can exhaust the idle budget. Never
                # turn an ownership change into a stale "busy" response.
                if isinstance(error, Refused) and str(error) != "control_unavailable":
                    raise
                if time.monotonic() < until - .002:  # Qt waits in whole milliseconds
                    raise
                return state
            if time.monotonic() >= until:
                return state
            state = fresh
        if not args.dry_run:
            deadline = time.monotonic() + EXIT_TIMEOUT
            for handle in handles:
                if _winapi.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000))) != 0:
                    raise Refused("exit_timeout")
                if _winapi.GetExitCodeProcess(handle) != 0:
                    raise Refused("exit_failed")
    return state


def run(settings, args):
    action = args.operation
    dry_run = getattr(args, "dry_run", False)
    result = dict(action=action, dry_run=dry_run, changed=False)
    if not 0 <= getattr(args, "wait_idle", 0) <= 300:
        return dict(result, error="invalid_arguments")
    owner = owner_id(settings)
    lock = QLockFile(settings.fileName() + ".lifecycle")
    lock.setStaleLockTime(0)
    try:
        if action != "status":
            Path(settings.fileName()).parent.mkdir(parents=True, exist_ok=True)
            if not lock.tryLock(0):
                raise Refused("operation_in_progress" if lock.error() == QLockFile.LockError.LockFailedError
                              else "lock_error")
        state = _query(settings, owner, time.monotonic() + RPC_TIMEOUT)
        if getattr(args, "instance", None) is not None and args.instance != state["instance"]:
            raise Refused("instance_changed")
        if action == "restart":
            _launch_command()  # Check the local launcher before releasing a working instance.
        without_tts = getattr(args, "without_tts", False)
        if action != "status" and "closing" in state["blockers"]:
            result["error"] = "busy"
        elif state["running"] and action in ("stop", "restart"):
            state = _stop(settings, owner, state, args)
            if state["busy"]:
                result["error"] = "busy"
            elif not dry_run:
                result["changed"] = True
                without_tts |= state["tts"]["unloaded"]
                state = _query(settings, owner, time.monotonic() + RPC_TIMEOUT)
                if state["running"]:
                    raise Refused("instance_changed")
        if not state["running"] and action in ("start", "restart") and not dry_run:
            state = _start(settings, owner, without_tts)
            result["changed"] = True
        result.update({key: state[key] for key in PUBLIC})
    except Refused as error:
        result["error"] = str(error)
    except (ValueError, TypeError, OSError, KeyError, RuntimeError, OverflowError):
        result["error"] = "control_unavailable"
    finally:
        if lock.isLocked():
            lock.unlock()
    return result
