"""Source-backed facts about the speaker, separate from the assistant's first-person notes."""
from dataclasses import dataclass
import re

from ..channel_ids import SOURCES, VOICE_SOURCES
from . import fact_store
from .storage import digest, policy, stamp, timestamp
from .topic_match import matches, normalize, topic_query


KINDS = {"fixed": "固定事实", "phase": "阶段经历", "preference": "偏好"}
STATES = {"active": "有效", "pending": "待核实", "past": "曾经", "corrected": "已纠正"}
CORROBORATED = "两次语音陈述相符"
ALIASES = {
    "出生地": ("出生城市", "出生的城市", "出生地点", "出生的地方", "出生地区",
               "birthplace", "place of birth", "birth city", "city of birth"),
    "现居城市": ("现居地", "居住城市", "当前城市", "居住地", "现在住的城市", "所在城市", "现住城市",
                 "目前居住地", "current city", "city of residence"),
    "籍贯": ("祖籍地", "ancestral home"),
    "母语": ("第一语言", "native language"),
}
_KEYS = {w: key for key, words in ALIASES.items() for w in words}
_LOOKUP = {
    "出生地": ("哪里出生", "在哪儿出生", "出生在哪", "出生于", "生在哪", "born"),
    "现居城市": ("住在哪", "住哪", "住的地方", "住在什么", "where i live"),
    "音乐": ("听歌", "乐队", "唱片", "music"),
    "饮食": ("口味", "吃什么", "喝什么", "美食", "food"),
}


def slot(topic):
    key = normalize(topic)
    return _KEYS.get(key, key)


def number(key):
    if isinstance(key, str) and re.fullmatch(r"F[1-9][0-9]{0,17}", key):
        return int(key[1:])


@dataclass(frozen=True)
class Evidence:
    source: str
    text: str
    at: float
    voice: bool = False

    @property
    def checksum(self):
        return digest(self.text)


def dialogue_source(db, audience, row):
    if (not row or row["audience"] != audience or row["hidden"] or row["attachment"]
            or row["captured_at"] is not None or row["source"] not in SOURCES
            or digest(row["user"]) != row["input_hash"]
            or row["output_hash"] and digest(row["assistant"]) != row["output_hash"]
            or db.execute("SELECT 1 FROM profile_excluded WHERE audience=? AND turn=?",
                          (audience, row["id"])).fetchone()):
        return
    return Evidence("D" + str(row["id"]), row["user"], row["occurred"], row["source"] in VOICE_SOURCES)


def rejected_source(db, audience, source):
    """An opted-out utterance must not be mined again under a different topic name."""
    return bool(db.execute(
        """SELECT 1 FROM profile_evidence e JOIN profile_facts f ON f.id=e.fact AND f.audience=e.audience
           WHERE e.audience=? AND e.source=? AND f.state IN ('withdrawn','dismissed') LIMIT 1""",
        (audience, source)).fetchone())


class Profile:
    """All decisions, including local management, use the caller's existing SQLite transaction."""

    def __init__(self, db, audience):
        self.db, self.who = db, audience
        self.state = db.execute("SELECT * FROM profile_state WHERE audience=?", (audience,)).fetchone()
        p = policy(db, audience)
        self.enabled = bool(self.state and self.state["enabled"] and p.dialogue and not p.paused)
        self.mutes = {}
        for label, resumed in db.execute("SELECT label,resumed FROM profile_mutes WHERE audience=?", (audience,)):
            key = slot(label)
            previous = self.mutes.get(key, 0)
            self.mutes[key] = None if previous is None or resumed is None else max(previous, resumed)
        # An explicit Q correction/withdrawal always takes precedence over an inferred slot.
        self.reserved = {slot(row[0]) for row in db.execute(
            """SELECT DISTINCT r.topic FROM revisions r
               LEFT JOIN events e ON e.audience=r.audience AND e.ticket=r.ticket
               WHERE r.audience=? AND (r.source='profile_document' OR e.result='control')
               AND (? OR r.retired)""", (audience, p.quotes))} if self.enabled else set()

    def source(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"D[1-9][0-9]{0,17}", key):
            return
        row = self.db.execute("SELECT * FROM life_turns WHERE audience=? AND id=?", (self.who, int(key[1:]))).fetchone()
        return dialogue_source(self.db, self.who, row)

    def _muted(self, key, category, at=None):
        return any(label in self.mutes and (self.mutes[label] is None or at is not None and at <= self.mutes[label])
                   for label in (slot(key), slot(category)))

    def _relation(self, label):
        """Read old spellings as one relation. Do not rewrite old IDs or evidence."""
        key = slot(label)
        names = (key, *ALIASES.get(key, ()))
        return f"audience=? AND slot IN ({','.join('?' for _ in names)})", (self.who, *names)

    def _can_corroborate(self, row, proof, item):
        # The opt-in boundary survives restarts and is independent of extraction order.
        if not item.voice or int(item.source[1:]) <= self.state["initial_limit"]:
            return False
        # Older pending rows can mix review-only speech and later clear claims.
        if row["reason"] == "口语自述待核实":
            from .fact_evidence import validate
            claim = {k: row[k] for k in ("topic", "category", "kind", "value", "change")}
            return validate(item.text, dict(claim, quote=proof["quote"]), voice=True) == "pending"
        return True

    def _proof(self, row, *, supporting=False):
        proofs = self.db.execute(
            """SELECT * FROM profile_evidence WHERE audience=? AND fact=? AND slot=?
               ORDER BY occurred DESC,source DESC""", (self.who, row["id"], row["slot"]))
        for proof in proofs:
            if normalize(row["value"]) not in normalize(proof["quote"]):
                continue
            origin = proof["source"]
            if origin.startswith("T:"):
                yield proof, "桌面本人陈述"
            else:
                item = self.source(origin)
                if (item and item.checksum == proof["checksum"] and item.at == proof["occurred"]
                        and proof["quote"] in item.text
                        and (not supporting or proof["trusted"] or self._can_corroborate(row, proof, item))):
                    yield proof, "语音转写" if item.voice else "本人文字"

    def _row(self, fid):
        return self.db.execute("SELECT * FROM profile_facts WHERE audience=? AND id=?",
                               (self.who, number(fid))).fetchone()

    def _evidence(self, row):
        if (not self.enabled or not row or row["state"] not in STATES or slot(row["slot"]) in self.reserved
                or self._muted(row["slot"], row["category"])):
            return
        if row["state"] == "pending":
            return next(self._proof(row), None)
        return self._support(self._proof(row, supporting=True))

    def _visible(self, row):
        if row and row["state"] == "active" and slot(row["slot"]) in ALIASES:
            head, proof = self._current(row["slot"])
            return proof if head and head["id"] == row["id"] else None
        return self._evidence(row)

    def _support(self, proofs):
        """Find the newest sufficient evidence, even if a text falls between two voices."""
        best = None
        speech = {}
        for proof, channel in proofs:
            if proof["trusted"]:
                if not speech:
                    return proof, channel
                if not best:
                    best = proof, channel
            # Confirming speech does not stop it corroborating a later recording.
            # Opt-in still excludes imported history from automatic corroboration.
            if channel == "语音转写" and int(proof["source"][1:]) > self.state["initial_limit"]:
                for i, (checksum, newer) in enumerate(speech.items()):
                    if checksum != proof["checksum"] and newer["occurred"] - proof["occurred"] >= 900:
                        if i == 0:
                            return newer, channel
                        if not best or newer["occurred"] > best[0]["occurred"]:
                            best = newer, channel
                # Only the two newest distinct transcripts can improve the answer.
                if not best and len(speech) < 2:
                    speech.setdefault(proof["checksum"], proof)
        return best

    def _corroborate(self, pending):
        proofs = list(self._proof(pending, supporting=True))
        support = self._support(proofs)
        if not support:
            return
        fid = pending["id"]
        if pending["reason"] == "口语自述待核实":
            # Keep review-only quotes on their original proposal. Future reads can
            # then check the pair without reinterpreting old active facts as new input.
            self.db.execute("UPDATE profile_facts SET state='superseded' WHERE id=?", (fid,))
            fid = self.db.execute(
                """INSERT INTO profile_facts(audience,slot,topic,category,kind,value,state,reason,change,occurred,recorded)
                   SELECT audience,slot,topic,category,kind,value,'active',?,change,?,?
                   FROM profile_facts WHERE id=?""", (CORROBORATED, support[0]["occurred"], timestamp(), fid)).lastrowid
            self.db.executemany("UPDATE profile_evidence SET fact=? WHERE fact=? AND source=?",
                                ((fid, pending["id"], proof["source"]) for proof, _ in proofs))
        else:
            self.db.execute("UPDATE profile_facts SET state='active',reason=?,occurred=? WHERE id=?",
                            (CORROBORATED, support[0]["occurred"], fid))
        return "F" + str(fid), "active"

    def valid(self, key):
        row = self._row(key)
        return bool(row and row["state"] == "active" and self._visible(row))

    def background(self, rows):
        """Suppress a repeated or stale literal in configured prose without rewriting that source."""
        if not self.enabled or not rows:
            return rows
        values = {normalize(row[0]) for row in self.db.execute(
            """SELECT value FROM profile_facts WHERE audience=? AND state IN
               ('active','withdrawn','past','corrected','unsupported') AND length(value)>=2""",
            (self.who,))}
        if not values:
            return rows

        def overlaps(text):
            normalized = normalize(text)
            return any(matches(value, normalized) for value in values)

        return [text for text in rows if not overlaps(text)]

    def _modified(self):
        self.db.execute("UPDATE profile_state SET dirty=1 WHERE audience=?", (self.who,))

    def _attach(self, fid, key, source, quote, trusted):
        self.db.execute("INSERT INTO profile_evidence VALUES(?,?,?,?,?,?,?,?)",
                        (self.who, source.source, key, fid, quote, source.checksum, source.at, trusted))
        self._modified()

    def _current(self, key, *, writing=False):
        """Use the newest supported head across spellings. Only retire unsupported rows on write."""
        where, args = self._relation(key)
        current = proof = None
        sql = f"SELECT * FROM profile_facts WHERE {where} AND state='active' ORDER BY id DESC"
        for head in self.db.execute(sql, args):
            support = self._evidence(head)
            if support:
                if not proof or support[0]["occurred"] > proof[0]["occurred"]:
                    current, proof = head, support
                continue
            if not writing:
                continue
            if slot(key) in self.reserved or self._muted(key, head["category"]):
                return head, None
            self.db.execute("UPDATE profile_facts SET state='unsupported' WHERE id=?", (head["id"],))
            self.db.execute("UPDATE profile_facts SET prior=NULL WHERE prior=? AND state='pending' AND audience=?",
                            (head["id"], self.who))
            self._modified()
        return current, proof

    def _end(self, head, when, correction):
        where, args = self._relation(head["slot"])
        self.db.execute(f"""UPDATE profile_facts SET ended=?,
                            state=CASE WHEN ? OR kind='fixed' THEN 'corrected' ELSE 'past' END
                            WHERE {where} AND state='active'""", (when, correction, *args))

    def propose(self, source, fact, *, history=False, target=None):
        """Only accept literal spans of the original input. Never trust model-provided source text or timestamps."""
        from .fact_evidence import changed, complete_aside, corrected, validate

        if not self.enabled or not source:
            return
        fact = complete_aside(source.text, fact)
        verdict = validate(source.text, fact, voice=source.voice)
        if verdict not in ("active", "pending", "review"):
            return
        relation = slot(fact["topic"])
        if (relation in self.reserved or self._muted(relation, fact["category"], source.at)
                or rejected_source(self.db, self.who, source.source)):
            return
        where, args = self._relation(relation)
        prior = self.db.execute(
            f"SELECT fact FROM profile_evidence WHERE {where} AND source=?",
            (*args, source.source)).fetchone()
        if prior:
            existing = self._row("F" + str(prior[0]))
            if (existing and existing["value"] == fact["value"] and existing["state"] in ("active", "pending")
                    and self._visible(existing)):
                return "F" + str(prior[0]), existing["state"]
            return
        # The live tool and the idle extractor may choose different labels for the same literal.
        other = self.db.execute(
            """SELECT f.value FROM profile_evidence e JOIN profile_facts f ON f.id=e.fact AND f.audience=e.audience
               WHERE e.audience=? AND e.source=? AND e.quote=?""", (self.who, source.source, fact["quote"]))
        if any(normalize(row[0]) == normalize(fact["value"]) for row in other):
            return
        head, support = self._current(relation, writing=True)
        if head and not support:
            return
        old_id = head["id"] if head else None
        if target and number(target) != old_id:
            return
        value, quote, kind = fact["value"], fact["quote"], fact["kind"]
        if relation == "出生地":
            kind = "fixed"
        if relation == "现居城市":
            kind = "phase"
        if head and normalize(head["value"]) == normalize(value):
            if history or verdict == "review":
                return
            self._attach(old_id, head["slot"], source, quote, verdict == "active")
            return "F" + str(old_id), "active"
        stale = head and source.at < support[0]["occurred"]
        if stale and not history and kind == head["kind"] and kind != "fixed":
            return
        # Do not turn a model label into evidence that the speaker actually corrected something.
        correction = fact["change"] == "correct" and corrected(source.text, quote)
        update = fact["change"] == "update" and changed(source.text, quote)
        reason = ""
        if history:
            reason = "历史整理"
        elif verdict == "review":
            reason = "口语自述待核实"
        elif verdict == "pending":
            reason = "转写或表述需核实"
        elif head:
            if (stale or kind != head["kind"]
                    or not (correction or kind != "fixed" and update)):
                reason = "与现有资料不同"
        elif fact["change"] == "correct" and not correction:
            reason = "更正依据不足"
        state = "pending" if reason else "active"
        pending = self.db.execute(
            f"""SELECT * FROM profile_facts WHERE {where} AND state='pending'
               AND value=? AND prior IS ? ORDER BY id DESC LIMIT 1""",
            (*args, value, old_id)).fetchone()
        if pending and state == "pending":
            if (history and pending["reason"] != "历史整理") or (verdict == "review" and pending["reason"] != reason):
                return
            self._attach(pending["id"], pending["slot"], source, quote, False)
            if (not history and verdict == "pending" and head is None
                    and pending["reason"] in ("转写或表述需核实", "历史整理", "口语自述待核实")
                    and pending["kind"] == kind and fact["change"] == pending["change"] == "add"
                    and not self.db.execute(
                        f"SELECT 1 FROM profile_facts WHERE {where} AND state='pending' AND id<>?",
                        (*args, pending["id"])).fetchone()):
                if promoted := self._corroborate(pending):
                    return promoted
            return "F" + str(pending["id"]), state
        if state == "active":
            if head:
                self._end(head, source.at, correction)
            if pending:
                self.db.execute("UPDATE profile_facts SET state='superseded' WHERE id=?", (pending["id"],))
        fid = self.db.execute(
            """INSERT INTO profile_facts(audience,slot,topic,category,kind,value,state,reason,prior,change,occurred,recorded)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.who, relation, fact["topic"], fact["category"], kind, value, state, reason, old_id,
             "correct" if correction else "update" if update else "add", source.at, timestamp())).lastrowid
        self._attach(fid, relation, source, quote, state == "active")
        return "F" + str(fid), state

    def decide(self, action, fid):
        """Owner actions always target a visible ID, never a mutable position in a list."""
        row = self._row(fid)
        if not row:
            return False
        if action == "withdraw":
            if row["state"] == "pending":
                self.db.execute("UPDATE profile_facts SET state='dismissed' WHERE id=?", (row["id"],))
            elif row["state"] == "active":
                # No fallback to an older version. A retried import cannot revive this topic.
                key = slot(row["slot"])
                where, args = self._relation(key)
                self.db.execute(f"UPDATE profile_facts SET state='withdrawn' WHERE {where}", args)
                if self.mutes.get(key, 0) is not None:
                    self._block(key, resume=True)
            else:
                return False
        elif action == "confirm" and row["state"] == "pending" and (proposal := self._visible(row)):
            head, support = self._current(row["slot"], writing=True)
            row = self._row(fid)
            if row["prior"] != (head["id"] if head else None):
                return False
            if head:
                if not support or support[0]["occurred"] > proposal[0]["occurred"]:
                    return False
                self._end(head, proposal[0]["occurred"], row["change"] == "correct")
            self.db.execute("UPDATE profile_facts SET state='active',reason='本人确认' WHERE id=?", (row["id"],))
            self.db.execute("UPDATE profile_evidence SET trusted=1 WHERE audience=? AND fact=?", (self.who, row["id"]))
        else:
            return False
        fact_store.invalidate(self.db, self.who)
        return True

    def _block(self, label, *, resume):
        now = timestamp()
        self.db.execute("INSERT OR REPLACE INTO profile_mutes VALUES(?,?,?,?)",
                        (self.who, label, now, now if resume else None))

    def mute(self, label, *, resume=False):
        key = slot(label)
        if not key or resume and self.mutes.get(key, 0) is not None:
            return False
        if resume:
            self.db.executemany("UPDATE profile_mutes SET resumed=? WHERE audience=? AND label=? AND resumed IS NULL",
                                ((timestamp(), self.who, name) for name in (key, *ALIASES.get(key, ()))))
        else:
            self._block(key, resume=False)
        fact_store.invalidate(self.db, self.who)
        return True

    def items(self, topic="", *, admin=False, detail=False, related=False, opening=False):
        """Opening/reading never expose pending proposals, past rows, or the speaker's raw dialogue."""
        if not self.enabled:
            return
        needle = topic_query(topic)
        if topic and not needle:
            return
        sql = "SELECT * FROM profile_facts WHERE audience=?"
        args = [self.who]
        if not admin:
            sql += " AND state='active'"
        if opening:
            priority = (*ALIASES, *_KEYS)
            sql += f" ORDER BY slot IN ({','.join('?' for _ in priority)}) DESC,kind='fixed' DESC,"
            args.extend(priority)
        else:
            sql += " ORDER BY state='pending' DESC,state='active' DESC,"
        for row in self.db.execute(sql + "occurred DESC,id DESC", args):
            fid = "F" + str(row["id"])
            if needle:
                relation = slot(row["slot"])
                labels = (relation, normalize(row["topic"]), normalize(row["value"]), normalize(row["category"]))
                if related:
                    terms = (*labels, *ALIASES.get(relation, ()))
                    if (not any(len(t) >= 2 and matches(t, needle) for t in terms)
                            and not any(any(group in label for label in labels)
                                        and any(matches(t, needle) for t in synonyms)
                                        for group, synonyms in _LOOKUP.items())):
                        continue
                elif number(needle.upper()):
                    if needle.upper() != fid:
                        continue
                elif slot(needle) not in labels and not any(needle in s for s in labels):
                    continue
            proof = self._visible(row)
            shadowed = admin and not proof and row["state"] == "active"
            if shadowed:
                proof = self._evidence(row)
            if not proof:
                continue
            evidence, channel = proof
            result = {"id": fid, "topic": row["topic"], "内容": row["value"], "分类": row["category"],
                      "性质": KINDS[row["kind"]], "陈述时间": stamp(row["occurred"])}
            if admin or detail:
                result.update({"状态": "旧称记录" if shadowed else STATES[row["state"]], "来源": channel,
                               "原话": evidence["quote"], "依据时间": stamp(evidence["occurred"])})
                if evidence["source"].startswith("D"):
                    result["依据"] = evidence["source"]
                if row["reason"]:
                    result["说明"] = row["reason"]
                if row["ended"] is not None:
                    result["截至"] = stamp(row["ended"])
            yield result

    def summary(self, *, budget=1100):
        if not self.enabled:
            return []
        from .storage import encode
        selected = []
        for item in self.items(opening=True):
            cost = len(encode(item)) + 1
            if cost > budget:
                break
            selected.append(item)
            budget -= cost
        return selected

    def markdown(self):
        # Render only current values. Quotes and superseded versions stay in the gated local view.
        lines = ["# 个人档案", "", "由本机记忆库生成。请在陪伴面板核对来源和版本，直接编辑这里不会改变记忆。"]
        if not self.enabled:
            lines.extend(["", "档案已暂停或关闭。"])
        else:
            groups = {}
            for item in self.items():
                groups.setdefault(item["分类"], []).append(item)
            for group, rows in groups.items():
                lines.extend(["", "## " + escape(group), ""])
                for item in rows:
                    lines.append(f"- **{escape(item['topic'])}**　{escape(item['内容'])}　"
                                 f"（{item['性质']}，{item['陈述时间'][:10]}，{item['id']}）")
            if not groups:
                lines.extend(["", "还没有生效的事实。"])
        return "\n".join(lines) + "\n"


def escape(text):
    return re.sub(r"([\\`*_\[\]()<>#!|&~])", r"\\\1", text)
