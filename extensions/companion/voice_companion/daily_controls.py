"""Host-only commands. Input is one fresh owner utterance, never a model prompt."""
from .clock import time_label, zone
from dataclasses import dataclass
from datetime import datetime, timedelta, time, UTC
import json
import re


@dataclass(frozen=True)
class Command:
    kind: str
    value: str = ""
    label: str = ""


_PREFIX = r"(?:请|麻烦)?(?:你)?(?:帮我|给我)?"
_GAME_NAME = r"游戏(?:陪玩)?模式"
_GAME_START = r"(?:开启|打开|进入|启动)"
_GAME_STOP = r"(?:关闭|退出|结束|停止|关掉)"
_INTERVAL_TARGET = r"(?:(?:游戏(?:陪玩)?模式|游戏|屏幕陪看(?:模式)?|主屏(?:幕)?|陪看)(?:的)?)?"
_INTERVAL_KIND = r"(?:(?:最大|最短|批量)?(?:发送|发图|推送|同步|截图|截屏|抓帧|采样)(?:的)?(?:间隔|频率|周期))"
_INTERVAL_VERB = r"(?:调整|调|改|设|设置|换)(?:成|为|到)?"
_INTERVAL_VALUE = (
    r"(?:(?:[1-9][0-9]{0,2}|[一两二三四五六七八九]?十[一二三四五六七八九]?|[一两二三四五六七八九]|半)"
    r"\s*(?:秒钟?|分钟?|s|sec|secs|seconds?|min|mins|minutes?)"
    r"|(?:[1-9]|[一两二三四五六七八九])分钟?(?:半|(?:[1-5]?[0-9]|[一两二三四五六七八九]?十[一二三四五六七八九]?|[一两二三四五六七八九])秒?))"
)
_INTERVAL_CMD = re.compile(
    _PREFIX + rf"(?:把)?(?P<target>{_INTERVAL_TARGET})(?P<kind>{_INTERVAL_KIND})"
    rf"{_INTERVAL_VERB}\s*(?P<value>{_INTERVAL_VALUE})(?:一次|一张|一轮|吧)?",
    re.I,
)
# A bare mode name, spoken clarification or question can only ask for status.
_GAME_STATUS = re.compile(
    rf"(?:你)?(?:现在)?(?:已经)?(?:"
    rf"(?:把)?{_GAME_NAME}(?:{_GAME_START}|{_GAME_STOP}|开着|开|在运行|的状态)?"
    rf"|(?:有没有|是否|是不是|怎么|如何)?{_GAME_START}(?:了)?{_GAME_NAME}"
    rf"|(?:在|是){_GAME_NAME})"
    rf"(?:了)?(?:吗|没有|没|呢)?[?？。]?"
    rf"(?:[，, ]*(?:就是|我是说|我说的是)[，, ]*(?:陪[，, ]*)?{_GAME_NAME}[?？。]?)?")
_GLANCE = re.compile(_PREFIX + r"(?:再|只|就)?(?:看一眼|瞄一眼|看一下)[，, ]*"
                     r"(?:我(?:的)?)?(?:现在的)?(?:主屏幕?|屏幕)吧?[？?]?", re.I)
# Only a standalone imperative can provide a frame without a model tool call.
_SNAPSHOT = re.compile(
    r"(?:(?:好的?|行)[，,。 ]*)?(?:现在[，, ]*)?" + _PREFIX + r"(?:现在)?(?:再|只|就)?"
    r"(?:截(?:一张|张|个|一下)?(?:图|屏)(?:一下)?|截(?:一张|张)(?:主屏幕?|屏幕)(?:截图|图)?|"
    r"(?:看一眼|看一下|看看|看下|瞄一眼)(?:我(?:的)?)?(?:现在的|当前的?)?(?:画面|主屏幕?|屏幕))(?:吧)?")
_VIEW = re.compile(_PREFIX + r"(?:看一下|看一眼|看看|看下|截一下|截一张)(?:我(?:的)?)?(?:现在的)?"
                   r"(主屏幕?|屏幕|当前窗口|游戏窗口|前台窗口)(?:[，,]?(陪我玩(?:游戏)?|帮我看看怎么打))?(?:吧)?")
_CONTEXT = r"(?:这(?:道|个|项|次)?(?:题|问题|任务|项目|工作|分析)(?:很|比较|有点|挺|太|非常)?(?:难|复杂|简单|费脑|重要)[，,]\s*)?"
_CHANGE = re.compile(_CONTEXT + _PREFIX +
                     r"(?:把)?(?:模型|思考等级|推理强度)?(?:切换|切|换|改|调)(?:成|为|到|回)?\s*"
                     r"(高思考|中等?思考|低思考|深度思考|高|中|低|high|medium|low|"
                     r"(?:gpt[- ]?6\.3[- ]?)?astra|gpt[- ]?6\.2[- ]?(?:astra|sol)|sol)(?:模式)?(?:吧)?", re.I)
_LEVELS = {"高思考": "high", "中思考": "medium", "中等思考": "medium", "低思考": "low",
           "深度思考": "high", "高": "high", "中": "medium", "低": "low"}
_LABEL = r"[\u4e00-\u9fffA-Za-z0-9][\u4e00-\u9fffA-Za-z0-9 ]{0,79}"
_QUERY = re.compile(_PREFIX + r"(?=查一下|看看|查询|列出|告诉我|我的|我?(?:今天|明天|后天|所有|全部|还有(?:哪些|什么)|有(?:哪些|什么))|"
                    r"(?:提醒|日程)(?:有哪些|是什么|有吗|吗))"
                    r"(?:查一下|看看|查询|列出|告诉我)?(?:我)?(今天|明天|后天)?"
                    r"(?:我)?(?:有(?:哪些|什么)|的|所有|全部|还有(?:哪些|什么))?(?:日程|提醒)(?:有哪些|是什么|有吗|吗)?[？?]?")
_CANCEL = re.compile(_PREFIX + rf"取消(?:提醒\s*#?([1-9][0-9]{{0,8}})|({_LABEL}?)的?提醒)")
_UNSPECIFIED = re.compile(r"(?:[这那](?:一?[个条]|些)?|我|全部|所有)?的?")
_NUM = r"(?:[0-9]{1,2}|[零一两二三四五六七八九十]{1,3})"
_EVERY = ("每天", "每日", "每晚", "每早")
_DAY = r"(?:今天|明天|后天|今晚|明晚|明早|" + "|".join(_EVERY) + r")"
_CLOCK = rf"(?:凌晨|早上|上午|中午|下午|晚上)?{_NUM}(?:点(?:半|一刻|三刻|{_NUM}分?)?|[:：][0-5][0-9])"
_DURATION = rf"(?:[1-9][0-9]{{0,3}}|{_NUM})分钟|(?:半个?|{_NUM}个?半?)小时"
_ADD = re.compile(_PREFIX + rf"({_DAY}{_CLOCK}|(?:{_DURATION})(?:之)?后)"
                  rf"[，, ]*(?:记得)?提醒我[，, ]*({_LABEL})")
_INTENT = re.compile(_PREFIX + rf"(?P<when>(?:{_DAY}|(?:{_DURATION})(?:之)?后)"
                     r"(?:凌晨|早上|上午|中午|下午|晚上)?[0-9零一两二三四五六七八九十点半分刻:： ，,]*)?"
                     r"(?:(?P<remind>(?:记得)?提醒我)|取消.{0,24}提醒|设置.{0,8}闹钟)")
_RECALL_QUESTION = re.compile(r".+(?:叫什么(?:名字)?|是什么|是哪(?:个|本|部)|在哪[里儿]|是谁)(?:来着)?[？?]?")
_REPORTED_REMINDER = re.compile(r"(?:的)?(?:朋友|同事|同学|家人|老师|妈妈|爸爸).+了[啊呢哦]?")
# A free-form item must not consume a question, reported speech or a second
# request. ASR can omit punctuation, so check the words even on a full match.
_INDIRECT = re.compile(
    r"吗|呢|么|是不是|能不能|可不可以|行不行|好不好|要不要|如何|怎么|谁|哪[个天里]|为何|"
    r"这句|那句|这段|那段|意思|例子|例如|示例|举例|引用|转述|翻译|复述|假如|如果|假设|"
    r"测试|演示|疑问|反问|陈述句|祈使句|例句|语句|句子|只是|而已|模拟|开玩笑|"
    r"说的|说过|说要|(?:他|她|人|朋友|同事|同学|家人|老师|妈妈|爸爸)说|让我|叫我|"
    r"别|不|取消|还是|改成|或|提醒|然后|顺便|同时|再帮|切换|思考等级")


def _specific_name(name, reason=""):
    return (isinstance(name, str) and re.fullmatch(_LABEL, name)
            and not _UNSPECIFIED.fullmatch(name.replace(" ", ""))
            and not _INDIRECT.search(name + reason))


def _cancel_by_name(name, reason=""):
    name = name.strip()
    if _specific_name(name, reason):
        return Command("cancel", name)
    return Command("clarify")


def parse_direct(raw, *, screen_watch=False, discord_voice=False, aliases=(), watching=False):
    if not isinstance(raw, str) or not raw.isprintable() or len(raw) > 150:
        return
    text = raw.strip().removesuffix("。").strip()
    called = False
    for name in sorted(filter(None, aliases), key=len, reverse=True):
        if text[:len(name)].casefold() == name.casefold():
            called = True
            text = text[len(name):].lstrip("，, ")
            break
    if called and screen_watch and re.fullmatch(r"看看我的屏幕[！!]?", text):
        return Command("screen_mode", label="single_when_disabled")
    if text.endswith(("!", "！")):
        text = text[:-1]
    if not discord_voice and (match := re.fullmatch(r"撤回回忆\s*([MD][1-9][0-9]{0,17})", text)):
        return Command("hide_memory", match[1])
    if re.fullmatch(_PREFIX + r"(?:新开|重开|开启新)(?:一段|一个)?(?:干净的|新的)?(?:对话|会话)", text):
        return Command("reset")
    if m := re.fullmatch(_PREFIX + r"(?:切换到|切到|切回)(技术讨论|技术频道|读书频道|读书|日常聊天)(?:吧)?", text):
        return Command("profile", ("engineering" if m[1].startswith("技术") else
                                   "reading" if m[1].startswith("读书") else "casual"), m[1])
    if re.fullmatch(_PREFIX + r"(?:开启|打开|启动)屏幕陪看(?:模式)?", text):
        return Command("screen_mode")
    if re.fullmatch(_PREFIX + r"(?:续看|继续陪看|续看一小时|屏幕陪看续一小时)", text):
        return Command("renew_screen")
    if re.fullmatch(r"(?:现在)?(?:屏幕陪看(?:模式)?(?:还(?:剩|有)(?:多久|几分钟|多少分钟)|开了吗|还开着吗|状态)|还在看我的屏幕吗)[？?]?", text):
        return Command("screen_status")
    if discord_voice and _GLANCE.fullmatch(text):
        return Command("view", "full")
    if m := _VIEW.fullmatch(text):
        return Command("view", "window" if m[1].endswith("窗口") else "full", m[2] or "")
    if text not in ("截图", "截屏") and _SNAPSHOT.fullmatch(text):
        return Command("view", "primary")
    if re.fullmatch(_PREFIX + r"陪我玩(?:游戏)?[，,]?(?:看一下|看看|看下)(?:当前|游戏)窗口", text):
        return Command("view", "window", "陪我玩游戏")
    if re.fullmatch(_PREFIX + r"陪我(?:一起)?玩(?:游戏)?", text):
        return Command("play")
    if m := re.fullmatch(_PREFIX + rf"(?:我要)?(?:{_GAME_START}(?:一下)?{_GAME_NAME}|把{_GAME_NAME}{_GAME_START})"
                         r"(?:[，, ]?(?:([1-9][0-9]?|[一两二三四五六七八九]?十[一二三四五六七八九]?|"
                         r"[一两二三四五六七八九])分钟|([一1半]个?小时)))?(?:吧)?", text):
        minutes = _number(m[1]) if m[1] else (30 if m[2] and m[2].startswith("半") else 60 if m[2] else 0)
        return Command("game_mode", str(minutes)) if minutes <= 60 else None
    if m := re.fullmatch(r"主动陪玩当前窗口([1-9]|10|[一两二三四五六七八九十])分钟", text):
        return Command("active_game", str(_number(m[1])))
    if m := re.fullmatch(_PREFIX + r"(?:(陪我(?:一起)?玩游戏)[，,])?跟随(?:这个|当前|游戏)窗口([1-9]|10|[一两二三四五六七八九十])分钟", text):
        return Command("follow", str(_number(m[2])), m[1] or "")
    if re.fullmatch(_PREFIX + r"(?:再看一眼|再看看)(?:刚才的|这个)游戏窗口", text):
        return Command("again")
    if watching and re.fullmatch(r"(?:(?:好的?|行了)[，, ]*)?" + _PREFIX +
                                 r"(?:先)?(?:不用看了|别看了|(?:不要|别|不用|停止)(?:再)?截[图屏]了?)(?:吧)?", text):
        return Command("stop")
    if m := re.fullmatch(r"(?:(?:好的?|行了)[，, ]*)?" + _PREFIX + rf"(?:先)?(?:停止跟随|结束陪玩|别看了|停止陪玩|{_GAME_STOP}(?:屏幕)?陪看(?:模式)?|"
                         rf"(?:别|不要|停止)看(?:我的)?屏幕(?:了)?|{_GAME_STOP}{_GAME_NAME}|"
                         rf"把{_GAME_NAME}{_GAME_STOP})(?:吧)?(?:[，, ]+谢谢(?:你)?)?"
                         r"(?:[，,。]\s*(.+))?", text):
        return Command("stop", label=m[1] or "")
    if _GAME_STATUS.fullmatch(text):
        # "现在打开游戏模式" also matches the legacy status grammar. Let the
        # voice model decide instead of forcing a status check or starting here.
        if discord_voice and re.fullmatch(
                rf"(?:你)?(?:现在)?(?:{_GAME_START}{_GAME_NAME}|(?:把)?{_GAME_NAME}{_GAME_START})", text):
            return
        return Command("game_status")
    if m := _INTERVAL_CMD.fullmatch(text):
        seconds = _seconds(m["value"])
        if seconds is not None:
            raw_target = m["target"] or ""
            target = ("game" if "游戏" in raw_target else
                      "screen" if ("屏幕" in raw_target or "主屏" in raw_target) else "current")
            is_send = any(word in m["kind"] for word in ("发送", "发图", "推送", "同步"))
            payload = dict(target=target, capture_seconds=0 if is_send else seconds,
                           send_seconds=seconds if is_send else 0)
            return Command("view_interval", json.dumps(payload, ensure_ascii=False))
    if m := re.fullmatch(_CONTEXT + _PREFIX + r"(?:把)?(?:思考等级|推理强度)调(高|低)(?:一点|一级|一档)(?:吧)?", text):
        return Command("relative", m[1])
    if re.fullmatch(_PREFIX + r"(?:切换|切|换|改)(?:成|为|到|回)?\s*(?:neon|gemini|agy|Claude)(?:吧)?", text, re.I):
        return Command("unsupported")
    if m := _CHANGE.fullmatch(text):
        target = m[1].casefold()
        if target in ("高", "中", "低", "low", "medium", "high") and not re.search(r"思考等级|推理强度", text):
            return
        level = _LEVELS.get(target, target)
        if level in ("low", "medium", "high"):
            if "模型" not in text:
                return Command("effort", level)
        elif not re.search("思考等级|推理强度", text):
            model = ("gpt-6.2-sol" if target.endswith("sol") else
                     "gpt-6.2-astra" if "6.2" in target else "gpt-6.3-astra")
            return Command("model", model)
    if m := _QUERY.fullmatch(text):
        return Command("query", m[1] or "")
    if m := re.fullmatch(r"我?(今天|明天|后天)有什么事(?:情)?要做(?:来着)?[？?]?", text):
        return Command("query", m[1])
    if m := re.fullmatch(rf"(?:那个|这个)?({_LABEL}?)的提醒取消吧(?:[，,]我(?:今天|昨天|刚刚)?已经([\u4e00-\u9fff]{{1,12}})了)?", text):
        return _cancel_by_name(m[1], m[2] or "")
    if m := _CANCEL.fullmatch(text):
        if m[1]:
            return Command("cancel_id", m[1])
        return _cancel_by_name(m[2])
    intent = _INTENT.match(text)
    if intent and intent["remind"]:
        rest = text[intent.end():].strip()
        if (_REPORTED_REMINDER.fullmatch(rest)
                or not intent["when"] and (_RECALL_QUESTION.fullmatch(rest)
                    or re.search(r"(?:怎么做|怎么写|是多少|为什么|怎么算|怎么读|[?？])$", rest))):
            return
    if m := _ADD.fullmatch(text):
        if not _INDIRECT.search(m[2].removeprefix("别忘了")) and m[2] != "别忘了":
            return Command("add", m[1], m[2].strip())
    if intent:
        return Command("clarify")


def _number(value):
    if value.isdecimal():
        return int(value)
    chars = "零一二三四五六七八九"
    value = value.replace("两", "二")
    if len(value) == 1 and value in chars:
        return chars.index(value)
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        a, b = value.split("十")
        return (chars.index(a) if a else 1)*10 + (chars.index(b) if b else 0)
    raise ValueError


def _seconds(raw):
    text = raw.strip().casefold().replace(" ", "")
    if m := re.fullmatch(r"([1-9]|[一两二三四五六七八九])分钟?(半|[1-5]?[0-9]|[一两二三四五六七八九]?十[一二三四五六七八九]?|[一两二三四五六七八九])秒?", text):
        try:
            mins = _number(m[1])
            extra = 30 if m[2] == "半" else _number(m[2])
            return mins * 60 + extra
        except ValueError:
            return None
    if m := re.fullmatch(r"(半|[1-9][0-9]{0,2}|[一两二三四五六七八九]?十[一二三四五六七八九]?|[一两二三四五六七八九])(秒钟?|分钟?|s|sec|secs|seconds?|min|mins|minutes?)", text):
        try:
            unit = m[2]
            if unit.startswith(("分", "min")):
                return 30 if m[1] == "半" else _number(m[1]) * 60
            return None if m[1] == "半" else _number(m[1])
        except ValueError:
            return None
    return None


def _due(value, now):
    if value.endswith("后"):
        span = value[:-1].removesuffix("之")
        if span.endswith("分钟"):
            minutes = _number(span[:-2])
        else:
            hours = span[:-2].replace("个", "")
            minutes = 60 * _number(hours.removesuffix("半") or "0") + (30 if hours.endswith("半") else 0)
        if minutes <= 0:
            raise ValueError
        return now.astimezone(UTC) + timedelta(minutes=minutes)
    repeat = value.startswith(_EVERY)
    day = 0 if repeat else {"今天": 0, "今晚": 0, "明天": 1, "明晚": 1, "明早": 1, "后天": 2}[value[:2]]
    part, hour, minute = re.fullmatch(rf"(凌晨|早上|上午|中午|下午|晚上)?({_NUM})(?:点|[:：])(半|一刻|三刻|{_NUM})?分?",
                                      value[2:]).groups()
    if value[:2] in ("今晚", "明晚", "明早", "每晚", "每早"):
        if part:
            raise ValueError
        part = "上午" if value[1] == "早" else "晚上"
    h = _number(hour)
    if part in ("下午", "晚上", "中午"):
        if not 1 <= h <= 12 or part == "中午" and h not in (12, 1) or part == "晚上" and h == 12:
            raise ValueError
        h = h % 12 + 12
    elif part and h >= 12 or not part and 1 <= h <= 12 and ":" not in value and "：" not in value:
        raise ValueError
    minutes = {"半": 30, "一刻": 15, "三刻": 45}.get(minute)
    local = datetime.combine(now.date() + timedelta(days=day),
                             time(h, minutes if minutes is not None else _number(minute or "0")), now.tzinfo)
    if repeat and local <= now:
        local += timedelta(days=1)
    if local.utcoffset() != local.replace(fold=1).utcoffset() or local <= now:
        raise ValueError
    return local.astimezone(UTC)


def handle_reminder(command, scheduler, profile):
    """Private to this profile. No model-generated operations or global cancellation."""
    if command.kind == "clarify" or (command.kind == "cancel" and not _specific_name(command.value)):
        return "请单独说清提醒时间和内容，取消时请提供唯一名称或编号。"
    tz = zone()
    now = datetime.fromtimestamp(scheduler._clock(), UTC)
    local = now.astimezone(tz)
    pending = [item for item in scheduler.store.pending() if item.profile_id == profile]
    if command.kind == "query":
        offset = {"今天": 0, "明天": 1, "后天": 2}.get(command.value)
        rows = []
        day = None if offset is None else local.date() + timedelta(days=offset)
        for item in pending:
            if due := item.occurrence(day):
                label = item.text if re.fullmatch(_LABEL, item.text) else "请在面板核对内容"
                rows.append(f"#{item.id} {due:%m月%d日 %H:%M} {label}" + ("（每天）" if item.repeat else ""))
        return f"{time_label()}，待响提醒：" + "。".join(rows) if rows else "这个范围内没有待响提醒。"
    if command.kind == "add":
        try:
            due = _due(command.value, local)
        except ValueError:
            return f"请确认{time_label()}的日期和时段，例如明晚七点。"
        op = dict(action="add", at=due.isoformat(), text=command.label, _direct=True)
        if command.value.startswith(_EVERY):
            op["repeat"] = "daily"
        result, = scheduler.apply(profile, [op])
        matches = [item for item in scheduler.store.pending() if item.profile_id == profile
                   and item.text == command.label and int(item.due_at // 60) == int(due.timestamp() // 60)]
        if result.ok and len(matches) == 1 and matches[0].repeat == op.get("repeat"):
            repeat = "（每天）" if matches[0].repeat else ""
            return f"已核对提醒 #{matches[0].id}{repeat}，{time_label()} {due.astimezone(tz):%m月%d日 %H:%M}，{command.label}。"
        if result.ok and len(matches) == 1 and matches[0].repeat:
            return f"已有同一时间的每日提醒 #{matches[0].id}，未另设一次性提醒。"
    elif command.kind in ("cancel", "cancel_id"):
        candidates = [item for item in pending if
                      (str(item.id) if command.kind == "cancel_id" else item.text) == command.value]
        if command.kind == "cancel" and len(candidates) != 1:
            possible = [f"#{item.id}" for item in pending if command.value in item.text]
            if possible:
                return "请确认具体编号后再取消，可能匹配 " + "、".join(possible) + "。"
        if len(candidates) != 1:
            return "没有唯一匹配的提醒，请核对编号。"
        rid = candidates[0].id
        if candidates[0].repeat and command.kind != "cancel_id":
            return "这是重复提醒，请用编号明确取消。"
        result, = scheduler.apply(profile, [dict(action="cancel", id=rid, _direct=True)])
        if result.ok and scheduler.store.cancelled(profile, rid):
            return f"已核对，提醒 #{rid} 已取消。"
    return "提醒操作未能核实，请先查询提醒。"
