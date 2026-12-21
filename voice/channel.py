"""Channel sink. Only the selected remote transport receives channel audio."""
import asyncio

from .audio import floats
from .engines import invoke
from .models import CaptureSource, EventKind, StreamEvent
from .playback import DiscordResampler


class ChannelOutput:
    def __init__(self, runtime, channel):
        self.runtime, self.channel = runtime, channel
        self.emit = runtime.emit
        self.queue = asyncio.Queue()
        self.controller = self.writer = None
        self._text = {}
        self._snapshots = {}
        self.extensions = None
        self._turn = None
        self._resampler = None
        self._played = self._sent = 0
        self._advanced = asyncio.Event()

    def start(self):
        self.writer = asyncio.create_task(self._write())

    async def _write(self):
        while True:
            event = await self.queue.get()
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
                self.queue.task_done()

    def enqueue(self, event):
        self.queue.put_nowait(event)

    def _control(self, turn, action):
        self.enqueue({"type": action, "gen": turn.playback_gen_id})

    def position(self, turn):
        return self._played if self._turn == turn else None

    async def wait_writable(self, turn):
        while self._turn == turn and self._sent - self._played > 3000:
            self._advanced.clear()
            await asyncio.wait_for(self._advanced.wait(), 30)

    def write_pcm(self, turn, pcm, *, pace_long_sigh=False):
        if self._turn != turn:
            self._turn = turn
            self._sent = self._played = 0
            self._resampler = DiscordResampler()
        self._send_pcm(turn, pcm)

    def _send_pcm(self, turn, pcm, *, final=False):
        audio = self._resampler.push(floats(pcm), self.runtime.volume, final=final)
        if not audio:
            return
        self._sent += len(audio) / 192
        self.enqueue({"type": "pcm", "gen": turn.playback_gen_id, "pcm": audio})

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

    def publish_text(self, turn, delta, *, final):
        self.emit("reply", text=delta, final=final, turn=turn.turn_id)
        self._text.setdefault(turn.turn_id, []).append(delta)
        enabled = turn.discord_channel_id and getattr(self.channel, "text_enabled", True)
        snapshots = getattr(self.channel, "partial_replies", False)
        now = asyncio.get_running_loop().time()
        if final:
            text = "".join(self._text.pop(turn.turn_id)).strip()
            self._snapshots.pop(turn.turn_id, None)
            if text and enabled:
                event = dict(type="text", channel=turn.discord_channel_id, text=text)
                if snapshots:
                    event.update(gen=turn.playback_gen_id, final=True)
                if self.extensions:
                    self.extensions.expect_reply(turn, event)
                self.enqueue(event)
            elif self.extensions:
                self.extensions.voice_only(turn, text)
        elif enabled and snapshots and now - self._snapshots.get(turn.turn_id, -2) >= 1.5:
            text = "".join(self._text[turn.turn_id]).strip()
            if text:
                self._snapshots[turn.turn_id] = now
                self.enqueue(dict(type="text", channel=turn.discord_channel_id, text=text,
                                  gen=turn.playback_gen_id, final=False))

    def publish_user_text(self, turn, text):
        self.emit("transcript", text=text)
        if turn.capture_source == CaptureSource.DISCORD_VOICE and getattr(self.channel, "echo", False):
            self.enqueue(dict(type="text", channel=turn.discord_channel_id, text="🎙️ " + text))

    def error(self, turn, message):
        self.emit("notice", text=message)

    async def feedback(self, event):
        turn = self._turn
        if event.get("type") == "ready":
            self.emit("state", text="渠道已连接")
            return
        if not turn or event.get("gen") != turn.playback_gen_id:
            return
        if event["type"] in ("cursor", "drained"):
            if event.get("failed"):
                self.emit("notice", text="Discord 播放失败，已取消当前音频")
                if not await self.controller.stop_discord_audio(turn, "channel_failed"):
                    await self.controller.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR,
                                                                          text="Discord 语音中断"))
                return
            self._played = max(self._played, float(event.get("ms", 0)))
            self._advanced.set()
            await self.controller.handle_event(
                StreamEvent.for_turn(turn, EventKind.PLAYBACK_CURSOR, position_ms=self._played,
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
