"""Shared PCM chunk boundaries and engine-neutral ASR transcript formatting."""

import re

from .asr_skill import ASRProtocol, DEFAULT_CHUNK_SECONDS


RATE = 16_000
OMNI_CHUNK_SECONDS = DEFAULT_CHUNK_SECONDS  # Compatibility alias for legacy callers.
CHUNK_SAMPLES = DEFAULT_CHUNK_SECONDS * RATE
PARTIAL_TRANSCRIPT_NOTICE = "已保留前段转录（未自动发送，可直接复制）："
_FRAME = RATE // 10
_PCM_DTYPES = {2: "<i2", 4: "<f4"}
_LEGACY_NEUTRAL_CUES = frozenset({
    "", "无", "没有", "正常", "中性", "平淡", "平静", "普通", "平稳", "平和",
    "无明显语气", "无特殊语气", "正常说话", "正常语速", "正常语气",
    "语气平淡", "语气平静", "语气平缓", "语气平和", "语气自然", "语气正常",
    "语速平稳", "语速正常", "语速适中", "语调平稳", "语调平淡", "语调平静",
    "情绪平静", "情绪平稳", "平静陈述", "平淡陈述", "自然陈述",
    "none", "null", "n/a",
})
# Only for old, single-string adapters. Structured adapters never infer metadata from punctuation.
_CUE_TAG = re.compile(r"\[(?:轻声|低声|认真|笑|轻笑|叹气|长叹|短叹|笑声|咳嗽|清嗓子|惊讶|激动|犹豫|喘气|难过)\]")
_LEADING_CUES = re.compile(rf"^(?:{_CUE_TAG.pattern}\s*)+")


def _quiet_midpoints(pcm, sample_width: int, start: int, end: int):
    import numpy as np

    frames = (end - start) // _FRAME
    if frames < 2:
        return []
    samples = np.frombuffer(pcm, dtype=_PCM_DTYPES[sample_width],
                            count=frames * _FRAME, offset=start * sample_width)
    samples = samples.astype(np.float64).reshape(frames, _FRAME)
    if sample_width == 2:
        samples /= 32768.0
    np.square(samples, out=samples)
    rms = np.sqrt(np.mean(samples, axis=1))
    quiet = rms <= max(0.005, 0.32 * float(np.median(rms)))
    return start + (np.flatnonzero(quiet[:-1] & quiet[1:]) + 1) * _FRAME


def pick_chunk_end_samples(pcm, *, sample_width: int, start_sample: int = 0,
                           max_samples: int = CHUNK_SAMPLES) -> int:
    """Return the exclusive end of the next chunk, measured in mono samples."""
    total = len(pcm) // sample_width
    end = start_sample + max_samples
    if total <= end:
        return total
    start = max(start_sample, end - 5 * RATE)
    quiet = _quiet_midpoints(pcm, sample_width, start, end)
    return int(quiet[-1]) if len(quiet) else end


def quiet_midpoint_samples(pcm: bytes, *, sample_width: int, min_samples: int) -> int:
    """Split near the middle, ensuring each retry has at least min_samples."""
    import numpy as np

    total = len(pcm) // sample_width
    middle = total // 2
    start = max(min_samples, middle - RATE)
    end = min(total - min_samples, middle + RATE)
    quiet = _quiet_midpoints(pcm, sample_width, start, end)
    if not len(quiet):
        return middle
    return int(quiet[np.argmin(np.abs(quiet - middle))])


def sanitize_cue(raw_cue, *, neutral_cues=None, max_chars: int = 36) -> str:
    if not isinstance(raw_cue, str):
        return ""
    neutrals = (
        frozenset(c.lower() for c in neutral_cues) | {""}
        if neutral_cues is not None
        else _LEGACY_NEUTRAL_CUES
    )
    raw = raw_cue.replace("\r", "\n").replace("、", "，").replace(",", "，")
    parts = []
    for line in raw.splitlines():
        for clause in line.split("，"):
            cue = clause.strip(" \t\r\n[]【】()（）\"'“”‘’。.")
            if cue.lower() not in neutrals and cue not in parts:
                parts.append(cue)
    return "，".join(parts)[:max_chars].rstrip("，、, ")


def _needs_space(left: str, right: str) -> bool:
    return all(char.isascii() and char.isalnum() for char in (left[-1], right[0]))


def format_segments(
    segments: list[tuple[str, str]],
    *,
    include_cues: bool = True,
    protocol: ASRProtocol | None = None,
) -> str:
    if protocol is not None and protocol.declared and not protocol.produces_cues:
        include_cues = False
    neutral_cues = protocol.neutral_cues if protocol is not None and protocol.declared else None
    max_chars = protocol.max_cue_chars if protocol is not None else 36
    out = []
    last_cue = ""
    for cue, text in segments:
        text = text.strip()
        if not text:
            continue
        cue = sanitize_cue(cue, neutral_cues=neutral_cues, max_chars=max_chars) if include_cues else ""
        if cue and cue != last_cue:
            if out:
                out.append(" ")
            out.append(protocol.format_cue(cue) if protocol is not None else f"[{cue}] ")
        elif out and _needs_space(out[-1], text):
            out.append(" ")
        out.append(text)
        last_cue = cue
    return "".join(out)


def legacy_cues(text: str) -> tuple[str, str]:
    match = _LEADING_CUES.match(text)
    return (match[0], text[match.end():]) if match else ("", text)


def tagged_remainder(segments, remainder: str, *, protocol: ASRProtocol | None = None) -> str:
    """Recover the cues for a suffix after spoken controls, never those for discarded clauses."""
    if not remainder:
        return ""
    tail = []
    end = len(remainder)
    for cue, raw in reversed(segments):
        text = raw.strip()
        if not text:
            continue
        size = min(end, len(text))
        if not remainder.endswith(text[-size:], 0, end):
            return remainder
        tail.append((cue, text[-size:]))
        end -= size
        if end and remainder[end - 1] == " ":
            end -= 1
        if not end:
            return format_segments(tail[::-1], protocol=protocol)
    return remainder


_LEGACY_CUE_PATTERN = object()


def trim_context_text(
    text: str,
    max_chars: int = 100,
    *,
    cue_pattern: re.Pattern[str] | str | None | object = _LEGACY_CUE_PATTERN,
) -> str:
    if cue_pattern is _LEGACY_CUE_PATTERN:
        cleaned = _CUE_TAG.sub("", text)
    elif cue_pattern is None or cue_pattern == "":
        cleaned = text
    else:
        pattern = re.compile(cue_pattern) if isinstance(cue_pattern, str) else cue_pattern
        cleaned = pattern.sub("", text)
    text = " ".join(cleaned.split())
    if max_chars <= 0 or len(text) <= max_chars:
        return text if max_chars > 0 else ""
    tail = text[-max_chars:]
    boundary_window = tail[:max_chars // 4]
    for pattern in (r"[。！？!?；;，,、：:]", r"\s"):
        boundary = re.search(pattern, boundary_window)
        if boundary:
            return tail[boundary.end():].lstrip()
    return tail


def build_context_hint(segments: list[tuple[str, str]], *, protocol: ASRProtocol | None = None) -> str:
    if protocol is None or not protocol.declared:
        cue_pattern: re.Pattern[str] | str | None | object = _LEGACY_CUE_PATTERN
    else:
        cue_pattern = protocol.compiled_cue_pattern()
    return trim_context_text(format_segments(segments, include_cues=False), cue_pattern=cue_pattern)


def split_pcm_chunks(pcm: bytes, *, sample_width: int = 4, max_samples: int = CHUNK_SAMPLES) -> list[bytes]:
    """Split mono audio on sample boundaries, preferring a pause near each limit."""
    if sample_width not in _PCM_DTYPES or len(pcm) % sample_width or max_samples <= 0:
        raise ValueError("无效的 PCM 音频或分块长度")
    result = []
    start = 0
    while start * sample_width < len(pcm):
        end = pick_chunk_end_samples(pcm, sample_width=sample_width, start_sample=start, max_samples=max_samples)
        result.append(pcm[start * sample_width:end * sample_width])
        start = end
    return result
