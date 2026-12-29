"""Incremental, read-only discovery of local T3 Code v2 assistant replies."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3

FINAL_TTL_S = 600.0
PROJECTION_WAIT_S = 60
STARTUP_TAIL = 4096


@dataclass(frozen=True)
class Reply:
    thread_id: str
    run_id: str
    status: str
    texts: tuple[str, ...]
    commentary: bool = False
    incomplete: bool = False
    completed_at: float = float("inf")
    message_ids: tuple[str, ...] = ()


# The CLI lists just one project at a time. Use the global sequence, never a
# directory walk or an assumption about which project currently has focus.
# Read IDs from events, but resolve status and text against the *current*
# projection so cancelled, withdrawn and deleted items cannot be resurrected.
_CHANGES = """
    SELECT stream_id,
           CASE WHEN event_type = 'run.updated' THEN json_extract(payload_json, '$.id')
                ELSE json_extract(payload_json, '$.runId') END, sequence, event_type
    FROM orchestration_events
    WHERE sequence > ? AND sequence <= ? AND application_event_version = 2
      AND aggregate_kind = 'thread' AND event_type IN ('run.updated', 'message.updated', 'turn-item.updated')
      AND julianday(occurred_at) > julianday(?) AND json_valid(payload_json)
      AND (event_type = 'run.updated' OR
           (event_type = 'message.updated' AND json_extract(payload_json, '$.role') = 'assistant') OR
           (event_type = 'turn-item.updated' AND json_extract(payload_json, '$.type') = 'assistant_message'))
    ORDER BY sequence
"""

_STATUS = """
    SELECT r.status, r.completed_at, julianday(r.completed_at)
    FROM orchestration_v2_projection_runs r
    JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
    JOIN projection_projects p ON p.project_id = t.project_id
    WHERE r.thread_id = ? AND r.run_id = ?
      AND p.deleted_at IS NULL AND p.archived_at IS NULL
      AND t.deleted_at IS NULL AND t.archived_at IS NULL
      AND json_valid(t.payload_json) AND json_valid(r.payload_json)
      AND json_extract(t.payload_json, '$.createdBy') = 'user'
      AND ((json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
            AND json_extract(t.payload_json, '$.lineage.relationshipToParent') IS NULL)
           OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'fork')
      AND NOT coalesce(json_extract(t.payload_json, '$.lineage.sideChat'), 0)
      AND NOT coalesce(json_extract(t.payload_json, '$.lineage.workflowStep'), 0)
      AND json_extract(t.payload_json, '$.delegatedFrom') IS NULL
      AND json_extract(t.payload_json, '$.workflowRun') IS NULL
      AND json_extract(r.payload_json, '$.delegatedTaskId') IS NULL
"""

_MESSAGES = """
    SELECT CASE WHEN json_extract(i.payload_json, '$.textOmitted') = 1
                THEN json_extract(m.payload_json, '$.text')
                ELSE json_extract(i.payload_json, '$.text') END,
           json_extract(i.payload_json, '$.phase'),
           i.status, json_extract(i.payload_json, '$.streaming'),
           json_extract(m.payload_json, '$.streaming') OR {streaming}, julianday(m.updated_at), m.message_id
    FROM orchestration_v2_projection_turn_items i
    LEFT JOIN orchestration_v2_projection_messages m
      ON m.message_id = json_extract(i.payload_json, '$.messageId')
    WHERE i.thread_id = ? AND i.run_id = ? AND i.type = 'assistant_message'
      AND i.status IN ('pending', 'running', 'waiting', 'completed')
      AND json_valid(i.payload_json)
      AND (m.message_id IS NULL OR (
           m.thread_id = i.thread_id AND m.run_id = i.run_id AND m.role = 'assistant'
           AND json_valid(m.payload_json)
           AND julianday(m.created_at) > julianday(?)
           AND julianday(coalesce(?, m.updated_at)) > julianday(?)
           AND json_extract(m.payload_json, '$.senderThreadId') IS NULL
           AND json_extract(m.payload_json, '$.notification') IS NULL))
    ORDER BY i.ordinal DESC LIMIT ?
"""


_TAIL = "SELECT sequence, event_id FROM orchestration_events ORDER BY sequence DESC LIMIT 1"


class T3Activity:
    def __init__(self, database=None, *, now=lambda: datetime.now(timezone.utc)):
        home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3").expanduser()
        self.database = database or home / "userdata" / "statev2.sqlite"
        self._now = now
        self._since = now().isoformat(timespec="milliseconds")
        self.epoch = 0
        self._retry = {}
        self._messages = None
        # Pin the sequence at activation, before the worker's first poll. A
        # late insert can have an older occurred_at than earlier inserts.
        try:
            with self._snapshot(timeout=0) as db:
                self._cursor = db.execute(_TAIL).fetchone() or (0, None)
        except RuntimeError:
            self._cursor = None

    @contextmanager
    def _snapshot(self, timeout=0.2):
        try:
            with closing(sqlite3.connect(self.database.absolute().as_uri() + "?mode=ro",
                                         uri=True, timeout=timeout)) as db:
                db.execute("PRAGMA query_only = ON")
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("BEGIN")
                yield db
        except (sqlite3.Error, OSError, ValueError) as error:
            raise RuntimeError("暂时无法读取本机 T3 回复。") from error

    def read(self, recheck, limit):
        """One short snapshot. Never advance past a failed read or hold a lock during playback."""
        with self._snapshot() as db:
            now = self._now()
            cursor = db.execute(_TAIL).fetchone() or (0, None)
            if self._cursor and self._cursor[0] and not db.execute(
                    "SELECT 1 FROM orchestration_events WHERE sequence = ? AND event_id = ?",
                    self._cursor).fetchone():
                # IDs and queued speech from the previous database are invalid.
                self._since = now.isoformat(timespec="milliseconds")
                self._cursor = cursor
                self._retry.clear()
                self._messages = None
                self.epoch += 1
                return []
            cutoff = (now - timedelta(seconds=FINAL_TTL_S)).isoformat(timespec="milliseconds")
            end = cursor[0]
            if self._cursor is None:
                # No database at activation. Limit cold recovery by indexed
                # sequence range, never by a backwards scan for a timestamp.
                start = max(0, end - STARTUP_TAIL)
                event_cutoff = max(self._since, cutoff)
            else:
                start, event_cutoff = self._cursor[0], cutoff

            retry = {key: times for key, times in self._retry.items() if times[1] > now}
            expired = self._retry.keys() - retry.keys()
            changed = dict.fromkeys(key for key, (due, _) in retry.items() if due <= now)
            order = {}
            for tid, rid, sequence, kind in db.execute(_CHANGES, (start, end, event_cutoff)):
                if not isinstance(tid, str) or not isinstance(rid, str) or not tid or not rid:
                    continue
                key = tid, rid
                changed[key] = None
                if key not in order or kind == "run.updated":
                    order[key] = sequence
                retry[key] = (now, now + timedelta(seconds=PROJECTION_WAIT_S))
            changed.update(dict.fromkeys(recheck))

            replies = [Reply(tid, rid, "", ()) for tid, rid in expired - changed.keys()]
            for key in changed:
                reply = self._reply(db, *key, limit, cutoff)
                replies.append(reply)
                if reply.incomplete:
                    # The projection can catch up without another event.
                    deadline = retry[key][1] if key in retry else now + timedelta(seconds=PROJECTION_WAIT_S)
                    retry[key] = (now + timedelta(seconds=2), deadline)
                else:
                    retry.pop(key, None)
            self._retry = retry
            self._cursor = cursor
            # A run's first update may precede several faster turns.
            return sorted(replies, key=lambda r: (r.completed_at, order.get((r.thread_id, r.run_id), 0)))

    def _reply(self, db, tid, rid, limit, cutoff):
        row = db.execute(_STATUS, (tid, rid)).fetchone()
        if not row:
            # Do not keep polling known private, hidden or archived threads.
            exists = db.execute("SELECT 1 FROM orchestration_v2_projection_runs r "
                                "JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id "
                                "JOIN projection_projects p ON p.project_id = t.project_id "
                                "WHERE r.thread_id = ? AND r.run_id = ?", (tid, rid)).fetchone()
            return Reply(tid, rid, "", (), incomplete=not exists)
        status, completed, stamp = row
        if status not in ("running", "waiting", "completed"):
            return Reply(tid, rid, status, ())
        if self._messages is None:
            fields = {col[1] for col in db.execute("PRAGMA table_info(orchestration_v2_projection_messages)")}
            self._messages = _MESSAGES.format(streaming="m.streaming" if "streaming" in fields else "0")
        count = limit if status == "running" else 1
        rows = db.execute(self._messages, (tid, rid, self._since, completed, cutoff, count)).fetchall()
        if not rows:
            return Reply(tid, rid, status, (), incomplete=True)
        text, phase, state, item_streaming, message_streaming, updated, mid = rows[0]
        if status in ("waiting", "completed"):
            # A pause or completion may arrive before either projection.
            # Never combine the newest phase with an older message's body.
            settled = state == "completed" or (status == "waiting" and state == "waiting")
            if (not settled or item_streaming or message_streaming or not mid
                    or not isinstance(text, str) or not text.strip() or phase == "partial_answer"
                    or (status == "completed" and phase == "commentary")):
                return Reply(tid, rid, status, (), incomplete=True)
            if status == "waiting":
                stamp = updated
            return Reply(tid, rid, status, (text,), phase == "commentary",
                         completed_at=stamp or float("inf"), message_ids=(mid,))
        messages = [(body, message_id) for body, *_, message_id in reversed(rows)
                    if message_id and isinstance(body, str) and body.strip()]
        return Reply(tid, rid, status, tuple(body for body, _ in messages),
                     message_ids=tuple(message_id for _, message_id in messages))
