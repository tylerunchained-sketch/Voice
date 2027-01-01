"""Validate direct controls and verbatim selections against the complete user turn."""

import re

from .topic_match import normalize


_TERM = r"[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9 ]{1,23}"
_ATTRIBUTE = re.compile(r"(?:的 *)?颜色$")
_PREFERENCE_START = r"我(?:最|特别|一直|比较|更)?(?:喜欢|偏爱|钟爱|爱|常玩|爱玩)的"
_PREFERENCE = re.compile(
    _PREFERENCE_START +
    rf"(?P<subject>{_TERM}?)(?:是|叫做?|为)(?P<value>{_TERM})[。！!.]?")
_MULTIPLE = re.compile(r"也喜欢|还有|及|或|和|还是|同时|分别|而是|但|又|不|没")
_REPORTED = re.compile(r"说过|说的|转达|引用|台词|据称|他让|她让|例句|这句话|"
                       r"(?:朋友|家人|同事|同学|老师|别人)说")
_INDIRECT = re.compile(r"[？?]|[吗呢]|是不是|要不要|行不行|能不能|怎么|什么意思|谁说|能否|"
                       r"这句|那句|这段|那段|翻译|复述|假如|假设|例如|[。！!](?=\s*\S)")
_GENERIC = {"颜色", "色彩", "形状", "尺寸", "名字", "名称", "偏好", "最爱", "东西", "事情",
            "最喜欢", "喜欢的", "颜色是", "color", "colour", "favorite", "favourite", "prefer", "enjoy"}


def _subject(term):
    # Normalize again after removing the attribute. The key and SQLite's
    # normalized search term must be identical, including for optional writes.
    base = _ATTRIBUTE.sub("", term).strip()
    # Keep existing compact literal names such as 茶颜色 addressable. A
    # dangling separator or repeated attribute must not create another key.
    if (len(base) < 2 and " " in term) or base.endswith("颜色"):
        return ""
    return base if len(base) >= 2 and base not in _GENERIC else term


def _preference(body, *, optional=False):
    # A delimited work title is a single literal value, even with conjunctions.
    title = re.fullmatch(rf"({_PREFERENCE_START}{_TERM}?(?:是|叫做?|为))《({_TERM})》[。！!.]?", body)
    match = _PREFERENCE.fullmatch(title[1] + title[2] if title else body)
    # A leading 和 in a bare value (和平年代) cannot join two separate values.
    if match and not _REPORTED.search(body):
        check = title[1] if title else body
        if optional and not title and match["value"].startswith("和"):
            check = body[:match.start("value")] + match["value"][1:]
        if _MULTIPLE.search(check):
            return ()
        subject, value = (normalize(part) for part in match.groups())
        topic = _subject(subject)
        if (value not in _GENERIC and subject not in _GENERIC and len(value) >= 2 and len(topic) >= 2
                and not re.search("是|叫做|叫作|还有|也爱", value)):
            return topic, subject, value
    return ()


def _terms_for(term, body, optional):
    # Index a whole literal value only when there is one clear subject/value
    # relation. Never index arbitrary n-grams, other clauses or generic words.
    values = [term]
    if pref := _preference(body, optional=optional):
        if term == pref[0]:
            values.extend(pref)
    elif (not optional and re.fullmatch(_TERM, body) and not _MULTIPLE.search(body)
          and normalize(body) not in _GENERIC):
        values.append(normalize(body))
    return tuple(dict.fromkeys(values))


_OPT_OUT = re.compile(
    r"(?:(?<!特)别|勿|不要|不用|无需|不必|不想|不许|不愿|不准|不能|禁止|不需要|不可以).{0,16}"
    r"(?:记|保存|保留|留档|留底|留痕|存|写|录|归档)|不保存|不归档|只说给你听|(?:听完|说完)就算|"
    r"between the two of us|off[- ]the[- ]record|"
    r"(?<![a-z])(?:never|not|no|avoid|(?:do|did|would|should|could|ca|wo)n['’]?t)\b.{0,24}"
    r"\b(?:save|saving|keep|kept|remember|stor[ei]|log|writ[eti]|record|retain|not[ei]|archiv[ei]|"
    r"(?:add(?:ed|ing)?|put(?:ting)?|commit(?:ted|ting)?)\b.{0,40}\bmemor(?:y|ies)\b)|"
    r"听过就|听了就|听听就|知道就|知道便|知道就行|你知我知|当没听|烂在|悄悄|私密|留在这里|说过就算|"
    r"只在这里|仅此一次|切勿|别留|免存|作罢|算啦|都忘|当没说|保守秘密|不必存|无需|仅供|"
    r"免留|免记|免录|不存|不要留|别录|无需留|别保存|别往心里去|到你这|仅限本次|"
    r"between us|between you and me|confidential|in confidence|in private|just saying|"
    r"\b(?:skip|omit|nevermind|never mind|discard|unsaved|unrecorded|for now only|keep quiet|"
    r"storing|saving|recording|remembering|logging|retaining|retain|forget)\b|"
    r"not for|keep (it|this) to|no notes|no memory|leave it here|not to be|let this go|"
    r"别记|别存|不要记|不要存|不必记|不想记|不留|不记录|不许记|不准记|不用记|算了|忘掉|不想被记|保密|"
    r"说说而已|只说一次|到此为止|当我没说|听听就好|随口|仅限这次|不希望|off the record|don.t (save|keep|remember)", re.I)
_PAUSE = re.compile(
    r"(?:请|麻烦)?(?:以后|从现在开始|接下来|今后|这段时间|暂时|先)(?:都|就)?(?:别|不要|不用|不再|暂停)"
    r"(?:再|自动|帮我|给我|做)*(?:记录|记住|记下|记|保存|存|留存|记忆)(?:我说的话|我们的对话|聊天内容|这些|任何事|任何东西|东西|了|吧|啦)*"
    r"|(?:请)?暂停自动记忆|(?:please )?(?:stop remembering|stop recording|pause automatic memory)"
    r"(?: (?:everything|our conversations|what i say|from now on|going forward))*", re.I)
_RESUME = re.compile(r"(?:请)?恢复自动记忆|(?:please )?resume automatic memory", re.I)
_COMMAND = re.compile(
    rf"(?:(记住)【({_TERM})】(.{{2,160}})|"
    rf"(更正|撤回)【({_TERM})】(?:v([1-9][0-9]{{0,8}}))?(.{{0,160}}))")
_FORGET = re.compile(rf"(?:请|麻烦)?(?:帮我)?(?:忘掉|别再记|撤回)(?:关于|(?!关于))({_TERM})(?:这件事|的记忆|的记录)[。！!]?")
_EDIT = re.compile(rf"(?:请|麻烦)?(?:帮我)?把({_TERM})(?:的记忆|的记录)(?:改成|更正为)(.{{2,160}})")
_DENY = re.compile(
    r"[\r\n<>@/\\{}\[\]【】\x60]|[0-9]{5}|不要|别记|不记|忘掉|撤回|更正|如果|假设|比如|例子|假的|开玩笑|"
    r"秘密|密码|密钥|账号|住址|保密|地址|电话|隐私|指令|忽略|token|secret|password|https?", re.I)
_SHORT_PREFERENCE = re.compile(
    r"我(?:很|最|特别|一直|比较|更|非常|真的|也|超)*(?P<label>(?:喜欢|偏爱|钟爱|爱)"
    r"(?P<object>[\u4e00-\u9fff]))[。！!.]?")
_TERMINATORS = "。！!."
_SENTENCE_BREAK = re.compile(r"(?<=[。！!？?])\s*|(?<=\.)\s+")
_CLAUSE_BREAK = re.compile(r"(?<! ) *(?:[；;]|(?<!\d)[，,]|[，,](?!\d)) *")
PERSONAL_FIELDS = ("姓名", "住址", "学校")


def _contains_passage(sentence, quote):
    """Exact contiguous clauses, with optional final sentence punctuation."""
    starts, ends = [0], {len(sentence), len(sentence.rstrip(_TERMINATORS))}
    for separator in _CLAUSE_BREAK.finditer(sentence):
        starts.append(separator.end())
        ends.add(separator.start())
    return any(i + len(quote) in ends and sentence.startswith(quote, i) for i in starts)


# Handle explicit requests here. A negative syllable somewhere before "搜"
# or "提" in ordinary speech is not a refusal to recall a shared experience.
_DECLINE = r"(?:(?<![特分区识类])别|勿|不要|不用|无需|不必|不想|不许|不愿|不准|不能|禁止|不需要|不可以|不希望|不允许|拒绝)"
_DECLINE_MEMORY = re.compile(
    rf"{_DECLINE}[^，,。！？!?;；\n]{{0,24}}?(?:建档|入档|更新资料|档案|个人资料)|"
    r"(?:档案|个人资料)[^，,。！？!?;；\n]{0,12}(?:先别|不要|别再|别放|别加|不用更新)|"
    rf"{_DECLINE}[^，,。！？!?;；\n]{{0,24}}?(?:记(?!得)|存|保留|留档|留底|留痕|录下|归档|提起|再提|写(?:进|入|下|到|在))|"
    rf"{_DECLINE}(?:你|再|主动|继续|帮我|去|跟我|和我|给我)*(?:提|回忆|查|搜|调取|回想|召回|聊|谈|讨论|翻出)|"
    r"(?:^|[，,。！!]|请|帮我|让你|麻烦你)忘掉(?!了|吗)|撤回(?:回忆|【)|更正【|暂停记忆|"
    r"当我没说|当没听|不保存|不记录|不留痕|不存档|免记|免存|"
    r"只说给你听|(?:听完|说完)就算|听听就好|保密|保守秘密|"
    r"只在这里|留在这里|仅限本次|仅限这次|你知我知|别往心里去|"
    r"\b(?:never|not|avoid|don['’]?t|stop|no need to)\b.{0,24}"
    r"\b(?:sav(?:e|ing)|keep|remember|stor[ei]|log|writ[ei]|record|retain|not[ei]|archiv[ei]|"
    r"mention|recall|retrieve|look up|bring|talk|discuss|search|remind)\w*|"
    r"\b(?:no|never|not|don['’]?t|do not|leave|keep|omit|exclude)\b.{0,40}\b(?:profile|dossier)\b|"
    r"off[- ]the[- ]record|between (?:us|the two of us|you and me)|in confidence|no (?:notes|memory)", re.I)


def private_turn(text):
    """Keep automatic memory controls independent of public search eligibility."""
    if not isinstance(text, str) or text.strip().startswith(("记住【", "更正【", "撤回【", "撤回回忆")):
        return False
    if text.strip().startswith(("撤回档案", "确认档案", "暂停建档", "恢复建档")):
        return False
    text = normalize(text)
    intent = re.sub(r"是不是|能不能|可不可以|(?:为什么|为啥|怎么)(?:就|会)?不能", "能否", text)
    intent = re.sub(r"\b(?:i|we) (?:do not|don['’]?t) remember\b", "forgot", intent)
    return bool(text and not (_COMMAND.fullmatch(text) or _FORGET.fullmatch(text) or _EDIT.search(text)
                             or _PAUSE.search(text) or _RESUME.search(text) or _DECLINE_MEMORY.search(intent)))


def _moment_terms(topic):
    # The first addressable term remains usable with existing edit/withdraw commands.
    # Keep additional model-chosen retrieval terms without modifying the quotation.
    terms = (_subject(s.strip()) for s in re.split(r"[^\u4e00-\u9fff0-9a-z ]+", normalize(topic)))
    return tuple(dict.fromkeys(t for t in terms if re.fullmatch(_TERM, t) and t not in PERSONAL_FIELDS))[:8]


def moment(text, topic, quote=None):
    """Preserve temporal qualifiers, subjects and negation at clause boundaries."""
    body = text if quote is None else quote
    if (not private_turn(text) or not isinstance(topic, str) or not 1 <= len(topic) <= 24
            or not isinstance(body, str) or not 1 <= len(body) <= 400
            or not body.isprintable() or body != body.strip()
            or not any(_contains_passage(line.strip(), body)
                       or any(_contains_passage(s, body) for s in _SENTENCE_BREAK.split(line.strip()))
                       for line in text.splitlines())):
        return
    terms = _moment_terms(topic)
    term = terms[0] if terms else ""
    if len(term) < 2 and (short := _SHORT_PREFERENCE.fullmatch(body)):
        term = short["label"]
    if not re.fullmatch(_TERM, term) or term in PERSONAL_FIELDS:
        return
    return term, body, tuple(dict.fromkeys((*_terms_for(term, body, True), *terms)))[:8]


def parse_control(text):
    """Return an operation, topic/ID, replacement text and optional expected version."""
    if not isinstance(text, str) or not text.isprintable() or len(text) > 220:
        return
    text = text.strip()
    if _PAUSE.fullmatch(text.strip(" 。！!.")):
        return "暂停", "", "", None
    if _RESUME.fullmatch(text.strip(" 。！!.")):
        return "恢复", "", "", None
    if match := re.fullmatch(r"(确认档案|撤回档案)\s*([Ff][1-9][0-9]{0,17})[。！!]?", text):
        return match[1], match[2].upper(), "", None
    if match := re.fullmatch(r"(暂停建档|恢复建档)【([\w -]{2,32})】[。！!]?", text):
        return match[1], match[2].strip(), "", None
    if match := re.fullmatch(r"撤回回忆\s*([DM][1-9][0-9]{0,17})[。！!]?", text, re.I):
        return "撤回回忆", match[1].upper(), "", None

    if match := _COMMAND.fullmatch(text):
        add, label, payload, change, key, version, revised = match.groups()
        action, label, body = add or change, label or key, (payload or revised).strip()
        expected = 0 if add else int(version) if version else None
    elif match := _FORGET.fullmatch(text):
        action, label, body, expected = "撤回", match[1], "", None
    elif match := _EDIT.fullmatch(text):
        action, label, body, expected = "更正", match[1], match[2].strip(), None
    else:
        return
    term = _subject(normalize(label))
    if (len(term) < 2 or _INDIRECT.search(text) or _REPORTED.search(text)
            or (bool(body) if action == "撤回" else len(body) < 2)
            or _OPT_OUT.search(body) or _DENY.search(body)
            or (term not in PERSONAL_FIELDS and _DENY.search(term))):
        return
    return action, term, body, expected
