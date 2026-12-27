"""Microphone input and incremental recognition. No device is opened during discovery."""
import asyncio
from contextlib import suppress
from math import gcd
from queue import Empty, SimpleQueue
import time

import numpy as np

import sounddevice as sd

from .asr_chunks import CHUNK_SAMPLES, RATE, build_context_hint, format_segments, pick_chunk_end_samples
from .asr_skill import protocol_for as asr_protocol_for
from .audio import convert, device_id, floats, pcm16, read_wav


class _InputConverter:
    """Convert native rates without inserting a filter edge at each driver callback."""

    def __init__(self, rate, channels):
        self.rate = rate
        self.channels = channels
        factor = gcd(rate, RATE)
        self.unit = rate // factor
        self.output = RATE // factor
        # scipy.signal.resample_poly uses a centered, 10 * max(up, down) FIR per side.
        # Retain more than its support on each side and keep every crop phase-aligned.
        self.guard = ((12 + min(self.unit, self.output) - 1) // min(self.unit, self.output)) * self.unit
        self.pending = np.empty(0, np.float32)
        self.skip = 0

    def push(self, raw=b"", *, final=False):
        if raw:
            data = floats(raw)
            if self.channels > 1:
                data = data.reshape(-1, self.channels).mean(axis=1)
            self.pending = np.concatenate((self.pending, data))
        end = len(self.pending) if final else (len(self.pending) - self.guard) // self.unit * self.unit
        if end <= self.skip:
            return b""
        rendered = convert(self.pending, self.rate, RATE)
        start = self.skip // self.unit * self.output
        stop = len(rendered) if final else end // self.unit * self.output
        keep = max(0, end - self.guard)
        self.pending = self.pending[keep:].copy()
        self.skip = end - keep
        return pcm16(rendered[start:stop])


class Microphone:
    """One owner per input stream. Callbacks copy bytes, only the event loop mutates state."""

    def __init__(self, *, device=None, limit_s=None):
        self.device = device
        self.limit_s = limit_s
        self.limited = self.ended = self.dropped = False
        self.stream = self._timer = None
        self.packets = asyncio.Queue()
        self._raw = SimpleQueue()
        self._stopping = False
        self._converter = None
        self.bytes = 0

    def feed(self, pcm):
        if self.ended:
            return
        limit = round(self.limit_s * RATE) * 2 if self.limit_s else None
        if limit:
            pcm = pcm[:limit - self.bytes]
        if pcm:
            self.packets.put_nowait(pcm)
            self.bytes += len(pcm)
        if limit and self.bytes >= limit:
            self.limited = True
            if not self._stopping:
                self.stop(limited=True)

    def _drain(self):
        while not self.ended:
            try:
                raw, dropped = self._raw.get_nowait()
            except Empty:
                return
            self.dropped |= dropped
            self.feed(self._converter.push(raw) if self._converter else raw)

    def _disconnected(self):
        if not self.ended:
            self.stop(error=OSError("麦克风已断开"))

    def open(self):
        loop = asyncio.get_running_loop()
        device = device_id(self.device, "input")

        def callback(data, frames, timing, status):
            with suppress(RuntimeError):
                self._raw.put((bytes(data), bool(status and status.input_overflow)))
                loop.call_soon_threadsafe(self._drain)

        def finished():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._disconnected)

        def open_device(rate, channels):
            return sd.RawInputStream(samplerate=rate, channels=channels, device=device,
                                     dtype="int16", blocksize=round(rate * 0.032),
                                     callback=callback, finished_callback=finished)

        try:
            self.stream = open_device(RATE, 1)
        except sd.PortAudioError as original:
            info = sd.query_devices(device, "input")
            rate = round(info["default_samplerate"])
            for channels in range(1, min(2, info["max_input_channels"]) + 1):
                if (rate, channels) == (RATE, 1):
                    continue
                try:
                    self.stream = open_device(rate, channels)
                except sd.PortAudioError:
                    continue
                self._converter = _InputConverter(rate, channels)
                break
            else:
                raise original
        try:
            self.started = time.perf_counter()
            self.stream.start()
            if self.limit_s:
                self._timer = loop.call_later(self.limit_s, lambda: self.stop(limited=True))
        except BaseException:
            self.close()
            raise

    def stop(self, *, limited=False, error=None):
        if self.ended or self._stopping:
            return
        self._stopping = True
        self.limited |= limited
        if self._timer:
            self._timer.cancel()
        if self.stream is not None:
            with suppress(sd.PortAudioError):
                self.stream.stop()
        # The last callback can already have run in PortAudio while the loop is
        # still dispatching the key release. Its samples and overflow flag count.
        self._drain()
        if self._converter:
            self.feed(self._converter.push(final=True))
        if self.stream is not None:
            with suppress(sd.PortAudioError):
                self.stream.close()
            self.stream = None
        self.ended = True
        self.packets.put_nowait(error)

    async def frames(self):
        while (packet := await self.packets.get()) is not None:
            if isinstance(packet, Exception):
                raise packet
            yield packet

    def close(self):
        self.stop()
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class PartialTranscript(RuntimeError):
    def __init__(self, message, text):
        self.text = text
        super().__init__(message)


async def recognize(bank, engine, frames, progress):
    """Decode completed chunks once. Wait for the actual end before publishing a final result."""
    pending = bytearray()
    segments = []
    proto = asr_protocol_for(engine)
    chunk_samples = proto.chunk_samples()

    async def decode(samples):
        pcm = bytes(pending[:samples * 2])
        del pending[:samples * 2]
        segments.extend(await bank.decode(engine, pcm, build_context_hint(segments, protocol=proto)))

    try:
        async for pcm in frames:
            pending.extend(pcm)
            while len(pending) > chunk_samples * 2:
                end = pick_chunk_end_samples(pending, sample_width=2, max_samples=chunk_samples)
                await decode(end)
                progress(format_segments(segments, include_cues=False))
        if pending:
            await decode(len(pending) // 2)
    except Exception as exc:
        partial = format_segments(segments + list(getattr(exc, "partial_segments", [])), include_cues=False)
        if partial:
            raise PartialTranscript(str(exc), partial) from exc
        raise
    text = format_segments(segments, include_cues=False)
    if not text:
        raise ValueError("没有识别到文字")
    return text


async def transcribe_file(bank, engine, data, progress):
    if not hasattr(engine, "transcribe_chunk"):
        from .worker import validate_wav
        validate_wav(data)
        text = await bank.decode_wav(engine, data)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("没有识别到文字")
        return text.strip()

    async def frames():
        pcm = await asyncio.to_thread(read_wav, data)
        for index in range(0, len(pcm), RATE * 2):
            yield pcm[index:index + RATE * 2]

    return await recognize(bank, engine, frames(), progress)
