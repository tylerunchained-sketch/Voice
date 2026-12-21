"""Common keyword boundaries for opt-in context sources."""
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
