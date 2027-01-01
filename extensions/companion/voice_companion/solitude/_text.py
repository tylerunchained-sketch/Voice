"""Solitude-specific checks for contact, reflection and autonomous searches."""
import re
import unicodedata

from ..browser_text import planned_term as _public_term, title_preview
from ..memory.topic_match import matches, normalize, topic_query


_NO_RECALL = re.compile(
    r"(?:(?<!特)别|勿|不(?:必|要|用|想|准|许|得|再|能|可以|允许|希望|需要|让)|无需|禁止|避免)[^，,。！？;；\n]{0,12}"
    r"(?:提|回忆|查|搜|调取|回想|召回|想起|聊|谈|讨论|翻出|"
    r"(?:读|用|参考).{0,6}(?:记忆|旧资料|聊天历史))|"
    r"不(?:提|查|搜|聊|谈|回忆|讨论|调取|召回)|不是(?!问)|并非(?!问)|(?:已经不|不再)(?:喜欢|偏爱|爱)|不想(?:说|听)|没(?:有)?说过|"
    r"\b(?:stop|quit|avoid) (?:talking about|bringing up|mentioning|discussing|recalling|reminding)\b|"
    r"\b(?:do not|don['’]?t|never|avoid|no need to|please not to)\b.{0,24}"
    r"\b(?:mention|recall|retrieve|look up|bring(?:ing)? up|talk(?:ing)? about|discuss|search|remind|remember)\w*\b|"
    r"\b(?:not (?:to )?(?:mention|recall|retrieve|discuss|use|search)|no longer)\b", re.I)


def recall_query(text):
    # A mixed request may contain both allowed and declined topics. Do not
    # pass the original sentence to a literal selector in that case.
    # The negative syllable inside a yes/no question is not a refusal.
    intent = re.sub(r"是不是|能不能|可不可以", "能否", normalize(text))
    if _NO_RECALL.search(intent):
        return ""
    return text


def planned_term(term):
    # Autonomous searches have stricter limits than a direct public request.
    return _public_term(term) and not _PERSONAL.search(unicodedata.normalize("NFKC", term))


_PERSONAL = re.compile(
    r"我(?:的|家|住|叫|就读|在读|就职)(?:姓名|学校|大学|地址|账号|电话|邮箱|住址|邮编|生日|密码|位置|附近)|"
    r"(?<!\w)my\s+(?:password|address|login|phone|email|account|school)\b|(?:\d[ -]?){8}", re.I)


def clean_title(value):
    if not isinstance(value, str):
        return ""
    value = "".join(c for c in value if unicodedata.category(c) != "Cf").strip()
    if not value.isprintable() or re.search(r"https?://|www\.|@|[\w.-]+\.(?:com|net|cn)/",
                                          unicodedata.normalize("NFKC", value), re.I):
        return ""
    return title_preview(value)


def note(value):
    """Optional notes are independent of other fields and are never commands."""
    if not isinstance(value, str):
        return ""
    return "\n".join(line.strip() for line in value.strip().splitlines() if line.strip().isprintable())


def keywords(raw):
    if isinstance(raw, str):
        raw = re.split("[,，、]", raw)
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(
        value.strip() for value in raw
        if isinstance(value, str) and value.strip() and value.strip().isprintable()
        and not re.search(r"[@<>|\x60\\\[\]/]|https?:|www\.", normalize(value))
    ))
