import sqlite3
from dataclasses import dataclass
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS prob_events (
    event_key TEXT PRIMARY KEY,
    relationship_id TEXT NOT NULL,
    turn_seq INTEGER NOT NULL,
    msg_hash TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    profile TEXT NOT NULL,
    kind TEXT NOT NULL,
    rule_id TEXT,
    raw_delta_milli INTEGER NOT NULL,
    applied_delta_milli INTEGER NOT NULL,
    multiplier INTEGER NOT NULL,
    points_before_milli INTEGER NOT NULL,
    points_after_milli INTEGER NOT NULL,
    day_key INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS anchor_memories (
    relationship_id TEXT NOT NULL,
    anchor_key TEXT NOT NULL,
    content TEXT NOT NULL,
    origin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(relationship_id, anchor_key)
);
"""

@dataclass
class CommitResult:
    inserted: bool
    event_key: str
    applied_delta_milli: int = 0

def open_ledger(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn

def write_audit(conn: sqlite3.Connection, audit_type: str, detail: str, created_at: str):
    conn.execute("INSERT INTO audit_log (type, detail, created_at) VALUES (?, ?, ?)", (audit_type, detail, created_at))
    conn.commit()

class LedgerView:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def count_recent(self, relationship_id: str, msg_hash: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM prob_events WHERE relationship_id = ? AND msg_hash = ?",
            (relationship_id, msg_hash)
        ).fetchone()
        return row[0] if row else 0

    def count_recent_family(self, relationship_id: str, rule_id: str) -> int:
        if rule_id == "none" or not rule_id:
            return 0
        row = self.conn.execute(
            "SELECT COUNT(*) FROM prob_events WHERE relationship_id = ? AND rule_id = ?",
            (relationship_id, rule_id)
        ).fetchone()
        return row[0] if row else 0

def commit_event(conn: sqlite3.Connection, event_key: str, relationship_id: str, turn_seq: int, msg_hash: str, policy_version: str, profile: str, kind: str, rule_id: str, raw_delta: int, applied: int, multiplier: int, before: int, after: int, day_key: int, created_at: str) -> CommitResult:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("SELECT applied_delta_milli FROM prob_events WHERE event_key = ?", (event_key,))
        row = cur.fetchone()
        if row is not None:
            conn.execute("COMMIT")
            return CommitResult(inserted=False, event_key=event_key, applied_delta_milli=row[0])
            
        conn.execute(
            "INSERT INTO prob_events (event_key, relationship_id, turn_seq, msg_hash, policy_version, profile, kind, rule_id, raw_delta_milli, applied_delta_milli, multiplier, points_before_milli, points_after_milli, day_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_key, relationship_id, turn_seq, msg_hash, policy_version, profile, kind, rule_id, raw_delta, applied, multiplier, before, after, day_key, created_at)
        )
        conn.execute("COMMIT")
        return CommitResult(inserted=True, event_key=event_key, applied_delta_milli=applied)
    except Exception:
        conn.execute("ROLLBACK")
        raise
