"""Optional, local memory. The host supplies the authenticated audience and role."""

from pathlib import Path
import re
from uuid import uuid4

from ..channel_ids import SOURCES, TEXT_SOURCES
from . import continuity, daily_memory, fact_store, interface, quotes
from .facts import Profile
from .recollections import MAX_PAGE, Opening, View, Visit, dialogue, page
from .review import Reviews, _owns
from .storage import Store, context_epoch, current, digest, identifier, policy, set_policy, timestamp


class Memory(Reviews):
    """Synchronous calls. Keep each generation's turn_id stable through tool calls and settlement."""

    schemas = staticmethod(interface.schemas)

    def __init__(self, root: Path, *, experiences=None, visible_event=None, drafts=None, decline=None):
        self.store = Store(root)
        self.profile_topics = self.background = ()
        self.experiences = experiences
        self.visible_event = visible_event
        self.drafts = drafts
        self.decline = decline
        self._visits = {}

    def close(self):
        self.store.closed = True
        self._visits.clear()

    def _rebound(self, key):
        """An in-flight event cannot be relabelled as another audience, session, or role."""
        return bool(key[-1] and key not in self._visits
                    and any(other[-1] == key[-1] for other in tuple(self._visits)))

    def configure(self, *, audience, dialogue=None, quotes=None, notes=None, facts=None):
        changes = {k: v for k, v in (("dialogue", dialogue), ("quotes", quotes), ("notes", notes)) if v is not None}
        if not all(type(v) is bool for v in changes.values()) or facts is not None and type(facts) is not bool:
            raise ValueError("Retention options must be booleans")
        with self.store.connect(write=True) as db:
            old = policy(db, audience)
            updated = facts is not None and fact_store.configure(db, audience, facts)
            if updated or any(getattr(old, k) != value for k, value in changes.items()):
                set_policy(db, audience, old, **changes)

    def status(self, *, audience):
        with self.store.connect() as db:
            p = policy(db, audience)
            count = db.execute(
                """SELECT (SELECT count(*) FROM life_reviews WHERE audience=?) +
                   (SELECT count(*) FROM daily_window WHERE audience=? AND (missed OR (due AND NOT reviewed)))""",
                (audience, audience),
            ).fetchone()[0]
            return dict(paused=p.paused, dialogue=p.dialogue, quotes=p.quotes, notes=p.notes,
                        review_pending=count)

    def recent(self, *, audience, session, limit=6):
        """Continue this daily conversation on another model, with delivered pairs only."""
        if not identifier(audience) or type(limit) is not int or limit <= 0:
            return []
        with self.store.connect() as db:
            settings = policy(db, audience)
            if settings.paused or not settings.dialogue or not current(db, audience, "daily", session):
                return []
            rows = db.execute(
                """SELECT * FROM life_turns WHERE audience=? AND session=? AND NOT hidden AND delivered=1
                   ORDER BY occurred DESC,id DESC""", (audience, session),
            )
            result = []
            for row in rows:
                item = dialogue(row)
                if item and "助手" in item:
                    result.append(dict(id=item["id"], user=item["本人"], assistant=item["助手"],
                                       source=row["source"], occurred=row["occurred"]))
                    if len(result) == limit:
                        break
            return result[::-1]

    def command(self, text, *, audience, role, session, source="discord_text", turn_id="", occurred=None):
        if role not in ("daily", "reading") or source not in SOURCES:
            return
        control = daily_memory.parse_control(text)
        if not control:
            if isinstance(text, str) and text.strip().startswith((
                    "记住【", "更正【", "撤回【", "撤回回忆", "撤回档案", "确认档案", "暂停建档", "恢复建档")):
                return "未能核实这条记忆指令，未更改。"
            return
        action, term, body, expected = control
        if source not in TEXT_SOURCES and action != "暂停":
            return "请在本人文字频道单独发送这条指令。"
        if action in ("撤回回忆", "确认档案", "撤回档案", "暂停建档", "恢复建档") and role != "daily":
            return "请在日常文字频道按编号撤回。"
        if self._rebound((audience, role, session, turn_id)):
            return "会话或受众已改变，未更改记忆。"
        when = timestamp(occurred)
        ticket = digest(turn_id or uuid4().hex)
        with self.store.connect(write=True) as db:
            if not current(db, audience, role, session):
                return "会话已改变，未更改记忆。"
            old = policy(db, audience)
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,'control')", (audience, ticket)).rowcount:
                return "这条指令已处理。"
            if action in ("暂停", "恢复"):
                if when <= old.changed:
                    return "指令早于当前记忆设置，未更改。"
                set_policy(db, audience, old, changed=when, paused=action == "暂停")
                return f"已{action}自动记忆。"
            if action == "撤回回忆":
                table = "life_turns" if term.startswith("D") else "life_notes"
                if db.execute(f"UPDATE {table} SET hidden=1 WHERE audience=? AND id=? AND NOT hidden",
                              (audience, int(term[1:]))).rowcount:
                    fact_store.invalidate(db, audience)
                    return f"已撤回回忆 {term}，依赖它的记忆也会退出后续召回。"
                return "找不到可撤回的回忆。"
            if action in ("确认档案", "撤回档案", "暂停建档", "恢复建档"):
                profile = Profile(db, audience)
                if not profile.state or not profile.state["enabled"]:
                    return "个人档案未启用。"
                if action in ("确认档案", "恢复建档") and (not profile.enabled or when <= old.changed):
                    return "当前不允许确认或恢复。"
                if action.endswith("档案"):
                    done = profile.decide("confirm" if action == "确认档案" else "withdraw", term)
                else:
                    done = profile.mute(term, resume=action == "恢复建档")
                return f"已{action} {term}。" if done else "记录不可用或已改变，请刷新后核对。"
            if action != "撤回" and (old.paused or not old.quotes or when <= old.changed):
                return "当前不允许新增或更正原话。"
            reply = quotes.revise(db, audience, ticket, source, when, text, action, term, body, expected)
            fact_store.invalidate(db, audience)
            return reply

    def _visit(self, view, role, session, turn_id, *, text="", source="", occurred=None, incoming_id=None,
               check_only=False):
        """Bind a tool proposal to one turn, without storing unconfirmed proposals in the database."""
        db, audience, settings = view.db, view.audience, view.settings
        if not current(db, audience, role, session):
            return
        key = (audience, role, session, turn_id)
        if self._rebound(key):
            return
        if (not settings.enabled or (source and source not in SOURCES)
                or (text and role != "solitude" and not daily_memory.private_turn(text))
                or (occurred is not None and settings.changed and timestamp(occurred) <= settings.changed)):
            if not check_only and role in ("daily", "reading") and identifier(turn_id):
                # No content or disk write during a pause. A resume cannot admit this older turn.
                self._visits[key] = Visit(-1)
            return
        if turn_id and (not identifier(turn_id) or db.execute(
                "SELECT 1 FROM events WHERE audience=? AND ticket=?", (audience, digest(turn_id))).fetchone()):
            return
        visit = self._visits.get(key)
        if not visit:
            if check_only:
                return
            visit = Visit(settings.generation, context_epoch(db, audience, role, session))
        if role == "solitude" and turn_id.startswith("review-"):
            # A late private callback must not turn into an unrestricted lookup after its claim expires.
            if not visit.review or not _owns(db, audience, session, turn_id) or not view.available(visit.offered):
                return
        if visit.generation != settings.generation:
            return
        evidence = digest(text) if text and role != "solitude" else ""
        if check_only:
            if (visit.evidence, visit.source, visit.occurred, visit.incoming_id) == (
                    evidence, source, occurred, incoming_id):
                return visit
            return
        if ((evidence and visit.evidence and visit.evidence != evidence)
                or (occurred is not None and visit.occurred is not None and visit.occurred != occurred)
                or (incoming_id is not None and visit.incoming_id is not None and visit.incoming_id != incoming_id)
                or (source and visit.source and visit.source != source)):
            return
        if evidence:
            visit.evidence = evidence
        if source:
            visit.source = source
        if occurred is not None:
            visit.occurred = timestamp(occurred)
        if incoming_id is not None:
            visit.incoming_id = incoming_id
        if turn_id:
            self._visits[key] = visit
        return visit

    def context(self, *, audience, role, session, text, turn_id="", source="discord_text",
                occurred=None, incoming_id=None):
        if not isinstance(text, str) or (role != "solitude" and not text.strip()):
            return ""
        opening = self.open_turn(audience=audience, role=role, session=session, text=text, turn_id=turn_id,
                                 source=source, occurred=occurred, incoming_id=incoming_id)
        return opening.text if opening else ""

    def open_turn(self, *, audience, role, session, text, turn_id, source, occurred, incoming_id,
                  include_context=True):
        """Bind the original input even when only explicit queries will be available."""
        if role not in interface.ACTIONS or not identifier(audience) or not isinstance(text, str):
            return
        with self.store.connect() as db:
            view = View(self, db, audience, policy(db, audience))
            visit = self._visit(view, role, session, turn_id, text=text, source=source,
                                occurred=occurred, incoming_id=incoming_id)
            if not visit:
                return
            if not include_context or (role != "solitude" and not text.strip()):
                return Opening()
            return continuity.context(view, visit, role, session, text, timestamp(occurred))

    def can_read(self, *, audience, role, session, turn_id, text, source, occurred, incoming_id):
        """Revalidate a foreground lookup without starting a visit or changing its evidence."""
        if role not in ("daily", "reading") or not identifier(audience) or not identifier(turn_id):
            return False
        with self.store.connect() as db:
            view = View(self, db, audience, policy(db, audience))
            return self._visit(view, role, session, turn_id, text=text, source=source,
                               occurred=occurred, incoming_id=incoming_id, check_only=True) is not None

    def tool(self, name, args, *, audience, role, session, turn_id="", user_text="", read_only=False,
             source="", occurred=None, incoming_id=None, require_visit=False):
        if role not in interface.ACTIONS or not identifier(audience):
            return interface.denied()
        with self.store.connect() as db:
            view = View(self, db, audience, policy(db, audience))
            visit = self._visit(view, role, session, turn_id, text=user_text, source=source,
                                occurred=occurred, incoming_id=incoming_id, check_only=require_visit)
            if not visit:
                return interface.denied()
            return interface.call(view, visit, name, args, role, session, turn_id, user_text, read_only=read_only)

    def release(self, *, audience, role, session, turn_id):
        """Forget a visit once the caller guarantees this turn can no longer be replayed."""
        self._visits.pop((audience, role, session, turn_id), None)

    def cancel_turn(self, *, audience, role, session, turn_id):
        self._visits.pop((audience, role, session, turn_id), None)
        if role in ("daily", "reading") and identifier(audience) and identifier(turn_id):
            with self.store.connect(write=True) as db:
                db.execute("INSERT OR IGNORE INTO events VALUES(?,?,'cancelled')", (audience, digest(turn_id)))

    def record_turn(self, *, audience, role, session, turn_id, user, assistant, delivered, source,
                    occurred=None, captured_at=None, attachment=False, completed=True, dialogue_only=False,
                    owner_statement=True):
        key = (audience, role, session, turn_id)
        if self._rebound(key):
            return
        visit = self._visits.pop(key, None)
        if (role not in ("daily", "reading") or not identifier(audience) or not identifier(turn_id)
                or source not in SOURCES or not daily_memory.private_turn(user)):
            return
        if completed is not True:
            self.cancel_turn(audience=audience, role=role, session=session, turn_id=turn_id)
            return
        ticket = digest(turn_id)
        when = timestamp(occurred if occurred is not None else visit.occurred if visit else None)
        result = None
        with self.store.connect(write=True) as db:
            settings = policy(db, audience)
            if not current(db, audience, role, session):
                return
            if not settings.enabled:
                self._visits[key] = Visit(-1)
                return
            if ((settings.changed and when <= settings.changed)
                    or (visit and (visit.generation != settings.generation
                                   or (visit.source and visit.source != source)
                                   or (visit.occurred is not None and visit.occurred != when)
                                   or (visit.evidence and visit.evidence != digest(user))))):
                db.execute("INSERT OR IGNORE INTO events VALUES(?,?,'cancelled')", (audience, ticket))
                return
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,'settled')", (audience, ticket)).rowcount:
                return
            if role == "daily" and settings.dialogue:
                output = assistant if delivered is True and isinstance(assistant, str) and assistant.strip() else ""
                row = db.execute(
                    """INSERT INTO life_turns(audience,session,ticket,source,occurred,captured_at,attachment,
                       user,assistant,delivered,input_hash,output_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (audience, session, ticket, source, when, timestamp(captured_at) if captured_at is not None else None,
                     int(attachment is True), user, output, bool(output), digest(user), digest(output) if output else ""),
                )
                result = "D" + str(row.lastrowid)
                if dialogue_only or not owner_statement:
                    db.execute("INSERT INTO profile_excluded VALUES(?,?)", (audience, row.lastrowid))
            # Control receipts are searchable dialogue. Never let
            # their completion commit a proposed quote, note or draft action.
            if dialogue_only:
                return result
            if visit:
                selected = None
                if visit.selection and settings.quotes and not (
                        visit.facts and any(proposal["quote"] == visit.selection[1] for proposal in visit.facts)):
                    term, quote, aliases = visit.selection
                    selected = quotes.revise(db, audience, ticket, source, when, user, "optional", term, quote, 0, aliases)
                    if selected:
                        fact_store.invalidate(db, audience)
                if result and visit.facts:
                    profile = Profile(db, audience)
                    evidence = profile.source(result)
                    for proposal in visit.facts:
                        profile.propose(evidence, proposal)
                view = View(self, db, audience, settings)
                origin = ("交谈:" if role == "daily" else "读书:") + ticket
                refs = (result or selected,) if result or selected else ()
                view.save(visit.proposals, origin, when, refs)
                continuity.confirm(db, audience, role, session, visit, when)
        if visit and visit.skipped and self.decline and role == "daily":
            current_drafts = self.pending_drafts(audience)
            choices = {k: v for k, v in visit.skipped.items() if current_drafts.get(k) == v}
            if choices and not self.status(audience=audience)["paused"]:
                self.decline(audience, choices)
        return result

    def history(self, audience, topic="", *, seen=None, budget=MAX_PAGE, incoming_id=None):
        if not self.experiences:
            return []
        rows = self.experiences(audience, topic, seen=seen, budget=budget, incoming_id=incoming_id)
        return [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)
                and r["id"].startswith("E") and r.get("audience", audience) == audience]

    def pending_drafts(self, audience):
        if not self.drafts:
            return {}
        return {k: v for k, v in self.drafts(audience).items()
                if isinstance(k, str) and k.startswith("P") and isinstance(v, str) and v}

    def event_available(self, audience, key):
        if not re.fullmatch(r"E[A-Za-z0-9_-]+", key):
            return False
        if self.visible_event:
            return self.visible_event(audience, key) is True
        return any(row["id"] == key for row in self.history(audience, key))

    def quotes(self, *, audience, seen=(), budget=3200):
        with self.store.connect() as db:
            settings = policy(db, audience)
            if settings.paused or not settings.quotes:
                return []
            return page(quotes.select(db, audience), seen=set(seen), budget=budget)

    def visible(self, audience, key):
        with self.store.connect() as db:
            return View(self, db, audience, policy(db, audience)).available((key,))

    def offer(self, *, audience, session, turn_id, refs):
        """Record precisely which verified citations a private host prompt included."""
        with self.store.connect() as db:
            view = View(self, db, audience, policy(db, audience))
            visit = self._visit(view, "solitude", session, turn_id)
            if not visit:
                return []
            available = [k for k in refs if view.available((k,))]
            visit.offered.update(available)
            return available
