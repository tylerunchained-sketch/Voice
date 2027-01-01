"""Recheck the chain of evidence for each memory, every time it is used."""

from dataclasses import dataclass, field
import json
import re

from ..channel_ids import VOICE_SOURCES
from . import quotes
from .storage import digest, encode, stamp


MAX_PAGE = 12_000  # Paging only. A single long record is always accessible.
_ORDER = " ORDER BY created DESC,(origin LIKE '换聊:%' OR origin LIKE '独处:%'),id DESC"


@dataclass(frozen=True)
class Note:
    topic: str
    note: str
    refs: tuple[str, ...]
    keep: bool

    @classmethod
    def parse(cls, obj, offered):
        if not isinstance(obj, dict) or obj.keys() - {"topic", "note", "refs", "keep"}:
            return
        topic, note = obj.get("topic"), obj.get("note")
        refs, keep = obj.get("refs", []), obj.get("keep", False)
        if (
            not isinstance(topic, str)
            or not topic.strip()
            or not isinstance(note, str)
            or not note.strip()
            or type(keep) is not bool
            or not isinstance(refs, list)
            or not all(isinstance(key, str) and (offered is None or key in offered) for key in refs)
        ):
            return
        return cls(topic.strip(), note.strip(), tuple(dict.fromkeys(refs)), keep)


@dataclass(frozen=True)
class Opening:
    """An admitted turn may have no automatic prompt (e.g. a screen capture)."""
    text: str = ""
    reflections: frozenset[str] = frozenset()
    sent: frozenset[str] = frozenset()


@dataclass
class Visit:
    generation: int
    epoch: int = 0
    evidence: str = ""
    source: str = ""
    incoming_id: str | None = None
    occurred: float | None = None
    offered: set = field(default_factory=set)
    pages: dict = field(default_factory=dict)
    proposals: list = field(default_factory=list)
    facts: list = field(default_factory=list)
    selection: tuple | None = None
    drafts: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)
    exposed: set = field(default_factory=set)
    mark: str = ""
    review: dict | None = None


def page(items, *, seen, budget=MAX_PAGE, preview=False):
    """Paginate whole items. A preview can be shortened, a manual lookup never is."""
    result = []
    for item in items:
        key = item["id"]
        if key in seen:
            continue
        body = encode(item)
        if len(body) + 1 > budget and (result or preview):
            if not result and preview and budget > 80:
                result.append({"id": key, "摘要预览": body[:budget - 80] + "…"})
            break
        budget -= len(body) + 1
        result.append(item)
        seen.add(key)
    return result


def _number(key):
    return int(key[1:]) if re.fullmatch(r"[MDQF][1-9][0-9]{0,17}", key) else None


_VOICE_TRANSCRIPT_HINT = "语音转写可能有误，请结合上下文理解；如记录含识别语气标注，非本人亲手输入。"


def dialogue(row):
    if not row or row["hidden"] or digest(row["user"]) != row["input_hash"]:
        return
    speech = row["source"] in VOICE_SOURCES
    item = {
        "id": "D" + str(row["id"]),
        "时间": stamp(row["occurred"]),
        "渠道": "语音转写" if speech else "文字及附件" if row["attachment"] else "文字",
        "本人": row["user"],
    }
    if speech:
        item["转写提示"] = _VOICE_TRANSCRIPT_HINT
    if row["captured_at"] is not None:
        item["截图时间"] = stamp(row["captured_at"])
    if row["delivered"] == 1 and row["assistant"] and digest(row["assistant"]) == row["output_hash"]:
        item["助手"] = row["assistant"]
    else:
        item["回复状态"] = "未确认完整交付"
    return item


class View:
    """An ID never grants access. The host verifies external permissions and delivery state."""

    def __init__(self, memory, db, audience, settings):
        self.memory = memory
        self.db = db
        self.audience = audience
        self.settings = settings
        self.valid = set()

    def available(self, refs):
        if not self.settings.enabled:
            return False
        pending = list(refs)
        visited = set()
        while pending:
            key = pending.pop()
            if not isinstance(key, str):
                return False
            if key in self.valid or key in visited:
                continue
            visited.add(key)
            if key.startswith("E"):
                if not self.memory.event_available(self.audience, key):
                    return False
                continue
            number = _number(key)
            if not number:
                return False
            if key.startswith("F"):
                from .facts import Profile
                if not Profile(self.db, self.audience).valid(key):
                    return False
            elif key.startswith("Q"):
                if not self.settings.quotes or not quotes.live(self.db, self.audience, number):
                    return False
            elif key.startswith("D"):
                if not self.settings.dialogue:
                    return False
                row = self.db.execute("SELECT * FROM life_turns WHERE audience=? AND id=?",
                                      (self.audience, number)).fetchone()
                item = dialogue(row)
                if not item or (row["output_hash"] and "助手" not in item):
                    return False
            else:
                if not self.settings.notes:
                    return False
                row = self.db.execute("SELECT refs FROM life_notes WHERE audience=? AND id=? AND NOT hidden",
                                      (self.audience, number)).fetchone()
                if not row:
                    return False
                older = json.loads(row[0])
                # Only previously offered notes can be referenced. Reject a broken forward edge.
                if any(k.startswith("M") and (_number(k) or 0) >= number for k in older):
                    return False
                pending.extend(older)
        self.valid.update(visited)
        return True

    def dialogues(self, topic="", *, scope=None, chronological=False):
        if not self.settings.dialogue:
            return
        needle = topic.casefold()
        sql = "SELECT * FROM life_turns WHERE audience=? AND NOT hidden"
        args = [self.audience]
        if scope:
            sql += " AND session=? AND id BETWEEN ? AND ?"
            args.extend(scope)
        if (number := _number(topic.upper())) and needle.startswith("d"):
            sql += " AND id=?"
            args.append(number)
        elif (topic and topic.upper() == topic.lower() and not topic[0].isdigit()
              and topic not in "文字及附件语音转写截图时间未确认完整交付"
              and topic not in _VOICE_TRANSCRIPT_HINT):
            # Skip unrelated literal subjects before hashing full years of dialogue.
            sql += " AND (instr(user,?) OR instr(assistant,?))"
            args.extend((topic, topic))
        sql += " ORDER BY id" if chronological else " ORDER BY occurred DESC,id DESC"
        for row in self.db.execute(sql, args):
            item = dialogue(row)
            if item and (not needle or ("截图时间" in item and needle in "截图时间")
                         or any(needle in v.casefold() for v in item.values())):
                yield item

    def latest(self, topic):
        rows = self.db.execute(
            "SELECT * FROM life_notes WHERE audience=? AND topic=? AND NOT hidden" + _ORDER,
            (self.audience, topic),
        )
        return next((row for row in rows if self.available(json.loads(row["refs"]))), None)

    def notes(self, topic="", *, opening=False):
        if not self.settings.notes:
            return
        needle = topic.casefold()
        sql = "SELECT * FROM life_notes WHERE audience=? AND NOT hidden"
        args = [self.audience]
        if (number := _number(topic.upper())) and needle.startswith("m"):
            sql += " AND id=?"
            args.append(number)
        heads = {}
        # Only the latest still available version of a topic can be promoted.
        # Filtering by keyword or ID must not make a superseded version current.
        for extra in ((" AND keep", " AND NOT keep") if opening else ("",)):
            for row in self.db.execute(sql + extra + _ORDER, args):
                key = "M" + str(row["id"])
                origin = row["origin"].partition(":")[0]
                when = stamp(row["created"])
                if needle and not any(needle in v.casefold() for v in
                                      (key, when, row["topic"], row["note"], row["refs"], origin)):
                    continue
                refs = json.loads(row["refs"])
                if not self.available(refs):
                    continue
                name = row["topic"]
                if name not in heads:
                    latest = self.latest(name)
                    heads[name] = latest["id"] if latest else None
                active = heads[name] == row["id"]
                if opening and not active:
                    continue
                yield {
                    "id": key, "记录时间": when, "主题": name,
                    "我的记忆": row["note"], "依据": refs, "当时": origin,
                    "当前挂念": active and bool(row["keep"]), "当前版本": active,
                }

    def save(self, proposals, origin, created, extra=()):
        if not self.settings.notes or self.settings.paused:
            return
        for entry in proposals:
            refs = list(dict.fromkeys((*extra, *entry.refs)))
            if not self.available(refs):
                continue
            previous = self.latest(entry.topic)
            if (previous and previous["created"] <= created
                    and (previous["note"], previous["keep"]) == (entry.note, int(entry.keep))):
                continue
            self.db.execute(
                """INSERT OR IGNORE INTO life_notes(audience,created,topic,note,keep,refs,origin)
                   VALUES(?,?,?,?,?,?,?)""",
                (self.audience, created, entry.topic, entry.note, entry.keep, encode(refs), origin),
            )
