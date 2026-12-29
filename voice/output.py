"""Route one active desktop speech generation to the system sound device."""
import asyncio
from contextlib import aclosing
from dataclasses import replace
import uuid

from .models import CaptureSource, EventKind, PlaybackSink, StreamEvent, TurnEnvelope
from .voice_protocol import plan_chat_pieces


class LocalOutput:
    def __init__(self, emit, *, device=None, playback=None):
        self.emit = emit
        self.loop = asyncio.get_running_loop()
        self._device = device
        self._volume = 1.0
        self.player = playback(self._on_drain, device=device) if playback is not None else None
        self._turn = self._gid = None
        self._pending = self._pending_turn = None
        self._closed = False
        self._retired_through = -1
        self.controller = None
        self.failure = ""

    def set_volume(self, volume):
        self._volume = volume
        if self.player is not None:
            self.player.volume = volume

    def _on_drain(self, gid, error):
        self.loop.call_soon_threadsafe(self._finished, gid, error)

    def _finished(self, gid, error):
        if gid != self._gid:
            return
        turn = self._turn
        self._gid = self._turn = None
        self._complete(turn, error)

    def _complete(self, turn, error):
        self._retired_through = max(self._retired_through, turn.playback_gen_id)
        if self._pending is not None:
            if not self._pending.done():
                if error:
                    self._pending.set_exception(error)
                else:
                    self._pending.set_result(True)
        elif self.controller:
            event = StreamEvent.for_turn(turn, EventKind.ERROR if error else EventKind.PLAYBACK_DONE,
                                         text=str(error or ""))
            self.loop.create_task(self.controller.handle_event(event))

    def _begin(self, turn):
        if self._closed or turn.playback_gen_id <= self._retired_through:
            return False
        if self._turn != turn:
            if self._turn and turn.playback_gen_id <= self._turn.playback_gen_id:
                return False
            if self.player is None:
                # Text-only, muted and cancelled replies never need a device
                # worker or its numerical dependencies.
                from .playback import DesktopPlayback

                self.player = DesktopPlayback(self._on_drain, device=self._device)
                self.player.volume = self._volume
            gid = self.player.begin()
            if gid is None:
                raise RuntimeError("桌面音频设备正由其他会话使用")
            if self._turn:
                self._retired_through = max(self._retired_through, self._turn.playback_gen_id)
            self._turn, self._gid = turn, gid
        return True

    async def wait_writable(self, turn):
        while self._turn == turn and self.player.congested(self._gid):
            await asyncio.sleep(0.015)

    def write_pcm(self, turn, pcm, *, pace_long_sigh=False):
        from .audio import PLAY_RATE, floats
        if self._begin(turn):
            self.player.push(self._gid, floats(pcm), PLAY_RATE)

    def finish_audio(self, turn):
        if self._turn != turn:
            if turn.playback_gen_id > self._retired_through and self._turn is None:
                self._complete(turn, RuntimeError("没有可播放的音频") if self._pending else None)
            return False
        self.player.push(self._gid, None, 0)
        return True

    def position(self, turn):
        if self._turn == turn:
            return self.player.position(self._gid)
        return None

    def stop_audio(self, turn):
        self._retired_through = max(self._retired_through, turn.playback_gen_id)
        if (self._pending_turn and self._pending_turn.playback_gen_id <= self._retired_through
                and not self._pending.done()):
            self._pending.cancel()
        if self._turn == turn:
            gid = self._gid
            self._turn = self._gid = None
            self.player.retire_desktop_speech(expected_generation=gid)

    def stop(self, turn):
        self.stop_audio(turn)

    def pause(self, turn):
        if self._turn == turn:
            self.player.pause(self._gid, True)

    def resume(self, turn):
        if self._turn == turn:
            self.player.pause(self._gid, False)

    def publish_text(self, turn, delta, *, final):
        self.emit("reply", text=delta, final=final, turn=turn.turn_id)

    def publish_user_text(self, turn, text):
        self.emit("transcript", text=text, turn=turn.turn_id)

    def hold_desktop_transcript(self, turn, text):
        self.emit("transcript", text=text, limited=True, turn=turn.turn_id)

    def error(self, turn, message):
        self.failure = message
        self.emit("notice", text=message)

    async def read(self, text, speech):
        protocol = getattr(speech, "protocol", None)
        pieces, muted = await asyncio.to_thread(plan_chat_pieces, text, protocol=protocol)
        if muted:
            return "已按朗读脚本静音"
        if not pieces:
            raise ValueError("没有可朗读的正文")
        turn = TurnEnvelope(uuid.uuid4().hex, max(1, self._retired_through + 1),
                            CaptureSource.DESKTOP_TEXT, "reader", "", PlaybackSink.PC)

        async def rest():
            for index, piece in enumerate(pieces[1:], 1):
                yield replace(piece, index=index)

        if self._closed:
            raise RuntimeError("桌面播放已停止")
        if self._pending:
            raise RuntimeError("已有朗读正在进行")
        self._pending_turn = turn
        self._pending = self.loop.create_future()

        async def synthesize():
            async with aclosing(speech.stream_turn(turn, replace(pieces[0], index=0), rest())) as events:
                async for event in events:
                    if self._pending.done():
                        await self._pending
                    if event.kind == EventKind.PCM:
                        await self.wait_writable(turn)
                        if self._pending.done():
                            await self._pending
                        self.write_pcm(turn, event.pcm)
                    elif event.kind == EventKind.SPEAKING:
                        self.emit("speaking", text=event.piece.text, index=event.piece.index, count=len(pieces))
                    elif event.kind == EventKind.ERROR:
                        raise RuntimeError(event.text)
                    elif event.kind == EventKind.TTS_DONE:
                        self.finish_audio(turn)
                        return
            raise RuntimeError("合成流提前结束")

        producer = asyncio.create_task(synthesize())
        try:
            # A device failure must surface even when the next network packet stalls.
            await asyncio.gather(producer, self._pending)
            return "朗读完成"
        finally:
            self.stop_audio(turn)
            if not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            self._pending = self._pending_turn = None

    def close(self):
        self._closed = True
        if self._pending_turn:
            self.stop_audio(self._pending_turn)
        if self.player is not None:
            self.player.shutdown()
