"""Common keyword boundaries for opt-in context sources."""
import re
import unicodedata


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def topic_query(value):
    # A suffix cut may turn "cart" into "art", including after NFKC expansion.
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    query = normalize(value)
    return query if len(query) <= 4096 else ""


def _word_at(text, index):
    # NFKC and casefold can leave marks on a base letter (e.g. İ -> i + dot).
    # Use the base on both sides of a proposed break, including a term ending
    # in a mark. A variation selector on a Han character stays non-Latin.
    while index >= 0 and unicodedata.category(text[index]).startswith("M"):
        index -= 1
    if index < 0:
        return False
    char = text[index]
    return (char == "_" or char.isdecimal()
            or (char.isalpha() and unicodedata.name(char, "").startswith("LATIN ")))


def _inside_word(text, offset):
    return 0 < offset < len(text) and _word_at(text, offset - 1) and _word_at(text, offset)


def matches(term, query):
    if not term or term not in query:
        return False
    # Keep Han/Latin adjacency, including "看café吧", without treating
    # letters with diacritics as separators inside a Latin word.
    start = query.find(term)
    while start >= 0:
        end = start + len(term)
        if not _inside_word(query, start) and not _inside_word(query, end):
            return True
        start = query.find(term, start + 1)
    return False


_NO_RECALL = re.compile(
    r"(?:(?<!特)别|勿|不|无需|禁止|避免)[^，,。！？;；\n]{0,12}(?:提|回忆|查|搜|调取|回想|召回|想起|聊|谈|讨论|翻出|"
    r"(?:读|用|参考).{0,6}(?:记忆|旧资料|聊天历史))|"
    r"不是(?!问)|并非(?!问)|(?:已经不|不再)(?:喜欢|偏爱|爱)|不想(?:说|听)|没(?:有)?说过|"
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


def title_preview(value):
    """Keep distinguishing suffixes such as episode numbers in unusually long titles."""
    return value if len(value) <= 512 else value[:320] + "…" + value[-191:]


# Validate the normalized spelling but submit the original spelling.
_PUNCTUATION = """ ·.+#:-_'"‘’“”«»′?!¿¡,;()[]&—–、。「」『』《》【】"""


def valid_query(term):
    if not isinstance(term, str) or not 1 <= len(term) <= 512 or term.strip() != term:
        return False
    text = unicodedata.normalize("NFKC", term)
    # Preserve decimals, ellipses and sentence endings without admitting
    # domain names. Only the check uses this normalization, never the request.
    words = re.sub(r"(?<=[0-9])\.(?=[0-9])|\.{2,}|\.(?= |$)", " ", text)
    return (any(c.isalnum() for c in text)
            and all(c in _PUNCTUATION or unicodedata.category(c)[0] in "LMN" for c in text)
            and "." not in words and not re.search(r"(?<=[a-zA-Z0-9])。(?=[a-zA-Z0-9])", words))


_NAMED = {site: re.compile(pattern, re.I) for site, pattern in {
    "bilibili": r"[b哔]\s*站|哔哩哔哩|bilibili",
    "xiaohongshu": r"小红书|rednote|xiaohongshu",
    "reddit": r"红迪|reddit",
    "youtube": r"youtube|油管",
    "x": r"推特|推文|twitter|(?<![a-z0-9])x(?:上|平台|站)|(?:去|在|用|上) *x(?=[^a-z0-9]|$)",
}.items()}

# “特别” is emphasis, while “推特别去…” ends a site name before a refusal.
_REFUSE = r"(?:(?<!特)|(?<=推特))别(?!人)"
_SITE_NAME = "|".join(pattern.pattern for pattern in _NAMED.values())
_DENY = re.compile(
    r"(?:(?:不要|不用|无需|不必|不准|(?<!能)不能|" + _REFUSE + r"|禁止|不想|不去|不许|避免|不允许|不需要|不再|不让|不希望)[^。！？\n]{0,18}|不)"
    r"(?:查|找|搜|看|浏览|上网|联网|打开|访问|用|哔哩|" + _SITE_NAME + r"|(?<![a-z0-9])x(?![a-z0-9]))|"
    r"仅(?:用|限)公开|只(?:用|查|看)公开|离线回答|别记|不要记|撤回【|更正【|记住【|"
    r"\b(?:without|do not|don['’]?t|never|no)\b.{0,25}\b(?:browse|search|look up|internet|web|online|use)\b", re.I)
_ASSIGNMENT = re.compile(
    r"(?:账号|住址|地址|电话|邮箱|姓名|生日|验证码|登录码|密码|密钥|\b(?:password|token|cookie|secret)\b)"
    r"\s*(?:[:：]|(?:是|为)(?!什么|怎么|怎样|如何)|\s+[a-z0-9-]*\d[a-z0-9-]*|\d{4,})", re.I)


def planned_term(term):
    if not valid_query(term):
        return False
    term = unicodedata.normalize("NFKC", term)
    return (not _DENY.search(term) and not _PERSONAL.search(term) and not _ASSIGNMENT.search(term)
            and not re.search(r"[0-9]{6}|[a-z0-9-]{24}", term, re.I)
            and (any(c.isalpha() for c in term) or term.isdecimal() and len(term) <= 4))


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
