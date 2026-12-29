"""Audio at plugin boundaries. Playback uses mono s16le 24 kHz, ASR uses 16 kHz."""
from __future__ import annotations

from functools import lru_cache, partial
from io import BytesIO
from math import gcd
from typing import TYPE_CHECKING
import wave

if TYPE_CHECKING:
    import numpy as np

PLAY_RATE = 24_000
CAPTURE_RATE = 16_000


def wav_bytes(pcm: bytes, rate: int = CAPTURE_RATE) -> bytes:
    if len(pcm) % 2:
        raise ValueError("PCM 末尾缺少一个字节")
    buffer = BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(pcm)
    return buffer.getvalue()


def floats(pcm: bytes, channels: int = 1) -> np.ndarray:
    """Decode signed PCM to mono without materializing both channels as floats."""
    import numpy as np

    raw = np.frombuffer(pcm, dtype="<i2")
    if channels == 1:
        return np.multiply(raw, 1 / 32768, dtype=np.float32)
    if channels == 2:
        stereo = raw.reshape(-1, 2)
        # All possible sums fit exactly in float32. Scale and average in one step.
        mono = np.add(stereo[:, 0], stereo[:, 1], dtype=np.float32)
        mono *= 1 / 65536
        return mono
    raise ValueError("请使用单声道或双声道 PCM")


def pcm16(samples: np.ndarray) -> bytes:
    import numpy as np

    # Reuse a single scratch array for full clips. NumPy's normal expression
    # is faster on the small packets used for live playback.
    if samples.nbytes >= 256 * 1024 and samples.dtype.kind == "f":
        scaled = samples * 32768
        np.rint(scaled, out=scaled)
        np.clip(scaled, -32768, 32767, out=scaled)
        return scaled.astype("<i2").tobytes()
    return np.clip(np.rint(samples * 32768), -32768, 32767).astype("<i2").tobytes()


@lru_cache(maxsize=12)
def _resampler(rate, target, dtype):
    """Cache the default resample_poly window, never audio or per-stream state."""
    from scipy.signal import firwin, resample_poly

    factor = gcd(rate, target)
    up, down = target // factor, rate // factor
    # Arbitrary WAV rates can have very large coprime factors. Keep those out
    # of the cache and let SciPy handle atypical dtypes with its own rules.
    limit = max(up, down)
    if 1 < limit <= 1024 and dtype in ("float32", "float64"):
        window = firwin(20 * limit + 1, 1 / limit, window=("kaiser", 5.0)).astype(dtype)
        window.flags.writeable = False
        return partial(resample_poly, up=up, down=down, window=window)
    return partial(resample_poly, up=up, down=down)


def prepare_conversion(rate: int, target: int) -> None:
    """Prepare a fallback microphone's filter before its callbacks start."""
    if rate != target:
        _resampler(rate, target, "float32")


def convert(samples: np.ndarray, rate: int, target: int) -> np.ndarray:
    if samples.ndim == 2 and samples.shape[1] == 2 and samples.dtype.name in ("float32", "float64"):
        samples = samples[:, 0] + samples[:, 1]
        samples *= 0.5
    elif samples.ndim > 1:
        samples = samples.mean(axis=1)
    if rate != target:
        samples = _resampler(rate, target, samples.dtype.name)(samples)
    return samples


def read_wav(data: bytes, target: int = CAPTURE_RATE) -> bytes:
    with wave.open(BytesIO(data)) as wav:
        count = wav.getnframes()
        channels = wav.getnchannels()
        rate = wav.getframerate()
        if wav.getsampwidth() != 2 or channels not in (1, 2) or not rate:
            raise ValueError("请使用 16 位单声道或双声道 PCM WAV")
        raw = wav.readframes(count)
    if not count or len(raw) != count * channels * 2:
        raise ValueError("音频为空或不完整")
    if channels == 1 and rate == target:
        return raw
    return pcm16(convert(floats(raw, channels), rate, target))


def _device_name(info, api):
    return f'{info["name"]}, {api["name"]}'


def device_choices():
    """Use PortAudio's full query strings. Index only devices with identical names."""
    from collections import Counter
    import sounddevice as sd

    devices, hosts = sd.query_devices(), sd.query_hostapis()
    result = {}
    for kind in ("input", "output"):
        items = [(index, _device_name(info, hosts[info["hostapi"]]))
                 for index, info in enumerate(devices) if info[f"max_{kind}_channels"] > 0]
        count = Counter(name.casefold() for _, name in items)
        result[kind] = [
            (name, name) if count[name.casefold()] == 1 else
            (f"{name}  ·  #{index}", {"name": name, "index": index}) for index, name in items
        ]
    return result


def device_id(selection, kind):
    if not isinstance(selection, dict):
        return selection
    import sounddevice as sd

    # An unplugged or reordered device must not silently select an unrelated endpoint.
    index = selection["index"]
    try:
        info = sd.query_devices(index, kind)
        if _device_name(info, sd.query_hostapis(info["hostapi"])) == selection["name"]:
            return index
    except (ValueError, sd.PortAudioError):
        pass
    raise ValueError("声音设备列表已变化，请在「设备、断句和称呼」中重新选择设备。")
