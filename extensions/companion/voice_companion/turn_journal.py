"""Durable session IDs and delivery records for standalone LLM drivers."""

import logging
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TurnRecord:
    turn_id: str
    profile_id: str
    provider: str
    session_id: str | None
    status: str
    user_input: str
    visible_output: str
    delivery_state: str
    created_at: str
    updated_at: str


class TurnJournal:
    """Open a journal per event loop. Each mutation commits independently."""

    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=0.4)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS sessions (
                profile_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                session_id TEXT NOT NULL,
                PRIMARY KEY (profile_id, provider)
            );
            CREATE TABLE IF NOT EXISTS lookup_sessions (
                profile_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                session_id TEXT NOT NULL,
                PRIMARY KEY (profile_id, provider)
            );
            CREATE TABLE IF NOT EXISTS view_sessions (
                profile_id TEXT NOT NULL, provider TEXT NOT NULL, session_id TEXT NOT NULL,
                PRIMARY KEY (profile_id, provider)
            );
            CREATE TABLE IF NOT EXISTS voice_tool_versions (
                profile_id TEXT NOT NULL, provider TEXT NOT NULL, session_id TEXT NOT NULL,
                version INTEGER NOT NULL, PRIMARY KEY (profile_id, provider)
            );
            CREATE TABLE IF NOT EXISTS observed_threads (
                provider TEXT NOT NULL,
                session_id TEXT NOT NULL,
                PRIMARY KEY (provider, session_id)
            );
            CREATE TABLE IF NOT EXISTS turns (
                turn_id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                session_id TEXT,
                status TEXT NOT NULL,
                user_input TEXT NOT NULL,
                visible_output TEXT NOT NULL DEFAULT '',
                delivery_state TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        self._create_context_tables()
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._reconcile_sessions()
        self._diag_ready = self._create_diag_table()

    @property
    def connection(self) -> sqlite3.Connection:
        """Share the event-loop-owned connection with adjacent journal tables."""
        return self._db

    def _has_table(self, name: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def _create_context_tables(self) -> None:
        """Track conversation boundaries beside `turns`, whose columns stay rollback-compatible."""
        if self._has_table("profile_epochs"):
            return
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self._has_table("profile_epochs"):
                return
            self._db.execute("""
                CREATE TABLE profile_epochs (
                    profile_id TEXT PRIMARY KEY,
                    epoch INTEGER NOT NULL DEFAULT 0,
                    start_rowid INTEGER NOT NULL DEFAULT 0
                )
            """)
            self._db.execute("""
                CREATE TABLE provider_context_watermarks (
                    profile_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    turn_rowid INTEGER NOT NULL,
                    PRIMARY KEY (profile_id, provider, session_id)
                )
            """)
            # Older versions recorded a new conversation only by deleting its sessions. The oldest
            # surviving session therefore bounds the current one. Without any, treat all turns as past.
            self._db.execute("""
                INSERT INTO profile_epochs (profile_id, start_rowid)
                SELECT profile_id, COALESCE((
                    SELECT MIN(live.rowid) - 1 FROM turns AS live
                    JOIN sessions USING (profile_id, provider, session_id)
                    WHERE live.profile_id = past.profile_id
                ), MAX(past.rowid)) FROM turns AS past GROUP BY profile_id
            """)
            self._db.execute("""
                INSERT INTO provider_context_watermarks
                SELECT profile_id, provider, session_id, MAX(turns.rowid) FROM turns
                JOIN sessions USING (profile_id, provider, session_id)
                GROUP BY profile_id, provider, session_id
            """)

    def _create_diag_table(self) -> bool:
        return self._write_diag("""
            CREATE TABLE IF NOT EXISTS turn_diag (
                id INTEGER PRIMARY KEY,
                turn_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                source TEXT NOT NULL,
                sink TEXT NOT NULL,
                asr_engine TEXT,
                speech_ms REAL,
                rms REAL,
                partial_text TEXT,
                dropped_frames INTEGER,
                eou_reason TEXT,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

    def record_diag(self, *, turn_id: str, profile_id: str, source: str, sink: str, action: str,
                    asr_engine: str | None = None, speech_ms: float | None = None,
                    rms: float | None = None, partial_text: str | None = None,
                    dropped_frames: int | None = None, eou_reason: str | None = None) -> None:
        if not self._diag_ready:
            self._diag_ready = self._create_diag_table()
            if not self._diag_ready:
                return
        self._write_diag("""
            INSERT INTO turn_diag (turn_id, profile_id, source, sink, asr_engine, speech_ms,
                                   rms, partial_text, dropped_frames, eou_reason, action)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (turn_id, profile_id, source, sink, asr_engine, speech_ms,
              rms, partial_text, dropped_frames, eou_reason, action))

    def enable_metrics(self):
        return self._write_diag("""CREATE TABLE IF NOT EXISTS voice_metrics (
            turn_id TEXT PRIMARY KEY, details TEXT NOT NULL)""")

    def metrics(self, key, details):
        self._write_diag("INSERT OR REPLACE INTO voice_metrics VALUES (?,?)",
                         (key, json.dumps(details)))

    def _write_diag(self, sql: str, values: tuple = ()) -> bool:
        try:
            # Diagnostics share the journal connection but skip a busy database.
            timeout = self._db.execute("PRAGMA busy_timeout").fetchone()[0]
            self._db.execute("PRAGMA busy_timeout=0")
            try:
                with self._db:
                    self._db.execute(sql, values)
            finally:
                self._db.execute(f"PRAGMA busy_timeout={timeout}")
        except (sqlite3.Error, OverflowError):
            LOGGER.debug("Could not write turn diagnostics", exc_info=True)
            return False
        return True

    def save_session(self, profile_id: str, provider: str, session_id: str) -> None:
        with self._db:
            self._db.execute("""
                INSERT INTO sessions VALUES (?, ?, ?)
                ON CONFLICT(profile_id, provider) DO UPDATE SET session_id=excluded.session_id
            """, (profile_id, provider, session_id))

    def get_session(self, profile_id: str, provider: str) -> str | None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._reconcile_sessions(profile_id)
            row = self._db.execute(
                "SELECT session_id FROM sessions WHERE profile_id=? AND provider=?", (profile_id, provider)
            ).fetchone()
        return row["session_id"] if row else None

    def session_matches(self, profile_id: str, provider: str, session_id: str) -> bool:
        """Status polling must never begin a writer transaction or change epochs."""
        return self._db.execute(
            "SELECT 1 FROM sessions WHERE profile_id=? AND provider=? AND session_id=?",
            (profile_id, provider, session_id),
        ).fetchone() is not None

    def current_epoch(self, profile_id: str) -> int:
        row = self._db.execute("SELECT epoch FROM profile_epochs WHERE profile_id=?", (profile_id,)).fetchone()
        return row[0] if row else 0

    def supports_lookup(self, profile_id, provider):
        row = self._db.execute("""
            SELECT l.session_id IS NOT NULL FROM sessions s
            LEFT JOIN lookup_sessions l USING (profile_id,provider,session_id)
            WHERE s.profile_id=? AND s.provider=?
        """, (profile_id, provider)).fetchone()
        return row is None or bool(row[0])

    def voice_tool_version(self, profile_id, provider):
        """None starts fresh, 0 predates voice_view, 1 only supports viewing."""
        row = self._db.execute("""
            SELECT COALESCE(t.version, v.session_id IS NOT NULL) FROM sessions s
            LEFT JOIN view_sessions v USING (profile_id,provider,session_id)
            LEFT JOIN voice_tool_versions t USING (profile_id,provider,session_id)
            WHERE s.profile_id=? AND s.provider=?
        """, (profile_id, provider)).fetchone()
        return None if row is None else row[0]

    def supports_view(self, profile_id, provider):
        return self.voice_tool_version(profile_id, provider) != 0

    def mark_observed(self, profile_id: str, provider: str, session_id: str) -> None:
        """Fence an image-only thread against later reuse, without recording a user turn."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if not self.session_matches(profile_id, provider, session_id):
                raise RuntimeError("Conversation changed before observation")
            self._db.execute("INSERT OR IGNORE INTO observed_threads VALUES (?, ?)", (provider, session_id))

    def bind_new_thread(self, profile_id: str, provider: str, epoch: int, session_id: str, *,
                        lookup=False, view=False, voice_version=1) -> None:
        """Accept a thread/start response only for a clean, still-current conversation."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self.current_epoch(profile_id) != epoch:
                raise RuntimeError("Conversation reset during thread start")
            inserted = self._db.execute("""
                INSERT INTO sessions SELECT :profile, :provider, :sid
                WHERE NOT EXISTS (SELECT 1 FROM sessions WHERE provider=:provider
                                  AND (session_id=:sid OR profile_id=:profile))
                  AND NOT EXISTS (SELECT 1 FROM turns WHERE provider=:provider AND session_id=:sid)
                  AND NOT EXISTS (SELECT 1 FROM observed_threads WHERE provider=:provider AND session_id=:sid)
            """, {"profile": profile_id, "provider": provider, "sid": session_id})
            if inserted.rowcount != 1:
                raise RuntimeError("Concurrent binding or reused provider thread")
            self._db.execute("DELETE FROM lookup_sessions WHERE profile_id=? AND provider=?", (profile_id, provider))
            self._db.execute("DELETE FROM view_sessions WHERE profile_id=? AND provider=?", (profile_id, provider))
            self._db.execute("DELETE FROM voice_tool_versions WHERE profile_id=? AND provider=?", (profile_id, provider))
            if view:
                self._db.execute("INSERT INTO view_sessions VALUES (?,?,?)", (profile_id, provider, session_id))
                self._db.execute("INSERT INTO voice_tool_versions VALUES (?,?,?,?)",
                                 (profile_id, provider, session_id, voice_version))
            if lookup:
                self._db.execute("INSERT INTO lookup_sessions VALUES (?,?,?)", (profile_id, provider, session_id))

    def bind_new_session(self, profile_id: str, provider: str, turn_id: str, session_id: str) -> None:
        """Bind a first provider event only to the still-current unbound turn."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            updated = self._db.execute("""
                UPDATE turns SET session_id=:sid, updated_at=CURRENT_TIMESTAMP
                WHERE profile_id=:profile AND provider=:provider AND turn_id=:turn
                  AND session_id IS NULL AND status='in_flight'
                  AND rowid > COALESCE((SELECT start_rowid FROM profile_epochs WHERE profile_id=:profile), 0)
                  AND NOT EXISTS (SELECT 1 FROM turns WHERE provider=:provider AND session_id=:sid)
                  AND NOT EXISTS (SELECT 1 FROM sessions WHERE provider=:provider
                                  AND (session_id=:sid OR profile_id=:profile))
            """, {"profile": profile_id, "provider": provider, "turn": turn_id, "sid": session_id})
            if updated.rowcount != 1:
                raise RuntimeError("Stale turn or reused provider session")
            self._db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (profile_id, provider, session_id))

    def _reconcile_sessions(self, profile_id: str | None = None) -> None:
        """Recover resets made by versions that only cleared Antigravity and Codex sessions."""
        # Legacy !new deleted the saved session IDs. Use the first replacement turn as
        # the boundary, or fence the profile's entire history if it has no replacement.
        self._db.execute("""
            WITH legacy_sessions AS (
                SELECT t.profile_id, MIN(t.rowid) AS first_turn, MAX(t.rowid) AS last_turn,
                       s.session_id IS NOT NULL AS live
                FROM turns AS t LEFT JOIN sessions AS s USING (profile_id, provider, session_id)
                LEFT JOIN profile_epochs AS e ON e.profile_id = t.profile_id
                WHERE (:profile IS NULL OR t.profile_id = :profile)
                AND t.provider IN ('agy', 'codex') AND t.session_id IS NOT NULL
                AND t.rowid > COALESCE(e.start_rowid, 0)
                GROUP BY t.profile_id, t.provider, t.session_id
            ), resets AS (
                SELECT profile_id, MAX(last_turn) AS last_cleared_turn
                FROM legacy_sessions WHERE NOT live GROUP BY profile_id
            )
            INSERT INTO profile_epochs (profile_id, epoch, start_rowid)
            SELECT r.profile_id, 1, COALESCE((
                SELECT MIN(s.first_turn) - 1 FROM legacy_sessions AS s
                WHERE s.live AND s.profile_id = r.profile_id AND s.first_turn > r.last_cleared_turn
            ), (SELECT MAX(t.rowid) FROM turns AS t WHERE t.profile_id = r.profile_id))
            FROM resets AS r WHERE 1
            ON CONFLICT(profile_id) DO UPDATE SET epoch = epoch + 1, start_rowid = excluded.start_rowid
        """, {"profile": profile_id})
        self._db.execute("""
            DELETE FROM sessions AS s WHERE (:profile IS NULL OR s.profile_id = :profile)
            AND (SELECT MAX(t.rowid) FROM turns AS t
                 WHERE t.profile_id=s.profile_id AND t.provider=s.provider AND t.session_id=s.session_id)
                <= (SELECT e.start_rowid FROM profile_epochs AS e WHERE e.profile_id=s.profile_id)
        """, {"profile": profile_id})

    def clear_session(self, profile_id: str, provider: str | None = None) -> None:
        with self._db:
            if provider is None:
                self._db.execute("DELETE FROM sessions WHERE profile_id=?", (profile_id,))
            else:
                self._db.execute(
                    "DELETE FROM sessions WHERE profile_id=? AND provider=?", (profile_id, provider)
                )

    def discard_unused_session(self, profile_id: str, provider: str, session_id: str) -> None:
        """Compensate a failed bootstrap without touching any replacement or used session."""
        with self._db:
            self._db.execute("""
                DELETE FROM sessions
                WHERE profile_id=:p AND provider=:driver AND session_id=:sid
                  AND NOT EXISTS (SELECT 1 FROM turns WHERE profile_id=:p
                                  AND provider=:driver AND session_id=:sid)
            """, {"p": profile_id, "driver": provider, "sid": session_id})

    def start_epoch(self, profile_id: str, *, before_reset=None) -> None:
        """Begin a new conversation: drop every provider session and fence off all earlier turns."""
        with self._db:
            if before_reset is not None:
                # A durable handoff and its boundary must either both commit or neither.
                self._db.execute("BEGIN IMMEDIATE")
                before_reset(self._db)
            self._db.execute("""
                INSERT INTO profile_epochs (profile_id, epoch, start_rowid)
                VALUES (?, 1, COALESCE((SELECT MAX(rowid) FROM turns), 0))
                ON CONFLICT(profile_id) DO UPDATE SET epoch=epoch + 1, start_rowid=excluded.start_rowid
            """, (profile_id,))
            self._db.execute("DELETE FROM provider_context_watermarks WHERE profile_id=?", (profile_id,))
            self._db.execute("DELETE FROM sessions WHERE profile_id=?", (profile_id,))

    def missing_context(self, profile_id: str, provider: str, session_id: str | None,
                        *, limit: int = 6) -> list[TurnRecord]:
        """Return the newest confirmed turns this provider session has not seen, oldest first."""
        rows = self._db.execute("""
            SELECT * FROM turns WHERE profile_id=:profile AND status='completed' AND delivery_state IN ('confirmed','delivered','sent','played')
            AND provider IN ('agy', 'codex', 'claude')
            AND TRIM(visible_output, char(9, 10, 13, 32)) <> ''
            AND (:session IS NULL OR NOT (provider=:provider AND session_id IS :session))
            AND rowid > MAX(
                COALESCE((SELECT start_rowid FROM profile_epochs WHERE profile_id=:profile), 0),
                COALESCE((SELECT turn_rowid FROM provider_context_watermarks
                          WHERE profile_id=:profile AND provider=:provider AND session_id=:session), 0)
            ) ORDER BY rowid DESC LIMIT :limit
        """, {"profile": profile_id, "provider": provider, "session": session_id, "limit": limit}).fetchall()
        return [TurnRecord(**dict(row)) for row in reversed(rows)]

    def mark_context_synced(self, profile_id: str, provider: str, session_id: str, turn_id: str) -> None:
        """Record that a provider session holds the conversation up to and including a turn."""
        with self._db:
            self._db.execute("""
                INSERT INTO provider_context_watermarks
                SELECT ?, ?, ?, rowid FROM turns WHERE turn_id=?
                ON CONFLICT(profile_id, provider, session_id)
                DO UPDATE SET turn_rowid=MAX(turn_rowid, excluded.turn_rowid)
            """, (profile_id, provider, session_id, turn_id))

    def has_session_turn(self, profile_id: str, provider: str, session_id: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM turns WHERE profile_id=? AND provider=? AND session_id=? AND status='completed' LIMIT 1",
            (profile_id, provider, session_id),
        ).fetchone() is not None

    def begin_turn(self, turn_id: str, profile_id: str, provider: str,
                   session_id: str | None, user_input: str) -> None:
        """Record admission before handing the request to a subprocess."""
        with self._db:
            self._db.execute("""
                INSERT INTO turns (turn_id, profile_id, provider, session_id, status, user_input)
                VALUES (?, ?, ?, ?, 'in_flight', ?)
            """, (turn_id, profile_id, provider, session_id, user_input))

    def update_turn(self, turn_id: str, *, status: str | None = None,
                    session_id: str | None = None, visible_output: str | None = None,
                    delivery_state: str | None = None) -> None:
        with self._db:
            result = self._db.execute("""
                UPDATE turns SET status=COALESCE(?, status), session_id=COALESCE(?, session_id),
                    visible_output=COALESCE(?, visible_output), delivery_state=COALESCE(?, delivery_state),
                    updated_at=CURRENT_TIMESTAMP WHERE turn_id=?
            """, (status, session_id, visible_output, delivery_state, turn_id))
            if result.rowcount != 1:
                raise KeyError(turn_id)

    def get_turn(self, turn_id: str) -> TurnRecord | None:
        row = self._db.execute("SELECT * FROM turns WHERE turn_id=?", (turn_id,)).fetchone()
        return TurnRecord(**dict(row)) if row else None

    def ambiguous_turns(self, profile_id: str | None = None) -> list[TurnRecord]:
        rows = self._db.execute("""
            SELECT * FROM turns WHERE status IN ('in_flight', 'ambiguous')
            AND (? IS NULL OR profile_id=?) ORDER BY created_at, rowid
        """, (profile_id, profile_id))
        return [TurnRecord(**dict(row)) for row in rows]

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        self.close()
