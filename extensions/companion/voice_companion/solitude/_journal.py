"""Opt-in local journal shared by the private worker, daily conversation and diary."""
from ..clock import zone
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from ..books.files import check_directory
from ._turn import permitted


APPLICATION_ID = 0x5643534F
VERSION = 1
QUIET = 600
LEASE = 300
TOPIC_SECONDS = 240
MAX_AGE = 8 * 3600
SITES = {"bilibili": "B站", "youtube": "YouTube", "xiaohongshu": "小红书 / RedNote",
         "reddit": "Reddit", "x": "X"}
SOURCE_NAMES = {**SITES, "web": "维基百科", "public": "公开网页"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS daily_blocks(
       day TEXT PRIMARY KEY, policy TEXT NOT NULL, owner TEXT NOT NULL, phase TEXT NOT NULL,
       started INTEGER NOT NULL, retry INTEGER NOT NULL, failures INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS runs(
       id TEXT PRIMARY KEY, day TEXT NOT NULL, started INTEGER NOT NULL,
       calls INTEGER NOT NULL, kind TEXT NOT NULL, result TEXT NOT NULL, source TEXT)""",
    """CREATE TABLE IF NOT EXISTS reading_log(
       id TEXT PRIMARY KEY REFERENCES runs(id), policy TEXT NOT NULL, titles TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS notes(
       id TEXT PRIMARY KEY, created INTEGER NOT NULL, policy TEXT NOT NULL,
       kind TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL,
       terms TEXT NOT NULL, thought TEXT NOT NULL, question TEXT NOT NULL,
       state TEXT NOT NULL, message TEXT UNIQUE, claimed INTEGER, hidden INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS experience(
       id TEXT PRIMARY KEY REFERENCES runs(id), curiosity TEXT NOT NULL,
       finding TEXT NOT NULL, motive TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS contact_plans(
       id TEXT PRIMARY KEY REFERENCES notes(id), delay_seconds INTEGER NOT NULL
       CHECK(delay_seconds BETWEEN 0 AND 25200), reply_terms TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS routes(
       id TEXT PRIMARY KEY REFERENCES notes(id), target TEXT NOT NULL,
       request_id TEXT UNIQUE, confirmed REAL)""",
    """CREATE TABLE IF NOT EXISTS last_contact(
       policy TEXT PRIMARY KEY, occurred INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS hidden_attempts(
       id TEXT PRIMARY KEY REFERENCES runs(id))""",
    "CREATE INDEX IF NOT EXISTS runs_day ON runs(day)",
    "CREATE INDEX IF NOT EXISTS notes_policy ON notes(policy,created)",
    "CREATE INDEX IF NOT EXISTS notes_state ON notes(policy,state,created)",
    "CREATE INDEX IF NOT EXISTS notes_claimed ON notes(claimed)",
)


def local_datetime(at):
    return datetime.fromtimestamp(at, zone())


def stamp(at):
    return local_datetime(at).strftime("%Y-%m-%d %H:%M:%S %Z")


def digest(value):
    return sha256(value.encode()).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def snowflake(value):
    return isinstance(value, str) and bool(re.fullmatch("[1-9][0-9]{15,19}", value))


def message_time(row):
    # Prefer the gateway time if consistent with the local dispatch interval.
    created = ((int(row["message"]) >> 22) + 1420070400000) / 1000
    return created if abs(created - row["claimed"]) <= 60 else row["confirmed"] or row["claimed"]


def topics_used(db, day):
    return db.execute("""SELECT count(*) FROM runs WHERE day=? AND kind NOT IN ('game','chat')
                      AND result <> 'no_topic'""", (day,)).fetchone()[0]


def local(path, *, directory=False):
    if (not path.is_absolute() or path.drive.startswith("\\") or path.resolve(strict=True) != path
            or (not path.is_dir() if directory else not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError("独处需要独立的本机目录和文件")
    return path


class Journal:
    def __init__(self, root: Path, options: dict, *, library=None, memory=None, clock=time.time):
        self.root = Path(root).absolute()
        check_directory(self.root, create=True)
        self.path = self.root / "solitude.sqlite"
        self.options = options
        self.library = library
        self.memory = memory
        self.clock = clock
        self._since = {}
        self._activity = {}
        self._generation = 0
        self._decisions = {}
        self._choose_after = {}
        self._delivering = False
        self._closed = False
        with self.db(create=True, write=True) as db:
            signature = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (signature, version) == (0, 0):
                # The original journal predates an application ID. Accept its
                # known layout, but never attach tables to an unrelated store.
                if db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    runs = {r[1] for r in db.execute("PRAGMA table_info(runs)")}
                    notes = {r[1] for r in db.execute("PRAGMA table_info(notes)")}
                    if (not {"id", "day", "started", "calls", "kind", "result", "source"} <= runs
                            or not {"id", "created", "policy", "kind", "source", "title", "terms", "thought",
                                    "question", "state", "message", "claimed", "hidden"} <= notes):
                        raise sqlite3.DatabaseError("无法识别独处库")
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                db.execute(f"PRAGMA user_version={VERSION}")
            elif (signature, version) != (APPLICATION_ID, VERSION):
                raise sqlite3.DatabaseError("不支持的独处库版本")
            for sql in SCHEMA:
                db.execute(sql)

    def close(self):
        """Revoke all outstanding local opportunities without altering durable claims."""
        self._closed = True
        self._generation += 1
        self._decisions.clear()
        self._choose_after.clear()
        self._activity.clear()
        self._since.clear()

    @contextmanager
    def db(self, *, write=False, create=False):
        local(self.root, directory=True)
        if not create or self.path.exists() or self.path.is_symlink():
            local(self.path)
        mode = "rwc" if create else ("rw" if write else "ro")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=.4)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @property
    def limit(self):
        value = self.options.get("daily_topics", 5)
        return value if type(value) is int and 1 <= value <= 5 else 0

    def enabled(self, audience):
        return (not self._closed and isinstance(audience, str) and bool(audience.strip()) and "\0" not in audience
                and self.options.get("enabled") is True and not (self.root / "PAUSE").exists())

    @property
    def continuity(self):
        return (self.options.get("recall_enabled") is True
                and self.options.get("continuity_enabled", True) is True)

    def public_sources(self):
        sites = self.options.get("browser_sites", [])
        approved = [s for s in SITES if isinstance(sites, list) and s in sites]
        if self.options.get("web") is True:
            approved.append("web")
        if self.options.get("open_web") is True:
            approved.append("public")
        return approved

    @property
    def flexible(self):
        return self.options.get("flexible_contact") is True

    def target(self, audience):
        if (not self.enabled(audience) or self.options.get("delivery_enabled") is not True
                or self.options.get("questions") is not True):
            return None
        fields = {k: self.options.get(k) for k in ("guild_id", "user_id", "channel_id")}
        if all(map(snowflake, fields.values())) and len(set(fields.values())) == 3:
            return fields

    def allowed(self, audience, kind):
        return bool(self.target(audience) and (kind == "web" or self.flexible and
                    (kind in ("chat", "relationship", "book", "file") or kind in self.public_sources())))

    def route_current(self, row, audience):
        target = self.target(audience)
        if not target or row["policy"] != audience or not row["target"]:
            return False
        try:
            return json.loads(row["target"]) == target
        except (TypeError, ValueError):
            return False

    def named_book(self, name):
        names = self.options.get("named_books", self.options.get("books"))
        if (not isinstance(names, list) or not isinstance(name, str) or name not in names
                or not re.fullmatch(r"[\w -]{1,60}\.txt", name)):
            raise ValueError("未授权的阅读材料")
        path = local(self.root / "reading" / name)
        if not 0 < path.stat().st_size <= 262144:
            raise ValueError("指定材料为空或超过大小限制")
        body = path.read_text(encoding="utf-8-sig").strip()
        if not body:
            raise ValueError("指定材料为空")
        return digest(body), body

    def source_current(self, row, audience):
        if not self.enabled(audience) or row["hidden"] or row["policy"] != audience:
            return False
        kind = row["kind"]
        if kind in SOURCE_NAMES:
            return kind in self.public_sources()
        if kind == "chat":
            return self.flexible and bool(self.target(audience))
        try:
            if kind == "relationship":
                return bool(self.options.get("reflect") is True and self.memory
                            and isinstance(row["source"], str) and row["source"].startswith("Q")
                            and self.memory.visible(audience, row["source"]))
            if kind == "book":
                return self.named_book(row["title"])[0] == row["source"].split(":")[0]
            if kind == "file":
                return bool(self.options.get("books") is True and self.library
                            and self.library.current(row["title"], row["source"]))
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            pass
        return False

    def _end_turn(self, audience, session, turn_id):
        if self.memory and hasattr(self.memory, "cancel_turn"):
            self.memory.cancel_turn(audience=audience, role="solitude", session=session, turn_id=turn_id)

    def last_contact(self, audience):
        if not self.enabled(audience):
            return None
        previous = self._activity.get(audience)
        if self.continuity:
            with self.db() as db:
                row = db.execute("SELECT occurred FROM last_contact WHERE policy=?", (audience,)).fetchone()
                if row is not None:
                    previous = max(previous or 0, row[0])
        return previous

    def activity(self, audience, at=None):
        """Only genuine daily inputs belong here. Never infer presence or a reply."""
        if not self.enabled(audience):
            return
        now = self.clock()
        at = now if at is None else min(float(at), now)
        if not math.isfinite(at) or at <= 0:
            return
        self._generation += 1
        self._decisions.pop(audience, None)
        self._activity[audience] = max(self._activity.get(audience, at), at)
        self._since[audience] = now
        if self.continuity:
            with self.db(write=True) as db:
                db.execute("""INSERT INTO last_contact VALUES(?,?) ON CONFLICT(policy)
                           DO UPDATE SET occurred=max(occurred,excluded.occurred)""", (audience, at))

    def idle(self, audience, available, *, quiet_seconds=None):
        now = self.clock()
        if not self.enabled(audience) or not permitted(available):
            self._since.pop(audience, None)
            self._decisions.pop(audience, None)
            return 0
        if quiet_seconds is not None:
            seconds = max(0, quiet_seconds) if math.isfinite(quiet_seconds) else 0
            self._since[audience] = now - seconds
        since = self._since.setdefault(audience, now)
        if since > now:
            self._since[audience] = now
            return 0
        return max(0, now - max(since, self.last_contact(audience) or 0))
