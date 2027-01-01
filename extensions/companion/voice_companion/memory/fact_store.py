"""Additive tables. Older readers keep their original v1 tables and version."""
from pathlib import Path
from tempfile import NamedTemporaryFile
import os


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS profile_state(
        audience TEXT PRIMARY KEY, enabled INTEGER NOT NULL, cursor INTEGER NOT NULL, initial_limit INTEGER NOT NULL,
        history_cursor INTEGER NOT NULL DEFAULT 0, history_until INTEGER NOT NULL DEFAULT 0,
        claim TEXT, until_time REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        dirty INTEGER NOT NULL DEFAULT 1) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS profile_excluded(
        audience TEXT NOT NULL, turn INTEGER NOT NULL, PRIMARY KEY(audience,turn)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS profile_facts(
        id INTEGER PRIMARY KEY, audience TEXT NOT NULL, slot TEXT NOT NULL, topic TEXT NOT NULL,
        category TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, state TEXT NOT NULL,
        reason TEXT NOT NULL, prior INTEGER, change TEXT NOT NULL,
        occurred REAL NOT NULL, recorded REAL NOT NULL, ended REAL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS profile_head ON profile_facts(audience,slot)
       WHERE state='active'""",
    """CREATE INDEX IF NOT EXISTS profile_topics ON profile_facts(audience,slot,state)""",
    """CREATE TABLE IF NOT EXISTS profile_evidence(
        audience TEXT NOT NULL, source TEXT NOT NULL, slot TEXT NOT NULL, fact INTEGER NOT NULL,
        quote TEXT NOT NULL, checksum TEXT NOT NULL, occurred REAL NOT NULL, trusted INTEGER NOT NULL,
        PRIMARY KEY(audience,source,slot), FOREIGN KEY(fact) REFERENCES profile_facts(id)) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS profile_proof ON profile_evidence(fact,occurred DESC)",
    """CREATE TABLE IF NOT EXISTS profile_mutes(
        audience TEXT NOT NULL, label TEXT NOT NULL, since REAL NOT NULL, resumed REAL,
        PRIMARY KEY(audience,label)) WITHOUT ROWID""",
)


def migrate(db):
    for statement in SCHEMA:
        db.execute(statement)


def ready(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'profile_%'")}
    return {"profile_state", "profile_excluded", "profile_facts", "profile_evidence", "profile_mutes"} <= names


def configure(db, audience, enabled):
    previous = db.execute("SELECT enabled FROM profile_state WHERE audience=?", (audience,)).fetchone()
    if not previous and not enabled or previous and bool(previous[0]) == enabled:
        return False
    # Opt-in covers new messages only. A separate, bounded import may be requested locally.
    ceiling = db.execute("SELECT coalesce(max(id),0) FROM life_turns WHERE audience=?", (audience,)).fetchone()[0]
    db.execute("""INSERT INTO profile_state(audience,enabled,cursor,initial_limit) VALUES(?,?,?,?)
                  ON CONFLICT(audience) DO UPDATE SET enabled=excluded.enabled, cursor=excluded.cursor,
                  dirty=1,claim=NULL,until_time=0,attempts=0""", (audience, enabled, ceiling, ceiling))
    return True


def invalidate(db, audience):
    db.execute("UPDATE profile_state SET dirty=1, claim=NULL, until_time=0, attempts=0 WHERE audience=?",
               (audience,))
    db.execute("UPDATE sessions SET mark='',synced=0 WHERE audience=?", (audience,))


def snapshot_path(root, audience):
    from .storage import digest
    return Path(root) / ("个人档案-" + digest(audience)[:16] + ".md")


def _write(path, body):
    if path.resolve() != path or path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise OSError("档案快照路径被占用。")
    marker = "<!-- Voice Companion generated profile -->\n"
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            if f.readline() != marker:
                raise OSError("档案快照位置有其他文件。")
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="\n", delete=False) as f:
            temporary = Path(f.name)
            f.write(marker + body)
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def publish(db, root):
    """After committing the data, serialize publishers with other writers. Never use this file to recall."""
    from .facts import Profile

    if not db.execute("SELECT 1 FROM profile_state WHERE dirty").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    for audience, in db.execute("SELECT audience FROM profile_state WHERE dirty").fetchall():
        profile = Profile(db, audience)
        _write(snapshot_path(root, audience), profile.markdown())
        db.execute("UPDATE profile_state SET dirty=0 WHERE audience=?", (audience,))
