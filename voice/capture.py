"""Microphone input and incremental recognition. No device is opened during discovery."""
import asyncio
from contextlib import closing, suppress
from io import BytesIO
from math import gcd
from pathlib import Path
from queue import Empty, SimpleQueue
import time
import wave

import sounddevice as sd

from .asr_chunks import CHUNK_SAMPLES, RATE, build_context_hint, format_segments, pick_chunk_end_samples
from .asr_skill import protocol_for as asr_protocol_for
from .audio import convert, device_id, floats, pcm16, prepare_conversion


class _InputConverter:
    """Convert native rates without inserting a filter edge at each driver callback."""

    def __init__(self, rate, channels):
        import numpy as np

        prepare_conversion(rate, RATE)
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
            import numpy as np

            data = floats(raw, self.channels)
            self.pending = np.concatenate((self.pending, data)) if self.pending.size else data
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
        self._sealed = False
        self._converter = self._preparing = self._error = None
        self.bytes = 0

    def feed(self, pcm):
        if self._sealed:
            return
        limit = round(self.limit_s * RATE) * 2 if self.limit_s else None
        if limit:
            pcm = pcm[:limit - self.bytes]
        if pcm:
            self.packets.put_nowait(pcm)
            self.bytes += len(pcm)
        if limit and self.bytes >= limit:
            self.limited = True
            if not self.ended:
                self.stop(limited=True)

    def _converter_ready(self, future):
        try:
            self._converter = future.result()
        except (Exception, asyncio.CancelledError) as error:
            # Never forward unconverted device bytes as 16 kHz after a failed import.
            self.stop()
            self._sealed = True
            self.packets.put_nowait(error if isinstance(error, Exception) else RuntimeError("音频转换已取消"))
        finally:
            self._preparing = None
        self._drain()

    def _drain(self):
        if self._preparing is not None:
            return
        while not self._sealed:
            try:
                raw, dropped = self._raw.get_nowait()
            except Empty:
                if self.ended:
                    if self._converter:
                        self.feed(self._converter.push(final=True))
                    self._sealed = True
                    self.packets.put_nowait(self._error)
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
                if self._preparing is None:
                    loop.call_soon_threadsafe(self._drain)

        def finished():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._disconnected)

        def open_device(rate, channels):
            return sd.RawInputStream(samplerate=rate, channels=channels, device=device,
                                     dtype="int16", blocksize=round(rate * 0.032),
                                     callback=callback, finished_callback=finished)

        rate, channels = RATE, 1
        try:
            self.stream = open_device(rate, channels)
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
                break
            else:
                raise original
        try:
            if (rate, channels) != (RATE, 1):
                # Capture the onset immediately while the fallback filter loads.
                # A short press may even end before the first conversion is ready.
                self._preparing = loop.run_in_executor(None, _InputConverter, rate, channels)
                self._preparing.add_done_callback(self._converter_ready)
            self.started = time.perf_counter()
            self.stream.start()
            if self.limit_s:
                self._timer = loop.call_later(self.limit_s, lambda: self.stop(limited=True))
        except BaseException:
            self.close()
            raise

    def stop(self, *, limited=False, error=None):
        if self.ended:
            return
        self.ended = True
        self._error = error
        self.limited |= limited
        if self._timer:
            self._timer.cancel()
        if self.stream is not None:
            with suppress(sd.PortAudioError):
                self.stream.stop()
            with suppress(sd.PortAudioError):
                self.stream.close()
            self.stream = None
        # Drain all callbacks including the last overflow flag, even when
        # preparing the converter outlives the physical stream.
        self._drain()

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
        pcm = bytes(memoryview(pending)[:samples * 2])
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


def _wav_blocks(data: Path | bytes):
    """Keep one conversion window in memory. Check for truncation before publishing any text."""
    with data.open("rb") if isinstance(data, Path) else BytesIO(data) as source, wave.open(source) as wav:
        count, rate, channels = wav.getnframes(), wav.getframerate(), wav.getnchannels()
        if wav.getsampwidth() != 2 or channels not in (1, 2) or not rate:
            raise ValueError("请使用 16 位单声道或双声道 PCM WAV")
        if count:
            wav.setpos(count - 1)
        if not count or len(wav.readframes(1)) != channels * 2:
            raise ValueError("音频为空或不完整")
        wav.rewind()
        converter = _InputConverter(rate, channels) if rate != RATE else None
        # Without conversion there are no float buffers. Read larger blocks
        # to avoid scheduling a worker for each small slice of native PCM.
        block_size = 12 * RATE if not converter and channels == 1 else min(rate * 4, 384_000)
        while count:
            frames = min(count, block_size)
            raw = wav.readframes(frames)
            if len(raw) != frames * channels * 2:
                raise ValueError("音频为空或不完整")
            count -= frames
            if converter:
                yield converter.push(raw, final=not count)
            elif channels == 2:
                yield pcm16(floats(raw, channels))
            else:
                yield raw


async def transcribe_file(bank, engine, data: Path | bytes, progress):
    if not hasattr(engine, "transcribe_chunk"):
        from .worker import validate_wav

        if isinstance(data, Path):
            data = await asyncio.to_thread(data.read_bytes)
        validate_wav(data)
        text = await bank.decode_wav(engine, data)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("没有识别到文字")
        return text.strip()

    from .engines import invoke

    async def frames():
        # Join an in-flight read before closing the iterator on cancellation.
        while (block := await invoke(next, blocks, None)) is not None:
            yield block

    with closing(_wav_blocks(data)) as blocks:
        return await recognize(bank, engine, frames(), progress)
