"""SQLite session persistence and short ID allocation (Spec 01)."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import (
    CandidateItem,
    CandidateStatus,
    DriveFilter,
    NormalizedCandidate,
    SlotStat,
)


class SessionStore:
    """Manages 24h TTL search sessions and candidate short IDs in SQLite."""

    def __init__(self, db_path: str | Path, ttl_hours: int = 24) -> None:
        self.db_path = Path(db_path).expanduser()
        self.ttl_hours = ttl_hours
        self._initialized = False

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    query TEXT NOT NULL,
                    drive_filter TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    fallback_triggered INTEGER NOT NULL,
                    slot_stats_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    short_id TEXT NOT NULL,
                    rank_score INTEGER NOT NULL,
                    drive_type TEXT NOT NULL,
                    share_id TEXT NOT NULL,
                    share_url TEXT NOT NULL,
                    passcode TEXT,
                    sources_json TEXT NOT NULL,
                    source_title TEXT NOT NULL,
                    extra_tags_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    invalid_reason TEXT,
                    inspection_json TEXT,
                    PRIMARY KEY (session_id, short_id)
                );
                """
            )
        self._initialized = True

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if not self._initialized:
            self.init_db()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    @staticmethod
    def _serialize_stats(slot_stats: list[SlotStat]) -> str:
        return json.dumps([stat.model_dump(mode="json") for stat in slot_stats])

    @staticmethod
    def _restore_candidate(row: sqlite3.Row) -> NormalizedCandidate:
        return NormalizedCandidate(
            drive_type=row["drive_type"],
            share_id=row["share_id"],
            share_url=row["share_url"],
            passcode=row["passcode"],
            sources=json.loads(row["sources_json"]),
            source_title=row["source_title"],
            consensus_score=row["rank_score"],
            extra_tags=json.loads(row["extra_tags_json"]),
        )

    @staticmethod
    def _insert_candidates(
        db: sqlite3.Connection,
        session_id: str,
        candidates: list[NormalizedCandidate],
        start: int = 1,
    ) -> None:
        db.executemany(
            """
            INSERT INTO candidates (
                session_id, short_id, rank_score, drive_type, share_id, share_url,
                passcode, sources_json, source_title, extra_tags_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                (
                    session_id,
                    f"c{index}",
                    candidate.consensus_score,
                    candidate.drive_type,
                    candidate.share_id,
                    candidate.share_url,
                    candidate.passcode,
                    json.dumps(candidate.sources),
                    candidate.source_title,
                    json.dumps(candidate.extra_tags),
                )
                for index, candidate in enumerate(candidates, start=start)
            ),
        )

    def purge_expired(self) -> int:
        with self._connection() as db:
            return db.execute(
                "DELETE FROM sessions WHERE created_at < ?",
                (time.time() - self.ttl_hours * 3600,),
            ).rowcount

    def create_session(
        self,
        *,
        query: str,
        drive_filter: DriveFilter,
        candidates: list[NormalizedCandidate],
        fallback_triggered: bool = False,
        slot_stats: list[SlotStat] | None = None,
    ) -> str:
        self.purge_expired()
        with self._connection() as db:
            while True:
                session_id = f"sess_{uuid4().hex[:8]}"
                inserted = db.execute(
                    """
                    INSERT INTO sessions (
                        session_id, query, drive_filter, created_at, fallback_triggered,
                        slot_stats_json
                    ) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO NOTHING
                    """,
                    (
                        session_id,
                        query,
                        drive_filter,
                        time.time(),
                        int(fallback_triggered),
                        self._serialize_stats(slot_stats or []),
                    ),
                )
                if inserted.rowcount:
                    break
            self._insert_candidates(db, session_id, candidates)
        return session_id

    def append_candidates(self, session_id: str, candidates: list[NormalizedCandidate]) -> int:
        """Merge ranked fallback results without replacing allocated candidate IDs."""
        self.get_session(session_id)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM candidates WHERE session_id = ?", (session_id,)
            ).fetchall()
            existing = {(row["drive_type"], row["share_id"]): row for row in rows}
            new_candidates = []
            for candidate in candidates:
                key = (candidate.drive_type, candidate.share_id)
                if key not in existing:
                    new_candidates.append(candidate)
                    existing[key] = None
                elif (row := existing[key]) is not None:
                    self._merge_candidate(db, row, candidate)
            start = 1 + max((int(row["short_id"][1:]) for row in rows), default=0)
            self._insert_candidates(db, session_id, new_candidates, start)
        return len(new_candidates)

    @staticmethod
    def _merge_candidate(
        db: sqlite3.Connection, row: sqlite3.Row, candidate: NormalizedCandidate
    ) -> None:
        retry = (
            row["status"] == "invalid"
            and row["invalid_reason"] == ErrorCode.PASSCODE_INVALID.value
            and bool(candidate.passcode)
            and candidate.passcode != row["passcode"]
        )
        if candidate == SessionStore._restore_candidate(row):
            return
        inspection = row["inspection_json"]
        if inspection is not None:
            item = CandidateItem.model_validate_json(inspection)
            item.sources = candidate.sources
            item.consensus_score = candidate.consensus_score
            item.source_title = candidate.source_title
            item.passcode = candidate.passcode
            inspection = item.model_dump_json()
        db.execute(
            """
            UPDATE candidates SET rank_score = ?, passcode = ?, sources_json = ?,
                source_title = ?, extra_tags_json = ?, inspection_json = ?,
                status = ?, invalid_reason = ?
            WHERE session_id = ? AND short_id = ?
            """,
            (
                candidate.consensus_score,
                candidate.passcode,
                json.dumps(candidate.sources),
                candidate.source_title,
                json.dumps(candidate.extra_tags),
                inspection,
                "pending" if retry else row["status"],
                None if retry else row["invalid_reason"],
                row["session_id"],
                row["short_id"],
            ),
        )

    def get_latest_session_id(self) -> str:
        self.purge_expired()
        with self._connection() as db:
            row = db.execute(
                "SELECT session_id FROM sessions ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if row is None:
            raise PanCliError(ErrorCode.SESSION_EXPIRED, "没有可用搜索会话，请重新搜索。")
        return row["session_id"]

    def get_session(self, session_id: str) -> dict:
        self.purge_expired()
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise PanCliError(
                ErrorCode.SESSION_EXPIRED, f"搜索会话 {session_id!r} 不存在或已过期。"
            )
        return {
            "session_id": row["session_id"],
            "query": row["query"],
            "drive_filter": row["drive_filter"],
            "created_at": row["created_at"],
            "fallback_triggered": bool(row["fallback_triggered"]),
            "slot_stats": json.loads(row["slot_stats_json"]),
        }

    def get_pending_candidates(
        self, session_id: str, limit: int = 8
    ) -> list[tuple[str, NormalizedCandidate]]:
        with self._connection() as db:
            rows = db.execute(
                """
                SELECT * FROM candidates WHERE session_id = ? AND status = 'pending'
                ORDER BY rank_score DESC, CAST(SUBSTR(short_id, 2) AS INTEGER) ASC LIMIT ?
                """,
                (session_id, max(0, limit)),
            ).fetchall()
        return [(row["short_id"], self._restore_candidate(row)) for row in rows]

    def count_pending(self, session_id: str) -> int:
        with self._connection() as db:
            return db.execute(
                "SELECT COUNT(*) FROM candidates WHERE session_id = ? AND status = 'pending'",
                (session_id,),
            ).fetchone()[0]

    def mark_candidate_valid(self, session_id: str, short_id: str, item: CandidateItem) -> None:
        with self._connection() as db:
            db.execute(
                """
                UPDATE candidates SET status = 'valid', inspection_json = ?, invalid_reason = NULL
                WHERE session_id = ? AND short_id = ?
                """,
                (item.model_dump_json(), session_id, short_id),
            )

    def mark_candidate_invalid(
        self, session_id: str, short_id: str, reason: str | None = None
    ) -> None:
        with self._connection() as db:
            db.execute(
                """
                UPDATE candidates SET status = 'invalid', inspection_json = NULL, invalid_reason = ?
                WHERE session_id = ? AND short_id = ?
                """,
                (reason, session_id, short_id),
            )

    def get_candidate(
        self, short_id: str, session_id: str | None = None
    ) -> tuple[str, CandidateStatus, NormalizedCandidate, CandidateItem | None]:
        if session_id is None:
            session_id = self.get_latest_session_id()
        else:
            self.get_session(session_id)
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM candidates WHERE session_id = ? AND short_id = ?",
                (session_id, short_id),
            ).fetchone()
        if row is None:
            raise PanCliError(ErrorCode.CANDIDATE_NOT_FOUND, f"找不到候选 {short_id!r}。")
        inspection = row["inspection_json"]
        item = CandidateItem.model_validate_json(inspection) if inspection is not None else None
        return session_id, row["status"], self._restore_candidate(row), item

    def update_session_meta(
        self,
        session_id: str,
        *,
        fallback_triggered: bool | None = None,
        slot_stats: list[SlotStat] | None = None,
    ) -> None:
        if fallback_triggered is None and slot_stats is None:
            return
        with self._connection() as db:
            db.execute(
                """
                UPDATE sessions SET fallback_triggered = COALESCE(?, fallback_triggered),
                    slot_stats_json = COALESCE(?, slot_stats_json)
                WHERE session_id = ?
                """,
                (
                    fallback_triggered,
                    self._serialize_stats(slot_stats) if slot_stats is not None else None,
                    session_id,
                ),
            )
