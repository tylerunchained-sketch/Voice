"""Optional, account-local project updates. Never open a project or its raw threads."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from .topic_match import matches, normalize, topic_query


LIFETIME = timedelta(days=14)
GENERIC = frozenset((
    "项目", "近况", "最近", "进度", "更新", "完成", "今天", "昨天", "明天",
    "project", "projects", "update", "updates", "recent", "today", "status",
    "idea", "research", "plan", "progress", "done", "想法", "调研", "计划", "进展", "已完成",
))


def _snapshot(path, cutoff):
    witness = path.with_suffix(".sqlite.head")
    for file in (path, witness):
        if file.resolve(strict=True) != file or file.stat().st_nlink != 1:
            return ()
    # This runs on the conversation path. Skip a locked snapshot instead of waiting for the writer.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("ATTACH DATABASE ? AS witness", (witness.as_uri() + "?mode=ro",))
        db.execute("BEGIN")
        if not db.execute("""SELECT 1 FROM main.generation JOIN witness.generation
                             USING(id, stamp) WHERE id=1""").fetchone():
            return ()
        return db.execute("""SELECT occurred, recorded, body FROM main.pulse_heads
                             WHERE occurred > ? AND length(body) <= 8192
                             ORDER BY occurred DESC, id LIMIT 1024""", (cutoff.isoformat(),)).fetchall()


def select(root, audience, role, text, at):
    """Return a small set of current summaries for this account and turn only."""
    if role not in ("daily", "reading", "solitude") or root.name != audience:
        return []
    query = topic_query(text)
    if not query and role != "solitude":
        return []
    now = datetime.fromtimestamp(at, timezone.utc)
    cutoff = now - LIFETIME
    try:
        rows = _snapshot(root / "ProjectPulse" / "delivery.sqlite", cutoff)
    except (OSError, RuntimeError, sqlite3.Error, UnicodeError):
        return []
    ranked = []
    for occurred, recorded, raw in rows:
        try:
            item = json.loads(raw)
            when = datetime.fromisoformat(occurred)
            if not (cutoff < when <= now and datetime.fromisoformat(recorded) <= now
                    and item["occurred"] == occurred and item["action"] in ("upsert", "private")
                    and item["audience"] == "voice"):
                continue
            summary, terms = item["summary"], item["terms"]
            if not (isinstance(summary, str) and isinstance(terms, list) and all(isinstance(t, str) for t in terms)):
                continue
            summary = summary.strip()
            if not 0 < len(summary) <= 400:
                continue
            # JSON can contain unpaired surrogates. Reject just this row before hashing the whole context.
            summary.encode("utf-8")
            score = 0
            if role != "solitude":
                hits = {t for t in map(normalize, terms) if t not in GENERIC
                        and sum(c.isalnum() for c in t) >= 2 and matches(t, query)}
                if not hits:
                    continue
                score = (len(hits) + min(max(map(len, hits)), 16) / 16) * ((when - cutoff) / LIFETIME)
            ranked.append((score, when, summary))
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            continue
    selected = []
    for _, when, summary in sorted(ranked, reverse=True):
        entry = {"时间": when.isoformat(), "摘要": summary}
        if entry not in selected:
            selected.append(entry)
        if len(selected) == 3:
            break
    return selected
