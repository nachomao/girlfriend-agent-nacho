"""SoulFrame R4 Phase 0: settlement event ledger (plan section 6).

SQLite, WAL, BEGIN IMMEDIATE; event_key is the idempotency key (turn_seq
based, reuses the stage-0 manifest signing). All deltas are fixed-point
milli-points. commit_settlement is the ONLY writer; replay support for
event-level rollback lives in DEPLOY.md (recompute from a pre-enable
snapshot by replaying surviving events in order).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from src.core.settlement import SettlementDecision, ExplicitEvent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settlement_events (
    event_key TEXT PRIMARY KEY,
    turn_seq INTEGER NOT NULL,
    policy_version TEXT NOT NULL,
    rule_id TEXT,
    event_kind TEXT NOT NULL,
    raw_delta_milli INTEGER NOT NULL,
    applied_delta_milli INTEGER NOT NULL,
    affinity_before_milli INTEGER NOT NULL,
    affinity_after_milli INTEGER NOT NULL,
    level_before INTEGER NOT NULL,
    level_after INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class CommitResult:
    inserted: bool          # False = duplicate event_key, nothing written
    event_key: str


def open_ledger(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_SCHEMA)
    conn.commit()
    return conn


def commit_settlement(
    conn: sqlite3.Connection,
    decision: SettlementDecision,
    event: ExplicitEvent,
    *,
    event_key: str,
    turn_seq: int,
    policy_version: str,
    expected_state_version: int | None = None,  # reserved: live state version check at deploy
    clock: datetime,
) -> CommitResult:
    """Insert one settlement event idempotently inside BEGIN IMMEDIATE."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "SELECT 1 FROM settlement_events WHERE event_key = ?", (event_key,)
        )
        if cur.fetchone() is not None:
            conn.execute("COMMIT")
            return CommitResult(inserted=False, event_key=event_key)
        conn.execute(
            "INSERT INTO settlement_events (event_key, turn_seq, policy_version,"
            " rule_id, event_kind, raw_delta_milli, applied_delta_milli,"
            " affinity_before_milli, affinity_after_milli, level_before,"
            " level_after, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_key, turn_seq, policy_version, decision.rule_id,
                decision.event_kind, decision.raw_delta_milli,
                decision.applied_delta_milli, decision.intimacy_before_milli,
                decision.intimacy_after_milli, decision.level_before,
                decision.level_after, clock.isoformat(),
            ),
        )
        conn.execute("COMMIT")
        return CommitResult(inserted=True, event_key=event_key)
    except Exception:
        conn.execute("ROLLBACK")
        raise


def daily_extended_gained_milli(conn: sqlite3.Connection, day: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(applied_delta_milli),0) FROM settlement_events"
        " WHERE substr(created_at,1,10) = ? AND event_kind != 'unknown'",
        (day,),
    ).fetchone()
    return int(row[0])
