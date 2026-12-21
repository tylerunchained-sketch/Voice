"""Stage private notes with drafts, then acknowledge them exactly once in the memory store."""

from dataclasses import asdict
import json
import sqlite3

from .recollections import Note, View
from .storage import current, encode, identifier, policy, timestamp


class _Interrupted(Exception):
    pass


class Closing:
    def stage_closing(self, db, *, audience, session, turn_id, day, entries, created):
        """Run in the caller's solitude transaction. Never commit or schedule a message here."""
        if not db.in_transaction:
            raise ValueError("Staging requires the draft transaction")
        if not identifier(day) or not identifier(turn_id) or not isinstance(entries, list):
            raise ValueError("Invalid closing submission")
        visit = self._visits.pop((audience, "solitude", session, turn_id), None)
        with self.store.connect() as source:
            settings = policy(source, audience)
            if (not current(source, audience, "solitude", session) or settings.paused or not settings.notes
                    or (visit and (visit.generation != settings.generation or visit.review))):
                return 0
        offered = visit.offered if visit else set()
        notes = [asdict(note) for item in entries if (note := Note.parse(item, offered))]
        if not notes:
            return 0
        db.execute("""CREATE TABLE IF NOT EXISTS closing_memories(
            audience TEXT NOT NULL, day TEXT NOT NULL, created REAL NOT NULL, entries TEXT NOT NULL,
            PRIMARY KEY(audience,day))""")
        db.execute("INSERT INTO closing_memories VALUES(?,?,?,?)", (audience, day, timestamp(created), encode(notes)))
        return len(notes)

    def recover_closing(self, db, *, audience, day=None, permitted=lambda: True):
        """A lost acknowledgement never inserts a second copy or revives a withdrawn note."""
        if not db.in_transaction:
            raise ValueError("Recovery requires the solitude transaction")
        if not permitted() or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='closing_memories'").fetchone():
            return
        row = db.execute(
            """SELECT day,created,entries FROM closing_memories WHERE audience=?
               AND (? IS NULL OR day=?) ORDER BY day LIMIT 1""",
            (audience, day, day),
        ).fetchone()
        if not row:
            return
        day, created, payload = row
        try:
            with self.store.connect(write=True, idle=True) as target:
                settings = policy(target, audience)
                if not permitted() or settings.paused or not settings.notes:
                    return
                if target.execute("INSERT OR IGNORE INTO life_closings VALUES(?,?)", (audience, day)).rowcount:
                    notes = [Note.parse(item, None) for item in json.loads(payload)]
                    if not all(notes):
                        raise ValueError("Invalid staged note")
                    View(self, target, audience, settings).save(notes, "独处:" + day, created)
                if not permitted():
                    raise _Interrupted()
        except _Interrupted:
            return
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return
            raise
        if permitted():
            db.execute("DELETE FROM closing_memories WHERE audience=? AND day=?", (audience, day))
            return day
