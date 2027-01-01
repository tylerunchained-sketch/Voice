"""Explicit local controls, shared by the panel and a pinned desktop client. No model or outbound calls."""
from itertools import islice
import re

from .memory import fact_jobs, fact_store
from .memory.facts import Evidence, Profile, number
from .memory.storage import timestamp


def denied(message="个人档案不可用，请检查启用状态、本人绑定及记忆开关。"):
    return dict(ok=False, message=message, items=[])


def _permitted(ws):
    cfg = ws.options
    return all((ws.binding.mapped, cfg["enabled"], cfg["facts"], cfg["dialogue"]))


def overview(ws):
    with ws.memory.store.connect() as db:
        p = Profile(db, ws.audience)
        state = p.state
        result = dict(enabled=bool(_permitted(ws) and p.enabled))
        if not result["enabled"]:
            return result
        result.update(binding=ws.audience if ws.options["profile_bridge"] else "",
                      snapshot_pending=bool(state["dirty"]),
                      waiting=db.execute("SELECT count(*) FROM life_turns WHERE audience=? AND id>? AND NOT hidden",
                                         (ws.audience, state["cursor"])).fetchone()[0],
                      history_until=state["history_until"], history_cursor=state["history_cursor"],
                      can_import=bool(state["initial_limit"] and not state["history_until"] and ws.options["review"]),
                      muted=[k for k, value in p.mutes.items() if value is None])
        return result


def view(ws, *, topic="", page=1, admin=True):
    if type(page) is not int or not 1 <= page <= 100000 or not isinstance(topic, str) or len(topic) > 128:
        return denied("请提供有效的主题和页号。")
    if not _permitted(ws):
        return denied()
    with ws.memory.store.connect() as db:
        profile = Profile(db, ws.audience)
        if not profile.enabled:
            return denied()
        entries = profile.items(topic, admin=admin, detail=True)
        items = list(islice(entries, (page - 1) * 15, page * 15 + 1))
        return dict(ok=True, items=items[:15], more=len(items) > 15)


def _propose(p, data):
    text, event = data.get("text"), data.get("event")
    if (not isinstance(text, str) or not 1 <= len(text) <= 12000 or not isinstance(event, str)
            or not re.fullmatch("[0-9a-f]{64}", event)):
        return denied("请核对本轮原话和事件标记。")
    target = None
    if data.keys() == {"action", "event", "text", "fact"} and data["action"] == "propose":
        fact = data["fact"]
    elif data.keys() == {"action", "event", "text", "id", "value", "quote"} and data["action"] == "correct":
        target = data["id"]
        if not number(target) or not p.valid(target):
            return denied("原记录不再有效，请重新查阅。")
        row = p._row(target)
        fact = dict(topic=row["topic"], category=row["category"], kind=row["kind"], change="correct",
                    value=data["value"], quote=data["quote"])
    else:
        return denied("请核对档案操作。")
    saved = p.propose(Evidence("T:" + event, text, timestamp()), fact, target=target)
    if not saved:
        return denied("未通过本人原话、资料范围或版本核验。")
    fid, state = saved
    return dict(ok=True, id=fid, state=state,
                message=f"{fid} 已生效。" if state == "active" else f"{fid} 待核实，尚未用于对话。")


def manage(ws, data, *, desktop=False):
    if not _permitted(ws):
        return denied()
    data = dict(data)
    action = data.get("action")
    if desktop and (not ws.options["profile_bridge"] or data.pop("binding", None) != ws.audience
                    or action not in ("summary", "search", "propose", "correct", "withdraw", "export")):
        return denied()
    if action == "search" and data.keys() <= {"action", "topic", "page"}:
        return view(ws, topic=data.get("topic", ""), page=data.get("page", 1), admin=not desktop)
    with ws.memory.store.connect(write=action != "summary") as db:
        p = Profile(db, ws.audience)
        if not p.enabled and not (action == "withdraw" and p.state and p.state["enabled"]):
            return denied()
        if data.keys() == {"action"} and action == "summary":
            return dict(ok=True, items=p.summary())
        if desktop and action in ("propose", "correct"):
            return _propose(p, data)
        if data.keys() == {"action", "id"} and action in ("confirm", "withdraw"):
            if not p.decide(action, data["id"]):
                return denied("记录已改变或不可用，请重新核对。")
            return dict(ok=True, message="已确认。" if action == "confirm" else "已撤回，不再用于后续召回。")
        if action == "backfill" and data.keys() == {"action"} and ws.options["review"]:
            if not fact_jobs.history(p):
                return denied("没有更早的日常原文或已经登记。")
            return dict(ok=True, message="已登记历史整理。只生成待核实条目。")
        if action != "export" or data.keys() != {"action"}:
            return denied("请核对档案操作和回顾开关。")
        p._modified()
    path = fact_store.snapshot_path(ws.root, ws.audience)
    with ws.memory.store.connect() as db:
        p = Profile(db, ws.audience)
        if not p.enabled or p.state["dirty"] or not path.is_file():
            return denied("快照未更新，请核对工作区和文件占用。")
    return dict(ok=True, path=str(path), message="已更新本机档案。")
