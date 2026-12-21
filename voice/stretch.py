"""Streaming waveform similarity overlap-add with a short ramp at speech edges."""
import numpy as np
from scipy.signal import correlate

from .speech_pacing import LongSighPause


class WSOLAStreamer:
    """Stretch a speech piece, tapering only its outer edges after speed conversion."""

    def __init__(self, sr: int = 24000, get_speed=lambda: 1.0, *, pace_long_sigh: bool = False):
        self.sr = sr
        self.sigh_pause = LongSighPause(sr) if pace_long_sigh else None
        self.get_speed = get_speed
        win_len = int(sr * 0.032)
        if win_len % 2 == 1:
            win_len += 1
        self.win_len = win_len
        self.hs = win_len // 2
        self.tol = int(sr * 0.008)
        self.hann = np.hanning(win_len).astype(np.float32)
        self.in_buf = np.zeros(0, dtype=np.float32)
        self.out_tail = np.zeros(self.hs, dtype=np.float32)
        self.w_tail = np.zeros(self.hs, dtype=np.float32)
        self.prev_in_pos = 0
        self.next_nom = 0.0
        self.started = False
        edge = max(2, round(sr * 0.006))
        self.ramp = np.hanning(2 * edge).astype(np.float32)[:edge]
        self.pending = np.empty(0, dtype=np.float32)
        self.emitted = 0

    def process(self, chunk: np.ndarray) -> np.ndarray:
        audio = self._taper(self._stretch(chunk), final=False)
        return self.sigh_pause.process(audio) if self.sigh_pause else audio

    def flush(self) -> np.ndarray:
        audio = self._taper(self._finish(), final=True)
        return self.sigh_pause.process(audio, final=True) if self.sigh_pause else audio

    def _taper(self, samples: np.ndarray, *, final: bool) -> np.ndarray:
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
            first = frame[:hs].copy()
            w0 = hann[:hs]
            m0 = w0 > 1e-4
            first[m0] /= w0[m0]
            out_pieces.append(first)
            self.out_tail = frame[hs:].copy()
            self.w_tail = hann[hs:].copy()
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
                corr = correlate(cand, ref, mode="valid")
                best = s0 + int(np.argmax(corr))
            else:
                best = nom

            frame = self.in_buf[best : best + win_len] * hann
            mixed = self.out_tail + frame[:hs]
            wmix = self.w_tail + hann[:hs]
            mask = wmix > 1e-4
            mixed[mask] /= wmix[mask]
            out_pieces.append(mixed)

            self.out_tail = frame[hs:].copy()
            self.w_tail = hann[hs:].copy()
            self.prev_in_pos = best
            self.next_nom += hs * speed

        keep_from = max(0, min(self.prev_in_pos, int(self.next_nom) - tol) - hs)
        if keep_from > 4096:
            self.in_buf = self.in_buf[keep_from:]
            self.prev_in_pos -= keep_from
            self.next_nom -= keep_from

        return np.concatenate(out_pieces) if out_pieces else np.zeros(0, dtype=np.float32)

    def _finish(self) -> np.ndarray:
        # Only the first half of the last aligned frame has been emitted.
        # Play its exact continuation at native speed through the final partial window.
        start = self.prev_in_pos + self.hs if self.started else 0
        tail = self.in_buf[start:]
        self.in_buf = np.zeros(0, dtype=np.float32)
        return tail
