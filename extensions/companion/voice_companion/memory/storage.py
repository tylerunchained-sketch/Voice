"""One local SQLite store. No access to another application's journal or settings."""

from ..clock import zone
from . import fact_store
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import time


APPLICATION_ID = 0x56434D45
VERSION = 1
DDL = (
    """CREATE TABLE retention(
        audience TEXT PRIMARY KEY, paused INTEGER NOT NULL, dialogue INTEGER NOT NULL,
        quotes INTEGER NOT NULL, notes INTEGER NOT NULL, generation INTEGER NOT NULL,
        changed REAL NOT NULL)""",
    """CREATE TABLE events(
        audience TEXT NOT NULL, ticket TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(audience,ticket)) WITHOUT ROWID""",
    """CREATE TABLE sessions(
        audience TEXT NOT NULL, room TEXT NOT NULL, session TEXT NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 0,
        mark TEXT NOT NULL DEFAULT '', synced REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(audience,room,session)) WITHOUT ROWID""",
    """CREATE TABLE shown(
        audience TEXT NOT NULL, room TEXT NOT NULL, session TEXT NOT NULL, reference TEXT NOT NULL,
        PRIMARY KEY(audience,room,session,reference)) WITHOUT ROWID""",
    """CREATE TABLE life_turns(
        id INTEGER PRIMARY KEY, audience TEXT NOT NULL, session TEXT NOT NULL, ticket TEXT NOT NULL,
        source TEXT NOT NULL, occurred REAL NOT NULL, captured_at REAL, attachment INTEGER NOT NULL,
        user TEXT NOT NULL, assistant TEXT NOT NULL, delivered INTEGER NOT NULL,
        input_hash TEXT NOT NULL, output_hash TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0,
        UNIQUE(audience,ticket))""",
    "CREATE INDEX life_chronology ON life_turns(audience,occurred DESC,id DESC)",
    "CREATE INDEX session_turns ON life_turns(audience,session,id)",
    "CREATE INDEX delivered_turns ON life_turns(audience,session,occurred DESC,id DESC) WHERE NOT hidden AND delivered=1",
    """CREATE TABLE revisions(
        id INTEGER PRIMARY KEY, audience TEXT NOT NULL, topic TEXT NOT NULL, version INTEGER NOT NULL,
        ticket TEXT NOT NULL, source TEXT NOT NULL, created REAL NOT NULL, quote TEXT NOT NULL,
        retired INTEGER NOT NULL, evidence TEXT NOT NULL,
        UNIQUE(audience,topic,version), UNIQUE(audience,ticket))""",
    """CREATE TABLE terms(
        prefix TEXT NOT NULL, term TEXT NOT NULL, revision INTEGER REFERENCES revisions(id),
        PRIMARY KEY(prefix,term,revision)) WITHOUT ROWID""",
    """CREATE TABLE life_notes(
        id INTEGER PRIMARY KEY, audience TEXT NOT NULL, created REAL NOT NULL, topic TEXT NOT NULL,
        note TEXT NOT NULL, keep INTEGER NOT NULL, refs TEXT NOT NULL, origin TEXT NOT NULL,
        hidden INTEGER NOT NULL DEFAULT 0, UNIQUE(audience,origin,topic,note))""",
    "CREATE INDEX note_heads ON life_notes(audience,topic,created DESC,id DESC)",
    "CREATE INDEX note_chronology ON life_notes(audience,created DESC,id DESC)",
    """CREATE TABLE life_closings(
        audience TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY(audience,day))""",
    """CREATE TABLE life_reviews(
        id INTEGER PRIMARY KEY AUTOINCREMENT, audience TEXT NOT NULL, session TEXT NOT NULL,
        first_row INTEGER NOT NULL, last_row INTEGER NOT NULL, cursor INTEGER NOT NULL,
        ended REAL NOT NULL, retry_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        claim TEXT, run_session TEXT, UNIQUE(audience,session))""",
    """CREATE TABLE daily_window(
        audience TEXT NOT NULL, session TEXT NOT NULL, cycle INTEGER NOT NULL, tokens INTEGER NOT NULL,
        usable INTEGER NOT NULL, due INTEGER NOT NULL, reviewed INTEGER NOT NULL,
        retry_at REAL NOT NULL, missed INTEGER NOT NULL, claim TEXT, attempts INTEGER NOT NULL,
        PRIMARY KEY(audience,session))""",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def timestamp(when=None):
    if when is None:
        return time.time()
    if type(when) not in (int, float) or not math.isfinite(when) or not 0 <= when < 253402214400:
        raise ValueError("Invalid UTC timestamp")
    return float(when)


def stamp(when):
    return datetime.fromtimestamp(when, zone()).strftime("%Y-%m-%d %H:%M:%S %Z")


def identifier(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def room(role):
    return "daily" if role == "solitude" else role


def current(db, audience, role, session):
    if role not in ("daily", "solitude", "reading") or not identifier(audience) or not identifier(session):
        return False
    return not db.execute(
        "SELECT 1 FROM sessions WHERE audience=? AND room=? AND session=? AND closed",
        (audience, room(role), session),
    ).fetchone()


def context_epoch(db, audience, role, session):
    row = db.execute("SELECT epoch FROM sessions WHERE audience=? AND room=? AND session=?",
                     (audience, room(role), session)).fetchone()
    return row[0] if row else 0


@dataclass(frozen=True)
class Policy:
    paused: bool = False
    dialogue: bool = True
    quotes: bool = True
    notes: bool = True
    generation: int = 0
    changed: float = 0

    @property
    def enabled(self):
        return not self.paused and (self.dialogue or self.quotes or self.notes)


def policy(db, audience):
    if not identifier(audience):
        raise ValueError("Missing audience")
    row = db.execute("SELECT * FROM retention WHERE audience=?", (audience,)).fetchone()
    if not row:
        return Policy()
    return Policy(*(bool(row[k]) for k in ("paused", "dialogue", "quotes", "notes")),
                  row["generation"], row["changed"])


def set_policy(db, audience, previous, *, changed=None, **changes):
    db.execute(
        "INSERT OR REPLACE INTO retention VALUES(?,?,?,?,?,?,?)",
        (audience, *(changes.get(k, getattr(previous, k)) for k in ("paused", "dialogue", "quotes", "notes")),
         previous.generation + 1, previous.changed if changed is None else changed),
    )
    db.execute("DELETE FROM shown WHERE audience=?", (audience,))
    fact_store.invalidate(db, audience)


class Store:
    """Fresh handles per operation, with short, atomic writes and no writer during model calls."""

    def __init__(self, root):
        root = Path(root).absolute()
        if root.drive.startswith("\\") or root.parent == root or root.resolve() != root:
            raise ValueError("Companion memory requires a local directory")
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "memory.sqlite3"
        self.closed = False
        if self.path.is_file() and self.path.stat().st_size:
            with self.connect() as db:
                if fact_store.ready(db):
                    return
        with self.connect(write=True, initialize=True):
            pass

    @contextmanager
    def connect(self, *, write=False, initialize=False, idle=False) -> Iterator[sqlite3.Connection]:
        if self.closed:
            raise RuntimeError("Memory closed")
        if self.path.resolve() != self.path or (self.path.exists() and self.path.stat().st_nlink != 1):
            raise ValueError("Invalid memory path")
        mode = "rwc" if initialize else "rw" if write else "ro"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True,
                                     timeout=0 if idle else 1 if write else 0.1)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if initialize and not app and not version and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                for statement in DDL:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute(f"PRAGMA user_version={VERSION}")
            elif (app, version) != (APPLICATION_ID, VERSION):
                raise sqlite3.DatabaseError("Unknown companion memory format")
            if initialize:
                fact_store.migrate(db)
            yield db
            if self.closed:
                raise RuntimeError("Memory closed")
            if write:
                db.commit()
                # Snapshot failures must not roll back or repeat a completed conversation.
                # The dirty flag survives so the next write (or explicit export) retries.
                try:
                    fact_store.publish(db, self.path.parent)
                except (OSError, UnicodeError, sqlite3.OperationalError):
                    db.rollback()
