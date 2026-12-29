"""Desktop output. One worker owns device open/close, with fenced PortAudio callbacks."""
from collections import deque
from contextlib import suppress
import logging
import queue
import threading
import time

import numpy as np
import sounddevice as sd

from .audio import PLAY_RATE, convert, device_id

PLAY_SHUTDOWN = object()
PC_STREAM_DRAINED = object()


def _stereo_pcm(x, volume):
    vol = max(0.0, min(1.5, float(volume)))
    s16 = np.rint(np.clip(x * vol, -1.0, 1.0) * 32767.0).astype("<i2")
    stereo = np.empty(len(s16) * 2, dtype="<i2")
    stereo[0::2] = s16
    stereo[1::2] = s16
    return stereo.tobytes()


class ChannelResampler:
    """24 to 48 kHz. Keep the original samples and interpolate only the midpoints."""

    # A windowed sinc centered halfway between samples needs 15 past and 16
    # future samples. Only the utterance boundaries may be padded with zeros.
    radius = 16
    taps = np.sinc(np.arange(-radius, radius) + 0.5) * np.kaiser(2 * radius, 8)
    taps /= taps.sum()

    def __init__(self):
        self.pending = np.zeros(self.radius - 1, dtype=np.float32)

    def push(self, samples, volume, *, final=False):
        data = np.concatenate((self.pending, samples))
        if final:
            data = np.pad(data, (0, self.radius))
        count = max(0, len(data) - len(self.taps) + 1)
        self.pending = data[-(self.radius - 1):].copy() if final else data[count:].copy()
        if not count:
            return b""
        out = np.empty(2 * count, dtype=np.float32)
        out[::2] = data[self.radius - 1:self.radius - 1 + count]
        out[1::2] = np.convolve(data, self.taps, mode="valid")
        return _stereo_pcm(out, volume)


DiscordResampler = ChannelResampler


def to_discord_pcm_48k_stereo(arr: np.ndarray, sr: int, volume: float = 0.85) -> bytes:
    """Convert a complete mono clip. Streaming callers keep one resampler per turn."""
    x = np.asarray(arr, dtype=np.float32).reshape(-1)
    if not len(x):
        return b""
    if sr == PLAY_RATE:
        return DiscordResampler().push(x, volume, final=True)
    return _stereo_pcm(convert(x, sr, 48000), volume)


class _PCPlaybackBuffer:
    """Per-utterance PCM shared by the playback worker and PortAudio callback."""

    INITIAL_SECONDS = 0.15
    GRACE_SECONDS = 0.10
    REBUFFER_SECONDS = 1.2
    MAX_REBUFFER_SECONDS = 2.7

    def __init__(self, gid, volume, is_current):
        self.gid = gid
        self.volume = volume
        self.is_current = is_current
        self.lock = threading.Lock()
        self.chunks = deque()
        self.offset = 0
        self.seconds = 0.0
        self.target = self.INITIAL_SECONDS
        self.first_at = None
        self.first_seconds = 0.0
        self.last_at = 0.0
        self.started = self.ended = False
        self.missing_frames = 0
        self.paused = False
        self.rendered_ms = 0.0
        self.scheduled = deque()

    def position(self, now):
        # Only count samples which have reached the DAC. Padding does not advance speech.
        with self.lock:
            return self._position_locked(now)

    def _position_locked(self, now):
        while self.scheduled:
            start, duration = self.scheduled[0]
            if now < start + duration:
                return self.rendered_ms + 1000 * max(0, now - start)
            self.rendered_ms += 1000 * duration
            self.scheduled.popleft()
        return self.rendered_ms

    def append(self, audio, sr, arrived):
        if not len(audio):
            return
        with self.lock:
            duration = len(audio) / sr
            self.chunks.append((audio, sr))
            self.seconds += duration
            if self.first_at is None:
                self.first_at = arrived
                self.first_seconds = duration
            self.last_at = arrived

    def end(self):
        with self.lock:
            self.ended = True

    def discard(self):
        with self.lock:
            self.chunks.clear()
            self.seconds = 0.0
            self.offset = 0

    def ready_rate(self):
        # Only the worker calls this, after the preceding stream has drained.
        with self.lock:
            if not self.chunks:
                return None
            if not self.ended:
                if self.seconds < self.target - 1e-9:
                    return None
                elapsed = self.last_at - self.first_at
                if (not self.started and self.target == self.INITIAL_SECONDS
                        and elapsed >= self.GRACE_SECONDS and self.seconds - self.first_seconds < 0.95 * elapsed):
                    self.target = self.REBUFFER_SECONDS
                    return None
            self.started = True
            self.missing_frames = 0
            return self.chunks[0][1]

    def fill(self, outdata, frames, sr, times=None):
        out = outdata[:, 0]
        with self.lock:
            if not self.is_current():
                out.fill(0)
                raise sd.CallbackAbort
            if self.paused:
                out.fill(0)
                return
            if self.seconds >= self.INITIAL_SECONDS - 1e-9:
                self.missing_frames = 0
            written = 0
            while self.chunks and written < frames:
                chunk, chunk_sr = self.chunks[0]
                if chunk_sr != sr:
                    break
                count = min(len(chunk) - self.offset, frames - written)
                out[written:written + count] = chunk[self.offset:self.offset + count]
                self.offset += count
                written += count
                if self.offset == len(chunk):
                    self.chunks.popleft()
                    self.offset = 0
            self.seconds = max(0.0, self.seconds - written / sr) if self.chunks else 0.0

            if written:
                start = getattr(times, "outputBufferDacTime", 0)
                if start > 0:
                    # Reading a long passage may never query the cursor. Fold
                    # played callbacks into the clock instead of retaining a
                    # tuple for every device buffer until the stream closes.
                    now = getattr(times, "currentTime", 0)
                    if now > 0:
                        self._position_locked(now)
                    self.scheduled.append((start, written / sr))
                else:
                    self.rendered_ms += 1000 * written / sr
            drain = self.chunks[0][1] != sr if self.chunks else self.ended
            if not drain and not self.ended:
                # Keep the stream open through a short gap. Repeated gaps count
                # toward the same budget until synthesis rebuilds some headroom.
                self.missing_frames += frames - written
                if self.missing_frames >= round(self.GRACE_SECONDS * sr):
                    self.target = min(self.MAX_REBUFFER_SECONDS, max(self.REBUFFER_SECONDS, self.target * 1.5))
                    drain = True

        if written < frames:
            out[written:].fill(0)
        if written:
            vol = max(0.0, min(1.5, float(self.volume())))
            speech = out[:written]
            if vol != 1.0:
                speech *= vol
            speech.clip(-1, 1, out=speech)
        if drain:
            # PortAudio plays this callback's data and any device backlog
            # before reporting the stream finished to the worker.
            raise sd.CallbackStop


class DesktopPlayback:
    def __init__(self, on_done, *, device=None, audio_queue=None):
        self.on_done = on_done
        self.device = device
        self.gen_lock = threading.RLock()
        self._pc_stream_lock = threading.Lock()
        self._pc_stream = self._buffer = None
        self._shutdown_event = threading.Event()
        self._active_desktop_gid = None
        self._paused = self.discord_voice_active = self.is_speaking = False
        self.generation_id = 0
        self.volume = 1.0
        self.audio_queue = audio_queue if audio_queue is not None else queue.Queue()
        self.play_thread = threading.Thread(target=self._play_worker, name="Voice playback", daemon=True)
        self.play_thread.start()

    def begin(self) -> int | None:
        with self.gen_lock:
            if self._shutdown_event.is_set() or self.discord_voice_active:
                return None
            retired = self._retire_desktop_locked()
            current = self._active_desktop_gid = self.generation_id
            self.is_speaking = True
        self._notify_retired(retired)
        return current

    def position(self, gid):
        with self.gen_lock:
            buffer = self._buffer
            if not buffer or gid != self.generation_id:
                return None
            with self._pc_stream_lock:
                stream = self._pc_stream
                try:
                    now = stream.time if stream else 0
                except sd.PortAudioError:
                    now = 0
            return buffer.position(now)

    def pause(self, gid, paused):
        with self.gen_lock:
            if gid == self.generation_id:
                self._paused = paused
                if self._buffer:
                    with self._buffer.lock:
                        self._buffer.paused = paused

    def congested(self, gid):
        with self.gen_lock:
            if gid != self.generation_id:
                return False
            if self.audio_queue.qsize() >= 32:
                return True
            if self._buffer:
                with self._buffer.lock:
                    return self._buffer.seconds > self._buffer.MAX_REBUFFER_SECONDS + 0.5
            return False

    def shutdown(self):
        with self.gen_lock:
            if self._shutdown_event.is_set():
                return
            self._shutdown_event.set()
            retired = self._retire_desktop_locked()
            self.audio_queue.put_nowait(PLAY_SHUTDOWN)
        self._notify_retired(retired)
        self.play_thread.join()

    def set_discord_active(self, active):
        with self.gen_lock:
            if self.discord_voice_active == active:
                return
            self.discord_voice_active = active
            retired = self._retire_desktop_locked()
        self._notify_retired(retired)

    def retire_desktop_speech(self, *, expected_generation: int | None = None) -> int | None:
        with self.gen_lock:
            if expected_generation is not None and (
                self._shutdown_event.is_set() or expected_generation != self.generation_id
            ):
                return None
            retired = self._retire_desktop_locked()
        self._notify_retired(retired)
        return retired

    def _notify_retired(self, gid):
        # Wake a waiting reader even if synthesis is stalled and never sends another packet.
        # Notify outside gen_lock. Device failures report their own, more specific cause.
        if gid is not None:
            self._notify(gid, RuntimeError("桌面播放已停止"))

    def _retire_desktop_locked(self) -> int | None:
        prev_gid = self._active_desktop_gid
        self.generation_id += 1
        self._active_desktop_gid = None
        with self._pc_stream_lock:
            pc_stream = self._pc_stream
            self._pc_stream = None
            if pc_stream is not None:
                try:
                    # The worker owns close(). Serialize it with abort() even
                    # when PortAudio finishes draining at the same time.
                    pc_stream.abort()
                except Exception:
                    pass
        self._paused = False
        self._buffer = None
        self.audio_queue.put_nowait((None, None, 0))
        self.is_speaking = False
        return prev_gid

    def push(self, gid: int, audio: np.ndarray | None, sr: int) -> None:
        with self.gen_lock:
            if gid == self._active_desktop_gid and not self._shutdown_event.is_set():
                if audio is None:
                    self.audio_queue.put_nowait((gid, None, 0))
                elif len(audio):
                    self.audio_queue.put_nowait((gid, audio, sr, time.monotonic()))

    def _notify(self, gid, error):
        try:
            self.on_done(gid, error)
        except Exception:
            logging.getLogger(__name__).exception("Audio completion callback failed")

    def _play_worker(self) -> None:
        stream: sd.OutputStream | None = None
        playback: _PCPlaybackBuffer | None = None
        drain_notice = None

        def is_pc_current(gid: int) -> bool:
            # PortAudio can call this while retirement holds gen_lock in abort().
            if gid != self.generation_id or self._shutdown_event.is_set() or self.discord_voice_active:
                return False
            return True

        def close_stream(*, abort: bool = False) -> None:
            nonlocal stream, drain_notice
            local = stream
            if local is None:
                return
            stream = None
            drain_notice = None
            with self._pc_stream_lock:
                if self._pc_stream is local:
                    self._pc_stream = None
                    if abort:
                        with suppress(Exception):
                            local.abort()
                with suppress(Exception):
                    local.close()

        def discard_playback() -> None:
            nonlocal playback
            close_stream(abort=True)
            if playback is not None:
                playback.discard()
                playback = None

        def start_stream(buffer: _PCPlaybackBuffer, sr: int) -> None:
            nonlocal stream, drain_notice
            with self.gen_lock:
                if not buffer.is_current():
                    return
                with self._pc_stream_lock:
                    notice = (PC_STREAM_DRAINED, buffer.gid, sr)
                    stream = sd.OutputStream(
                        samplerate=sr, channels=1, dtype="float32", latency="low",
                        device=device_id(self.device, "output"),
                        callback=lambda outdata, frames, times, status: buffer.fill(outdata, frames, sr, times),
                        finished_callback=lambda: self.audio_queue.put_nowait(notice),
                    )
                    drain_notice = notice
                    self._pc_stream = stream
                    stream.start()

        def finish(gid) -> None:
            with self.gen_lock:
                if gid == self.generation_id:
                    self._active_desktop_gid = None
                    self.is_speaking = False
                    self._buffer = None
                else:
                    return
            self._notify(gid, None)

        while True:
            item = self.audio_queue.get()
            if item is PLAY_SHUTDOWN:
                discard_playback()
                return
            if playback is not None and not playback.is_current():
                discard_playback()

            if item[0] is PC_STREAM_DRAINED:
                if item is not drain_notice:
                    continue
                playback.position(float("inf"))
                close_stream()
            else:
                gid, audio, sr = item[:3]
                with self.gen_lock:
                    if gid is None or gid != self._active_desktop_gid or self._shutdown_event.is_set():
                        continue
                    discord_active = self.discord_voice_active

                # Discord voice owns the speakers: desktop speech is dropped, never queued.
                if discord_active:
                    discard_playback()
                    if audio is None:
                        finish(gid)
                    continue

                if audio is None:
                    if playback is None:
                        finish(gid)
                        continue
                    playback.end()
                else:
                    if playback is None:
                        playback = _PCPlaybackBuffer(
                            gid, lambda: self.volume, lambda gid=gid: is_pc_current(gid),
                        )
                        with self.gen_lock:
                            if playback.is_current():
                                self._buffer = playback
                                playback.paused = self._paused
                    playback.append(audio, sr, item[3])

            if stream is None:
                gid = playback.gid
                try:
                    if sr := playback.ready_rate():
                        start_stream(playback, sr)
                except Exception as e:
                    with self.gen_lock:
                        current = playback.is_current()
                        if current:
                            self._retire_desktop_locked()
                    discard_playback()
                    if current:
                        self._notify(gid, e)
                    continue
                if stream is None and playback.ended:
                    finish(gid)
                    playback = None
