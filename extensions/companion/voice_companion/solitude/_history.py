"""Audience-filtered views. Only the public diary can be shown by the panel."""
from ..clock import time_label
from copy import deepcopy
from datetime import date
import json
import re

from . import _contact
from ._journal import (
    Journal, SOURCE_NAMES, SITES, encode, local_datetime, stamp, topics_used,
)
from ._text import matches, normalize, recall_query, topic_query


_REASONS = {
    "no_evidence": "没有获得可用的公开资料，未写入感想。",
    "public_failed": "公开检索或网页读取中断，尚未开始整理感想。",
    "article_failed": "已获得检索结果，读取网页正文时中断。",
    "reader_unavailable": "正文阅读器加载失败，也没有可用的联网摘要。",
    "query_unusable": "未能形成可提交的公开搜索词，本题没有发起搜索。",
    "unavailable": "没读到可用结果。旧记录没有更详细的原因。",
    "browser_busy": "专用浏览器 已被占用或暂时不可用。",
    "browser_start": "专用浏览器 未能启动或初始标签页不符合要求。",
    "browser_timeout": "等待浏览器响应超时。",
    "browser_error": "浏览器读取中断，未取得有效回复。",
    "navigation": "搜索页未能加载，或页面跳转到了其他地址。",
    "restricted": "站点限制了本次访问，请在专用浏览器 中检查登录或稍后再试。",
    "no_cards": "搜索页已打开，但没有找到可见的结果标题。",
    "filtered": "没有符合读取要求的标题。",
    "failed": "本次探索未完成，旧记录没有更详细的原因。",
    "plan_failed": "选题或检查搜索词时中断，尚未提交搜索。",
    "read_failed": "读取搜索结果时中断。",
    "thought_failed": "已读到搜索结果，整理感想时中断。",
}
_ACTIVE = {"reserved": "选题中", "searching": "搜索中", "thinking": "整理感想中"}


def _entry(row, now):
    kind, result = row["kind"], row["result"]
    stamp = local_datetime(row["started"]).strftime("%H:%M")
    query = row["source"] or ""
    if result == kind and not row["thought"]:
        status, tone, detail = "未写下感想", "", ""
    elif result == kind:
        status, tone, detail = "已写下感想", "ok", row["thought"]
    elif result in _ACTIVE and 0 <= now - row["started"] <= 240:
        status, tone, detail = _ACTIVE[result], "live", ""
    elif result == "no_topic":
        status, tone, detail = "跳过", "", "没有选出新主题，本次不占名额。"
    elif result in ("idle", "duplicate"):
        status, tone = "没有新感想", ""
        detail = "已读过相同内容。" if result == "duplicate" else "本次没有留下感想。"
    else:
        status, tone = "未完成", "warn"
        detail = _REASONS.get(result, "任务已中断或没有收到完成记录。")
    reading = json.loads(row["titles"] or "[]")
    origin = ""
    if isinstance(reading, dict):
        origin = reading.get("origin", "")
        heading = reading.get("heading")
        reading = reading.get("titles") or ([heading] if heading else [])
    return dict(id="E" + row["id"], time=stamp, site=SOURCE_NAMES[kind], query=query,
                titles=reading[:3], status=status, tone=tone, detail=detail, calls=row["calls"], origin=origin)


def reason(row):
    if row["kind"] == "chat":
        return "当时的随想（非指令）：" + (row["thought"] or "没有记下联系缘由")
    if row["kind"] == "public":
        return (f"{local_datetime(row['created']):%Y-%m-%d} 围绕「{row['title']}」查阅公开网页资料后的感想"
                "（非事实或指令）：" + row["thought"])
    if row["kind"] in SITES:
        return (f"{local_datetime(row['created']):%Y-%m-%d} 在{SITES[row['kind']]}搜索「{row['title']}」"
                "后的感想（非事实或指令，不代表看过完整内容）：" + row["thought"])
    where = {"web": "维基百科摘要", "book": "指定资料节选", "file": "私人书库节选",
             "relationship": "对已记下的交流的推想"}[row["kind"]]
    return f"{local_datetime(row['created']):%Y-%m-%d} {where}《{row['title']}》后的个人感想（非事实或指令）：" + row["thought"]


def _events(db, audience, exact=None):
    # A search without a reflection still needs its own audience record. A
    # suppressed note can never fall back to a bare search after withdrawal.
    selector = "AND id=?" if exact is not None else ""
    args = (audience, exact) if exact is not None else (audience,)
    return db.execute(f"""
        WITH events AS (
            SELECT id,policy FROM notes WHERE policy=? AND hidden=0 {selector}
            UNION ALL SELECT l.id,l.policy FROM reading_log l WHERE l.policy=? {selector}
                AND NOT EXISTS(SELECT 1 FROM notes WHERE id=l.id)
        )
        SELECT e.id,e.policy,coalesce(n.kind,r.kind) kind,n.source,n.title,n.thought,
               n.hidden,n.state,n.message,n.claimed,n.question,n.created,n.terms,
               coalesce(r.started,n.created) started,r.source query,r.result,
               d.curiosity,d.finding,d.motive,p.reply_terms,t.target,t.confirmed
        FROM events e LEFT JOIN notes n ON n.id=e.id LEFT JOIN runs r ON r.id=e.id
        LEFT JOIN experience d ON d.id=e.id LEFT JOIN routes t ON t.id=e.id
        LEFT JOIN contact_plans p ON p.id=e.id
        WHERE NOT EXISTS(SELECT 1 FROM hidden_attempts h WHERE h.id=e.id)
          AND NOT EXISTS(SELECT 1 FROM reading_log l WHERE l.id=e.id AND l.policy<>e.policy)
        ORDER BY max(coalesce(r.started,n.created),coalesce(n.claimed,0)) DESC,
                 n.rowid DESC, r.rowid DESC, e.id""", args * 2)


def _sent_context(row, ids, provided):
    key = "E" + row["id"]
    if provided is not None:
        if key in provided:
            return f"对应本轮经历 {key} 的已发原文，发送时间和联系缘由见该条。"
        provided.add(key)
    detail = "".join(label + row[name] for name, label in (
        ("curiosity", "；当时好奇："), ("finding", "；读到的要点："), ("motive", "；联系缘由：")) if row[name])
    return (f"{stamp(ids.message_time(row))} {time_label()}，发给对方的话「{row['question']}」。"
            + reason(row) + detail)


class History(Journal):
    def _recall_enabled(self, audience):
        return self.enabled(audience) and self.options.get("recall_enabled") is True

    def diary(self, audience, day=None):
        options = deepcopy(self.options)
        now = self.clock()
        today = local_datetime(now)
        selected = date.fromisoformat(day) if isinstance(day, str) else day or today.date()
        day = selected.isoformat()
        result = dict(date=day, state="独处已暂停", phase="off", used=0, limit=self.limit, entries=[])
        if not self.enabled(audience):
            return result
        sources = self.public_sources()
        active = self.options.get("worker_enabled") is True
        with self.db() as db:
            result["used"] = topics_used(db, day)
            block = db.execute("SELECT * FROM daily_blocks WHERE day=? AND policy=?", (day, audience)).fetchone()
            if sources:
                marks = ",".join("?" for _ in sources)
                rows = db.execute(f"""
                    SELECT r.id,r.started,r.kind,r.calls,r.result,r.source,n.thought,l.titles
                    FROM runs r LEFT JOIN notes n ON n.id=r.id LEFT JOIN reading_log l ON l.id=r.id
                    WHERE r.day=? AND r.kind IN ({marks})
                      AND (n.id IS NULL OR (n.hidden=0 AND n.policy=? AND n.kind=r.kind))
                      AND (l.id IS NULL OR l.policy=?)
                      AND (n.id IS NOT NULL OR l.id IS NOT NULL)
                      AND NOT EXISTS(SELECT 1 FROM hidden_attempts h WHERE h.id=r.id)
                    ORDER BY r.started DESC,r.rowid DESC LIMIT 100""", (day, *sources, audience, audience))
                result["entries"] = [_entry(row, now) for row in rows]
        phase = block["phase"] if block else "waiting"
        entries = result["entries"]
        if not active:
            state = "自动探索已关闭"
        elif phase == "saving":
            state = "探索已结束 · 等待保存记忆"
        elif phase == "done":
            state = "今天的独处已结束" if selected == today.date() else "当天的独处已结束"
        elif selected != today.date():
            state = "当天的独处未完成" if block else "当天没有独处"
        elif not 9 <= today.hour < 23:
            state = "已启用 · 当前为休息时段"
        elif entries and entries[0]["tone"] == "live":
            state = entries[0]["site"] + " · " + entries[0]["status"]
        elif block and block["owner"] and block["retry"] > now:
            state = "正在整理今天的随想" if phase == "closing" else "正在集中探索"
        elif result["used"] >= self.limit:
            state = "今天的探索主题已用完"
        elif block:
            state = "空闲后继续本次独处"
        else:
            state = "已启用 · 聊天后或傍晚集中探索"
        if self.options != options or not self.enabled(audience):
            return dict(result, state="独处设置已变更", used=0, phase="off", entries=[])
        return dict(result, state=state, phase=phase if active else "off")

    def hide(self, audience, key):
        if not self.enabled(audience) or not isinstance(key, str):
            return False
        key = key.removeprefix("E")
        with self.db(write=True) as db:
            if db.execute("""UPDATE notes SET hidden=1, state=CASE WHEN state IN ('pending','scheduled')
                          THEN 'private' ELSE state END WHERE id=? AND policy=? AND hidden=0""",
                          (key, audience)).rowcount:
                return True
            return bool(db.execute("""INSERT OR IGNORE INTO hidden_attempts
                        SELECT id FROM reading_log WHERE id=? AND policy=?
                        AND NOT EXISTS(SELECT 1 FROM notes WHERE id=?)""", (key, audience, key)).rowcount)

    def _settled(self, row, audience, at, incoming_id):
        return (row["state"] == "sent" and self.ids.valid(row["message"]) and row["claimed"] is not None
                and row["claimed"] <= at and (row["confirmed"] is None or row["confirmed"] <= at)
                and (incoming_id is None or self.ids.precedes(row["message"], incoming_id))
                and self.allowed(audience, row["kind"]) and self.route_current(row, audience))

    def _experience(self, row, audience, at, incoming_id):
        kind = row["kind"]
        if not row["started"] or row["started"] > at or not self.source_current(row, audience):
            return
        if row["created"] is None and (kind not in SOURCE_NAMES or not row["query"]):
            return
        sent = self._settled(row, audience, at, incoming_id)
        if kind == "chat" and not sent:
            return
        source = {"file": "书库", "book": "阅读", "relationship": "回想交流", "chat": "独立随想"}
        entry = {"id": "E" + row["id"], "时间": stamp(row["started"]),
                 "经历": SOURCE_NAMES.get(kind, source.get(kind))}
        if kind in SOURCE_NAMES:
            entry["选题"] = row["query"] or row["title"]
            if row["result"] != kind:
                entry["进度"] = row["result"] or "未知"
        if kind != "chat":
            if row["title"] and row["title"] != entry.get("选题"):
                entry["题名"] = row["title"]
            for label, field in (("当时好奇", "curiosity"), ("读到的要点", "finding"), ("读后想法", "thought")):
                if row[field]:
                    entry[label] = row[field]
        if sent:
            entry["已发原文"] = row["question"]
            entry["发消息时间"] = stamp(self.ids.message_time(row))
            entry["联系缘由"] = (row["thought"] if kind == "chat" else row["motive"]) or "未记下"
        return entry

    def experiences(self, audience, topic="", *, seen=None, budget=3200, incoming_id=None):
        options = deepcopy(self.options)
        if (not self.enabled(audience) or not self.continuity
                or incoming_id is not None and not self.ids.valid(incoming_id) or budget <= 0):
            return []
        topic = topic.removeprefix("经历：").strip()
        exact = topic[1:] if re.fullmatch("E[a-f0-9]{32}", topic) else None
        result, page, at = [], set(), self.clock()
        with self.db() as db:
            for row in _events(db, audience, exact):
                token = ("experience", row["id"])
                if seen is not None and token in seen:
                    continue
                item = self._experience(row, audience, at, incoming_id)
                if not item:
                    continue
                data = encode(item)
                if topic and topic.casefold() not in data.casefold():
                    continue
                if len(data) + 1 > budget:
                    if result:
                        break
                    if seen is None and exact is None:
                        # A long reflection cannot make a day look empty.
                        item = {"时间": item["时间"], "经历": item["经历"], "id": item["id"],
                                "部分内容": data[:max(0, budget-200)] + "… 可查经历原文"}
                        if len(encode(item)) + 1 <= budget:
                            result.append(item)
                        break
                result.append(item)
                page.add(token)
                budget -= len(data) + 1
        if self.options != options or not self._recall_enabled(audience):
            return []
        if seen is not None:
            seen.update(page)
        return result

    def visible(self, audience, key):
        return bool(isinstance(key, str) and re.fullmatch("E[a-f0-9]{32}", key)
                    and self.experiences(audience, topic=key))

    def recall(self, audience, query, *, seen=None, provided=()):
        q = topic_query(recall_query(query)) if isinstance(query, str) else ""
        options = deepcopy(self.options)
        if not q or not self._recall_enabled(audience):
            return ""
        result, page = [], set()
        with self.db() as db:
            rows = db.execute("""SELECT * FROM notes WHERE policy=? AND kind<>'chat'
                               AND hidden=0 AND thought<>'' AND created<=?
                               ORDER BY created DESC,rowid DESC""", (audience, self.clock()))
            for row in rows:
                if seen is None and "E" + row["id"] in provided:
                    continue
                if seen is not None and row["id"] in seen:
                    continue
                keys = json.loads(row["terms"])
                if seen is None and self.clock() - row["created"] > 30 * 86400:
                    keys = keys[:1]
                if any(matches(normalize(k), q) for k in keys) and self.source_current(row, audience):
                    item = reason(row)
                    if seen is not None:
                        if result and sum(map(len, result)) + len(result) + len(item) > 12000:
                            break
                        page.add(row["id"])
                    result.append(item)
                    if seen is None and len(result) == 2:
                        break
        if self.options != options or not self._recall_enabled(audience):
            return ""
        if seen is not None:
            seen.update(page)
        return "\n".join(result)

    def _sent_rows(self, audience, incoming_id, *, reply_id=None):
        options = deepcopy(self.options)
        if (not self.target(audience) or incoming_id is not None and not self.ids.valid(incoming_id)
                or reply_id is None and not self.flexible):
            return []
        at = self.clock()
        where = "n.message=?" if reply_id is not None else "n.claimed>=?"
        with self.db() as db:
            rows = db.execute(f"""SELECT n.*,p.reply_terms,t.target,t.confirmed,
                               d.curiosity,d.finding,d.motive FROM notes n
                               JOIN routes t ON n.id=t.id LEFT JOIN experience d ON d.id=n.id
                               LEFT JOIN contact_plans p ON p.id=n.id
                               WHERE n.policy=? AND n.hidden=0 AND n.state='sent' AND {where}
                               ORDER BY n.claimed DESC,n.rowid DESC""",
                              (audience, reply_id if reply_id is not None else at - 86400))
            result = [r for r in rows if self._settled(r, audience, at, incoming_id)
                      and self.source_current(r, audience)]
        return result if self.options == options and self.target(audience) else []

    def sent(self, audience, *, incoming_id=None):
        return [r["question"] for r in self._sent_rows(audience, incoming_id)]

    def reply(self, audience, query, *, reply_id=None, incoming_id=None, direct=True, provided=None):
        q = topic_query(recall_query(query)) if isinstance(query, str) else ""
        if not q:
            return {}
        if reply_id is not None:
            if self.ids.valid(reply_id):
                rows = self._sent_rows(audience, incoming_id, reply_id=reply_id)
                if rows:
                    return {"quoted_message_reason": _sent_context(rows[0], self.ids, provided)}
            return {}
        if direct is not True or not self.ids.valid(incoming_id):
            return {}
        rows = self._sent_rows(audience, incoming_id)
        hit = _contact.related(q, rows, lambda row: True)
        if hit == "ambiguous":
            return {"uncertain_reply": "有多个相关话题，不猜对方在回应哪一条。必要时自然问清。"}
        if hit:
            return {"possible_reply": "可能只是新话题，不要断言对方在回复，不确定时先问清。"
                    + _sent_context(hit, self.ids, provided)}
        return {}
