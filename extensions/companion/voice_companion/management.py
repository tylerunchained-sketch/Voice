"""Local, explicit administration. No credentials, playback, login or direct send path."""
from .clock import localized, zone
from datetime import datetime
import time
from uuid import uuid4

from .view import request_stop, status as view_status
from .workspace import Account, Workspace, profile_workspace
from . import profile_admin


HELP = {
    "afterimage": "检测 Afterimage（action=detect），或用 action=works 只读列出作品。program、home 可选。",
    "init": "准备本机空白存储，返回状态和目录，再次运行保留现有内容。",
    "status": "查看角色、启用状态、书库路径和记忆开关。",
    "diary": "独处日记。day 可选，使用工作区当地日期 YYYY-MM-DD。",
    "memory": "本机查询。kind 可选 notes、dialogue、quotes、facts 或 experience，page 从 1 开始。",
    "profile": "已绑定桌面助手使用。提供 binding 和 action（summary、search、propose、correct、withdraw、export）。",
    "profile-admin": "本机核对个人档案。action 支持 search、confirm、withdraw、export 和 backfill（只生成待核实项）。",
    "memory-pause": "立即暂停自动记忆，现有资料保留。恢复请本人在日常文字频道单发「恢复自动记忆」。",
    "books": "书库和进度。query 可选，number 为首条序号，默认 1。",
    "read": "按书库接口读原文和继续阅读。参数同 read_book，会更新读书进度。",
    "drafts": "查看可以放弃的延迟草稿及编号。",
    "decline": "传入 drafts 中原样的 id 和 text。只放弃这一条，不会发送。",
    "reminders": "查看当前待响提醒和送达待核对项。",
    "add-reminder": "按 profile、text 和带时区的 ISO 日期时间 at 登记本地提醒。daily 可选，布尔值。连接后到点投递。",
    "cancel-reminder": "按已核对的 id 和 profile 取消本机待响提醒。",
    "hide": "按 id 隐藏一段独处经历，保留历史占用和投递记录。",
    "pause": "暂停后台探索、回顾及联系。保留正在进行的普通对话、读书和已有提醒。",
    "resume": "恢复后台资格，仍取决于各功能的单独开关。",
    "view": "查看当前陪看状态。不会截图。",
    "stop-view": "结束正在进行或等待确认的陪看。",
}


def lookup(ws, kind="notes", topic="", page=1):
    if kind == "facts":
        return profile_admin.view(ws, topic=topic, page=page)
    if not isinstance(topic, str) or type(page) is not int or page < 1:
        raise ValueError("请提供有效的检索词和页号。")
    if kind not in ("notes", "dialogue", "quotes", "experience"):
        raise ValueError("未知的查询类别。")
    if not ws.options["recall_enabled" if kind == "experience" else kind]:
        return dict(ok=False, message="该类资料已停用。", items=[])
    info = dict(audience=ws.audience, session=ws.session(ws.binding.daily), turn_id="local-" + uuid4().hex,
                role="daily")
    try:
        for _ in range(page):
            if kind == "quotes":
                result = ws.memory.tool("recall_context", dict(topic=topic, reread=True), **info)
            else:
                result = ws.memory.tool("life_memory", dict(action=kind, topic=topic), **info)
            if not result.get("items"):
                break
        return result
    finally:
        ws.memory.release(**info)


def reminders(ws):
    profiles = {ws.binding.slot(p): p for p in ws.binding.channels}
    rows = ws.journal.connection.execute("""
        SELECT id, profile_id, due_at, text, repeat, status, attempted_at FROM reminders
        WHERE status IN ('pending','uncertain') ORDER BY due_at
    """)
    result = []
    for rid, slot, due, text, repeat, state, attempt in rows:
        if slot not in profiles:
            continue
        label = "送达待核对" if state == "uncertain" or attempt else "待响"
        result.append(dict(id=rid, profile=profiles[slot], due=datetime.fromtimestamp(due, zone()).isoformat(),
                           text=text, daily=bool(repeat), status=label))
    unresolved = ws.journal.connection.execute("""
        SELECT a.reminder_id, a.due_at, r.profile_id FROM reminder_attempts a
        JOIN reminders r ON a.reminder_id=r.id WHERE a.state='uncertain' AND r.due_at!=a.due_at
    """)
    for rid, due, slot in unresolved:
        if slot in profiles:
            result.append(dict(id=rid, profile=profiles[slot], due=datetime.fromtimestamp(due, zone()).isoformat(),
                               text="未收到这一次的回执，已停止重投。", daily=True, status="送达待核对"))
    return result


def _profile(ws, key, *, adding=False):
    if (key not in (ws.binding.daily, ws.binding.reading) or key not in ws.binding.channels
            or adding and (not ws.binding.mapped or not ws.binding.channels[key])):
        raise ValueError("请核对提醒所属的日常或读书文字频道。")
    return ws.binding.slot(key)


def add_reminder(ws, data):
    if not ws.options["reminders"]:
        raise ValueError("请先在陪伴扩展中启用提醒。")
    slot = _profile(ws, data.get("profile"), adding=True)
    if (data.keys() - {"profile", "text", "at", "daily"} or type(data.get("daily", False)) is not bool
            or not isinstance(data.get("at"), str) or not isinstance(data.get("text"), str)):
        raise ValueError(HELP["add-reminder"])
    now = time.time()
    try:
        when = datetime.fromisoformat(data["at"])
        if when.utcoffset() is None or when.timestamp() <= now:
            raise ValueError
    except (ValueError, OSError, OverflowError):
        raise ValueError("请提供带时区的未来时间，例如 2030-01-02T17:30:00+00:00。") from None
    op = dict(action="add", at=when.isoformat(), text=data["text"])
    if data.get("daily"):
        op["repeat"] = "daily"
    result, = ws.reminders.apply(slot, [op], now)
    if not result.ok:
        raise ValueError(result.message)
    from .reminders import _parse_text

    text = _parse_text(data["text"])
    return dict(message=result.message, profile=data["profile"], reminders=[
        item for item in reminders(ws)
        if item["profile"] == data["profile"] and item["text"] == text
        and datetime.fromisoformat(item["due"]).timestamp() // 60 == when.timestamp() // 60])


@localized
def manage(ws, operation, data):
    who = ws.audience
    if operation in ("init", "status"):
        return dict(ws.status(), profile=profile_admin.overview(ws))
    if operation in ("profile", "profile-admin"):
        return profile_admin.manage(ws, data, desktop=operation == "profile")
    if operation == "diary":
        return ws.solitude.diary(who, data.get("day"))
    if operation == "memory":
        return lookup(ws, **data)
    if operation == "memory-pause":
        return dict(message=ws.memory.command("暂停自动记忆", audience=who, role="daily",
                                              session=ws.session(ws.binding.daily)))
    if operation in ("read", "books"):
        if not ws.options["reading"]:
            raise ValueError("读书尚未启用。")
        if operation == "books":
            data = {**data, "action": "list"}
        key = ws.binding.reading
        if operation == "read" and not key:
            raise ValueError("请先为阅读进度选择一个读书频道。")
        return ws.books.tool(data, audience=who, session=ws.session(key) if key else "catalog")
    if operation == "drafts":
        return ws.solitude.drafts(who)
    if operation == "decline":
        return dict(changed=ws.solitude.decline(who, {data["id"]: data["text"]}))
    if operation == "hide":
        return dict(changed=ws.solitude.hide(who, data["id"]))
    if operation == "reminders":
        return reminders(ws)
    if operation == "add-reminder":
        return add_reminder(ws, data)
    if operation == "cancel-reminder":
        key, number = data.get("profile"), data.get("id")
        if type(number) is not int or data.keys() != {"profile", "id"}:
            raise ValueError("请核对提醒编号与所属频道。")
        item, = ws.reminders.apply(_profile(ws, key), [dict(action="cancel", id=number)],
                                   datetime.now(zone()).timestamp())
        return dict(changed=item.ok, message=item.message)
    if operation in ("pause", "resume"):
        path = ws.root / "background.pause"
        if operation == "pause":
            path.touch()
        else:
            path.unlink(missing_ok=True)
        return dict(paused=path.exists())
    if operation == "stop-view":
        request_stop(ws.root)
    if operation in ("view", "stop-view"):
        return view_status(ws.root)
    raise ValueError("请使用 help 查看陪伴扩展的操作。")


def execute(operation, data, *, options, identity):
    if not isinstance(data, dict):
        raise ValueError("请提供 JSON 对象参数。")
    if operation == "help":
        return HELP
    if operation == "afterimage":
        from .afterimage import manage as cinema
        return cinema(options, data)
    if operation not in HELP:
        raise ValueError("请使用 help 查看陪伴扩展的操作。")
    if operation in ("view", "stop-view", "pause", "resume"):
        return manage(Account(options, identity), operation, data)
    profile = operation in ("profile", "profile-admin") or (operation == "memory" and data.get("kind") == "facts")
    open_workspace = profile_workspace if profile else Workspace
    with open_workspace(options, identity) as workspace:
        return manage(workspace, operation, data)
