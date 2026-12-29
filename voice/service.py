"""Qt-side worker ownership. A blocked plugin must never end someone else's session."""
import json
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .environment import KEYS, requested_keys
from .plugins import BUILTINS, same_model_spec

MODEL_LABELS = {"asr": "语音识别", "tts": "语音合成"}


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


@dataclass
class _ModelSwitch:
    request: dict
    pending: set[int] = field(default_factory=set)
    exiting: set[QProcess] = field(default_factory=set)
    error: str = ""
    result: dict | None = None
    unloading_next: bool = False

    @property
    def waiting(self):
        return bool(self.pending or self.exiting)

    @property
    def kind(self):
        return self.request["kind"]

    @property
    def label(self):
        return MODEL_LABELS[self.kind]

    def unconfirmed(self, reason):
        return dict(id=self.request["id"], event="error", text=f"{self.label}卸载未确认。{reason}",
                    **{self.kind + "_unloaded": True, self.kind + "_unconfirmed": True})


class Service(QObject):
    result = Signal(dict)
    channel = Signal(dict)
    ready = Signal()
    prepared = Signal(dict)
    model_status = Signal(dict)
    invalidated = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = None
        self.sequence = 0
        self.bridge = self.active = None
        self._tts_workers = set()
        self._asr_workers = set()
        self._model_switch = None
        self._connecting_voice = self._channel_voice = None
        self._channel_asr = None
        self._channel_decoders = {}
        self.dictations = set()
        self._preloads = {}
        self._probes = {}
        self._buffers = {}
        self._owners = {}
        self._stopped = set()
        self._stalled = set()
        self._plugin_inputs = set()

    @property
    def has_asr(self):
        return bool(self._asr_workers or "asr" in self._preloads.values())

    @property
    def has_tts(self):
        return bool(self._tts_workers or self.warming_tts or self._channel_voice)

    @property
    def warming_tts(self):
        return "tts" in self._preloads.values() or bool(self._connecting_voice)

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
        key = message["id"]
        if message.get("manual_tts") or message.get("manual_asr"):
            bridge = message.get("channel_id")
            if bridge != self.bridge or (bridge is not None and (
                    bridge not in self._owners or bridge in self._stopped)):
                label = MODEL_LABELS[message["kind"]]
                self._terminal(key, dict(id=key, event="error", text=f"频道连接已变化，请重试{label}操作。"))
                return
            if bridge is not None:
                self._owners[key] = self._owners[bridge]
            else:
                self.start(owner=key)
            if key in self._owners:
                # The worker cancels its own cold start. Retire the UI receipt
                # now so a late warmup cannot overwrite the manual result.
                for pending, kind in self._preloads.items():
                    if kind == message["kind"]:
                        self._preloads[pending] = None
                self._switch_model(message)
            return
        cleanup = message["action"] == "unload" and message.get("kind") == "tts"
        reuse = message["action"] == "read" and same_model_spec(self._channel_voice, message.get("tts"))
        channel_worker = self._owners.get(self.bridge)
        # An internal picker cleanup must not queue behind the plugin preload
        # that just forced a detach. A manual switch still releases both banks.
        if cleanup and self.process not in self._tts_workers:
            reuse = not any(self._owners.get(k) is channel_worker for k in self._stopped & self._preloads.keys())
        reuse_asr = (message["action"] in ("dictate", "record", "transcribe") and self._channel_asr
                     and same_model_spec(self._channel_asr, message.get("asr"))
                     and not any(self._owners.get(k) is channel_worker for k in self._plugin_inputs & self._stopped))
        if (channel_worker is not None and self.bridge not in self._stopped
                and ((self._channel_voice and reuse) or reuse_asr)):
            # A previous stall may have detached this worker. Reuse the
            # explicitly loaded model without moving an agent session.
            self._owners[key] = channel_worker
        else:
            self.start(owner=key)
        if cleanup and channel_worker is not None and channel_worker is not self._owners.get(key):
            message["detached_channel"] = True
        if key in self._owners and message.get("tts", {}).get("name") and message["action"] != "connect":
            self._tts_workers.add(self._owners[key])
        if key in self._owners and name and message["action"] != "connect":
            self._asr_workers.add(self._owners[key])
        self._send(message)

    def _workers(self, kind):
        return self._asr_workers if kind == "asr" else self._tts_workers

    def _released(self, kind, worker):
        if kind == "asr" and any(self._owners.get(key) is worker for key in self.dictations):
            return  # A new recording may already be waiting for the model lock.
        self._workers(kind).discard(worker)

    def _switch_model(self, message):
        # A detached channel still owns its own bank and the old desktop slot.
        # Release any other desktop copies. Only the channel worker may load.
        switch = self._model_switch = _ModelSwitch(message)
        owner = self._owners[message["id"]]
        live = {child for key, child in self._owners.items() if key not in self._stopped}
        for child in self._workers(switch.kind) - {owner}:
            if child is self.process or child in live:
                self.sequence += 1
                self._owners[self.sequence] = child
                switch.pending.add(self.sequence)
            else:
                # Do not give a retiring worker a new owner. Its last cancelled
                # task may still hold a model until QProcess reports exit.
                switch.exiting.add(child)
        if message["action"] == "unload" or not switch.waiting:
            self._send(message)
        for key in tuple(switch.pending):
            self._send(dict(id=key, action="unload", kind=switch.kind, **{"cleanup_" + switch.kind: True}))

    def _switch_reply(self, switch, key, event):
        request = switch.request
        main = request["id"]
        if key == main:
            # Stop may produce a second terminal event before the other worker
            # has acknowledged cleanup. Preserve the first committed outcome.
            if switch.result is None or event["event"] == "error":
                switch.result = event
        else:
            switch.pending.remove(key)
            owner = self._owners.pop(key)
            if event["event"] == "done" and event.get(switch.kind + "_released") is True:
                self._released(switch.kind, owner)
            else:
                switch.error = event.get("text") or "桌面语音进程未确认释放。"
                # Retire the failed bank. _collect waits for independent
                # recordings and a subsequent switch must still wait for exit.
                if owner is not self._owners.get(self.bridge):
                    self._detach(owner)
        return self._advance_switch(switch)

    def _advance_switch(self, switch):
        request = switch.request
        main = request["id"]
        if switch.waiting:
            return
        if switch.result is None:
            if request["action"] == "unload":
                return  # The channel response is still outstanding.
            if (not switch.error and main not in self._stopped and self.bridge == request.get("channel_id")
                    and self.bridge not in self._stopped):
                self._send(request)
                return
            switch.result = dict(id=main, event="error", text=f"频道连接已变化，请重试{switch.label}操作。")
        result = switch.result
        unloaded = switch.kind + "_unloaded"
        if switch.error and request["action"] == "load":
            # Cleanup failed before the load was sent. Keep the previous
            # channel state, including any explicit suspension already in force.
            result = dict(id=main, event="error", text=f"桌面{switch.label}清理未确认，未切换频道引擎。{switch.error}")
            if switch.kind == "asr":
                result["asr_unchanged"] = True
        elif switch.error:
            if (result.get("tts_unloaded") and self.bridge is not None
                    and self.bridge == request.get("channel_id") and self.bridge not in self._stopped):
                self.bridge_control("tts_release_failed", operation=main)
            result = switch.unconfirmed(switch.error)
        elif result["event"] == "done":
            unload = request["action"] == "unload"
            if (result.get(unloaded) is not unload or request.get("channel_id") != self.bridge
                    or self.bridge in self._stopped):
                result = dict(id=main, event="error", text=f"{switch.label}操作未确认，请检查频道连接后重试。")
            elif unload:
                self._released(switch.kind, self._owners[main])
            elif self.bridge is not None and switch.kind == "asr":
                self._channel_asr = deepcopy(request["asr"])
                self._channel_decoders[self._channel_asr["name"]] = self._channel_asr
            elif self.bridge is not None:
                self._connecting_voice = None
                self._channel_voice = deepcopy(request["tts"])
        if result.get(unloaded) and request.get("channel_id") == self.bridge:
            if switch.kind == "tts":
                self._connecting_voice = self._channel_voice = None
            else:
                self._channel_asr = None
        self._model_switch = None
        if request["action"] == "unload" and result["event"] == "error" and unloaded not in result:
            # A lost pipe, including after Esc, is not a cancellation receipt.
            return switch.unconfirmed(result["text"])
        return result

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
            if event["event"] == "model_status":
                if child is self.process or child is self._owners.get(self.bridge):
                    self.model_status.emit(event)
                continue
            key = event.get("id")
            if not isinstance(key, (str, int)) or self._owners.get(key) is not child:
                continue
            # A failed open and a failed decode leave different amounts of
            # work behind. Only the worker can tell whether a decoder remains.
            resident = event.pop("_desktop_asr", None)
            if resident is True:
                self._asr_workers.add(child)
            elif resident is False:
                self._asr_workers.discard(child)
            if event["event"] in ("done", "error", "stopped"):
                self._terminal(key, event)
                self._collect(child)
            elif key not in self._stopped:
                if event["event"] == "load_progress" and key in self._preloads:
                    if self._preloads[key] and child is self.process:
                        self.prepared.emit(dict(event, kind=self._preloads[key]))
                elif key == self.bridge:
                    # Only this connection's worker can confirm attachment.
                    # A muted connection may first acquire TTS on unmute.
                    if event["event"] == "controls":
                        if not event.get("voice"):
                            self._connecting_voice = None
                        elif event.get("tts") is True and self._connecting_voice:
                            self._channel_voice, self._connecting_voice = self._connecting_voice, None
                        self._channel_asr = (self._channel_decoders.get(event.get("asr_engine"))
                                             if event.get("listening") else None)
                    self.channel.emit(event)
                elif key in self.dictations or key == self.active:
                    self.result.emit(event)

    def _terminal(self, key, event):
        switch = self._model_switch
        if switch and (key == switch.request["id"] or key in switch.pending):
            event = self._switch_reply(switch, key, event)
            if event is None:
                return
            key = switch.request["id"]
        owner = self._owners.pop(key, None)
        if key in self._preloads and owner is not self.process and event["event"] == "done":
            self._preloads[key] = None
        self._plugin_inputs.discard(key)
        self._stalled.discard(key)
        if key in self._stopped:
            self._stopped.discard(key)
            # The user may press Esc after a shared switch has committed.
            if "tts_unloaded" not in event and "asr_unloaded" not in event and not event.get("idle_release_failed"):
                event = dict(id=key, event="stopped", text="已停止")
        self._release(key, event)

    def _release(self, key, event):
        if self._model_switch and key == self._model_switch.request["id"]:
            switch, self._model_switch = self._model_switch, None
            for pending in switch.pending:
                self._stop(pending)
            if switch.request["action"] == "unload":
                event = switch.unconfirmed("请检查插件后重试。")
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
            self._connecting_voice = self._channel_voice = None
            self._channel_asr = None
            self._channel_decoders.clear()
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
        self._tts_workers.discard(child)
        self._asr_workers.discard(child)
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
        switch = self._model_switch
        if switch and child in switch.exiting:
            switch.exiting.remove(child)
            if result := self._advance_switch(switch):
                self._terminal(switch.request["id"], result)

    def _send(self, message):
        child = self._owners.get(message["id"])
        if child is not None:
            if keys := requested_keys(message):
                message = dict(message, _access=keys)
            manual = message.get("manual_tts") or message.get("manual_asr")
            if manual and message["action"] == "load":
                self._workers(message["kind"]).add(child)
            written = child.write(json.dumps(message).encode("ascii") + b"\n")
            if written == -1 and (manual or message.get("cleanup_tts") or message.get("cleanup_asr")):
                self._terminal(message["id"], dict(id=message["id"], event="error", text="语音进程未接收请求。"))

    def set_idle_minutes(self, kind, name, minutes):
        # Do not launch a worker just to update a timer. A new worker gets
        # the saved preference with its model specification.
        message = dict(id=0, action="idle_policy", kind=kind, engine=name, minutes=minutes or 0)
        for child in {self.process, self._owners.get(self.bridge)} - {None}:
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
        self._channel_voice = None
        voice = params.get("tts") or {}
        self._connecting_voice = deepcopy(voice) if voice.get("name") and not params.get("tts_unloaded") else None
        self._channel_asr = None
        self._channel_decoders = deepcopy(params.get("asr_choices", {}))
        if name := params.get("asr", {}).get("name"):
            self._channel_decoders[name] = deepcopy(params["asr"])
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
        key = self.active
        self._begin(dict(action=action, id=key, **params))
        return key

    def control(self, action, **params):
        if self.active is not None:
            self._send(dict(action=action, id=self.active, **params))

    def stop(self, *, unloading_next=False):
        if unloading_next and self._model_switch:
            self._model_switch.unloading_next = True
        if self.active is not None:
            self._stop(self.active)

    def _stop(self, key, *, retire_worker=True):
        child = self._owners.get(key)
        if child is None or key in self._stopped:
            return
        self._stopped.add(key)
        switch = self._model_switch
        if (switch and key == switch.request["id"] and switch.waiting
                and switch.request["action"] == "load"):
            # No foreground command was sent yet, so there will be no reply.
            self._release(key, dict(id=key, event="stopped", text="已停止"))
            self._owners.pop(key, None)
            self._stopped.discard(key)
            self._collect(child)
            return
        if not (switch and key == switch.request["id"] and switch.result is not None):
            self._send(dict(id=key, action="stop"))

        def retire_stalled(*, grace=True):
            if key not in self._stopped or self._owners.get(key) is not child:
                return
            switch = self._model_switch
            if (grace and switch and key == switch.request["id"]
                    and (switch.request["action"] == "unload" or switch.unloading_next)
                    and self._owners.get(self.bridge) is child):
                # A shared shutdown can outlast the generic cancellation timer.
                # Detaching here would strand the channel in the old worker.
                self.result.emit(dict(id=key, event="notice", text=f"正在等待频道释放{switch.label}引擎。"))
                QTimer.singleShot(15000, self, lambda: retire_stalled(grace=False))
                return
            self._stalled.add(key)
            if switch and key == switch.request["id"] and switch.result is not None:
                self._owners.pop(key, None)
                self._stalled.discard(key)
                self._stopped.discard(key)
            # A cancelled check alone never evicts the shared worker. It can
            # still be the last abandoned task on a previously detached worker.
            if retire_worker:
                if child is self._owners.get(self.bridge) and key == self.active:
                    self._channel_voice = None
                    self._channel_asr = None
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
        self._tts_workers.clear()
        self._asr_workers.clear()
        self._channel_asr = None
        self._channel_decoders.clear()
        self._model_switch = self._connecting_voice = self._channel_voice = None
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
