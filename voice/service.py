"""Qt-side worker ownership. A blocked plugin must never end someone else's session."""
import json
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .environment import KEYS, requested_keys
from .plugins import BUILTINS


def isolate_access(child):
    environment = QProcessEnvironment.systemEnvironment()
    for key in KEYS:
        environment.remove(key)
    child.setProcessEnvironment(environment)


def interpreter():
    # In a windowed distribution use python.exe with QProcess's redirected handles.
    path = Path(sys.executable)
    console = path.with_name("python.exe")
    return str(console if path.name.lower() == "pythonw.exe" and console.is_file() else path)


class Service(QObject):
    result = Signal(dict)
    channel = Signal(dict)
    ready = Signal()
    prepared = Signal(dict)
    invalidated = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = None
        self.sequence = 0
        self.bridge = self.active = None
        self.dictations = set()
        self._preloads = {}
        self._probes = {}
        self._buffers = {}
        self._owners = {}
        self._stopped = set()
        self._stalled = set()
        self._plugin_inputs = set()

    def start(self, *, owner=None):
        if self.process is not None:
            if owner is not None:
                self._owners[owner] = self.process
            return
        child = self.process = QProcess(self)
        # On Windows FailedToStart can run synchronously from QProcess.start().
        if owner is not None:
            self._owners[owner] = child
        isolate_access(child)
        self._buffers[child] = bytearray()
        child.readyReadStandardOutput.connect(lambda: self._read(child))
        child.readyReadStandardError.connect(child.readAllStandardError)
        child.finished.connect(lambda *_: self._lost(child))
        child.errorOccurred.connect(lambda error: self._failure(child, error))
        child.start(interpreter(), ["-B", "-m", "voice.runtime"])

    def _detach(self, child):
        """Stop all background work when replacing this worker. Keep ongoing sessions alive."""
        if child is not self.process:
            return
        self.process = None
        for key in list(self._preloads):
            if self._owners.get(key) is child:
                self._preloads[key] = None
                self._stop(key)
        self.invalidated.emit()

    def _begin(self, message):
        # Normally every role reuses the same warm process. If a blocking plugin
        # is still decoding after Esc, give new work an independent queue and model.
        if any(self._owners.get(key) is self.process for key in self._plugin_inputs & self._stopped):
            self._detach(self.process)
        name = message.get("asr", {}).get("name")
        candidates = set(message.get("asr_choices", {}))
        if name:
            candidates.add(name)
        plugin_preload = (message.get("action") == "preload" and message.get("kind") == "tts"
                          and message["tts"].get("name") not in BUILTINS["tts"])
        if candidates.difference(BUILTINS["asr"]) or plugin_preload:
            self._plugin_inputs.add(message["id"])
        self.start(owner=message["id"])
        self._send(message)

    def _read(self, child):
        if child not in self._buffers:
            return
        pending = self._buffers[child]
        pending.extend(bytes(child.readAllStandardOutput()))
        while child in self._buffers and (end := pending.find(b"\n")) >= 0:
            line = pending[:end]
            del pending[:end + 1]
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                continue
            if event["event"] == "ready":
                if child is self.process:
                    self.ready.emit()
                continue
            key = event.get("id")
            if not isinstance(key, (str, int)) or self._owners.get(key) is not child:
                continue
            if event["event"] in ("done", "error", "stopped"):
                self._terminal(key, event)
                self._collect(child)
            elif key not in self._stopped:
                if key == self.bridge:
                    self.channel.emit(event)
                elif key in self.dictations or key == self.active:
                    self.result.emit(event)

    def _terminal(self, key, event):
        owner = self._owners.pop(key, None)
        if key in self._preloads and owner is not self.process and event["event"] == "done":
            self._preloads[key] = None
        self._plugin_inputs.discard(key)
        self._stalled.discard(key)
        if key in self._stopped:
            self._stopped.discard(key)
            event = dict(id=key, event="stopped", text="已停止")
        self._release(key, event)

    def _release(self, key, event):
        if key in self._probes:
            callback = self._probes.pop(key)
            if callback is not None:
                callback(event)
        elif key in self._preloads:
            kind = self._preloads.pop(key)
            if kind is not None:
                self.prepared.emit(dict(event, kind=kind))
        elif key == self.bridge:
            self.bridge = None
            self.channel.emit(event)
        elif key in self.dictations:
            self.dictations.remove(key)
            self.result.emit(event)
        elif key == self.active:
            self.active = None
            self.result.emit(event)

    def _failure(self, child, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._lost(child)

    def _lost(self, child):
        if child not in self._buffers:
            return
        if self.process is child:
            self.process = None
            self.invalidated.emit()
        self._read(child)
        if self._buffers.pop(child, None) is None:
            return
        child.deleteLater()
        for key, owner in list(self._owners.items()):
            if owner is child:
                if key == self.bridge:
                    reason = "渠道进程已退出，请重新连接。"
                elif key in self.dictations:
                    reason = "录音进程已退出，请检查设备和识别引擎。"
                else:
                    reason = "语音进程已退出，请检查模型或插件后重试。"
                self._terminal(key, dict(id=key, event="error", text=reason))

    def _send(self, message):
        child = self._owners.get(message["id"])
        if child is not None:
            if keys := requested_keys(message):
                message = dict(message, _access=keys)
            child.write(json.dumps(message).encode("ascii") + b"\n")

    def probe(self, check, callback):
        # Never create or replace a worker for a check. Only a previously
        # loaded model may be borrowed, with no audio device or output.
        if self.process is None:
            return None
        self.sequence += 1
        key = self.sequence
        self._owners[key] = self.process
        self._probes[key] = callback
        self._send(dict(id=key, action="probe", check=check))
        return key

    def cancel_probe(self, key):
        if key in self._probes and key not in self._stopped:
            self._probes[key] = None
            self._stop(key, retire_worker=False)
            owner = self._owners.get(key)
            if owner is not None and owner is not self.process:
                self._collect(owner)

    def cancel_preload(self, kind):
        for key, value in list(self._preloads.items()):
            if value == kind:
                self._preloads[key] = None
                self._stop(key)

    def preload(self, kind, spec):
        self.cancel_preload(kind)
        self.sequence += 1
        self._preloads[self.sequence] = kind
        self._begin(dict(id=self.sequence, action="preload", kind=kind, **{kind: spec}))

    def dictate(self, key, **params):
        self.dictations.add(key)
        self._begin(dict(id=key, action="dictate", **params))

    def end_dictation(self, key, *, cancel=False, limited=False):
        if key in self.dictations:
            if cancel:
                self._stop(key)
            else:
                self._send(dict(id=key, action="finish", limited=limited))

    def connect_channel(self, **params):
        self.sequence += 1
        self.bridge = self.sequence
        self._begin(dict(action="connect", id=self.bridge, **params))

    def bridge_control(self, action, **params):
        if self.bridge is not None:
            if action == "stop":
                self._stop(self.bridge)
            else:
                self._send(dict(action=action, id=self.bridge, **params))

    def request(self, action, **params):
        self.sequence += 1
        self.active = self.sequence
        self._begin(dict(action=action, id=self.sequence, **params))
        return self.sequence

    def control(self, action, **params):
        if self.active is not None:
            self._send(dict(action=action, id=self.active, **params))

    def stop(self):
        if self.active is not None:
            self._stop(self.active)

    def _stop(self, key, *, retire_worker=True):
        child = self._owners.get(key)
        if child is None or key in self._stopped:
            return
        self._stopped.add(key)
        self._send(dict(id=key, action="stop"))

        def retire_stalled():
            if key not in self._stopped or self._owners.get(key) is not child:
                return
            self._stalled.add(key)
            # A cancelled check alone never evicts the shared worker. It can
            # still be the last abandoned task on a previously detached worker.
            if retire_worker:
                self._detach(child)
            # Keep outstanding recording/channel pipes live. A late completion
            # from this worker cannot change a replacement worker's state.
            self._collect(child)
            self._release(key, dict(id=key, event="stopped", text="已停止"))

        QTimer.singleShot(1800, self, retire_stalled)

    def _collect(self, child):
        if child not in self._buffers or child is self.process:
            return
        owned = {key for key, owner in self._owners.items() if owner is child}
        if owned & self._stalled and owned <= self._stopped:
            child.kill()
        elif not owned and child.state() != QProcess.ProcessState.NotRunning:
            self._exit(child)
            QTimer.singleShot(2500, self, lambda: child.kill() if child in self._buffers else None)

    @staticmethod
    def _exit(child):
        child.write(b'{"action":"exit"}\n')
        child.closeWriteChannel()

    def close(self):
        self._owners.clear()
        self.dictations.clear()
        self._stopped.clear()
        self._stalled.clear()
        self._plugin_inputs.clear()
        self._preloads.clear()
        self._probes.clear()
        self.bridge = self.active = self.process = None
        for child in list(self._buffers):
            self._exit(child)
        for child in list(self._buffers):
            if child in self._buffers:
                if not child.waitForFinished(2500):
                    child.kill()
                    child.waitForFinished(1500)
                self._lost(child)
