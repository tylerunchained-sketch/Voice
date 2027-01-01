"""Text shared by the planner and both readers. No browser dependencies."""
import re
import unicodedata


def title_preview(value):
    """Keep distinguishing suffixes such as episode numbers in unusually long titles."""
    return value if len(value) <= 512 else value[:320] + "…" + value[-191:]


# Keep in sync with validQuery in browser_text.mjs. A question or a quoted
# title is ordinary search text. The caller still checks what may be shared.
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


SITE_PATTERNS = {site: re.compile(pattern, re.I) for site, pattern in {
    "bilibili": r"[b哔]\s*站|哔哩哔哩|bilibili",
    "xiaohongshu": r"小红书|rednote|xiaohongshu",
    "reddit": r"红迪|reddit",
    "youtube": r"youtube|油管",
    "x": r"推特|推文|twitter|(?<![a-z0-9])x(?:上|平台|站)|(?:去|在|用|上) *x(?=[^a-z0-9]|$)",
}.items()}

# “特别” is emphasis, while “推特别去…” ends a site name before a refusal.
REFUSE = r"(?:(?<!特)|(?<=推特))别(?!人)"
_SITE_NAME = "|".join(pattern.pattern for pattern in SITE_PATTERNS.values())
DENIED_SEARCH = re.compile(
    r"(?:(?:不要|不用|无需|不必|不准|(?<!能)不能|" + REFUSE + r"|禁止|不想|不去|不许|避免|不允许|不需要|不再|不让|不希望)[^。！？\n]{0,18}|不)"
    r"(?:查|找|搜|看|浏览|上网|联网|打开|访问|用|哔哩|" + _SITE_NAME + r"|(?<![a-z0-9])x(?![a-z0-9]))|"
    r"仅(?:用|限)公开|只(?:用|查|看)公开|离线回答|别记|不要记|撤回【|更正【|记住【|"
    r"\b(?:without|do not|don['’]?t|never|no)\b.{0,25}\b(?:browse|search|look up|internet|web|online|use)\b", re.I)

# This topic is selected before the reader sees a single page. Never give
# a page the same exception when it suggests a different search.
_ASSIGNMENT = re.compile(
    r"(?:账号|住址|地址|电话|邮箱|姓名|生日|验证码|登录码|密码|密钥|\b(?:password|token|cookie|secret)\b)"
    r"\s*(?:[:：]|(?:是|为)(?!什么|怎么|怎样|如何)|\s+[a-z0-9-]*\d[a-z0-9-]*|\d{4,})", re.I)


def planned_term(term):
    if not valid_query(term):
        return False
    term = unicodedata.normalize("NFKC", term)
    return (not DENIED_SEARCH.search(term) and not _ASSIGNMENT.search(term)
            and not re.search(r"[0-9]{6}|[a-z0-9-]{24}", term, re.I)
            and (any(c.isalpha() for c in term) or term.isdecimal() and len(term) <= 4))
