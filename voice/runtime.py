"""Warm Voice process. Only explicit requests open devices, engines or channels."""
import asyncio
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys

from . import plugins
from .capture import Microphone, PartialTranscript, recognize, transcribe_file
from .dictation import CAPTURE_SECONDS
from .engines import Engines, Speech, invoke
from .output import LocalOutput


class Runtime:
    def __init__(self, send, *, microphone=Microphone, output=LocalOutput):
        self.send = send
        self.microphone = microphone
        self.output_factory = output
        self.bank = Engines()
        self.output = self.capture = self.task = self.live = None
        self.volume = self.speed = 1.0
        self._finished_capture = self._limited = False
        self.current = self.action = None
        self.bridge = self.bridge_id = self.channel_task = None
        self.dictations = {}
        self._dictation_order = asyncio.Lock()
        self._retiring = set()
        self._preloads = {}
        self._probes = {}

    def emit(self, event, **fields):
        self.send(dict(id=self.current, event=event, **fields))

    def levels(self, message):
        self.volume = max(0, min(message.get("volume", self.volume * 100) / 100, 1.5))
        self.speed = max(0.8, min(message.get("speed", self.speed * 100) / 100, 1.6))
        if self.output:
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
            if self.output:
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
            context = self.bridge.runtime
            try:
                result = await self.bridge.run()
            finally:
                await context.bank.close()
            self.send(dict(id=key, event="done", text=result))
        except Exception as error:
            self.send(dict(id=key, event="error", text=str(error) or type(error).__name__))
        finally:
            if key == self.bridge_id:
                self.bridge = self.bridge_id = None

    async def _dictate(self, request, mic):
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
            if loading == kind and spec != replacement:
                self._cancel_once(task)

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
                await self.bank.get(kind, spec)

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

    async def receive(self, message, *, access=None):
        action = message["action"]
        key = message.get("id")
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
        if action == "unload":
            self._supersede(message["kind"], None)
        if action in ("dictate", "load", "read", "transcribe", "record", "live", "chat"):
            for kind in ("asr", "tts"):
                if kind in message:
                    self._supersede(kind, message[kind])
        if action == "adjust":
            session = self.bridge if key is not None and key == self.bridge_id else (
                self.live if key is not None and key == self.current else None)
            if session:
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
                self.emit("stopped")
            return
        # A channel can disappear before a queued post arrives. Only explicit
        # foreground requests may ever cancel or replace a desktop job.
        if action not in ("load", "unload", "read", "record", "chat", "live", "deliver", "transcribe", "reset"):
            return
        await self.cancel()
        self.current = message["id"]
        self.action = action
        self._finished_capture = self._limited = False
        self.levels(message)
        self.task = asyncio.create_task(self._run(message, access=access))

    async def _run(self, request, *, access=None):
        try:
            text = await self.execute(request, access=access)
            self.emit("done", text=text or "")
        except PartialTranscript as error:
            self.emit("error", text=f"已保留前段转录，未自动发送。{error}", partial=error.text)
        except Exception as error:
            self.emit("error", text=str(error) or type(error).__name__)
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

    async def execute(self, request, *, access=None):
        action = request["action"]
        if action in ("load", "unload"):
            kind = request["kind"]

            async def change():
                if action == "unload":
                    await self.bank.unload(kind)
                    return "已卸载"
                await self.bank.get(kind, request[kind])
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
            asr = await self.bank.get("asr", request["asr"])
            data = await asyncio.to_thread(Path(request["path"]).read_bytes)
            text = await transcribe_file(self.bank, asr, data, self._progress)
            self.emit("transcript", text=text)
            return "转录完成"
        if action == "record":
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
            self.output.player.volume = self.volume
            if action == "read":
                engine = await self.bank.get("tts", request["tts"])
                speech = Speech(self.bank, engine, lambda: self.speed)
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

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.runtime.close()


async def serve():
    output = sys.stdout.buffer

    def send(message):
        output.write(json.dumps(message).encode("ascii") + b"\n")
        output.flush()

    with redirect_stdout(sys.stderr):
        runtime = Runtime(send)
        commands = Commands(runtime)
        send({"event": "ready"})
        try:
            while raw := await asyncio.to_thread(sys.stdin.buffer.readline):
                try:
                    message = json.loads(raw)
                    if message["action"] == "exit":
                        break
                    commands.submit(message)
                except Exception as error:
                    runtime.emit("error", text=str(error) or type(error).__name__)
        finally:
            await commands.close()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--describe":
        describe(sys.argv[2], sys.argv[3])
    else:
        asyncio.run(serve())
