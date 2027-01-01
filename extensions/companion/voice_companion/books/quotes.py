"""Locate a quotation from the current user's message without returning later prose."""
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import time

from . import files


BOOK_TYPES = frozenset((".txt", ".md", ".markdown", ".epub"))
SEARCH_SECONDS = 18
SEARCH_BYTES = 6 * files.LIMIT
_QUOTED = re.compile(r'“([^”\n]+)”|「([^」\n]+)」|『([^』\n]+)』|"([^"\n]+)"|‘([^’\n]+)’')
_SPOKEN = re.compile(
    r"(?:我(?:刚刚|刚才|刚|现在|已经)?读到|原文(?:是|写道)|书[里中上](?:写着|写道|说|提到))"
    r"(?:的是|了)?[，,:： ]*(?:《[^》]+》(?:[里中]的?)?[，,:： ]*)?"
    r"(?:这(?:一)?(?:句话|句|段话|段)[，,:： ]+)?"
    r"([^。？！!?\n]+)")
_QUESTION = re.compile(
    r"[，,\s]+(?=(?:[这那](?:一段|段|句话|句|里)?(?:怎么|是什|有什|为什|啥意思)|"
    r"怎么|为什么|你觉得|你怎么|能不能|帮我|什么意思))")


def _outside_quote(query):
    text = _QUOTED.sub("原句", query)
    if text == query and (spoken := _SPOKEN.search(query)):
        text = text[:spoken.start(1)] + re.sub("不是|并非", "原句", spoken[1]) + text[spoken.end(1):]
    return text


def allowed(question):
    """Respect a direct refusal, leaving quoted negatives and unrelated clauses alone."""
    return isinstance(question, str) and bool(question.strip()) and not re.search(
        r"(?:(?<!特)别|不要|不用|不许|禁止|不想|无需|不准|避免|不必|不可以)[^。！？,，；;]{0,12}"
        r"(?:查|(?<!漏)看(?!剧透\s*[,，;；])|搜|读|调取|翻|打开|访问|用书库)|"
        r"不(?:读|查|看|用)书|(?:只|仅)(?:凭|按|用)(?:印象|记忆|我说的)|"
        r"\b(?:don['’]?t|do not|never|avoid|without)\b"
        r"(?:(?:\s+(?:ever|even|please))?\s*[,，][^,，;；.!?。！？\n]{1,30}[,，])?"
        r"[^,，;；.!?。！？\n]{0,30}"
        r"\b(?:(?:read|open|consult|look|search|use)\w*|"
        r"check(?:ing)?\s+(?:(?:the|my|your|this|that|our|a)\s+)?"
        r"(?:books?|library|pages?|chapters?|textbook|novel|pdf)\b)",
        _outside_quote(question), re.I)


def quotation(query):
    if len(query) > 1500:
        return None
    titles = set(re.findall("《([^》]+)》", _QUOTED.sub("", query)))
    if len(titles) > 1:
        return None
    title = next(iter(titles), None)
    matches = list(_QUOTED.finditer(query))
    spoken = _SPOKEN.search(query)
    if matches:
        if spoken and spoken.start(1) < matches[0].start():
            return None
        if any(query[a.end():b.start()].strip(" \t，,、。") for a, b in zip(matches, matches[1:])):
            # The reader may be asking about a word inside the first quotation.
            # Two different passages cannot establish a single reading position.
            if not all(m[m.lastindex] in matches[0][matches[0].lastindex] for m in matches[1:]):
                return None
            matches = matches[:1]
        quote = "".join(m[m.lastindex] for m in matches)
    elif spoken:
        quote = _QUESTION.split(spoken[1], maxsplit=1)[0]
        if re.match(r"第?\s*[\d一二三四五六七八九十百千零〇两]+\s*[页章回节卷]了?(?:$|[，,])", quote):
            return None
    else:
        return None
    if not title and not spoken and sum(c.isalnum() for c in quote.casefold()) < 8:
        return None
    return quote, title


def _candidates(root, title):
    def selected(name):
        return (Path(name).suffix.lower() in BOOK_TYPES
                and (title is None or title.casefold() in name.casefold()))

    return list(files.inventory(root, select=selected))


def lookup(root, quote, title=None, *, active):
    """Return an entry and its excerpt only after a complete, unique match."""
    if not isinstance(quote, str) or not 1 <= len(quote) <= 400:
        return None
    key = "".join(c for c in quote.casefold() if c.isalnum())
    if len(key) < 2 or (title is not None and (
            not isinstance(title, str) or not title.strip() or len(title) > 256)):
        return None
    deadline = time.monotonic() + SEARCH_SECONDS
    remaining = SEARCH_BYTES
    hit = None
    try:
        candidates = _candidates(root, title)
        versions = {}
        for entry in candidates:
            if not active() or time.monotonic() >= deadline:
                return None
            raw = entry.read()
            remaining -= len(raw)
            timeout = min(3, deadline - time.monotonic())
            if remaining < 0 or timeout <= 0 or not active():
                return None
            versions[entry] = sha256(raw).hexdigest()
            excerpt = files.parse(entry, raw, {"action": "quote", "key": key}, timeout=timeout)
            if excerpt is None or excerpt == {"unsupported": True}:
                continue
            if not isinstance(excerpt, str) or not excerpt or hit:
                return None
            hit = entry, excerpt
        # A new or changed non-hit can also invalidate uniqueness.
        if hit and active() and candidates == _candidates(root, title) and all(
                active() and time.monotonic() < deadline and entry.current(digest)
                for entry, digest in versions.items()):
            return hit
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return None
