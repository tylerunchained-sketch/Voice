"""Settings RPC for a single logged-in user. No TCP listener, playback, recording or send commands."""
from contextlib import ExitStack, contextmanager
import json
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
        self.settings = settings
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
        if peer in self.pending:
            service, key = self.pending.pop(peer)
            service.cancel_probe(key)
        peer.deleteLater()

    @staticmethod
    def _reply(peer, reply):
        peer.write(json.dumps(reply).encode("ascii") + b"\n")
        peer.flush()
        peer.disconnectFromServer()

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
            if self.panel is None or self.panel._closed:
                raise ValueError("面板正在启动或退出。")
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


def _send(name, request):
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(2000):
        raise NotConnected("Voice 面板尚未就绪，请重新查询状态。")
    try:
        packet = json.dumps(request).encode("ascii") + b"\n"
        if socket.write(packet) != len(packet):
            raise OSError("未能将设置交给 Voice。")
        probing = request.get("action") == "probe"
        deadline = time.monotonic() + (request["timeout"] if probing else 15)
        while not socket.canReadLine():
            timeout = int((deadline - time.monotonic()) * 1000)
            if timeout <= 0 or not socket.waitForReadyRead(min(timeout, 2147483647)):
                if socket.canReadLine():
                    break
                if probing:
                    raise OSError("面板中的引擎试运行未完成。未修改设置。")
                raise OSError("未收到面板确认，请用 get 核对当前设置，不要直接重试。")
        reply = json.loads(bytes(socket.readLine()))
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
