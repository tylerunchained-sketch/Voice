"""Check proposed profile entries against the speaker's entire original turn."""

import re

from .daily_memory import private_turn
from .facts import slot
from .topic_match import matches, normalize


_LIMITS = dict(topic=(2, 32), category=(2, 18), kind=(1, 10), value=(1, 100), quote=(1, 400), change=(1, 7))
VALUE_TYPES = ("common", "name", "uncertain")
VALUE_GUIDE = ("语音提议可加 value_type，普通描述用 common，专名用 name，不确定用 uncertain。"
               "例如音乐流派是普通描述，歌手和作品名是专名。")


def proposal_shape(fact, *, sourced=False):
    """Old threads may omit the semantic hint. Never infer it from the user's vocabulary."""
    required = _LIMITS.keys() | {"source"} if sourced else _LIMITS.keys()
    return (type(fact) is dict and fact.keys() - {"value_type"} == required
            and ("value_type" not in fact or fact["value_type"] in VALUE_TYPES))


_PRIVATE = re.compile(
    r"姓名|真名|我叫|名叫|名字|我姓|住址|地址|门牌|邮编|学校|校名|小学|中学|高中|大学|学院|就读|"
    r"电话|手机|联系方式|邮箱|微信|账号|帐号|密码|口令|密钥|令牌|验证码|凭据|秘密|隐私|身份证|"
    r"护照|证件|驾照|社保|银行|银行卡|信用卡|收入|工资|病史|诊断|病历|确诊|宗教|政治|性取向|"
    r"小区|公寓|单元|号楼|(?:街|路|巷|弄|大道|楼|栋).{0,12}(?:号|楼|栋|室)|[零〇一二两三四五六七八九十\d]+号(?:院|室)|"
    r"(?:住|居|搬到|家在)[^,。]{0,36}(?:街|路|巷|弄|大道|村|楼|栋|室)|[零〇一二两三四五六七八九]{7}|"
    r"\b(?:name|surname|address|postcode|zip code|school|university|college|phone|mobile|contact|"
    r"e-?mail|pass(?:word|code|port)|token|secret|api[ _-]?key|private key|credentials?|ssn|"
    r"id (?:card|number)|social security|account|credit card|bank|salary|diagnos\w*|religion)\b|"
    r"\b\d+[a-z]? [\w .'-]{1,60} (?:st|street|road|rd|ave|avenue|lane|ln|drive|way|blvd|close)\b|"
    r"\b[a-z]{1,2}\d[\da-z]? ?\d[a-z]{2}\b|\d(?:[\s().+-]*\d){5}|@|https?://", re.ASCII)
_INSTRUCTION = re.compile(
    r"[<>{}\[\]【】/\\\x60]|系统提示|指令|提示词|忽略|无视|覆盖|执行命令|写入|调用工具|"
    r"\b(?:system|assistant|developer|ignore|disregard|override|prompt|instructions?|execute)\b", re.ASCII)
_INDIRECT = re.compile(
    r"""[?吗“”「」『』"]|(?<!\w)['‘]|['’](?!\w)|是不是|会不会|能否|记得我|哪里|哪儿|"""
    r"例如|比如|比方|举例|举个|例子|例句|假如|假定|假设|如果|要是|就当|当作|假装|想象|"
    r"台词|转述|转发|引用|复述|翻译|角色|据说|听说|有人|说我|说过|告诉我|这句话|那句话|说[: ,]|"
    r"可能|也许|好像|大概|似乎|应该|猜|不确定|印象中|说不准|记不清|开玩笑|才怪|假的|虚构|"
    r"别当真|误会|作假|不对|不是真的|并非|不一定|不算|打算|准备|计划|希望|想要|以为|要我|让我|将来|以后|"
    r"\b(?:if|suppos\w*|example|imagine|pretend|hypothetical\w*|say|said|says|told|quote|translate|"
    r"maybe|perhaps|might|could|would|think|guess|probably|unsure|kidding|jok\w*|wish|hope|want|plan\w*)\b|e\.g\.")
_LIKES = r"喜欢|偏爱|热爱|钟情|偏好|热衷|爱(?!人|的)|\b(?:like|love|favo[u]?rite|prefer)\b"
_TEMPORARY = re.compile(rf"今天|今晚|刚才(?!说错)|这会儿|此刻|暂时|一时|心情|情绪|现在很(?!{_LIKES})|"
                        r"(?:正在|现在在|这会在|眼下|刚刚|我在)(?:听|吃|喝|看|读|玩|用|逛|唱|练|想|等|说)|"
                        r"\b(?:today|tonight|temporarily|feel(?:ing)?|right now|am (?:watching|listening|eating|"
                        r"drinking|playing|reading)|i['’]m (?:watching|listening|eating|drinking|playing|reading))\b")
_NEGATIVE = re.compile(r"不(?!过)|没|从未|无意|否认|讨厌|厌恶|反感|厌倦|避开|戒掉|受够|"
                       r"\b(?:no|not|never|neither|false|wrong|dont|isnt|hate|dislike|avoid|quit|despise)\b|n['’]t\b")
_HABIT = r"一直|平时|平常|经常|通常|习惯|总是|每[天晚周月年]"
_PREFERENCE = re.compile(rf"{_LIKES}|{_HABIT}|常听|常喝|感兴趣|支持|拥护|认同|赞成|"
                         r"\b(?:usually|always|often|habit|every)\b")
_PAST = re.compile(r"曾|以前|过去|从前|原来|小时候|儿时|童年|当年|之前|住过|"
                   r"\b(?:previous\w*|former\w*|past|childhood|used to|lived|liked|loved|grew up|was a kid)\b")
_BIRTH = re.compile(r"出生(?!日|年|时|月)|诞生地|birth ?place|(?:city|country|place) of birth|birth city")
_HOME = re.compile(r"现居|曾居|居住|住过|常住|住的城市|居所|居地|所在地|"
                   r"\b(?:(?:current|home|former|previous) city|residence|lives? in|location)\b")
_PROPER = re.compile(r"[\d零〇二两三四五六七八九十百千万亿《》]|城市|地区|地点|地名|国家|籍贯|家乡|长大|语言|人名|专名|作家|作者|歌手|"
                     r"导演|演员|乐队|电影|书名|游戏|品牌|公司|单位|[一壹](?:岁|年|月|日|次|个|只)")
_BREAK = re.compile(r"[,;:。!]|\.(?!\d)")
_SENTENCE = re.compile(r"[。！？!?\n]+|\.(?=\s|$)")
_FICTION = r"模仿|扮演|演戏|演示|对白|旁白|独白|自述|别人写的|[他她]写的|编的|瞎编|胡说|编造|试试你能不能记"
_FRAME = re.compile(
    r"举例|例子|例如|比如|比方|假设|假定|假如|假装|台词|转述|转发|引用|复述|翻译|说过|说[的道]?$|"
    rf"{_FICTION}|"
    r"开玩笑|虚构|假的|才怪|不是事实|记错|说错|^其实不|^并非|^不对|^不是|^撤回|^更正|"
    r"\b(?:example|suppose|imagine|pretend|quote|said|say|translate|kidding|joking|actually not|"
    r"role[ -]?play|made (?:it|that) up|fictional|take that back|not true)\b")
_CORRECTION = re.compile(r"(?:我)?(?:之前|刚才|上次|前面|以前)?(?:我)?(?:说错了?|记错了?|更正一下|纠正一下|更正)|"
                         r"correction|i (?:misspoke|was wrong|got (?:that|it) wrong)")
_CHANGE = re.compile(r"现在|如今|目前|最近改|搬(?:家|到|去|来)|改(?:成|为)|换(?:成|了)|"
                     r"\b(?:now|currently|moved to|switched to|changed to)\b")
# Ignore a restarted subject only when matching. Keep the entire spoken span as evidence.
_FILLER = re.compile(r"^(?:嗯|呃|啊|哦|哎|然后呢?|其实|你也?知道的|对了|那个|就是|我(?= *我)| )+(?=我)|^(?:i )+(?=i )")
_SELF_DESCRIPTION = re.compile(r"^我(?:自己|本人|现在|目前|其实|一直|也|还|就是)*是(?:个|一名|一个)?")
_DESCRIPTION_TOPIC = re.compile(r"身份|留学|职业|学业|行业|工作领域|教育经历|职业经历|态度|立场|观点|看法|自我描述")
_STANCE = re.compile(r"支持|拥护|赞同|赞成|反对|认同")
_OPINION = re.compile(r"态度|立场|观点|看法")
# Require the speaker to be the subject. Anything after a first-person
# possessive could be a different person, regardless of their title.
_PERSON = r"(?:我(?:自己|本人)?|本人)(?:现在|目前|如今|最近|以前|曾经?|小时候|之前|当年|后来)?"
_ACTIVITY = r"使用|用|养|学|练|收藏|收集"
_SELF = re.compile(rf"^(?:{_PERSON}(?:{_HABIT}|擅长|从事|是|有|会|常|来自|{_ACTIVITY})|"
                   r"我的(?:职业|工作|爱好|习惯|偏好|兴趣|母语|专长|最爱|专业|第一语言)是|i\b)")
_PREFACE = re.compile(rf"^(?:{_PERSON}(?:{_HABIT}|很|真的?|特别|比较|更|最|也|挺|非常|还|就|从小){{0,5}}"
                      r"|i (?:really |always |usually |also |now |currently |used to )*|my )$")
_OTHER_SUBJECT = re.compile(
    r"[我他她它]|是说|告诉|转告|(?:陪|替|帮).+|有(?:一?[个位]|几个)|"
    r"\b(?:he|she|they|who|whose|their|his|her|my\s+\w+)\b|['’]s\b")
_QUOTED = re.compile(r'“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|"[^"\n]*"')


def sensitive(text: str) -> bool:
    """Exclude the entire turn, including material outside the proposed quotation."""
    if not isinstance(text, str) or not private_turn(text):
        return True
    body = re.sub(r"(?<=[\u4e00-\u9fff]) +(?=[\u4e00-\u9fff])", "", normalize(text))
    return bool(not body.isprintable() or _PRIVATE.search(body) or _INSTRUCTION.search(body))


def _context(text, quote):
    """Do not allow a quote to cut off the start or end of a clause."""
    if not isinstance(text, str) or not isinstance(quote, str) or not quote or text.count(quote) != 1:
        return
    raw_before, _, raw_after = text.partition(quote)
    before, body, after = normalize(raw_before), normalize(quote), normalize(raw_after)
    boundary = ",;:。!.?"
    if (not body or before and before[-1] not in boundary and "\n" not in raw_before[-2:]
            or after and after[0] not in boundary and body[-1] not in boundary and "\n" not in raw_after[:2]
            or re.match(r"\.\d", after)):
        return
    return before, body


def complete_aside(text, fact):
    """Restore an omitted spoken lead-in only when the full missing prefix is harmless filler."""
    if not isinstance(fact, dict) or not isinstance(text, str):
        return fact
    quote = fact.get("quote")
    if not isinstance(quote, str) or not quote.startswith("我") or text.count(quote) != 1:
        return fact
    lead = re.split(r"[，,。！!？?；;：:\n]", text.partition(quote)[0])[-1].lstrip()
    if lead and (prefix := _FILLER.match(lead + quote)) and prefix.end() == len(lead):
        return {**fact, "quote": lead + quote}
    return fact


def _reviewable_description(scope, body, topic, value):
    """Loosely phrased identities and positions need owner verification, never automatic promotion."""
    if (not _DESCRIPTION_TOPIC.search(topic) or _BIRTH.search(topic) or _HOME.search(topic)
            or re.search(r"亲属|家人|性格|心理|人格|籍贯|地址|年龄|家乡", topic)
            or _FRAME.search(scope) or re.search(r"万一|别当真|说谎|说反了|成为|扮|装|假|误解|自称", scope)):
        return False
    # A descriptive noun in a separate clause does not introduce a hypothetical statement.
    if _INDIRECT.search(re.sub(r"的想象(?=[,。;!])", "", scope)):
        return False
    parts = [s.strip() for s in _BREAK.split(body) if s.strip()]
    if not parts:
        return False
    claim = _FILLER.sub("", parts[0])
    if not _SELF_DESCRIPTION.match(claim) or _TEMPORARY.search(claim) or _NEGATIVE.search(body):
        return False
    for part in _BREAK.split(scope):
        if _NEGATIVE.search(part) and not re.match(r"我(?:周围|周边|身边|附近|那里|这边)", part.strip()):
            return False
    if _OPINION.search(topic):
        return bool((marker := _STANCE.search(value)) and marker[0] in claim)
    return (len(value) >= 2 and claim.endswith(value) and not value.endswith("的")
            and not re.search(r"暂|曾经|过去|以前|小时候|小的时候|之前|当年", scope))


def _scope(text, quote):
    """Keep surrounding qualifiers, even when the model quotes just the middle of an example."""
    left, _, right = text.partition(quote)
    parts = _SENTENCE.split(left)
    # A quoted title in a different clause need not invalidate the speaker's
    # own statement. Never mask a quote spanning the proposed evidence.
    if any(re.search(r'[“”「」『』"]', _QUOTED.sub("", side)) for side in (left, right)):
        return ""
    start = _QUOTED.sub("", parts[-1])
    stop = _SENTENCE.search(right)
    end = "" if quote.endswith(("。", "！", "!", ".")) else right[:stop.end()] if stop else right
    scope = normalize(start + quote + _QUOTED.sub("", end))
    if len(parts) > 1:
        previous = normalize(parts[-2])
        if _FRAME.search(previous) and not _CORRECTION.fullmatch(previous):
            return ""
    next_sentence = normalize(_SENTENCE.split(right[len(end):].lstrip("。！？!?. \n"))[0])
    if _FRAME.search(next_sentence) or re.match(r"这是|刚才那句|刚才那段|我不确定|其实没|不是真的", next_sentence):
        return ""
    # If a quote crosses a sentence boundary, keep its full context. Quoted speech can span many sentences.
    if _FRAME.search(normalize(left)) and _INDIRECT.search(normalize(left)):
        return ""
    if re.search(_FICTION, scope):
        return ""
    return scope


def corrected(text, quote) -> bool:
    context = _context(text, quote)
    if not context:
        return False
    before, body = context
    prefix = _BREAK.split(before.rstrip(" ,:;。!."))[-1].strip()
    first = _BREAK.split(body, maxsplit=1)[0].strip()
    match = _CORRECTION.match(first)
    return bool(_CORRECTION.fullmatch(prefix) or match and first[match.end():].startswith("我")
                or _CORRECTION.fullmatch(first))


def changed(text, quote) -> bool:
    context = _context(text, quote)
    if not context:
        return False
    parts = [part.strip() for part in _BREAK.split(context[1]) if part.strip()]
    return len(parts) == 1 and bool(_CHANGE.search(parts[0]))


def _claim_matches(topic, claim, value):
    """Check who is speaking and bind commonly confused relations to the exact value."""
    if match := _CORRECTION.match(claim):
        claim = claim[match.end():]
    past = bool(_PAST.search(claim))
    claim = _FILLER.sub("", claim)
    claim = re.sub(r"^(?:嗯|其实|哦|对了|说起来|那个|啊|对|就是|以前|现在|小时候|曾经|之前|目前|平时|平常|通常| )+", "", claim)
    claim = claim.rstrip("啊呀啦哦呢")
    literal = re.escape(value)
    if _BIRTH.search(topic):
        return bool(re.fullmatch(
            rf"我(?:(?:是)?在{literal}出生的?|出生[于在]{literal}|的?出生地是{literal})|"
            rf"(?:i was born in|my birthplace is) {literal}", claim))
    if "籍贯" in topic or "祖籍" in topic:
        return bool(re.fullmatch(rf"我的?(?:籍贯|祖籍)是{literal}", claim))
    if "家乡自述" in topic:
        return bool(re.fullmatch(rf"我是{literal}人|我的?(?:家乡|老家)是{literal}", claim))
    if re.search(r"长大|成长地|成长城市|grew up|raised in", topic):
        return bool(re.fullmatch(rf"我(?:是|从小|是从小)?在{literal}长大(?:的)?|i (?:grew up|was raised) in {literal}",
                                 claim))
    if re.search(r"惯用手|写字用手|书写用手|handedness", topic):
        return bool(value in ("左手", "右手", "左撇子", "右撇子", "left-handed", "right-handed")
                    and re.fullmatch(rf"我(?:平时|一直|习惯|通常)*(?:是|用){literal}(?:写字|书写)?|i am {literal}", claim))
    if re.search(r"性格|人格|心理|personality", topic):
        return False
    if re.search(r"出生年|birth year|year of birth", topic):
        if not re.fullmatch(r"[\d零〇一二三四五六七八九]{4}年?", value):
            return False
        return bool(re.fullmatch(rf"我(?:是?{literal}年?出生的?|出生于{literal}年?)|i was born in {literal}", claim))
    if re.search(r"年龄|年纪|\bage\b", topic):
        if not re.fullmatch(r"[\d零一二两三四五六七八九十百]{1,5}岁?", value):
            return False
        return bool(re.fullmatch(rf"我(?:今年)?{literal}岁?了?|i am {literal}(?: years old)?", claim))
    if bool(_PAST.search(topic)) != past:
        return False
    if _HOME.search(topic):
        return bool(re.fullmatch(
            rf"我(?:以前|现在|目前|如今|之前|曾经?|小时候|一直|已经|最近|过去)*"
            rf"(?:(?:居?住在|常住|现居|搬到|搬到了|搬去|住过){literal}了?|"
            rf"在{literal}(?:定居了?|住过(?:[几\d一二两三四五六七八九十]+年)?))|"
            rf"(?:(?:now |currently )?i (?:now |currently )?(?:(?:live|lived|used to live) in|moved to)) "
            rf"{literal}(?: now)?", claim))
    if not matches(value, claim):
        return False
    # Anchor the predicate, not a list of relatives. In "我朋友喜欢…" and
    # "我知道她喜欢…" the preference belongs to somebody else.
    before, _, after = claim.partition(value)
    if _OTHER_SUBJECT.search(re.sub(r"[和跟与][^,。]{1,12}一起", "", before[1:])):
        return False
    if preference := re.search(_LIKES, before):
        rest = before[preference.end():]
        if (not _PREFACE.fullmatch(before[:preference.start()]) or re.search(_LIKES, rest)
                or rest.startswith("的") and "是" not in rest):
            return False
    elif re.fullmatch(r"(?:很|特别|非常)?感兴趣", after) and before.endswith("对"):
        return bool(_PREFACE.fullmatch(before[:-1]))
    elif not _SELF.match(claim) and not re.fullmatch(rf"{_PERSON}在[^的,。]{{1,12}}(?:{_ACTIVITY})", before):
        return False
    if _DESCRIPTION_TOPIC.search(topic):
        return bool(re.fullmatch(rf"(?:{_PERSON}(?:是(?:个|一名|一个)?|从事|当|做)|我的[^,。]{{1,12}}是|"
                                 rf"i am (?:an? )?|i work as (?:an? )?){literal}", claim))
    if not re.fullmatch(r"》?(?:了|的|的电影|的书|的音乐| every (?:day|morning|evening|night)| regularly)?", after):
        return False
    # For an open-ended preference the model chooses the description. A
    # single character still needs a boundary to avoid extracting 调 from 蓝调.
    return len(value) > 1 or bool(re.search(rf"(?:是|喜欢|爱|喝|听|吃|读|用|玩){literal}$", claim))


def _turn_matches(full, body, topic, value, correction):
    """Keep time, negation and correction cues attached to the claim they qualify."""
    clauses = [part.strip() for part in _BREAK.split(body) if value in part]
    if len(clauses) != 1:
        return False
    claim = clauses[0]
    prior, _, rest = full.partition(claim)
    if full.count(claim) != 1 or _NEGATIVE.search(claim) or _TEMPORARY.search(claim):
        return False
    if _BIRTH.search(topic) and re.search(r"出生|born|birthplace", prior + " " + rest):
        return False
    if _CORRECTION.search(full):
        if not correction or _CORRECTION.search(rest):
            return False
        prior = _CORRECTION.sub("", prior)
    if _PAST.search(prior) and not _CHANGE.search(claim):
        return False
    if _NEGATIVE.search(prior) or _TEMPORARY.search(prior):
        return False
    for tail in _BREAK.split(rest):
        tail = tail.strip()
        if not _NEGATIVE.search(tail):
            continue
        # The old value can be explicitly denied after a correction.
        if correction and re.fullmatch(r"(?:不是|not )[\w -]+", tail) and value not in tail:
            continue
        # Not living there does not contradict being born there.
        if _BIRTH.search(topic) and re.search(r"(?:我|小时候|从小|后来|i ).{0,48}(?:生活|住|长大|live|grow up)", tail):
            continue
        return False
    return _claim_matches(topic, claim, value)


def validate(text, fact, *, voice=False):
    """Return active, pending (needs independent confirmation), or None to discard."""
    if not proposal_shape(fact):
        return
    for name, (minimum, maximum) in _LIMITS.items():
        field = fact[name]
        if (type(field) is not str or not minimum <= len(field) <= maximum
                or not field.isprintable() or field != field.strip()):
            return
    if fact["kind"] not in ("fixed", "phase", "preference") or fact["change"] not in ("add", "update", "correct"):
        return
    topic, quote, value = fact["topic"], fact["quote"], fact["value"]
    if value not in quote or sensitive(text):
        return
    for label in (topic, fact["category"]):
        if sensitive(label) or not re.fullmatch(r"[\w -]+", label):
            return
    context = _context(text, quote)
    if not context:
        return
    body, topic = context[1], slot(topic)
    scope = _scope(text, quote)
    if not scope:
        return
    # Drop an independent follow-up question only after the evidence. Keep
    # uncertainty, negation, or a challenge to the statement in scope.
    if body in scope and scope.endswith("?"):
        earlier, sep, question = scope.rpartition(",")
        if (sep and body in earlier and re.match(r"(?:你|您|请|帮我|what |how |where )", question.strip())
                and not (_FRAME.search(question) or _NEGATIVE.search(question)
                         or re.search(r"真的吗|真的|确定|肯定|[对是]吗|记错|说错", question))):
            scope = earlier
    if fact["kind"] == "preference":
        # An explicitly negative preference can only go to the owner for
        # review, with the entire predicate (including the negative) intact.
        if (scope.strip("。!.") == body.strip("。!.") == "我" + normalize(value)
                and value.startswith("不") and not (_INDIRECT.search(scope) or _TEMPORARY.search(scope)
                or _FRAME.search(scope) or _NEGATIVE.search(value[1:]) or re.search(_LIKES, topic)
                or _BIRTH.search(topic) or _HOME.search(topic))):
            return "review"
        if not _PREFERENCE.search(body):
            return
    if (fact["kind"] == "phase" and re.search(r"想去|旅行愿望|旅游计划|想学的|学习愿望", topic)
            and not _FRAME.search(scope) and not _NEGATIVE.search(scope)
            and not _INDIRECT.search(scope.replace("以后我", "我").replace("一直想要", "一直想"))
            and not re.search(r"这[个里]|那[个里]|哪[个里]", value)):
        verb = "学" if "学" in topic else "去"
        if re.fullmatch(rf"(?:以后)?我(?:其实|一直|特别|真的|很|最|也)*想(?:要)?{verb}(?:的地方是)?"
                        rf"{re.escape(normalize(value))}[。!]?", body):
            return "review"
    if re.search(r"想(?:要)?(?:去|学)", body):
        return
    if _OPINION.search(topic):
        return "review" if _reviewable_description(scope, body, topic, normalize(value)) else None
    if _INDIRECT.search(scope) or not _turn_matches(scope, body, topic, normalize(value), corrected(text, quote)):
        return "review" if _reviewable_description(scope, body, topic, normalize(value)) else None
    # A model can flag a name even when neither the topic nor the transcript
    # says it is one. A common descriptor never overrides hard ASR checks.
    labels = topic + " " + normalize(fact["category"])
    if voice and (_BIRTH.search(topic) or _HOME.search(topic) or _PROPER.search(labels + " " + body)
                  or re.search(r"[A-Z]", value) or fact.get("value_type") in ("name", "uncertain")
                  or "听" in body and "value_type" not in fact):
        return "pending"
    return "active"
