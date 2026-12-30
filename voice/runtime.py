"""Warm Voice process. Only explicit requests open devices, engines or channels."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, redirect_stdout
import json
import os
from pathlib import Path
import sys
from threading import Event

from . import plugins
from .dictation import CAPTURE_SECONDS
from .engines import Engines, Speech, invoke
from .environment import configure_audio_worker
from .output import LocalOutput


class Runtime:
    def __init__(self, send, *, microphone=None, output=LocalOutput):
        # Keep PortAudio ready for the first hotkey, but never initialize it
        # in a short-lived process that only describes a model's settings.
        if microphone is None:
            from .capture import Microphone

            microphone = Microphone
        self.send = send
        self.microphone = microphone
        self.output_factory = output
        self.bank = Engines(model_status=send)
        self.output = self.capture = self.task = self.live = None
        self.volume = self.speed = 1.0
        self._finished_capture = self._limited = False
        self.current = self.action = None
        self._stop_state = {}
        self.bridge = self.bridge_id = self.channel_task = None
        self.dictations = {}
        self._dictation_order = asyncio.Lock()
        self._retiring = set()
        self._preloads = {}
        self._tts_unconfirmed = False
        self._probes = {}

    def emit(self, event, **fields):
        self.send(dict(id=self.current, event=event, **fields))

    def levels(self, message):
        self.volume = max(0, min(message.get("volume", self.volume * 100) / 100, 1.5))
        self.speed = max(0.8, min(message.get("speed", self.speed * 100) / 100, 1.6))
        if self.output:
            self._set_output_volume()

    def _set_output_volume(self):
        if isinstance(self.output, LocalOutput):
            self.output.set_volume(self.volume)
        else:
            self.output.player.volume = self.volume

    @property
    def dictating(self):
        return any(not mic.ended for mic, _ in self.dictations.values())

    def finish_capture(self, limited=False):
        self._finished_capture = True
        self._limited |= limited
        if self.capture:
            self.capture.stop(limited=self._limited)

    def _stop_reader(self):
        if self.action == "read" and self.task and not self.task.done():
            if self.output and self.output.player is not None:
                self.output.player.retire_desktop_speech()
            if not self.task.cancelling():
                self.task.cancel()

    async def cancel(self):
        if self.task:
            self._stop_reader()
            await self._retire(self.task)
            self.task = None

    @staticmethod
    def _cancel_once(task):
        if not task.done() and not task.cancelling():
            task.cancel()

    async def _retire(self, task):
        # Commands.close() cancels the queue consumer first. Keep its cancellation
        # out of the worker's finally block. Runtime.close() joins the same task.
        self._cancel_once(task)
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))

    async def close(self):
        warming = [task for _, _, task in self._preloads.values()] + list(self._probes.values())
        for task in warming:
            self._cancel_once(task)
        pending = list(self.dictations.values())
        for mic, task in pending:
            mic.close()
            self._cancel_once(task)
        await asyncio.gather(*(task for _, task in pending), *self._retiring, *warming, return_exceptions=True)
        self.dictations.clear()
        await self.cancel()
        await self.close_bridge()
        await self.bank.close()

    async def close_bridge(self):
        if self.channel_task:
            await self._retire(self.channel_task)
            self.channel_task = self.bridge = self.bridge_id = None

    async def _connect(self, request):
        key = request["id"]
        try:
            session = self.bridge
            try:
                result = await session.run()
            finally:
                await session.close_engines()
            self.send(dict(id=key, event="done", text=result))
        except Exception as error:
            self.send(dict(id=key, event="error", text=str(error) or type(error).__name__))
        finally:
            if key == self.bridge_id:
                self.bridge = self.bridge_id = None

    async def _dictate(self, request, mic):
        from .capture import PartialTranscript, recognize

        key = request["id"]

        def emit(event, **fields):
            if key in self.dictations and self.dictations[key][0] is mic:
                self.send(dict(id=key, event=event, **fields))

        try:
            async with self._dictation_order:
                asr = await self.bank.get("asr", request["asr"])
                text = await recognize(self.bank, asr, mic.frames(), lambda s: emit("partial", text=s))
                emit("transcript", text=text, limited=mic.limited, incomplete=mic.dropped)
                emit("done")
        except PartialTranscript as error:
            emit("error", text=f"已保留前段转录，未自动发送。{error}", partial=error.text)
        except Exception as error:
            emit("error", text=str(error) or type(error).__name__)
        finally:
            if key in self.dictations and self.dictations[key][0] is mic:
                self.dictations.pop(key, None)
            mic.close()

    def _supersede(self, kind, replacement):
        for loading, spec, task in self._preloads.values():
            if loading == kind and not plugins.same_model_spec(spec, replacement):
                self._cancel_once(task)

    async def _load_model(self, message):
        kind = message["kind"]
        spec = message[kind]
        if kind != "tts":
            return await self.bank.get(kind, spec)
        loop = asyncio.get_running_loop()
        started = loop.time()

        def tick():
            nonlocal timer
            stage = self.bank.startup_stage(kind, spec)
            if isinstance(stage, str) and stage:
                self.send(dict(id=message["id"], event="load_progress", kind=kind,
                               stage=stage, elapsed=int(loop.time() - started)))
            timer = loop.call_later(1, tick)

        timer = loop.call_later(1, tick)
        try:
            return await self.bank.get(kind, spec)
        finally:
            timer.cancel()

    def _preload(self, message):
        key, kind = message["id"], message["kind"]
        if kind not in ("asr", "tts") or key in self._preloads:
            raise ValueError("不支持的启动加载任务")

        spec = message[kind]
        # A late startup request must never replace an in-use selection.
        if self.task and not self.task.done() and self.action in ("load", "unload", "live", "chat", "read", "transcribe", "record"):
            self.send(dict(id=key, event="stopped"))
            return
        self._supersede(kind, spec)

        async def prepare():
            if kind == "asr":
                async with self._dictation_order:
                    await self.bank.get(kind, spec)
            else:
                await self._load_model(message)

        def done(finished):
            owner = self._preloads.pop(key, None)
            if not owner or owner[2] is not finished:
                return
            if finished.cancelled():
                self.send(dict(id=key, event="stopped"))
            elif error := finished.exception():
                self.send(dict(id=key, event="error", text=str(error) or type(error).__name__))
            else:
                self.send(dict(id=key, event="done"))

        # Use the same model lock and bank as the first real request. Recording
        # can start while its model is being loaded, without losing the onset.
        task = asyncio.create_task(prepare())
        self._preloads[key] = (kind, spec, task)
        task.add_done_callback(done)

    def _probe(self, message):
        from .probe import run

        key, check = message["id"], message["check"]
        if key in self._probes:
            raise ValueError("重复的引擎试运行任务")

        def done(task):
            self._probes.pop(key, None)
            if task.cancelled():
                self.send(dict(id=key, event="stopped"))
            elif error := task.exception():
                self.send(dict(id=key, event="error", text=str(error) or type(error).__name__))
            else:
                self.send(dict(id=key, event="done", probe=task.result()))

        task = asyncio.create_task(run(check, shared=self.bank))
        self._probes[key] = task
        task.add_done_callback(done)

    async def _idle_check(self, message):
        key, token = message["id"], message["token"]
        session = self.bridge
        resume = message.get("_resume")
        idle = False
        try:
            async with asyncio.timeout(1):
                idle = bool(session and self.bridge_id == key
                            and await session.confirm_idle(token, message["revision"])
                            and self.bridge is session and self.bridge_id == key
                            and not (self.dictations or self._retiring or self._preloads or self._probes)
                            and (not self.task or self.task.done())
                            and not (resume and resume.is_set()))
        except Exception:
            # A check must never turn a timeout or a plugin exception into a
            # terminal error for the live channel.
            pass
        self.send(dict(id=key, event="idle_result", token=token, idle=idle))
        if idle and resume:
            # This is the handoff point. Park the worker loop (including timers
            # and new turns) only after confirmation. The independent pipe reader
            # wakes it on *any* next command, EOF, or a bounded GUI failure.
            resume.wait(2)

    async def receive(self, message, *, access=None):
        action = message["action"]
        key = message.get("id")
        if action == "idle_check":
            await self._idle_check(message)
            return
        if action == "idle_policy":
            self.bank.set_idle_minutes(message["kind"], message["engine"], message["minutes"])
            return
        if action == "probe":
            self._probe(message)
            return
        if key in self._probes:
            if action == "stop":
                self._cancel_once(self._probes[key])
            return
        if action == "preload":
            self._preload(message)
            return
        if key in self._preloads:
            if action == "stop":
                self._cancel_once(self._preloads[key][2])
            return
        # A manual operation validates the channel before cancelling either
        # warmup. If stopped before its task starts it must have no effects.
        manual = message.get("manual_asr") or message.get("manual_tts")
        if action == "unload" and not manual:
            self._supersede(message["kind"], None)
        if not manual and action in ("dictate", "load", "read", "transcribe", "record", "live", "chat"):
            for kind in ("asr", "tts"):
                if kind in message:
                    self._supersede(kind, message[kind])
        if action in ("adjust", "breeze_reference", "tts_skill"):
            session = self.bridge if key is not None and key == self.bridge_id else (
                self.live if key is not None and key == self.current else None)
            if session and action == "tts_skill":
                if session.request.get("tts", {}).get("name") == message["engine"]:
                    session.speech.set_skill(message["engine"], message["body"])
            elif session and action == "breeze_reference":
                session.update_breeze_reference(message["options"])
            elif session:
                await session.adjust(message.get("scope"), message.get("field"), message.get("value"))
            return
        if action == "connect":
            from .conversation import ChannelSession
            await self.close_bridge()
            self.levels(message)
            self.bridge_id = key
            context = BridgeContext(self, key)
            self.bridge = ChannelSession(context, message, access=access)
            self.channel_task = asyncio.create_task(self._connect(message))
            return
        if key is not None and key == self.bridge_id:
            if action == "stop":
                await self.close_bridge()
                self.send(dict(id=key, event="stopped"))
            elif action == "tts_release_failed":
                # A second desktop worker failed after our own release. A
                # delayed notice must not undo a later explicit reload.
                if message.get("operation") == self.current and self.bridge.tts_unloaded:
                    self._tts_unconfirmed = True
                    self.bridge.tts_release_failed()
            elif action == "levels":
                self.levels(message)
            elif action == "post":
                self.bridge.post(message["post_id"], message["text"])
            elif action in ("mute", "interrupt", "commit", "extensions"):
                try:
                    if action == "extensions":
                        await self.bridge.update_extensions(message["extensions"])
                    elif action == "mute":
                        await self.bridge.mute(bool(message["muted"]))
                    else:
                        await getattr(self.bridge, action)()
                except Exception as error:
                    self.send(dict(id=key, event="notice", text=str(error) or type(error).__name__))
            return
        if action == "dictate":
            if key in self.dictations:
                return
            try:
                if self.dictating:
                    raise ValueError("已有听写正在录音")
                # Stop the physical stream before opening input, even if the stop
                # message is still waiting behind a foreground control.
                self._stop_reader()
                if self.action == "chat" and self.live and self.live.controller:
                    controller = self.live.controller
                    if turn := controller.active_turn:
                        await controller.stop_output(turn, "dictation")
                mic = self.microphone(device=message.get("input"), limit_s=CAPTURE_SECONDS)
                mic.open()
                self.dictations[key] = mic, asyncio.create_task(self._dictate(message, mic))
                self.send(dict(id=key, event="recording", started=mic.started))
            except Exception as error:
                self.send(dict(id=key, event="error", text=str(error)))
            return
        if key in self.dictations:
            mic, task = self.dictations[key]
            if action == "finish":
                mic.stop(limited=bool(message.get("limited")))
            elif action == "stop":
                self.dictations.pop(key)
                mic.close()
                task.cancel()
                # A not-yet-started task will never run its own finally block.
                self._retiring.add(task)

                def stopped(finished):
                    self._retiring.discard(finished)
                    self.send(dict(id=key, event="stopped"))

                task.add_done_callback(stopped)
            return
        if isinstance(key, str):
            # A late control for a retired recording must never affect the desktop.
            return
        if action == "levels":
            if key is None or key == self.current:
                self.levels(message)
            return
        if action == "submit":
            if key == self.current and self.live and self.live.controller:
                await self.live.controller.submit_desktop(message["text"])
                self.emit("typed", text=message["text"])
            return
        if action == "mute":
            if key == self.current and self.live:
                try:
                    await self.live.mute(bool(message["muted"]))
                except Exception as error:
                    self.emit("notice", text=str(error))
            return
        if action in ("finish", "stop", "commit", "interrupt"):
            if message.get("id") != self.current:
                return
            if action == "finish":
                self.finish_capture(message.get("limited", False))
            elif action == "commit" and self.live:
                await self.live.commit()
            elif action == "interrupt" and self.live:
                await self.live.interrupt()
            elif action == "stop":
                await self.cancel()
                self.emit("stopped", **self._stop_state)
            return
        # A channel can disappear before a queued post arrives. Only explicit
        # foreground requests may ever cancel or replace a desktop job.
        if action not in ("load", "unload", "read", "record", "chat", "live", "deliver", "transcribe", "reset"):
            return
        await self.cancel()
        self.current = message["id"]
        self._stop_state = {}
        self.action = action
        self._finished_capture = self._limited = False
        self.levels(message)
        self.task = asyncio.create_task(self._run(message, access=access))

    def _model_failure_state(self, request):
        kind = request.get("kind")
        if (request["action"] == "load" and kind in ("asr", "tts")
                and isinstance(spec := request.get(kind), dict) and self.bank.idle_release_failed(kind, spec.get("name"))):
            return dict(idle_release_failed=True)
        if request.get("manual_asr"):
            if self.bank.release_pending("asr"):
                return dict(asr_unloaded=True, asr_unconfirmed=True)
            channel_held = self.bridge is not None and "asr" in self.bridge.bank.slots
            return dict(asr_unloaded=not channel_held and "asr" not in self.bank.slots)
        if not request.get("manual_tts"):
            return {}
        if self._tts_unconfirmed:
            return dict(tts_unloaded=True, tts_unconfirmed=True)
        if self.bank.pending_managed_tts():
            # Preserve a failed close across Esc, even if the initial load
            # never reached the point where the channel would switch voices.
            held = (self.bridge is not None and self.bridge_id == request.get("channel_id")
                    and not self.bridge.tts_unloaded and self.bridge.tts is not None)
            return dict(tts_unloaded=not held, tts_unconfirmed=True)
        # A load can fail before touching the old voice, or after it has
        # retired. Only the latter should suspend desktop/background speech.
        if (request["action"] == "load" and self.bridge is not None
                and self.bridge_id == request.get("channel_id") and self.bridge.tts_unloaded):
            return dict(tts_unloaded=True)
        return {}

    async def _run(self, request, *, access=None):
        from .capture import PartialTranscript

        try:
            manual = request.get("manual_tts") or request.get("manual_asr")
            if manual and request["action"] == "unload":
                # Once release begins, do not leave the desktop and channel on
                # opposite sides of the switch when Esc races engine shutdown.
                release = asyncio.create_task(self.execute(request, access=access))
                try:
                    text = await asyncio.shield(release)
                except asyncio.CancelledError:
                    text = await release
            else:
                text = await self.execute(request, access=access)
            receipt = {}
            if manual:
                receipt[request["kind"] + "_unloaded"] = request["action"] == "unload"
            elif request.get("cleanup_tts") or request.get("cleanup_asr"):
                receipt[request["kind"] + "_released"] = True
            self.emit("done", text=text or "", **receipt)
        except asyncio.CancelledError:
            # The stop command sends the single terminal receipt after joining
            # this task. Capture the voice state before another switch can run.
            self._stop_state = self._model_failure_state(request)
            raise
        except PartialTranscript as error:
            self.emit("error", text=f"已保留前段转录，未自动发送。{error}", partial=error.text)
        except Exception as error:
            text = str(error) or type(error).__name__
            state = self._model_failure_state(request)
            if state.get("tts_unconfirmed") and not state["tts_unloaded"]:
                text = f"语音合成卸载未确认，频道仍在使用原引擎。{text}"
            elif state.get("tts_unconfirmed"):
                text = f"语音合成卸载未确认，已暂停播报。{text}"
            elif state.get("tts_unloaded"):
                text = f"语音合成已暂停，请点击加载重试。{text}"
            elif state.get("asr_unconfirmed"):
                text = f"语音识别卸载未确认，请重试卸载。{text}"
            elif state.get("asr_unloaded"):
                text = f"语音识别已暂停，请点击加载重试。{text}"
            self.emit("error", text=text, **state)
        finally:
            if self.capture:
                self.capture.close()
                self.capture = None
            if self.output:
                self.output.close()
                self.output = None
            self.live = None

    def _progress(self, text):
        self.emit("partial", text=text)

    async def _switch_model(self, request):
        session = self.bridge
        kind = request["kind"]
        spec = request[kind] if request["action"] == "load" else None

        def check_channel():
            if (self.bridge_id != request.get("channel_id") or self.bridge is not session
                    or (session and session._closing)):
                label = "识别" if kind == "asr" else "合成"
                raise RuntimeError(f"频道连接已变化，请重试语音{label}操作。")

        check_channel()
        self._supersede(kind, spec)
        if session and not plugins.same_model_spec(spec, session.request.get(kind)):
            session.cancel_attachment(kind)
        if kind == "asr":
            if session:
                await session.set_channel_asr(spec)
            else:
                async with self._dictation_order:
                    check_channel()
                    await self.bank.replace_asr(spec)
            try:
                check_channel()
            except RuntimeError:
                await self.bank.unload("asr")
                raise
            return "已卸载" if spec is None else "引擎已就绪"
        if spec is None:
            # Either bank can be the last owner. Always release both, even
            # when a different voice in the first bank fails to close.
            try:
                try:
                    if session:
                        await session.set_channel_tts(None)
                except BaseException:
                    # The channel just attempted its own release. Drop our
                    # reference too, without repeating that failed callback.
                    await self.bank.unload("tts")
                    raise
                if not await self.bank.unload("tts", retry_failed=True):
                    raise RuntimeError("请检查仍占用语音合成的会话或插件。")
            except Exception:
                self._tts_unconfirmed = True
                if session:
                    session.tts_release_failed()
                raise
            check_channel()
            self._tts_unconfirmed = False
            if session and session.tts_unconfirmed:
                session.tts_unconfirmed = False
                session._announce()
            return "已卸载"

        if self.bank.release_pending("tts"):
            await self.bank.retry_managed_tts()
            check_channel()
        engine = await self._load_model(request)
        try:
            check_channel()
            if session:
                await session.set_channel_tts(spec, engine=engine, skill=request.get("tts_skill"))
            check_channel()
        except BaseException:
            released = False
            try:
                released = await self.bank.unload("tts")
            finally:
                if session and session is self.bridge and session.tts_unloaded:
                    if not released or session.tts_unconfirmed:
                        self._tts_unconfirmed = True
                        session.tts_release_failed()
                    else:
                        session._announce()
            raise
        self._tts_unconfirmed = False
        return "引擎已就绪"

    async def execute(self, request, *, access=None):
        action = request["action"]
        if action in ("load", "unload"):
            kind = request["kind"]
            if request.get("manual_tts") or request.get("manual_asr"):
                return await self._switch_model(request)

            async def change():
                if action == "unload":
                    cleanup = request.get("cleanup_tts") or request.get("cleanup_asr")
                    released = await self.bank.unload(kind, retry_failed=bool(cleanup))
                    if request.get("cleanup_tts") and not released:
                        raise RuntimeError("请检查仍占用语音合成的会话或插件。")
                    if request.get("cleanup_asr") and not released:
                        raise RuntimeError("请检查仍占用语音识别的会话或插件。")
                    if not released:
                        return "仍有会话使用中"
                    if request.get("detached_channel"):
                        return "已清理当前进程，频道保持原状"
                    return "已卸载"
                await self._load_model(request)
                return "引擎已就绪"

            if kind == "asr":
                async with self._dictation_order:
                    return await change()
            return await change()
        if action == "deliver":
            channel = await self.bank.get("channel", request["channel"], access=access)
            try:
                await invoke(channel.deliver, request["text"])
            finally:
                await self.bank.unload("channel")
            return "已投递"
        if action == "transcribe":
            from .capture import transcribe_file

            asr = await self.bank.get("asr", request["asr"])
            text = await transcribe_file(self.bank, asr, Path(request["path"]), self._progress)
            self.emit("transcript", text=text)
            return "转录完成"
        if action == "record":
            from .capture import recognize

            if self._finished_capture:
                raise ValueError("录音时间过短")
            mic = self.capture = self.microphone(device=request.get("input"))
            mic.open()
            self.emit("recording", started=mic.started)
            asr = await self.bank.get("asr", request["asr"])
            text = await recognize(self.bank, asr, mic.frames(), self._progress)
            self.emit("transcript", text=text, limited=mic.limited or self._limited, incomplete=mic.dropped)
            return "转录完成"
        if action in ("read", "chat", "live"):
            self.output = self.output_factory(self.emit, device=request.get("output"))
            self._set_output_volume()
            if action == "read":
                engine = await self.bank.get("tts", request["tts"])
                speech = Speech(self.bank, engine, lambda: self.speed, name=request["tts"].get("name", ""))
                return await self.output.read(request["text"], speech)
            from .conversation import Conversation
            self.live = Conversation(self, request, access=access)
            return await self.live.run()
        if action == "reset":
            await self.bank.unload("agent")
            return "已新开对话"
        raise ValueError("不支持的任务")


class BridgeContext:
    """The channel keeps its own event identity even as foreground jobs change."""
    output = None

    def __init__(self, owner, key):
        self.owner, self.key = owner, key
        self.bank = Engines(shared=owner.bank)

    @asynccontextmanager
    async def asr_change(self, spec, *, session_only=False):
        """Take the session lock before this one. Never interrupt a desktop recording."""
        owner = self.owner
        if session_only:
            if owner.dictations or (owner.task and not owner.task.done()
                                    and owner.action in ("live", "record", "transcribe", "load", "unload")):
                raise RuntimeError("桌面正在使用识别引擎，请等当前任务结束后重试。")
            owner._supersede("asr", spec)
        async with owner._dictation_order:
            yield owner.bank

    @property
    def speed(self):
        return self.owner.speed

    @property
    def volume(self):
        return self.owner.volume

    def emit(self, event, **fields):
        if self.owner.bridge_id == self.key:
            self.owner.send(dict(id=self.key, event=event, **fields))


def describe(kind, name):
    output = sys.stdout.buffer
    try:
        with redirect_stdout(sys.stderr):
            if kind == "devices":
                from .audio import device_choices
                data = device_choices()
            elif kind == "tts_skill":
                data = plugins.describe_tts_skill(name)
            elif kind == "asr_skill":
                data = plugins.describe_asr_skill(name)
            else:
                data = {"fields": plugins.describe(kind, name)}
        output.write(json.dumps(data).encode("ascii"))
    except Exception as error:
        output.write(json.dumps({"error": str(error)}).encode("ascii"))


class Commands:
    """FIFO within a role. Draining a slow SDK cannot stall another role's controls."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.bridge_id = None
        self.desktop = asyncio.Queue()
        self.channel = asyncio.Queue()
        self.dictation = asyncio.Queue()
        self.tasks = [asyncio.create_task(self._consume(queue))
                      for queue in (self.desktop, self.channel, self.dictation)]

    def submit(self, message):
        key = message["id"]
        if message["action"] == "connect":
            self.bridge_id = key
        if key == self.bridge_id:
            queue = self.channel
        elif isinstance(key, str):
            queue = self.dictation
        else:
            queue = self.desktop
        queue.put_nowait(message)

    async def _consume(self, queue):
        while True:
            message = await queue.get()
            try:
                await self.runtime.receive(message, access=message.pop("_access", {}))
            except Exception as error:
                self.runtime.send(dict(id=message["id"], event="error", text=str(error) or type(error).__name__))
            finally:
                queue.task_done()
                del message  # Do not pin a large reading request while the next command is idle.

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.runtime.close()


@contextmanager
def _command_pipe():
    # A blocking read on standard input can stall Windows DLL initialization
    # (including NumPy and SciPy) until the *next* command. Keep the private
    # pipe on a nonstandard descriptor and give native libraries an EOF stdin.
    fd = sys.stdin.fileno()
    inherited = os.get_inheritable(fd)
    with os.fdopen(os.dup(fd), "rb") as pipe, open(os.devnull, "rb") as empty:
        os.dup2(empty.fileno(), fd, inheritable=False)
        try:
            yield pipe
        finally:
            os.dup2(pipe.fileno(), fd, inheritable=inherited)


async def serve():
    output = sys.stdout.buffer

    def send(message):
        if message["event"] in ("done", "error", "stopped", "controls"):
            message = dict(message, _desktop_asr=runtime.bank.holds_asr())
        output.write(json.dumps(message).encode("ascii") + b"\n")
        output.flush()

    def read_command(resume):
        try:
            return pipe.readline()
        finally:
            if resume:
                resume.set()

    with _command_pipe() as pipe, redirect_stdout(sys.stderr):
        runtime = Runtime(send)
        commands = Commands(runtime)
        send({"event": "ready"})
        try:
            resume = None
            while raw := await asyncio.to_thread(read_command, resume):
                resume = None
                try:
                    message = json.loads(raw)
                    if message["action"] == "exit":
                        break
                    if message["action"] == "idle_resume":
                        continue
                    if message["action"] == "idle_check":
                        message["_resume"] = resume = Event()
                    commands.submit(message)
                    del message
                except Exception as error:
                    runtime.emit("error", text=str(error) or type(error).__name__)
                finally:
                    del raw
        finally:
            await commands.close()


if __name__ == "__main__":
    configure_audio_worker()
    if len(sys.argv) == 4 and sys.argv[1] == "--describe":
        describe(sys.argv[2], sys.argv[3])
    else:
        asyncio.run(serve())
