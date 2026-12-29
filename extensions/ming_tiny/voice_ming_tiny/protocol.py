"""Native text/instruction formatting, language routing and continuous resampling for Ming-3.0-tts-tiny."""
from __future__ import annotations

from functools import lru_cache
from math import gcd
import re
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    import numpy as np

from . import MING_NATIVE_CUES

MING_SAMPLE_RATE = 44_100
VOICE_PLAY_RATE = 24_000

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_CJK_OR_PUNCT_CLASS = r"\u3400-\u4dbf\u4e00-\u9fff，。！？、；：（）「」『』《》【】“”‘’…"
_NATIVE_TAG = "(?:" + "|".join(map(re.escape, MING_NATIVE_CUES)) + ")"
_PARALINGUISTIC_RE = re.compile(_NATIVE_TAG, re.I)
_SPACE_BEFORE_TAG_RE = re.compile(rf"(?<=[{_CJK_OR_PUNCT_CLASS}])[ \t]+(?={_NATIVE_TAG})", re.I)
_SPACE_AFTER_TAG_RE = re.compile(rf"({_NATIVE_TAG})[ \t]+(?=[{_CJK_OR_PUNCT_CLASS}])", re.I)
_DANGLING_TERMINAL_LAUGHTER_RE = re.compile(r"(?<=[。！？!?\.…])[ \t]*\[Laughter\][ \t]*$")

DEFAULT_ZH_STYLE = "像在跟熟人当面聊天，顺着意思自然连读，重点轻轻带出来，问句和转折有起伏。"
DEFAULT_EN_STYLE = (
    "Speaking naturally and warmly like chatting face-to-face with a close friend, "
    "smooth phrasing with gentle conversational inflection."
)


def normalize_text(text: str) -> str:
    """Normalize whitespace and CJK-adjacent cue spacing for Ming-3.0-tts-tiny.

    Ming's Chinese paralinguistic training data attaches tags directly to Han
    characters/punctuation without surrounding ASCII spaces (spaces squeeze
    mid-sentence laughter). Trailing dangling [Laughter] after terminal
    punctuation with no following speech is also stripped to prevent unnatural
    hallucinated laughs.
    """
    cleaned = re.sub(r"[ \t]{2,}", " ", text).strip()
    cleaned = _SPACE_BEFORE_TAG_RE.sub("", cleaned)
    cleaned = _SPACE_AFTER_TAG_RE.sub(r"\1", cleaned)
    cleaned = _DANGLING_TERMINAL_LAUGHTER_RE.sub("", cleaned).strip()
    return cleaned


def is_cue_only(text: str) -> bool:
    """Return True when text has only paralinguistic tags/punctuation and no spoken words."""
    stripped = _PARALINGUISTIC_RE.sub("", text)
    return not any(ch.isalnum() for ch in stripped)


def detect_language(text: str) -> str:
    """Return 'zh' if the spoken text contains any Han characters, otherwise 'en'."""
    stripped = _PARALINGUISTIC_RE.sub("", text)
    return "zh" if _CJK_RE.search(stripped) else "en"


def select_reference(options: Mapping[str, object], text: str) -> tuple[str, str, str]:
    """Choose (ref_audio, ref_text, target_language) based on ref_language setting and text."""
    pref = str(options.get("ref_language", "auto") or "auto").strip().lower()
    zh_audio = str(options.get("ref_audio", "") or "").strip()
    zh_text = str(options.get("ref_text", "") or "").strip()
    en_audio = str(options.get("ref_audio_en", "") or "").strip()
    en_text = str(options.get("ref_text_en", "") or "").strip()

    lang = detect_language(text) if pref == "auto" else ("en" if pref == "en" else "zh")
    if lang == "en":
        if en_audio:
            return en_audio, en_text, "English"
        if zh_audio:
            return zh_audio, zh_text, "English"
        return "", "", "English"
    if zh_audio:
        return zh_audio, zh_text, "Chinese"
    if en_audio:
        return en_audio, en_text, "Chinese"
    return "", "", "Chinese"


def select_speaker_reference(
    options: Mapping[str, object],
    target_language: str,
    fallback_ref_audio: str,
) -> str:
    """Return optional decoupled speaker-embedding reference WAV, falling back to ref_audio."""
    key = "speaker_ref_audio_en" if target_language == "English" else "speaker_ref_audio"
    chosen = str(options.get(key, "") or "").strip()
    return chosen or fallback_ref_audio


def format_instruction(
    direction: str | None,
    *,
    instruction_language: str = "zh",
    custom_style: str = "",
) -> str | None:
    """Wrap a native free-form SpeechPiece direction into Ming-3.0-tts-tiny's instruction format."""
    raw = re.sub(r"\s+", " ", (direction or "")).strip()
    extra = re.sub(r"\s+", " ", (custom_style or "")).strip()
    if raw:
        style = f"{raw} {extra}".strip() if (extra and extra not in raw) else raw
    else:
        base = DEFAULT_EN_STYLE if instruction_language == "en" else DEFAULT_ZH_STYLE
        style = f"{base} {extra}".strip() if (extra and extra not in base) else base

    if not style:
        return None
    if style.startswith("Speaking instruction:"):
        return style
    return f"Speaking instruction: Speak in this style: {style}"


def _filter(up: int, down: int, half_len: int):
    from scipy.signal import firwin

    taps = firwin(2 * half_len + 1, 1.0 / max(up, down), window=("kaiser", 5.0)) * up
    taps.flags.writeable = False
    return taps


@lru_cache(maxsize=1)
def _ming_filter(up: int, down: int, half_len: int):
    """One cycle of the 44.1 → 24 kHz FIR, without a cold scipy.signal import."""
    import numpy as np

    # Same unit-gain sinc as firwin(..., 1/147, window=("kaiser", 5.0)).
    cutoff = 1.0 / down
    taps = cutoff * np.sinc(np.arange(-half_len, half_len + 1) * cutoff)
    taps *= np.kaiser(taps.size, 5.0)
    taps = taps / taps.sum() * up

    # Each 147 input samples advance exactly 80 output samples. For output
    # i, input j contributes tap i*down - j*up. Include the preceding 36
    # samples so each cycle is a single small matrix product.
    inputs = np.arange(-(2 * half_len // up), down)
    indices = np.arange(up)[:, None] * down - inputs * up
    valid = (indices >= 0) & (indices < taps.size)
    weights = np.zeros(indices.shape)
    weights[valid] = taps[indices[valid]]
    weights.flags.writeable = False
    return weights


class ContinuousResampler:
    """Stateful overlap-save polyphase FIR resampler aligned with scipy.signal.resample_poly."""

    def __init__(self, src_rate: int = MING_SAMPLE_RATE, dst_rate: int = VOICE_PLAY_RATE):
        import numpy as np

        self.src_rate = int(src_rate)
        self.dst_rate = int(dst_rate)
        self._standard = (self.src_rate, self.dst_rate) == (MING_SAMPLE_RATE, VOICE_PLAY_RATE)
        if self.src_rate == self.dst_rate:
            self._up = self._down = 1
            self._h = None
            self._delay_up = 0
            self._pad_out = 0
        else:
            g = gcd(self.src_rate, self.dst_rate)
            self._up = self.dst_rate // g
            self._down = self.src_rate // g
            # Round the group delay to an integer number of output samples.
            half_len = 10 * max(self._up, self._down)
            if half_len % self._down:
                half_len = ((half_len // self._down) + 1) * self._down
            # A dense cycle is small only for our known rate pair. Keep
            # external rates on SciPy's sparse algorithm, without caching.
            self._h = (_ming_filter if self._standard else _filter)(self._up, self._down, half_len)
            self._delay_up = half_len
            self._pad_out = half_len // self._down
        self._ring = np.zeros(0, dtype=np.float64)
        self._ring_origin = 0  # always a multiple of self._down
        self._next_out = 0
        self._total_pushed = 0

    def process(self, samples: np.ndarray, *, final: bool = False) -> np.ndarray:
        import numpy as np

        x = np.asarray(samples, dtype=np.float64).reshape(-1)
        if self._h is None:
            return x.astype(np.float32)
        if x.size:
            self._ring = np.concatenate((self._ring, x)) if self._ring.size else x.copy()
            self._total_pushed += x.size
        if self._ring.size == 0:
            return np.zeros(0, dtype=np.float32)

        base_out = (self._ring_origin * self._up) // self._down
        if final:
            target_out = (self._total_pushed * self._up + self._down - 1) // self._down
        else:
            max_n_local = ((self._ring.size - 1) * self._up) // self._down
            target_out = max(self._next_out, base_out + max_n_local - self._pad_out)

        if target_out <= self._next_out:
            return np.zeros(0, dtype=np.float32)

        start_idx = (self._next_out - base_out) + self._pad_out
        end_idx = (target_out - base_out) + self._pad_out
        if self._standard:
            # Round up only the computation. Never emit padding or wait for
            # a full cycle when part of a short HTTP packet is already usable.
            cycles = (end_idx + self._up - 1) // self._up
            width = self._h.shape[1]
            right = max(0, cycles * self._down - self._ring.size)
            padded = np.pad(self._ring, (width - self._down, right))
            windows = np.lib.stride_tricks.sliding_window_view(padded, width)[::self._down]
            # Direct contraction avoids a persistent BLAS workspace for
            # these small blocks in workers that have not needed it yet.
            y = np.einsum("ij,kj->ik", windows, self._h, optimize=False).reshape(-1)
        else:
            from scipy.signal import upfirdn

            y = upfirdn(self._h, self._ring, up=self._up, down=self._down)
            if end_idx > y.size:
                y = np.pad(y, (0, end_idx - y.size))
        chunk = y[start_idx:end_idx]
        self._next_out = target_out

        if not final:
            min_in_needed = max(0, (self._next_out * self._down - self._delay_up) // self._up - 2)
            new_origin = (min_in_needed // self._down) * self._down
            drop = new_origin - self._ring_origin
            if drop > 0:
                # A small view would pin the entire received audio block.
                self._ring = self._ring[drop:].copy()
                self._ring_origin = new_origin

        return chunk.astype(np.float32)
