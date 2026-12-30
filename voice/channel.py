"""Channel sink. Only the selected remote transport receives channel audio."""
import asyncio

from .audio import floats
from .engines import invoke
from .models import CaptureSource, EventKind, StreamEvent


class ChannelOutput:
    def __init__(self, runtime, channel):
        self.runtime, self.channel = runtime, channel
        self.emit = runtime.emit
        self.queue = asyncio.Queue()
        self.writing = False
        self.activity = None
        self.controller = self.writer = None
        self._text = {}
        self._snapshots = {}
        self._progress = {}
        self._anchors = {}
        self.extensions = None
        self._turn = None
        self._resampler = None
        self._played = self._sent = self._buffered = 0
        self._advanced = asyncio.Event()

    def start(self):
        self.writer = asyncio.create_task(self._write())

    async def _write(self):
        while True:
            event = await self.queue.get()
            self.writing = True
            try:
                confirm = event.get("confirm")
                if (confirm and confirm["purpose"] != "reply" and self.extensions
                        and (self.extensions.switching or event.get("id") not in self.extensions.waiting)):
                    continue
                if event["type"] in ("end", "pcm", "pause", "resume"):
                    if not self._turn or self._turn.playback_gen_id != event["gen"]:
                        continue
                if hasattr(self.channel, "send_event"):
                    await invoke(self.channel.send_event, event)
                elif event["type"] == "text":
                    await invoke(self.channel.deliver, event["text"])
                else:
                    raise RuntimeError("语音渠道必须实现 send_event")
            finally:
                self.writing = False
                self.queue.task_done()
                if self.activity and self.queue.empty():
                    self.activity()

    def bind_input(self, turn, message_id):
        # A suspended turn can resume under a different playback generation.
        if turn and message_id and getattr(self.channel, "reply_anchors", False):
            self._anchors.setdefault(turn.turn_id, message_id)
            if len(self._anchors) > 32:
                self._anchors.pop(next(iter(self._anchors)))

    def enqueue(self, event, *, turn=None, reply_to=None):
        if getattr(self.channel, "reply_anchors", False):
            anchor = self._anchors.get(turn.turn_id) if turn else reply_to
            if anchor:
                event["reply_to"] = anchor
            if event["type"] == "text" and hasattr(self.channel, "reply_epoch"):
                event["reply_epoch"] = self.channel.reply_epoch
        started = not self.writing and self.queue.empty()
        self.queue.put_nowait(event)
        if started and self.activity:
            self.activity()

    def _control(self, turn, action):
        self.enqueue({"type": action, "gen": turn.playback_gen_id})

    def position(self, turn):
        return self._played if self._turn == turn else None

    async def wait_writable(self, turn):
        while self._turn == turn and self._sent - max(self._played, self._buffered) > 3000:
            self._advanced.clear()
            await asyncio.wait_for(self._advanced.wait(), 30)

    def write_pcm(self, turn, pcm, *, pace_long_sigh=False):
        if self._turn != turn:
            from .playback import ChannelResampler

            self._turn = turn
            self._sent = self._played = self._buffered = 0
            self._resampler = ChannelResampler()
        self._send_pcm(turn, pcm)

    def _send_pcm(self, turn, pcm, *, final=False):
        audio = self._resampler.push(floats(pcm), self.runtime.volume, final=final)
        if not audio:
            return
        event = {"type": "pcm", "gen": turn.playback_gen_id, "pcm": audio}
        if target := getattr(self.controller, "buffer_target_ms", None):
            event["bufferMs"] = target(turn, self._sent - self._played)
        self._sent += len(audio) / 192
        self.enqueue(event, turn=turn)

    def finish_audio(self, turn):
        if self._turn == turn:
            self._send_pcm(turn, b"", final=True)
            self._control(turn, "end")
            return True
        asyncio.create_task(self.controller.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE)))
        return False

    def stop_audio(self, turn):
        if self._turn == turn:
            self._turn = None
            self._resampler = None
            self._advanced.set()
            self._control(turn, "stop")

    def stop(self, turn):
        self._progress.pop(turn.turn_id, None)
        self._text.pop(turn.turn_id, None)
        if self._snapshots.pop(turn.turn_id, None) is not None:
            self._control(turn, "cancel_text")
        self.stop_audio(turn)

    def pause(self, turn):
        if self._turn == turn:
            self._control(turn, "pause")

    def resume(self, turn):
        if self._turn == turn:
            self._control(turn, "resume")

    def publish_progress(self, turn, stage, *, refresh=False):
        if (not turn.channel_id or not getattr(self.channel, "text_enabled", True)
                or not getattr(self.channel, "partial_replies", False)
                or not refresh and self._progress.get(turn.turn_id) == stage):
            return
        label = {"waiting": "还在处理，请稍等…", "compacting": "正在压缩上下文，完成后会继续回答…",
                 "resuming": "上下文已压缩，正在继续回答…"}[stage]
        self._progress[turn.turn_id] = stage
        self._snapshots[turn.turn_id] = asyncio.get_running_loop().time()
        preview = "".join(self._text.get(turn.turn_id, ())).strip()
        self.enqueue(dict(type="text", channel=turn.channel_id,
                          text=label + ("\n\n" + preview if preview else ""),
                          gen=turn.playback_gen_id, final=False, progress=True))

    def publish_text(self, turn, delta, *, final):
        self.emit("reply", text=delta, final=final, turn=turn.turn_id)
        self._text.setdefault(turn.turn_id, []).append(delta)
        enabled = turn.channel_id and getattr(self.channel, "text_enabled", True)
        snapshots = getattr(self.channel, "partial_replies", False)
        now = asyncio.get_running_loop().time()
        if final:
            text = "".join(self._text.pop(turn.turn_id)).strip()
            self._progress.pop(turn.turn_id, None)
            draft = self._snapshots.pop(turn.turn_id, None) is not None
            if text and enabled:
                event = dict(type="text", channel=turn.channel_id, text=text)
                if snapshots:
                    event.update(gen=turn.playback_gen_id, final=True)
                if self.extensions:
                    self.extensions.expect_reply(turn, event)
                # A separate notification has its own receipt and cannot
                # replace the draft that was posted under this generation.
                if draft and "gen" not in event:
                    self.enqueue(dict(type="cancel_text", gen=turn.playback_gen_id, completed=True))
                self.enqueue(event, turn=turn)
            else:
                if draft:
                    self.enqueue(dict(type="cancel_text", gen=turn.playback_gen_id, completed=True))
                if self.extensions:
                    self.extensions.voice_only(turn, text)
        elif enabled and snapshots and now - self._snapshots.get(turn.turn_id, -2) >= 1.5:
            if stage := self._progress.get(turn.turn_id):
                self.publish_progress(turn, stage, refresh=True)
                return
            text = "".join(self._text[turn.turn_id]).strip()
            if text:
                self._snapshots[turn.turn_id] = now
                self.enqueue(dict(type="text", channel=turn.channel_id, text=text,
                                  gen=turn.playback_gen_id, final=False))

    def publish_user_text(self, turn, text):
        self.emit("transcript", text=text)
        if turn.capture_source == CaptureSource.CHANNEL_VOICE and getattr(self.channel, "echo", False):
            self.enqueue(dict(type="text", channel=turn.channel_id, text="🎙️ " + text), turn=turn)

    def error(self, turn, message):
        self.emit("notice", text=message)

    async def feedback(self, event):
        turn = self._turn
        if event.get("type") == "ready":
            self.emit("state", text="渠道已连接")
            return
        if not turn or event.get("gen") != turn.playback_gen_id:
            return
        if event["type"] == "buffered":
            # Clip encoders can consume a whole turn before upload. This isn't playback.
            self._buffered = max(self._buffered, min(float(event["ms"]), self._sent))
            self._advanced.set()
            return
        if event["type"] in ("cursor", "drained"):
            if event.get("failed"):
                label = getattr(self.channel, "platform_label", "渠道")
                self.emit("notice", text=f"{label} 播放失败，已取消当前音频")
                stop = getattr(self.controller, "stop_channel_audio", None) or self.controller.stop_discord_audio
                if not await stop(turn, "channel_failed"):
                    await self.controller.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR,
                                                                          text=f"{label} 语音中断"))
                return
            self._played = max(self._played, float(event.get("ms", 0)))
            self._advanced.set()
            underruns, gap = event.get("underruns"), event.get("gapMs")
            await self.controller.handle_event(
                StreamEvent.for_turn(turn, EventKind.PLAYBACK_CURSOR, position_ms=self._played,
                                     playback_started=event.get("started") is True and self._played > 0,
                                     underruns=underruns if type(underruns) is int and underruns >= 0 else None,
                                     gap_ms=gap if type(gap) is int and gap >= 0 else None,
                                     uncertain=bool(event.get("uncertain"))))
            if event["type"] == "drained":
                self._turn = None
                await self.controller.handle_event(StreamEvent.for_turn(turn, EventKind.PLAYBACK_DONE))
        elif event["type"] == "error":
            await self.controller.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR, text="渠道播放中断"))

    async def close(self):
        if self.writer:
            self.writer.cancel()
            await asyncio.gather(self.writer, return_exceptions=True)
