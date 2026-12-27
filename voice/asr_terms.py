"""Choose short Qwen hints from a first pass, then verify them against the same audio."""
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
from unicodedata import normalize

from .dictation_text import parse_hotwords, phonetic_matches


_MAX_TERMS = 8
_MAX_HINT_BYTES = 240
_MAX_WORD = 64
_THRESHOLD = 0.8
_NUMBERS = str.maketrans("〇零一二三四五六七八九", "00123456789")


def validate_words(value):
    if not isinstance(value, str):
        raise ValueError("复听词表应为文字")
    if "\x00" in value or any("<|" in line or "|>" in line for line in value.splitlines()
                              if line.strip() and not line.lstrip().startswith("#")):
        raise ValueError("复听词表不能含有模型控制标记")
    for target, (forms, _) in parse_hotwords(value).items():
        if any(len(form) > _MAX_WORD for form in forms):
            raise ValueError(f"复听词表中的每个词或别名最多 {_MAX_WORD} 个字符")
        if not any(c.isalnum() for c in target):
            raise ValueError("复听词表的目标词应包含文字或数字")


def _key(text):
    # Match across punctuation and casing differences, but never copy those
    # differences back into the first transcript.
    text = normalize("NFKC", text).casefold()
    text = re.sub(r"(?<=\d)\.(?=\d)", "点", text)
    return "".join(c for c in text if c.isalnum() or c in "+#")


def _digits(key):
    return "".join(c for c in key.translate(_NUMBERS) if c.isdecimal())


@dataclass(frozen=True, slots=True)
class Recheck:
    original: str
    spans: tuple[tuple[int, int, str], ...]
    hint: str

    def confirmed(self, second: str) -> str:
        """Require the name at the same place, and keep every other original character."""
        if not second:
            return self.original
        heard = _key(second)
        if not heard or heard == _key(self.original):
            return self.original
        # Align the expected spellings with what the model independently wrote.
        # A changed filler elsewhere shouldn't veto a corroborated term.
        expected = ""
        offsets = []
        cursor = 0
        for start, end, target in self.spans:
            wanted = _key(target)
            if wanted not in heard:
                continue
            expected += _key(self.original[cursor:start])
            offsets.append((len(expected), len(expected) + len(wanted), start, end, target))
            expected += wanted
            cursor = end
        expected += _key(self.original[cursor:])
        if not offsets or len(heard) > len(expected) * 1.4:
            return self.original
        alignment = SequenceMatcher(None, expected, heard, autojunk=False)
        if alignment.ratio() < 0.8:
            return self.original
        parts = []
        cursor = 0
        for pos, stop, start, end, target in offsets:
            # Require two matching neighbours on either side, or the actual
            # transcript boundary. Never trust a list copied as a prefix/suffix.
            for a, b, size in alignment.get_matching_blocks():
                if a > max(0, pos - 2) or a + size < min(len(expected), stop + 2):
                    continue
                if (pos < 2 and a != b) or (stop + 2 > len(expected) and b + size != len(heard)):
                    continue
                parts.extend((self.original[cursor:start], target))
                cursor = end
                break
        return "".join([*parts, self.original[cursor:]])


def select(text: str, vocabulary: str) -> Recheck | None:
    """Send only the spelling of a plausible match to the decoder, never the alias list."""
    if not text.strip() or not vocabulary or not parse_hotwords(vocabulary):
        return None
    selected = []
    spans = []
    matches = list(phonetic_matches(text, vocabulary, _THRESHOLD, acoustic=True))
    # A correctly spelt short name can be part of a longer, misheard name.
    # Protect it from shorter matches, without masking the longer candidate.
    correct = [(a, b) for a, b, term in matches if _key(text[a:b]) == _key(term)]
    used = bytearray(len(text))
    for start, end, target in matches:
        if any(used[start:end]) or any(
                a < end and b > start and not (start <= a and b <= end and (start < a or b < end))
                for a, b in correct):
            continue
        old = text[start:end]
        key, wanted = _key(old), _key(target)
        if len(key) < 2 or wanted in key or re.search(r"[\r\n。！？!?]", old):
            continue
        # A fuzzy deletion must not turn a bare name into a model number or
        # change a version. Only explicitly listed aliases can omit the digit.
        if _digits(key) != _digits(wanted) and not any(
                key == _key(alias) for alias in parse_hotwords(vocabulary)[target][0]):
            continue
        if target not in selected:
            if len(selected) == _MAX_TERMS or len("，".join([*selected, target]).encode()) > _MAX_HINT_BYTES:
                continue
            selected.append(target)
        used[start:end] = b"\1" * (end - start)
        spans.append((start, end, target))
    if not spans:
        return None
    return Recheck(text, tuple(sorted(spans)), "可能出现的热词：" + "，".join(selected))
