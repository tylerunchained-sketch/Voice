"""Local, optional corrections for a finished dictation. No window or device access."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PureWindowsPath
import re
from unicodedata import category, normalize


_CONVERSIONS = {
    "": "保留原文",
    "s2t": "简体 → 繁体",
    "s2tw": "简体 → 台湾正体",
    "s2twp": "简体 → 台湾正体和词汇",
    "s2hk": "简体 → 香港繁体",
    "t2s": "繁体 → 简体",
    "tw2s": "台湾正体 → 简体",
    "tw2sp": "台湾正体和词汇 → 简体",
    "hk2s": "香港繁体 → 简体",
    "t2tw": "繁体 → 台湾正体",
    "t2hk": "繁体 → 香港繁体",
}
_UNIT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[a-zA-Z]+|\d+")
_TONE = re.compile(r"([a-zv]+)([1-5])")
_INITIAL = re.compile(r"^(?:zh|ch|sh|[bpmfdtnlgkhjqxrzcswy])")
_DEFAULT_THRESHOLD = 0.85
_DEFAULT_LENGTH = 10


def fields():
    return [
        dict(key="conversion", type="choice", label="简繁转换",
             choices=[(label, key) for key, label in _CONVERSIONS.items()], default=""),
        dict(key="hotwords", type="text", label="听写热词（每行一个）",
             hint="填写期望的写法，也可写成 目标词|别名 ~~~ 排除词。留空关闭。"),
        dict(key="hot_threshold", type="float", label="热词匹配阈值", min=0, max=1,
             default=_DEFAULT_THRESHOLD, step=0.01, decimals=2,
             hint="数值越高越严格，1 仅匹配相同读音和声调或相同写法。"),
        dict(key="punctuation", label="可去掉的末尾标点", placeholder="例如 。！？",
             hint="只去掉最后一个指定字符。留空保留标点。"),
        dict(key="max_units", type="int", label="去标点的长度上限（0 不限）",
             min=0, max=2147483647, default=_DEFAULT_LENGTH,
             hint="一个汉字、一个英文单词、一串数字各算一个单位。"),
        dict(key="strip_apps", type="text", label="忽略长度上限的应用（每行一个进程名）",
             hint="例如 Editor.exe。只影响上方指定的标点。"),
        dict(key="rules", type="text", label="正则替换（每行一条）",
             hint=r"按行依次替换，例如 毫秒 = ms。可用 \1 引用分组，用 \s 插入空格。"),
    ]


def _lines(value):
    for number, raw in enumerate(value.splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            yield number, line


def _replacement(match):
    token = match.group()
    if token == r"\s":
        return " "
    if token == "$$":
        return "$"
    if token.startswith("$"):
        return rf"\g<{token[1:]}>"
    return token


@lru_cache(maxsize=1)
def _rules(value):
    result = []
    for number, line in _lines(value):
        parts = re.split(r"\s+=\s*", line, maxsplit=1)
        if len(parts) != 2:
            raise ValueError(f"正则替换第 {number} 行应写成「模式 = 替换内容」，等号前需要空格")
        pattern, replacement = parts
        replacement = re.sub(r"\\\\|\\s|\$\$|\$\d+", _replacement, replacement)
        try:
            regex = re.compile(pattern)
            regex.sub(replacement, "")  # Check group references even when no input matches.
        except (re.error, IndexError, OverflowError, RecursionError) as error:
            raise ValueError(f"正则替换第 {number} 行无效，请检查表达式和分组引用") from error
        result.append((regex, replacement))
    return tuple(result)


@lru_cache(maxsize=2)
def parse_hotwords(value):
    entries = {}
    for number, line in _lines(value):
        terms, _, blocked = line.partition("~~~")
        target, *aliases = (part.strip() for part in terms.split("|"))
        if not target:
            raise ValueError(f"听写热词第 {number} 行缺少目标词，请把期望的写法放在最前面")
        blocked = tuple(word.strip().casefold() for word in blocked.split("|") if word.strip())
        entries[target] = (tuple(dict.fromkeys([target, *filter(None, aliases)])), blocked)
    return entries


def validate(options):
    """Check all user-entered rules before accepting changes. Do not load dictionaries here."""
    if not isinstance(options, dict):
        raise ValueError("听写文字设置应为一组配置项")
    for key, title in (("conversion", "简繁转换"), ("hotwords", "热词"), ("punctuation", "末尾标点"),
                       ("strip_apps", "应用名称"), ("rules", "正则替换")):
        if not isinstance(options.get(key, ""), str):
            raise ValueError(f"{title}应为文字")
    if options.get("conversion", "") not in _CONVERSIONS:
        raise ValueError("请选择有效的简繁转换方式")
    threshold = options.get("hot_threshold", _DEFAULT_THRESHOLD)
    if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
        raise ValueError("热词匹配阈值应在 0 到 1 之间")
    limit = options.get("max_units", _DEFAULT_LENGTH)
    if type(limit) is not int or limit < 0:
        raise ValueError("去标点的长度上限应为非负整数")
    parse_hotwords(options.get("hotwords", ""))
    _rules(options.get("rules", ""))


@lru_cache(maxsize=1)
def _converter(mode):
    try:
        from opencc import OpenCC
    except ImportError as error:
        raise ValueError("简繁转换需要 opencc-python-reimplemented，请安装依赖或关闭转换") from error
    return OpenCC(mode)


@dataclass(frozen=True, slots=True)
class _Sound:
    letter: str
    reading: str
    family: str
    initial: str = ""
    final: str = ""


@lru_cache(maxsize=512)
def _syllable(base):
    """Keep just syllable components, never the utterance or the original letter."""
    match = _INITIAL.match(base)
    initial = match[0] if match else ""
    family = re.sub(r"^([zcs])h", r"\1", base)
    family = re.sub(r"^l", "n", family)
    family = re.sub(r"^h", "f", family)
    family = re.sub(r"([aei]n)g$", r"\1", family)
    return family, initial, base[len(initial):]


def _sounds(text):
    """Keep original character positions while folding case, spaces and similar Mandarin sounds."""
    try:
        from pypinyin import Style, lazy_pinyin
    except ImportError as error:
        raise ValueError("听写热词需要 pypinyin，请安装依赖或清空热词") from error
    readings = lazy_pinyin(text, style=Style.TONE3, neutral_tone_with_five=True, errors=list)
    if len(readings) != len(text):
        raise ValueError("热词拼音与原文无法对齐，请检查 pypinyin 版本")
    for pos, (char, reading) in enumerate(zip(text, readings)):
        if char.isspace():
            continue
        letter = normalize("NFKC", char).casefold()
        tone = _TONE.fullmatch(reading)
        if tone:
            # Keep tone separately for scoring. Group common initial and nasal-final confusions.
            yield pos, _Sound(letter, reading, *_syllable(tone[1]))
        else:
            yield pos, _Sound(letter, "", "=" + letter)


@lru_cache(maxsize=2)
def _vocabulary(value):
    groups = defaultdict(list)
    for order, (target, (aliases, blocked)) in enumerate(parse_hotwords(value).items()):
        for alias in aliases:
            word = tuple(sound for _, sound in _sounds(alias))
            marks = frozenset(sound.letter for sound in word if not sound.letter.isalnum())
            groups[marks].append((order, target, word, blocked))
    return groups


def warm_hotwords(value):
    """Load pinyin and populate the same index used by phonetic_matches."""
    _vocabulary(value)


def _distance(a, b, partial=False):
    # Hundredths of an edit. Exact spelling also covers polyphonic words in a new context.
    if a.letter == b.letter or (a.reading and a.reading == b.reading):
        return 0
    if a.family != b.family:
        if partial and a.reading and b.reading:
            # A shared initial or final can suggest a word for an acoustic
            # check. It is never sufficient for a direct text replacement.
            if (a.initial and a.initial == b.initial) or a.final == b.final:
                return 60
        return 100
    return 10 * (a.reading[-1] != b.reading[-1]) + 20 * (a.reading[:-1] != b.reading[:-1])


def _starts(word, positions, size, edits):
    # With d edits at least one of d+1 distinct positions must still match.
    if edits >= len(word):
        return range(size)
    anchors = []
    for i, sound in enumerate(word):
        hits = positions.get(sound.family, ())
        if sound.reading:
            hits = (*hits, *positions.get("=" + sound.letter, ()))
        anchors.append((len(hits), i, hits))
    starts = set()
    for _, index, hits in sorted(anchors)[:edits + 1]:
        for pos in hits:
            offset = pos - index
            starts.update(range(max(0, offset - edits), min(size, offset + edits + 1)))
    return starts


def _matches(word, source, start, budget, partial=False):
    length = len(word)
    edits = int(budget // 100)
    width = min(len(source) - start, length + edits)
    if width < length - edits:
        return
    if not edits:
        cost = 0
        for offset, wanted in enumerate(word):
            cost += _distance(wanted, source[start + offset], partial)
            if cost > budget:
                return
        yield start + length, cost
        return

    # Every insertion/deletion costs 100. Outside this diagonal band even
    # perfect substitutions cannot bring a prefix back within the budget.
    previous = list(range(0, (width + 1) * 100, 100))
    unreachable = (length + width + 1) * 100
    for i, wanted in enumerate(word, 1):
        row = [unreachable] * (width + 1)
        row[0] = 100 * i
        for j in range(max(1, i - edits), min(width, i + edits) + 1):
            row[j] = min(row[j - 1] + 100, previous[j] + 100,
                         previous[j - 1] + _distance(wanted, source[start + j - 1], partial))
        if min(row) > budget:
            return
        previous = row
    for count in range(max(1, length - edits), width + 1):
        if previous[count] <= budget and previous[count] < length * 100:
            yield start + count, previous[count]


def _blocked(text, start, stop, blocked, units):
    left, right = units
    begin = bisect_right(right, start)
    end = bisect_left(left, stop)
    if begin < end:
        start = left[max(0, begin - 5)]
        stop = right[min(len(right), end + 5) - 1]
    else:
        start, stop = max(0, start - 5), stop + 5
    context = text[start:stop].casefold()
    return any(term in context for term in blocked)


def _in_word(text, pos):
    return (0 < pos < len(text) and text[pos - 1].isascii() and text[pos - 1].isalnum()
            and text[pos].isascii() and text[pos].isalnum())


def _candidates(text, source, vocabulary, marks, threshold, acoustic):
    chars = []
    sounds = []
    positions = defaultdict(list)
    for pos, sound in source:
        # ASR can insert a comma inside a name. Keep explicit symbols in words such as C#.
        if category(text[pos]).startswith("P") and sound.letter not in marks:
            continue
        positions[sound.family].append(len(sounds))
        if sound.reading:
            positions["=" + sound.letter].append(len(sounds))
        chars.append(pos)
        sounds.append(sound)

    units = None
    for order, target, word, blocked in vocabulary:
        budget = (1 - threshold) * len(word) * 100 + 1e-8
        if acoustic and not any(s.reading for s in word):
            # Spelling distance is a poor pronunciation model for Latin text.
            # Use the listed forms, so that "code" doesn't suggest "Codex".
            budget = 0
        partial = acoustic and len(word) >= 3 and all(s.reading for s in word)
        # Partial substitutions break an exact anchor at less than one edit.
        for offset in _starts(word, positions, len(sounds), int(budget // (60 if partial else 100))):
            start = chars[offset]
            if _in_word(text, start) or (not text[start].isalnum() and sounds[offset] != word[0]):
                continue
            for end, cost in _matches(word, sounds, offset, budget, partial):
                stop = chars[end - 1] + 1
                if _in_word(text, stop) or (not text[stop - 1].isalnum() and sounds[end - 1] != word[-1]):
                    continue
                if blocked:
                    if units is None:
                        spans = [match.span() for match in _UNIT.finditer(text)]
                        units = ([a for a, _ in spans], [b for _, b in spans])
                    if _blocked(text, start, stop, blocked, units):
                        continue
                yield cost / len(word), start - stop, order, start, stop, target


def phonetic_matches(text, value, threshold, *, acoustic=False):
    """Yield original-text spans, best match first, without applying substitutions."""
    source = tuple(_sounds(text))
    # An entry containing punctuation must not change how another entry treats ASR commas.
    candidates = []
    for marks, vocabulary in _vocabulary(value).items():
        candidates.extend(_candidates(text, source, vocabulary, marks, threshold, acoustic))
    for _, _, _, start, stop, target in sorted(candidates):
        yield start, stop, target


def _correct(text, value, threshold):
    # Decide overlaps on the original text. A replacement never feeds another hotword.
    used = bytearray(len(text))
    accepted = []
    for start, stop, target in phonetic_matches(text, value, threshold):
        if not any(used[start:stop]):
            used[start:stop] = b"\1" * (stop - start)
            accepted.append((start, stop, target))
    parts = []
    cursor = 0
    for start, stop, target in sorted(accepted):
        parts.extend((text[cursor:start], target))
        cursor = stop
    return "".join([*parts, text[cursor:]])


def _application(name):
    return PureWindowsPath(name.strip()).name.casefold().removesuffix(".exe")


def _trim(text, options, process_name):
    punctuation = options.get("punctuation", "")
    end = len(text.removesuffix("\n").removesuffix("\r"))
    if end < 2 or text[end - 1] not in punctuation or text[end - 2] in "\r\n":
        return text
    limit = options.get("max_units", _DEFAULT_LENGTH)
    if limit and len(_UNIT.findall(text)) > limit:
        apps = re.split(r"[,，;；、\r\n]", options.get("strip_apps", ""))
        current = _application(process_name or "")
        if not current or not any(current == _application(app) for app in apps):
            return text
    return text[:end - 1] + text[end:]


def process(text: str, options: dict, process_name: str = "") -> str:
    """Apply locale conversion, vocabulary, trailing punctuation and regex rules, in order."""
    if not options:
        return text
    validate(options)
    if mode := options.get("conversion"):
        text = _converter(mode).convert(text)
    words = options.get("hotwords", "")
    if text and parse_hotwords(words):
        text = _correct(text, words, options.get("hot_threshold", _DEFAULT_THRESHOLD))
    if text and options.get("punctuation"):
        text = _trim(text, options, process_name)
    if text:
        for pattern, replacement in _rules(options.get("rules", "")):
            text = pattern.sub(replacement, text)
    return text
