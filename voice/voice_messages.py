"""Adapt the channel event stream to one recorded voice message per reply."""
import asyncio


class VoiceMessages:
    """Per connection. send_clip is async, emit is a synchronous event queue put."""

    def __init__(self, send_clip, emit, *, max_seconds=180):
        if not 0 < max_seconds <= 3600:
            raise ValueError("语音消息时长上限应大于 0 且不超过 3600 秒")
        self._send = send_clip
        self._emit = emit
        self._limit = int(max_seconds * 48000) * 4
        self._gen = -1
        self._pcm = bytearray()
        self._upload = None
        self._paused = self._ended = self._closed = False

    @staticmethod
    def incoming(pcm):
        """Yield 32 ms frames of decoded mono s16le at 16 kHz, then commit."""
        if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
            raise ValueError("需要完整的 16 kHz 单声道 PCM 字节")
        for offset in range(0, len(pcm), 1024):
            yield {"type": "audio", "pcm": pcm[offset:offset + 1024]}
        yield {"type": "commit"}

    async def _discard(self):
        self._pcm.clear()
        self._ended = True
        if self._upload:
            task, self._upload = self._upload, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _deliver(self, gen, data):
        try:
            await self._send(data)
        except Exception:
            receipt = dict(type="drained", gen=gen, failed=True)
        else:
            receipt = dict(type="drained", gen=gen, ms=len(data) / 192)
        if self._upload is asyncio.current_task() and not self._closed:
            self._emit(receipt)

    async def handle(self, event):
        """Consume outgoing audio; return False for text and other events."""
        kind = event["type"]
        if kind not in ("pcm", "end", "pause", "resume", "stop"):
            return False
        gen = event["gen"]
        if self._closed or gen < self._gen:
            return True
        if gen > self._gen:
            await self._discard()
            self._gen = gen
            self._paused = self._ended = False
        if kind == "stop":
            await self._discard()
        elif kind == "pause":
            self._paused = True
        elif kind == "resume":
            self._paused = False
        elif kind == "pcm" and not self._ended:
            data = event["pcm"]
            if len(data) % 4 or len(self._pcm) + len(data) > self._limit:
                await self._discard()
                self._emit(dict(type="drained", gen=gen, failed=True))
            else:
                self._pcm.extend(data)
                # Release synthesis backpressure without claiming remote delivery.
                self._emit(dict(type="buffered", gen=gen, ms=len(self._pcm) / 192))
        elif kind == "end":
            self._ended = True
        if self._ended and not self._paused and self._pcm:
            self._upload = asyncio.create_task(self._deliver(gen, bytes(self._pcm)))
            self._pcm.clear()
        return True

    async def close(self):
        self._closed = True
        await self._discard()
