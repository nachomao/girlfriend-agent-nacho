"""Authoritative relationship state and formal turn settlement for one data directory."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from src.core.config import Config
from src.core.models import RelationshipState


class SharedRelationshipError(RuntimeError):
    """An operation would restore or replace the legacy relationship snapshot."""


ROLLBACK_MESSAGE = (
    "Git rollback is unavailable in shared SQLite mode. "
    "Use gf_turn --export-relationship for an offline rollback."
)


@contextmanager
def write_transaction(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        yield


def read_last_turn(data_root: Path) -> dict:
    try:
        value = json.loads((data_root / "last_turn.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _legacy_seq(data_root: Path, last_turn: dict) -> int:
    seq = last_turn.get("seq", 0)
    highest = seq if type(seq) is int else 0
    try:
        with (data_root / "turn_audit.jsonl").open(encoding="utf-8", errors="replace") as f:
            for count, line in enumerate(f, 1):
                highest = max(highest, count)
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    for key in ("seq", "turn_seq"):
                        seq = row.get(key)
                        if type(seq) is int:
                            highest = max(highest, seq)
    except OSError:
        pass
    return highest


class RelationshipStore:
    def __init__(self, config: Config):
        self.config = config
        self.data_root = Path(config.data_dir) / "data"
        self.path = self.data_root / "gf_turn_settlement.sqlite3"

    @property
    def enabled(self) -> bool:
        # A failed or inaccessible database must never re-enable JSON writes.
        try:
            self.path.lstat()
        except FileNotFoundError:
            return False
        return True

    @contextmanager
    def guard(self):
        """Serialize cutover, legacy writes, and shared chat sidecars across processes."""
        self.data_root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.data_root / "gf_turn.lock", timeout=120)) as conn:
            with write_transaction(conn):
                yield

    @contextmanager
    def legacy_only(self, message: str):
        with self.guard():
            if self.enabled:
                raise SharedRelationshipError(message)
            yield

    @contextmanager
    def connect(self, *, existing: bool = False):
        # mode=rw may recover a hot journal after an interrupted writer and cannot create a new database.
        target = self.path.absolute().as_uri() + "?mode=rw" if existing else self.path
        with closing(sqlite3.connect(target, uri=existing, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def initialize(self, conn):
        """Create or upgrade the schema and import legacy state inside the caller's transaction."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS relationship (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                state_json TEXT NOT NULL,
                legacy_json TEXT,
                legacy_seq INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settled_turn (
                seq INTEGER PRIMARY KEY,
                turn_id TEXT UNIQUE,
                input_hash TEXT NOT NULL,
                ts TEXT NOT NULL,
                prev_layer TEXT,
                active_layer TEXT NOT NULL,
                state_json TEXT NOT NULL,
                session_json TEXT NOT NULL,
                card TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS relationship_event (
                seq INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                state_json TEXT NOT NULL
            )
        """)
        row = self._state_row(conn)
        if row is not None:
            return row
        for table in ("settled_turn", "relationship_event"):
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise RuntimeError("Relationship row is missing from a database with settled events")

        try:
            legacy_json = Path(self.config.relationship_config_path).read_bytes().decode("utf-8")
        except FileNotFoundError:
            legacy_json = None
        state = RelationshipState() if legacy_json is None else RelationshipState.model_validate_json(legacy_json)
        conn.execute(
            "INSERT INTO relationship VALUES (1, ?, ?, ?)",
            (state.model_dump_json(), legacy_json, _legacy_seq(self.data_root, read_last_turn(self.data_root))),
        )
        return self._state_row(conn)

    @staticmethod
    def _state_row(conn):
        return conn.execute("SELECT * FROM relationship WHERE singleton = 1").fetchone()

    def _read_snapshot(self):
        with self.connect(existing=True) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'relationship'"
            ).fetchone():
                return self._state_row(conn)
        return None

    def export_snapshot(self) -> dict | None:
        if not self.enabled:
            return None
        row = self._read_snapshot()
        if row is None:
            raise RuntimeError("Shared relationship initialization is incomplete; retry with chat or MCP status")
        original = json.loads(row["legacy_json"]) if row["legacy_json"] is not None else {}
        return {**original, **json.loads(row["state_json"])}

    def load(self) -> RelationshipState:
        row = self._read_snapshot() if self.enabled else None
        if row is not None:
            return RelationshipState.model_validate_json(row["state_json"])
        with self.guard():
            return self.load_locked()

    def load_locked(self) -> RelationshipState:
        """Load or initialize while holding the directory guard."""
        with self.connect() as conn, write_transaction(conn):
            row = self.initialize(conn)
            return RelationshipState.model_validate_json(row["state_json"])

    def update_locked(self, mutate, *, source: str | None = None):
        """Apply a mutation to fresh state and optionally record an unkeyed event."""
        with self.connect() as conn, write_transaction(conn):
            row = self.initialize(conn)
            state = mutate(RelationshipState.model_validate_json(row["state_json"]))
            state_json = state.model_dump_json()
            self.write_state(conn, state_json)
            seq = None
            if source is not None:
                seq = self.latest_seq(conn) + 1
                conn.execute(
                    "INSERT INTO relationship_event (seq, source, state_json) VALUES (?, ?, ?)",
                    (seq, source, state_json),
                )
            return state, seq

    @staticmethod
    def write_state(conn, state_json: str) -> None:
        conn.execute("UPDATE relationship SET state_json = ? WHERE singleton = 1", (state_json,))

    @staticmethod
    def latest_seq(conn) -> int:
        return conn.execute("""
            SELECT MAX(seq) FROM (
                SELECT legacy_seq AS seq FROM relationship WHERE singleton = 1
                UNION ALL SELECT MAX(seq) FROM settled_turn
                UNION ALL SELECT MAX(seq) FROM relationship_event
            )
        """).fetchone()[0]
