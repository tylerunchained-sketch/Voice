"""Session selection and versioned cursors. Keep original passages out of SQLite."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import stat

from .files import check_directory


@dataclass(frozen=True)
class Scope:
    audience: str
    mode: str
    session: str

    @property
    def reader(self):
        return self.audience, self.mode


@dataclass(frozen=True)
class Cursor:
    number: int = 0
    offset: int = 0
    next_number: int | None = 1
    next_offset: int = 0
    failures: int = 0
    checksum: str = ""
    revision: int = 0

    @classmethod
    def from_result(cls, result, checksum):
        more = result.get("next_offset")
        return cls(result["number"], result.get("offset", 0),
                   result["number"] if more is not None else result["next"], more or 0, checksum=checksum)

    def progress(self):
        return dict(number=self.number or None, offset=self.offset, next=self.next_number,
                    next_offset=self.next_offset, finished=self.next_number is None)


class State:
    def __init__(self, root: Path):
        self.path = root / "books.sqlite3"
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS book_selection (
                audience TEXT NOT NULL, mode TEXT NOT NULL, session TEXT NOT NULL, token TEXT NOT NULL,
                PRIMARY KEY (audience, mode, session))""")
            db.execute("""CREATE TABLE IF NOT EXISTS book_progress (
                audience TEXT NOT NULL, mode TEXT NOT NULL, token TEXT NOT NULL,
                number INTEGER NOT NULL, offset INTEGER NOT NULL, next_number INTEGER,
                next_offset INTEGER NOT NULL, failures INTEGER NOT NULL,
                checksum TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY (audience, mode, token))""")

    @contextmanager
    def connect(self):
        check_directory(self.path.parent)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("Invalid progress database")
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            yield db

    @staticmethod
    def _selected(db, scope):
        row = db.execute(
            "SELECT token FROM book_selection WHERE audience=? AND mode=? AND session=?",
            (*scope.reader, scope.session)).fetchone()
        return row[0] if row else None

    def load(self, scope: Scope):
        with self.connect() as db:
            db.execute("BEGIN")
            selected = self._selected(db, scope)
            rows = db.execute("""SELECT token,number,offset,next_number,next_offset,failures,checksum,revision
                FROM book_progress WHERE audience=? AND mode=?""", scope.reader)
            return selected, {key: Cursor(*values) for key, *values in rows}

    def save(self, scope: Scope, token: str, before: Cursor, after: Cursor | None, selected, *, select=True,
             active=lambda: True):
        """Compare the original checkpoint in the same transaction as the update."""
        key = (*scope.reader, token)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not active() or select and selected != self._selected(db, scope):
                return False
            row = db.execute("SELECT revision FROM book_progress WHERE audience=? AND mode=? AND token=?",
                             key).fetchone()
            if before.revision != (row[0] if row else 0):
                return False
            if after is not None:
                db.execute("""INSERT INTO book_progress VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(audience,mode,token) DO UPDATE SET
                    number=excluded.number,offset=excluded.offset,next_number=excluded.next_number,
                    next_offset=excluded.next_offset,failures=excluded.failures,checksum=excluded.checksum,
                    revision=excluded.revision""",
                           (*key, after.number, after.offset, after.next_number, after.next_offset,
                            after.failures, after.checksum, before.revision + 1))
            if select:
                db.execute("""INSERT INTO book_selection VALUES (?,?,?,?)
                    ON CONFLICT(audience,mode,session) DO UPDATE SET token=excluded.token""",
                           (*scope.reader, scope.session, token))
        return True
