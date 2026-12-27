"""Sentence pauses between independently synthesized pieces of one reply."""

import numpy as np

from .voice_protocol import starts_with_vocal_event


SENTENCE_PAUSE_MS = 270
EVENT_PAUSE_MS = 80
LONG_SIGH_PAUSE_MS = 260
_QUIET_PEAK = 0.005  # About -46 dBFS, before playback volume.
_EVENT_FLOOR = 0.001  # Preserve even very soft breaths above -60 dBFS.


class LongSighPause:
    """Cap only the first distinct digital silence after speech, at playback speed."""

    def __init__(self, sr: int):
        self.limit = round(sr * LONG_SIGH_PAUSE_MS / 1000)
        self.minimum = round(sr * 0.080)  # Ignore zero crossings and brief closures.
        self.started = False
        self.done = False
        self.zeros = 0

    def process(self, samples: np.ndarray, *, final: bool = False) -> np.ndarray:
        if self.done:
            return samples
        start = 0
        if not self.started:
            voiced = np.abs(samples) > _QUIET_PEAK
            if not voiced.any():
                return samples
            start = int(np.argmax(voiced))
            self.started = True

        # A negative left edge counts zeros already seen in previous packets.
        # Never discard a nonzero sample, even at the very start of an inhale.
        nonzero = np.flatnonzero(samples[start:]) + start
        edges = np.r_[start - 1 - self.zeros, nonzero]
        gaps = np.flatnonzero(np.diff(edges) > self.minimum)
        if gaps.size:
            self.done = True
            i = gaps[0]
            cut = max(0, edges[i] + 1 + self.limit)
            end = edges[i + 1]
            return np.concatenate((samples[:cut], samples[end:])) if cut < end else samples

        # Emit up to the cap immediately. Keep only a count of excess zeros
        # until we know whether sound resumes or this was just the final tail.
        if final:
            self.done = True
            held = max(0, self.zeros - self.limit)
            return np.pad(samples, (held, 0)) if held else samples
        self.zeros = len(samples) - 1 - int(edges[-1])
        excess = max(0, self.zeros - self.limit)
        return samples[:max(0, len(samples) - excess)] if excess else samples


class SentencePause:
    """Pace sentence boundaries after speed conversion, without buffering the stream."""

    def __init__(self, *, protocol=None):
        self._protocol = protocol
        self._quiet_tail = 0
        self._remaining: int | None = None  # None after the first audible sample.
        self._event = False
        self.adjustment = 0
        self.gap_frames = 0

    def between(self, previous: str, upcoming: str, sr: int) -> int:
        """Return the reserved frames before the next onset, including any native lead-in."""
        terminal = previous.rstrip(" \t\r\n”’」』）】)\"'").endswith(("。", "！", "？", ".", "!", "?", "…"))
        event = (self._protocol.starts_with_vocal_event(upcoming)
                 if self._protocol is not None else starts_with_vocal_event(upcoming))
        self._event = terminal and event
        pause = EVENT_PAUSE_MS if self._event else SENTENCE_PAUSE_MS
        target = round(sr * pause / 1000) if terminal else 0
        self._remaining = max(0, target - self._quiet_tail)
        self.adjustment = 0
        self.gap_frames = self._quiet_tail
        return self._remaining

    def process(self, samples: np.ndarray) -> np.ndarray:
        audible = np.abs(samples) > (_EVENT_FLOOR if self._event else _QUIET_PEAK)
        started = audible.any()
        if self._remaining is not None:
            leading = int(np.argmax(audible)) if started else len(samples)
            self.gap_frames += leading
            missing = self._remaining - leading
            self._remaining = None if started else max(0, missing)
            if missing < 0 and self._event:
                # A sigh or laugh is itself a pause. Only shorten its near-silent prefix.
                samples = samples[-missing:]
                self.adjustment += missing
            elif missing > 0 and started:
                samples = np.concatenate((np.zeros(missing, dtype=samples.dtype), samples))
                self.adjustment += missing
        if started:
            self._quiet_tail = int(np.argmax(audible[::-1]))
        else:
            self._quiet_tail += len(samples)
        return samples
