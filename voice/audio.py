"""Audio at plugin boundaries. Playback uses mono s16le 24 kHz, ASR uses 16 kHz."""
from io import BytesIO
from math import gcd
import wave

import numpy as np
from scipy.signal import resample_poly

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


def floats(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def pcm16(samples: np.ndarray) -> bytes:
    return np.clip(np.rint(samples * 32768), -32768, 32767).astype("<i2").tobytes()


def convert(samples: np.ndarray, rate: int, target: int) -> np.ndarray:
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    if rate != target:
        factor = gcd(rate, target)
        samples = resample_poly(samples, target // factor, rate // factor)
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
    return pcm16(convert(floats(raw).reshape(-1, channels), rate, target))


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
