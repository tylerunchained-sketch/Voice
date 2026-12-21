"""Versioned source material. Only the latest revision of a topic can be recalled."""

from .daily_memory import _contains_passage, _terms_for, _TERMINATORS
from .storage import digest, stamp
from .topic_match import matches, normalize, topic_query


def _known(db, audience, body, evidence):
    # A different topic or a shorter selection cannot resurrect a retired quote.
    needle = body.strip().rstrip(_TERMINATORS).lower()
    rows = db.execute(
        """SELECT quote,evidence FROM revisions WHERE audience=? AND
           (evidence=? OR instr(lower(quote),?) OR instr(?,lower(rtrim(trim(quote),?))))""",
        (audience, evidence, needle, needle, _TERMINATORS),
    )
    for previous, original in rows:
        previous = previous.strip().rstrip(_TERMINATORS).lower()
        if (original == evidence or _contains_passage(previous, needle)
                or _contains_passage(needle, previous)):
            return True
    return False


def revise(db, audience, ticket, source, occurred, text, action, term, body, expected, aliases=()):
    """An optional selection can create a topic once. Only a direct command can revise it."""
    head = db.execute(
        "SELECT * FROM revisions WHERE audience=? AND topic=? ORDER BY version DESC LIMIT 1",
        (audience, term),
    ).fetchone()
    version = head["version"] if head else 0
    evidence = digest(text)
    if action == "optional" and (head or _known(db, audience, body, evidence)):
        return
    if expected is not None and expected != version:
        return "原话版本不符，未更改。"
    if (head and (head["retired"] or occurred < head["created"])) or (not head and action in ("更正", "撤回")):
        return "没有可更改的当前原话。"
    if head:
        # A correction also retires the dialogue that supplied this quote and its dependent notes.
        db.execute("UPDATE life_turns SET hidden=1 WHERE audience=? AND ticket=?", (audience, head["ticket"]))
    row = db.execute(
        """INSERT INTO revisions(audience,topic,version,ticket,source,created,quote,retired,evidence)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (audience, term, version + 1, ticket, source, occurred, body, action == "撤回", evidence),
    )
    if action != "撤回":
        db.executemany("INSERT INTO terms VALUES(?,?,?)",
                       ((t[:2], t, row.lastrowid) for t in (aliases or _terms_for(term, body, False))))
    if action == "optional":
        return "Q" + str(row.lastrowid)
    return f"已{action}【{term}】v{version + 1}。"


def _item(row):
    base = dict(id="Q" + str(row["id"]), topic=row["topic"], version=row["version"])
    when = stamp(row["created"])
    source = row["source"]
    if source in ("document", "profile_document"):
        label = "资料摘录" if source == "profile_document" else "文档摘录"
        return {**base, "来源": label, "入库时间": when, "摘录": row["quote"]}
    if source in ("voice_summary", "text_summary"):
        label = "语音转写摘要" if source == "voice_summary" else "文字摘要"
        return {**base, "来源": label, "记录时间": when, "大意": row["quote"]}
    if source not in ("discord_voice", "discord_text"):
        return {**base, "来源": "来源待核对", "记录时间": when, "记录": row["quote"]}
    return {
        **base, "quote": row["quote"], "时间": when,
        "渠道": "语音转写" if source == "discord_voice" else "文字",
    }


_LIVE = """r.audience=? AND NOT r.retired AND r.version=(
    SELECT max(version) FROM revisions WHERE audience=r.audience AND topic=r.topic)"""


def profile(db, audience, topics):
    for name in topics:
        row = db.execute(f"SELECT r.* FROM revisions r WHERE {_LIVE} AND r.topic=?",
                         (audience, normalize(name))).fetchone()
        if row:
            yield _item(row)


def live(db, audience, number):
    return bool(db.execute(f"SELECT 1 FROM revisions r WHERE {_LIVE} AND r.id=?", (audience, number)).fetchone())


def select(db, audience, topic="", *, manual=False):
    """Use aliases for automatic recall. Only direct speech belongs in an unprompted quote menu."""
    query = topic_query(topic)
    if topic and not query:
        return
    if not query or manual:
        rows = db.execute(f"SELECT r.* FROM revisions r WHERE {_LIVE} ORDER BY r.created DESC,r.id DESC",
                          (audience,))
        for row in rows:
            if not manual and row["source"] not in ("discord_text", "discord_voice"):
                continue
            item = _item(row)
            if (not query or query == item["id"].casefold() or query in stamp(row["created"])
                    or matches(query, normalize(row["quote"])) or matches(query, item["topic"])
                    or any(matches(t[0], query) or matches(query, t[0]) for t in
                           db.execute("SELECT term FROM terms WHERE revision=?", (row["id"],)))):
                yield item
        return
    prefixes = tuple({query[i:i + 2] for i in range(len(query) - 1)})
    if not prefixes:
        return
    db.create_function("matches", 1, lambda term: matches(term, query), deterministic=True)
    rows = db.execute(
        f"""SELECT r.* FROM terms t JOIN revisions r ON r.id=t.revision
            WHERE {_LIVE} AND t.prefix IN ({','.join('?' for _ in prefixes)}) AND matches(t.term)
            GROUP BY r.id ORDER BY count(*) DESC,max(length(t.term)) DESC,r.created DESC,r.id DESC""",
        (audience, *prefixes),
    )
    for row in rows:
        yield _item(row)
