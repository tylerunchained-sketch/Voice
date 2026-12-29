"""Streaming waveform similarity overlap-add with a short ramp at speech edges."""
from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np


@lru_cache(maxsize=8)
def _window(length):
    import numpy as np

    values = np.hanning(length).astype(np.float32)
    values.flags.writeable = False
    return values


class WSOLAStreamer:
    """Stretch a speech piece, tapering only its outer edges after speed conversion."""

    def __init__(self, sr: int = 24000, get_speed=lambda: 1.0, *, pace_long_sigh: bool = False):
        import numpy as np

        self.sr = sr
        self.sigh_pause = None
        if pace_long_sigh:
            from .speech_pacing import LongSighPause

            self.sigh_pause = LongSighPause(sr)
        self.get_speed = get_speed
        win_len = int(sr * 0.032)
        if win_len % 2 == 1:
            win_len += 1
        self.win_len = win_len
        self.hs = win_len // 2
        self.tol = int(sr * 0.008)
        self.hann = _window(win_len)
        self.in_buf = np.zeros(0, dtype=np.float32)
        self.prev_in_pos = 0
        self.next_nom = 0.0
        self.started = False
        edge = max(2, round(sr * 0.006))
        self.ramp = _window(2 * edge)[:edge]
        self.pending = np.empty(0, dtype=np.float32)
        self.emitted = 0

    def process(self, chunk: np.ndarray) -> np.ndarray:
        audio = self._taper(self._stretch(chunk), final=False)
        return self.sigh_pause.process(audio) if self.sigh_pause else audio

    def flush(self) -> np.ndarray:
        audio = self._taper(self._finish(), final=True)
        return self.sigh_pause.process(audio, final=True) if self.sigh_pause else audio

    def _taper(self, samples: np.ndarray, *, final: bool) -> np.ndarray:
        if not final and not samples.size:
            return samples
        import numpy as np

        edge = len(self.ramp)
        audio = np.concatenate((self.pending, samples))
        if final:
            self.pending = np.empty(0, dtype=np.float32)
            count = min(edge, len(audio))
            if count:
                audio[-count:] *= self.ramp[:count][::-1]
        else:
            self.pending = audio[-edge:].copy()
            audio = audio[:-edge]
        count = min(len(audio), edge - self.emitted)
        if count > 0:
            audio[:count] *= self.ramp[self.emitted:self.emitted + count]
        self.emitted += len(audio)
        return audio

    def _stretch(self, chunk: np.ndarray) -> np.ndarray:
        import numpy as np

        chunk = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if len(chunk) == 0:
            return np.zeros(0, dtype=np.float32)
        speed = max(0.7, min(1.8, float(self.get_speed())))
        if abs(speed - 1.0) < 0.01 and not self.started and len(self.in_buf) == 0:
            return chunk

        self.in_buf = np.concatenate([self.in_buf, chunk]) if len(self.in_buf) else chunk.copy()
        out_pieces: list[np.ndarray] = []
        win_len, hs, tol, hann = self.win_len, self.hs, self.tol, self.hann

        if not self.started:
            if len(self.in_buf) < win_len:
                return np.zeros(0, dtype=np.float32)
            frame = self.in_buf[:win_len] * hann
            first = frame[:hs]
            w0 = hann[:hs]
            m0 = w0 > 1e-4
            first[m0] /= w0[m0]
            out_pieces.append(first)
            self.out_tail = frame[hs:].copy()
            # Every overlap uses the same two halves of this Hann window.
            self._weight = hann[hs:] + w0
            self._weight[self._weight <= 1e-4] = 1.0
            # At speech rates SciPy chooses the same direct 1-D operation.
            # Keep its automatic FFT choice available for very high rates.
            if self.sr > 96000:
                from scipy.signal import correlate
                self._correlate = correlate
            else:
                self._correlate = np.correlate
            self.prev_in_pos = 0
            self.next_nom = hs * speed
            self.started = True

        while True:
            speed = max(0.7, min(1.8, float(self.get_speed())))
            nom = int(round(self.next_nom))
            needed = max(nom + tol + win_len, self.prev_in_pos + hs + hs)
            if needed > len(self.in_buf):
                break
            nat = self.prev_in_pos + hs
            ref = self.in_buf[nat : nat + hs]
            s0 = max(0, nom - tol)
            s1 = min(len(self.in_buf) - win_len, nom + tol)
            if s1 > s0 and float(np.dot(ref, ref)) > 1e-8:
                cand = self.in_buf[s0 : s1 + hs]
                corr = self._correlate(cand, ref, mode="valid")
                best = s0 + int(np.argmax(corr))
            else:
                best = nom

            mixed = self.in_buf[best : best + hs] * hann[:hs]
            mixed += self.out_tail
            mixed /= self._weight
            out_pieces.append(mixed)

            np.multiply(self.in_buf[best + hs : best + win_len], hann[hs:], out=self.out_tail)
            self.prev_in_pos = best
            self.next_nom += hs * speed

        keep_from = max(0, min(self.prev_in_pos, int(self.next_nom) - tol) - hs)
        if keep_from > 4096:
            # A slice would pin the entire input packet until the next call.
            self.in_buf = self.in_buf[keep_from:].copy()
            self.prev_in_pos -= keep_from
            self.next_nom -= keep_from

        return np.concatenate(out_pieces) if out_pieces else np.zeros(0, dtype=np.float32)

    def _finish(self) -> np.ndarray:
        import numpy as np

        # Only the first half of the last aligned frame has been emitted.
        # Play its exact continuation at native speed through the final partial window.
        start = self.prev_in_pos + self.hs if self.started else 0
        tail = self.in_buf[start:]
        self.in_buf = np.zeros(0, dtype=np.float32)
        return tail
