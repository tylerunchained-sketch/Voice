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
