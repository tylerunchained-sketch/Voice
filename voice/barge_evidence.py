"""Classify provisional and final Discord speech."""

import re
import unicodedata
from typing import Literal, NamedTuple


_PROMPT_LEAKS = frozenset({"you are a helpful", "you are a helpful assistant"})
_SHORT_PHRASES = frozenset({"you", "thank you", "thanks", "bye"})
HALLUCINATIONS = _PROMPT_LEAKS | _SHORT_PHRASES
_TAGS = re.compile(r"\[[^\]\r\n]*\]|［[^］\r\n]*］")
_FILLER_CHARS = "嗯哼啊哦噢呃额唉哎诶哈咳嘶唔呀嘛哇"
_BACKCHANNEL = re.compile(rf"(?:[{_FILLER_CHARS}对]|"
                          r"(?:uh|um|hm|mm|mhm|yeah|yep|oh|ah|eh)(?![a-z]))\s*")
_FILLER_ONLY = re.compile(
    rf"(?:[{_FILLER_CHARS}欸哟]|(?:uh+|um+|hm+|mm+|mhm+|oh+|ah+|eh+)(?![a-z])| )+"
)
_KEYWORD = re.compile(
    r"^(?:停|别|等一|等等|等下|等会|先等|不对|不是|不要|打住|暂停|闭嘴|安静|够了|算了|"
    r"(?:voice|stop|wait|no|hold on|hey)(?![a-z]))"
)
_ENGLISH_WORD = re.compile(r"[a-z]+")
_LEAD_INS = frozenset({"那", "等", "不", "喂"})


class Evidence(NamedTuple):
    decision: Literal["PENDING", "COMMIT", "DISMISS"]
    reason: str = ""


def normalize(text: str, *, separator: str = "") -> str:
    text = unicodedata.normalize("NFKC", _TAGS.sub(separator, text)).lower()
    return " ".join("".join(separator if unicodedata.category(c).startswith("P") else c
                            for c in text).split())


def is_hallucination(text: str, *, streaming_partial: str = "") -> bool:
    normalized = normalize(text)
    return normalized in _PROMPT_LEAKS or (normalized in _SHORT_PHRASES and not normalize(streaming_partial))


def is_filler_only(text: str) -> bool:
    """Require a whole utterance of fillers. Affirmations like 对 and yeah are answers."""
    # Keep English words distinct even when ASR omits spaces after punctuation.
    return _FILLER_ONLY.fullmatch(normalize(text, separator=" ").replace("~", " ").strip()) is not None


def classify(text: str, *, ended: bool, elapsed_ms: float, speech_ms: float,
             streaming: bool = True, aliases: tuple[str, ...] = ()) -> Evidence:
    if not streaming:
        if speech_ms >= 300:
            return Evidence("COMMIT", "sustained_speech")
        return Evidence("DISMISS", "noise") if ended else Evidence("PENDING")

    normalized = normalize(text)
    if normalized in HALLUCINATIONS:
        return Evidence("DISMISS", "hallucination") if ended else Evidence("PENDING")
    if not ended and any(phrase.startswith(normalized) for phrase in HALLUCINATIONS):
        return Evidence("PENDING")

    start = 0
    while match := _BACKCHANNEL.match(normalized, start):
        start = match.end()
    residue = normalized[start:]
    if not residue:
        reason = "backchannel" if normalized else "noise"
        return Evidence("DISMISS", reason) if ended else Evidence("PENDING")
    if _KEYWORD.match(residue) or any(
        re.match(re.escape(name) + (r"(?![a-z])" if name[-1].isascii() else ""), residue)
        for alias in aliases if (name := normalize(alias))
    ):
        return Evidence("COMMIT", "keyword")

    han_count = sum(unicodedata.name(c, "").startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH"))
                    for c in residue)
    units = han_count + len(_ENGLISH_WORD.findall(residue))
    if units >= 4:
        return Evidence("COMMIT", "content")
    if ended and units >= 2:
        return Evidence("COMMIT", "short_content")
    if ended and residue in _LEAD_INS:
        return Evidence("COMMIT", "lead_in")
    if ended and units == 1:
        return Evidence("DISMISS", "weak_single")
    if elapsed_ms >= 960 and units >= 2:
        return Evidence("COMMIT", "deadline_content")
    return Evidence("PENDING")
