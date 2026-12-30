"""Settings RPC for a single logged-in user. No TCP listener, playback, recording or send commands."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import time
import uuid

from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from . import configuration, plugins
from .config_store import commit, lock_for, reopen, revision


def _address(settings):
    return Path(settings.fileName() + ".control")


def _describe(request):
    def describe(kind, name):
        if name in plugins.BUILTINS.get(kind, {}) and (kind, name) != ("tts", "windows"):
            return plugins.describe(kind, name)
        # The command-line client inspected the chosen plugin in a separate
        # worker. Never run a third-party schema method in the desktop process.
        fields = request.get("schemas", {}).get(f"{kind}.{name}")
        if not isinstance(fields, list):
            raise ValueError("插件参数定义不可用，请刷新配置。")
        return fields
    return describe


def _session(panel, name):
    if name not in ("desktop", "channel"):
        raise ValueError("请选择 desktop 或 channel。")
    card = panel.desktop_controls if name == "desktop" else panel.channel_controls
    return card, card.state


def _session_state(panel):
    states = {}
    for name in ("desktop", "channel"):
        card, state = _session(panel, name)
        if state:
            states[name] = {**state, "pending": card.waiting}
    return states


def _adjust(panel, request):
    name, field, value = request["session"], request["field"], request["value"]
    card, state = _session(panel, name)
    if not state or card.waiting:
        raise ValueError("会话未连接或正在处理上一个设置，请使用 status 核对。")
    if (request.get("instance") != panel.control_id or state["scope"] != request.get("scope")
            or state["id"] != request.get("id")):
        raise ValueError("会话已经变化，请先刷新状态。")
    if field in ("barge", "outdoor_enabled"):
        if type(value) is not bool or not state.get("voice") or not state.get("realtime", True):
            raise ValueError("此语音开关不可用，或开关值无效。")
    elif field not in ("asr_engine", "profile_id", "provider", "model", "effort") or not isinstance(value, str):
        raise ValueError("未知的会话选项或参数类型。")
    if field in ("model", "effort") and state["agent"] not in ("cli", "chat_api"):
        raise ValueError("该引擎未提供模型选择。")
    if field == "model" and state["agent"] == "chat_api" and not value.strip():
        raise ValueError("请填写模型 ID。")
    choices = {"profile_id": state["profiles"], "asr_engine": state["asr_choices"],
               "effort": ["", "low", "medium", "high", "xhigh"],
               "provider": (["codex", "agy", "claude"] + (["custom"] if state.get("has_custom") else [])
                            if state["agent"] == "cli" else [])}
    if field in choices and value not in choices[field]:
        raise ValueError("该会话不支持此选项，请使用 status 查看可选项。")
    current = (state["scope"]["profile"] if field == "profile_id" else
               state["scope"]["provider"] if field == "provider" else state.get(field))
    if value == current:
        return dict(queued=False, unchanged=True)
    card.external_change(field, value)
    return dict(queued=card.waiting, unchanged=False)


def dispatch(settings, request, panel=None):
    action = request["action"]
    if action == "probe":
        return dict(probe=None)  # No desktop worker is running.
    if action == "list":
        version = revision(settings)
        return dict(groups=configuration.groups(), selected=configuration.values(settings, "engines"),
                    profile=configuration.profile_name() or "default", revision=version)
    if action == "get":
        group = request["group"]
        specs = configuration.schema(group, _describe(request))
        keys = request["fields"] or specs.keys()
        if any(key not in specs for key in keys):
            raise ValueError("设置项不存在，请用 schema 查看选项。")
        version = revision(settings)
        stored = configuration.values(settings, group)
        return dict(group=group, revision=version,
                    values={key: stored.get(key, specs[key]["default"]) for key in keys
                            if not request.get("stored_only") or key in stored})
    if action == "status":
        result = dict(running=panel is not None, revision=revision(settings), sessions={})
        if panel is not None:
            result.update(sessions=_session_state(panel), task=panel.action, instance=panel.control_id,
                          recording=bool(panel.dictation.recording), connected=panel.service.bridge is not None)
        return result
    if action == "session":
        if panel is None:
            raise ValueError("请先启动 Voice 和对应会话。")
        return _adjust(panel, request)
    if panel is not None and not request.get("dry_run"):
        panel.check_config_change(request)
        before_models = {key: configuration.read_json(settings, key, {}) for key in settings.allKeys()
                         if key.startswith(("options/asr/", "options/tts/"))}
    result = commit(settings, request, describe=_describe(request))
    result["running"] = panel is not None
    if panel is not None and result.get("undo_id"):
        try:
            result["applied"] = panel.apply_config_change(result["changed"], before_models=before_models)
        except Exception:
            result["applied"] = "restart"
            result["warning"] = "已保存。请重开 Voice 以刷新界面。"
    return result


class WriterBusy(RuntimeError):
    """A different writer still owns the file. Never start a second writer."""


@contextmanager
def panel_controller(settings):
    """Keep desktop features usable if the optional local endpoint is unavailable."""
    with ExitStack() as stack:
        try:
            host = stack.enter_context(ControllerHost(settings))
        except OSError:
            host = None
        yield host


class ControllerHost:
    """The open panel owns the writer lock and serializes changes on its Qt thread."""
    def __init__(self, settings):
        from .lifecycle import owner_id, version
        self.settings = settings
        self.owner = owner_id(settings)
        self.version = version()
        self.launcher = os.getppid() if os.environ.pop("VOICE_LAUNCHER_PID", "") == str(os.getppid()) else None
        self.start_token = os.environ.pop("VOICE_START_TOKEN", None)
        self.checking_exit = None
        self.lock = lock_for(settings)
        self.server = QLocalServer()
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept)
        self.panel = None
        self.available = False
        self.sockets = set()
        self.pending = {}
        self.address = _address(settings)
        self.name = "voice-config-" + uuid.uuid4().hex

    def __enter__(self):
        if not self.lock.tryLock(5000):
            raise WriterBusy("Voice 的设置仍由另一进程写入，请等它完成后再打开。")
        try:
            self.address.unlink(missing_ok=True)
            if self.server.listen(self.name):
                self.address.write_text(self.name, encoding="ascii")
                self.available = True
            return self
        except OSError:
            self.server.close()
            return self
        except BaseException:
            self.server.close()
            self.lock.unlock()
            raise

    def __exit__(self, *exc):
        self.panel = None
        self.server.close()
        if self.checking_exit is not None:
            self.checking_exit.abort()
        for client in tuple(self.sockets | self.pending.keys()):
            client.abort()
        try:
            if self.available:
                self.address.unlink(missing_ok=True)
        except OSError:
            pass  # An inactive address is ignored while there is no writer lock.
        finally:
            self.lock.unlock()

    def _accept(self):
        while self.server.hasPendingConnections():
            peer = self.server.nextPendingConnection()
            self.sockets.add(peer)
            peer.disconnected.connect(lambda p=peer: self._drop(p))
            peer.readyRead.connect(lambda p=peer: self._read(p))
            QTimer.singleShot(15000, peer, lambda p=peer: p.abort() if p in self.sockets else None)
            self._read(peer)

    def _drop(self, peer):
        self.sockets.discard(peer)
        if peer is self.checking_exit:
            # Keep ownership until this worker callback has released its reservation.
            # A second request must not inherit a late finish_idle_exit(False).
            return
        if peer in self.pending:
            service, key = self.pending.pop(peer)
            service.cancel_probe(key)
        peer.deleteLater()

    @staticmethod
    def _reply(peer, reply):
        packet = json.dumps(reply).encode("ascii") + b"\n"
        if peer.write(packet) != len(packet):
            peer.abort()
            return False
        peer.flush()
        if peer.bytesToWrite() and "lifecycle" in reply.get("result", {}):
            if not peer.waitForBytesWritten(40) or peer.bytesToWrite():
                peer.abort()
                return False
        peer.disconnectFromServer()
        return True

    def _owned(self, request):
        from .lifecycle import owner_id
        return (request.get("owner") == self.owner == owner_id(self.panel.settings)
                and self.lock.isLocked() and self.lock.getLockInfo()[0] == os.getpid()
                and self.address.read_text(encoding="ascii") == self.name)

    def _snapshot(self, extra=()):
        panel = self.panel
        service = dict(blockers=[], channel_state="closing") if panel._closed else panel.service.lifecycle_state()
        blockers = list(dict.fromkeys([*panel.lifecycle_blockers(), *service["blockers"], *extra]))
        if not all(re.fullmatch("[a-z][a-z0-9_]{0,63}", code) for code in [*blockers, service["channel_state"]]):
            raise ValueError("无效的工作进程状态。")
        if self.pending and "probe" not in blockers:
            blockers.append("probe")
        return dict(lifecycle=1, owner=self.owner, pid=os.getpid(), launcher=self.launcher, start_token=self.start_token,
                    instance=panel.control_id, running=True, version=self.version, panel_visible=panel.isVisible(),
                    recording="recording" in blockers,
                    asr=panel.lifecycle_model("asr"), tts=panel.lifecycle_model("tts"),
                    channel=panel.channel.currentData() or "", channel_state=service["channel_state"],
                    busy=bool(blockers), blockers=blockers)

    def _lifecycle(self, peer, request):
        from .lifecycle import RPC_TIMEOUT
        operation = request["lifecycle"]
        panel = self.panel

        def reply(result):
            return self._reply(peer, dict(ok=True, result=result))

        def valid():
            return (self.panel is panel and not panel._closed and panel.control_id == request.get("instance")
                    and 0 < request["deadline"] - time.monotonic() <= RPC_TIMEOUT and self._owned(request)
                    and peer.state() == QLocalSocket.LocalSocketState.ConnectedState)

        if not self._owned(request):
            error = "other_installation" if request.get("owner") != self.owner else "lock_error"
            reply(dict(lifecycle=1, error=error))
            return
        snapshot = self._snapshot()
        if operation == "status":
            reply(snapshot)
            return
        if operation not in ("stop", "restart") or type(request["dry_run"]) is not bool or not valid():
            reply(dict(snapshot, error="instance_changed"))
            return
        if self.checking_exit is not None:
            reply(dict(snapshot, error="operation_in_progress"))
            return
        if snapshot["busy"]:
            reply(snapshot)
            return
        if operation == "restart" and (error := panel.restart_error()):
            reply(dict(snapshot, error=error))
            return

        def finish(blockers):
            accepted = False
            try:
                if self.checking_exit is not peer or not valid():
                    return
                current = self._snapshot(blockers)
                if current["busy"] or request["dry_run"]:
                    reply(current)
                    return
                if operation == "restart" and (error := panel.restart_error()):
                    reply(dict(current, error=error))
                    return
                # An old queued request, or one whose client has gone away,
                # cannot quit Voice. Do not run a nested Qt event loop here.
                token = uuid.uuid4().hex
                peer.write(json.dumps(dict(confirm=token)).encode("ascii") + b"\n")
                peer.flush()
                if not peer.canReadLine():
                    peer.waitForReadyRead(200)
                if (not peer.canReadLine() or bytes(peer.readLine()) != token.encode() + b"\n"
                        or self.checking_exit is not peer or not valid()):
                    return
                current = self._snapshot()
                accepted = reply(current) and not current["busy"]
            finally:
                if self.checking_exit is peer:
                    self.checking_exit = None
                    if not accepted and peer.state() == QLocalSocket.LocalSocketState.ConnectedState:
                        peer.abort()
                    peer.deleteLater()
                panel.service.finish_idle_exit(accepted)
            if accepted:
                panel.shutdown(idle_exit=True)

        self.checking_exit = peer
        try:
            panel.service.request_idle_exit(finish)
        except Exception:
            self.checking_exit = None
            raise

    def _probe(self, peer, request):
        check = request["check"]
        kind, name = check["kind"], check["spec"]["name"]
        if kind not in ("asr", "tts") or name not in plugins.BUILTINS[kind]:
            raise ValueError("只复用已加载的内置语音引擎。")
        if request["expected"] != revision(self.settings):
            raise ValueError("设置已经发生变化，请重新读取当前值。")

        def finish(event):
            if not self.pending.pop(peer, None):
                return
            if event["event"] == "done":
                self._reply(peer, dict(ok=True, result=dict(probe=event["probe"])))
            else:
                self._reply(peer, dict(ok=False, error=event.get("text") or "试运行已取消。"))

        service = self.panel.service
        key = service.probe(check, finish)
        if key is not None:
            self.pending[peer] = service, key
            return True
        return False

    def _read(self, peer):
        if peer not in self.sockets or not peer.canReadLine():
            return
        self.sockets.discard(peer)  # Exactly one command per connection.
        try:
            request = json.loads(bytes(peer.readLine()))
            lifecycle = request.get("action") == "status" and "lifecycle" in request
            if self.panel is None or self.panel._closed and not (lifecycle and request["lifecycle"] == "status"):
                raise ValueError("面板正在启动或退出。")
            if lifecycle:
                self._lifecycle(peer, request)
                return
            self.settings = self.panel.settings  # A GUI write may have reopened the profile.
            # QSettings remembers its first failure. Reopen after a failed
            # flush so a transient sharing violation does not poison the GUI.
            if self.settings.status() != self.settings.Status.NoError:
                self.settings = self.panel.settings = reopen(self.settings)
            try:
                if request.get("action") == "probe" and self._probe(peer, request):
                    return
                result = dispatch(self.settings, request, self.panel)
            finally:
                if self.settings.status() != self.settings.Status.NoError:
                    self.settings = self.panel.settings = reopen(self.settings)
            reply = dict(ok=True, result=result)
        except (ValueError, OSError) as error:
            reply = dict(ok=False, error=str(error))
        except Exception:
            reply = dict(ok=False, error="无法执行设置操作，请核对参数。")
        self._reply(peer, reply)


class NotConnected(OSError):
    """Safe to recheck the writer. No bytes of a request have been sent."""


def _send(name, request, *, deadline=None):
    socket = QLocalSocket()
    socket.connectToServer(name)
    connect_ms = 2000 if deadline is None else min(2000, max(0, int((deadline - time.monotonic()) * 1000)))
    if not socket.waitForConnected(connect_ms):
        raise NotConnected("Voice 面板尚未就绪，请重新查询状态。")
    try:
        packet = json.dumps(request).encode("ascii") + b"\n"
        if socket.write(packet) != len(packet):
            raise OSError("未能将设置交给 Voice。")
        probing = request.get("action") == "probe"
        if deadline is None:
            deadline = time.monotonic() + (request["timeout"] if probing else 15)
        while True:
            if socket.canReadLine():
                reply = json.loads(bytes(socket.readLine()))
                if ("confirm" in reply and request.get("lifecycle") in ("stop", "restart")
                        and request.get("dry_run") is False and time.monotonic() < request["deadline"]
                        and re.fullmatch("[0-9a-f]{32}", reply["confirm"])):
                    socket.write(reply["confirm"].encode("ascii") + b"\n")
                    socket.flush()
                    continue
                break
            timeout = int((deadline - time.monotonic()) * 1000)
            if timeout <= 0 or not socket.waitForReadyRead(min(timeout, 2147483647)):
                if socket.canReadLine():
                    continue
                if probing:
                    raise OSError("面板中的引擎试运行未完成。未修改设置。")
                raise OSError("未收到面板确认，请用 get 核对当前设置，不要直接重试。")
        if not reply["ok"]:
            raise ValueError(reply["error"])
        return reply["result"]
    finally:
        socket.abort()


def transact(settings, request):
    """A stopped desktop needs no server. Never retry an operation after writing to a pipe."""
    lock = lock_for(settings)
    address = _address(settings)
    deadline = time.monotonic() + 4
    previous = None
    while not lock.tryLock(0):
        try:
            name = address.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            name = ""
        if name != previous and re.fullmatch(r"voice-config-[0-9a-f]{32}", name):
            try:
                return _send(name, request)
            except NotConnected:
                previous = name
        if time.monotonic() >= deadline:
            raise OSError("当前有其他设置操作正在进行，请刷新状态。")
        if lock.tryLock(100):
            break
    try:
        # The last panel may have been killed before removing its endpoint.
        address.unlink(missing_ok=True)
        return dispatch(settings, request)
    finally:
        lock.unlock()
