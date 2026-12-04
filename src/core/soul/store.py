"""SQLite WAL persistent substrate for girlfriend-agent's soul layer.

Stores versioned runtime state (self-model, affect, presence, planner progress),
working goals, work queue, procedural rules, semantic facts with temporal validity,
memory links, episodic records, pending discoveries, self-model revisions,
introspection events, risk-tiered pending evolutions, diary entries, sleep cycles,
maturity records, soul events, and persistent daily LLM API call caps.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from src.core.soul.types import (
    AffectState,
    BeliefCorrection,
    DiaryEntry,
    EvolutionCategory,
    EvolutionRiskLevel,
    EvolutionStatus,
    IntrospectionEvent,
    PendingDiscovery,
    PendingEvolution,
    PlannerProgress,
    PresenceState,
    ProceduralRule,
    RuntimeStateRecord,
    SelfModel,
    SelfModelRevision,
    SemanticFact,
    USER_PRESENCE_THRESHOLD_S,
    UserPresenceInfo,
    WorkItem,
    WorkItemSource,
    WorkItemStatus,
    WorkItemStats,
    WorkingGoal,
    utc_now_iso,
)

EPISODIC_RESTORE_GRACE_HOURS = 24
_EPISODIC_COLUMNS = (
    "id, agent_id, namespace, summary, kind, successes_json, failures_json, "
    "open_loops_json, importance, created_at"
)
_EPISODE_SUMMARY_QUERY = (
    "SELECT fact.id FROM memory_links AS link JOIN semantic_facts AS fact ON fact.id = link.source_id "
    "WHERE link.target_id = episode.id AND link.link_type = 'derived_from' "
    "AND fact.agent_id = episode.agent_id AND fact.namespace = episode.namespace "
    "AND fact.source_kind = 'sleep_compaction'"
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS soul_state_snapshots (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(agent_id, namespace)
);

CREATE TABLE IF NOT EXISTS working_memories (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    goal TEXT NOT NULL,
    plan_json TEXT NOT NULL DEFAULT '[]',
    blockers_json TEXT NOT NULL DEFAULT '[]',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    expires_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_items (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    priority INTEGER NOT NULL DEFAULT 0,
    parent_id TEXT,
    source TEXT NOT NULL DEFAULT 'planner',
    proof TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    verified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_work_items_status ON work_items(agent_id, namespace, status, priority DESC);

CREATE TABLE IF NOT EXISTS procedural_memories (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    rule_text TEXT NOT NULL,
    trigger_text TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    last_applied_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS semantic_facts (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    subject TEXT NOT NULL,
    key_name TEXT NOT NULL,
    value_text TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    source_count INTEGER NOT NULL DEFAULT 1,
    objectivity TEXT NOT NULL DEFAULT 'fact',
    source_kind TEXT NOT NULL DEFAULT 'conversation',
    source_ref TEXT NOT NULL DEFAULT '',
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    consolidated_into TEXT,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_semantic_active ON semantic_facts(agent_id, namespace, valid_until, consolidated_into);

CREATE TABLE IF NOT EXISTS memory_links (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    link_type TEXT NOT NULL DEFAULT 'derived_from',
    strength REAL NOT NULL DEFAULT 0.9,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source_id, target_id, link_type)
);
CREATE INDEX IF NOT EXISTS idx_memory_links_target ON memory_links(target_id, link_type);

CREATE TABLE IF NOT EXISTS episodic_records (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    summary TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'planner',
    successes_json TEXT NOT NULL DEFAULT '[]',
    failures_json TEXT NOT NULL DEFAULT '[]',
    open_loops_json TEXT NOT NULL DEFAULT '[]',
    importance REAL NOT NULL DEFAULT 0.6,
    created_at TEXT NOT NULL,
    archive_protected_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_episodic_created ON episodic_records(agent_id, namespace, created_at DESC);

CREATE TABLE IF NOT EXISTS episodic_archive (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    summary TEXT NOT NULL,
    kind TEXT NOT NULL,
    successes_json TEXT NOT NULL,
    failures_json TEXT NOT NULL,
    open_loops_json TEXT NOT NULL,
    importance REAL NOT NULL,
    created_at TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('sleep_compaction', 'capacity')),
    archived_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodic_archive_scope ON episodic_archive(agent_id, namespace, archived_at DESC, id);

CREATE TABLE IF NOT EXISTS pending_discoveries (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    summary TEXT NOT NULL,
    source_action TEXT NOT NULL,
    source_experiment_id TEXT NOT NULL DEFAULT '',
    importance REAL NOT NULL DEFAULT 0.6,
    surfaced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS self_model_revisions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    summary TEXT NOT NULL,
    strategy TEXT NOT NULL,
    next_question TEXT NOT NULL,
    previous_summary TEXT NOT NULL DEFAULT '',
    previous_strategy TEXT NOT NULL DEFAULT '',
    previous_next_question TEXT NOT NULL DEFAULT '',
    corrections_json TEXT NOT NULL DEFAULT '[]',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    trigger_action TEXT NOT NULL DEFAULT 'introspect',
    trigger_outcome TEXT NOT NULL DEFAULT 'success',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS introspection_events (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    purpose_alignment REAL NOT NULL DEFAULT 0.5,
    principle_alignment REAL NOT NULL DEFAULT 0.5,
    focus_alignment REAL NOT NULL DEFAULT 0.5,
    maturity_score REAL NOT NULL DEFAULT 0.3,
    summary TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    tensions_json TEXT NOT NULL DEFAULT '[]',
    existential_questions_json TEXT NOT NULL DEFAULT '[]',
    should_reflect_further INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_evolutions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL,
    code TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS diary_entries (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    tone TEXT NOT NULL DEFAULT 'sleep',
    summary TEXT NOT NULL,
    notable_events_json TEXT NOT NULL DEFAULT '[]',
    dominant_drives_json TEXT NOT NULL DEFAULT '[]',
    state_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep_cycles (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    summary TEXT NOT NULL,
    pruned_episodes INTEGER NOT NULL DEFAULT 0,
    diary_entry_id TEXT,
    slept_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maturity_records (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    stage TEXT NOT NULL,
    score REAL NOT NULL,
    summary TEXT NOT NULL,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS soul_events (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    planner_source TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    importance REAL NOT NULL DEFAULT 0.5,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_soul_events_kind ON soul_events(agent_id, namespace, kind, occurred_at DESC);

CREATE TABLE IF NOT EXISTS api_call_caps (
    key_suffix TEXT NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_suffix, date)
);
"""


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class SoulStore:
    """Thread-safe SQLite WAL store backing autonomous planning & self-cognition."""

    def __init__(self, db_path: str, agent_id: str = "girlfriend", namespace: str = "default"):
        self.db_path = db_path
        self.agent_id = agent_id
        self.namespace = namespace
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(_SCHEMA_SQL)
            if not self._has_episode_restore_column(conn):
                conn.execute("BEGIN IMMEDIATE")
                if not self._has_episode_restore_column(conn):
                    conn.execute("ALTER TABLE episodic_records ADD COLUMN archive_protected_until TEXT")

    @staticmethod
    def _has_episode_restore_column(conn: sqlite3.Connection) -> bool:
        return any(row["name"] == "archive_protected_until" for row in conn.execute("PRAGMA table_info(episodic_records)"))

    # ------------------------------------------------------------------
    # Runtime State Snapshot (SelfModel, Affect, Presence, Progress)
    # ------------------------------------------------------------------

    def get_runtime_state(self) -> RuntimeStateRecord:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT version, state_json, updated_at FROM soul_state_snapshots "
                "WHERE agent_id = ? AND namespace = ? LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        if not row:
            return self.upsert_state({})
        data = _safe_json_loads(row["state_json"], {})
        data["version"] = row["version"]
        data["updated_at"] = row["updated_at"]
        try:
            return RuntimeStateRecord.model_validate(data)
        except Exception:
            return RuntimeStateRecord()

    def get_self_model(self) -> SelfModel:
        return self.get_runtime_state().self_model

    def upsert_state(self, patch: dict[str, Any]) -> RuntimeStateRecord:
        now = utc_now_iso()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT version, state_json FROM soul_state_snapshots "
                "WHERE agent_id = ? AND namespace = ? LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
            prev = _safe_json_loads(row["state_json"], {}) if row else RuntimeStateRecord().model_dump()
            version = (int(row["version"]) + 1) if row else 1

            merged = dict(prev)
            for k, v in patch.items():
                if hasattr(v, "model_dump"):
                    merged[k] = v.model_dump()
                elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                    sub = dict(merged[k])
                    sub.update(v)
                    merged[k] = sub
                else:
                    merged[k] = v

            merged["version"] = version
            merged["updated_at"] = now
            record = RuntimeStateRecord.model_validate(merged)

            conn.execute(
                "INSERT INTO soul_state_snapshots (id, agent_id, namespace, version, state_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, namespace) DO UPDATE SET "
                "version = excluded.version, state_json = excluded.state_json, updated_at = excluded.updated_at",
                (
                    f"state:{self.agent_id}:{self.namespace}",
                    self.agent_id,
                    self.namespace,
                    version,
                    json.dumps(record.model_dump(), ensure_ascii=False),
                    now,
                ),
            )
        return record

    def record_user_interaction(self, at: str | None = None) -> None:
        now = at or utc_now_iso()
        self.upsert_state({
            "last_user_interaction": now,
            "presence": {"mode": "idle", "is_typing": False, "last_active_at": now},
        })

    def record_host_access(self, at: str | None = None) -> None:
        self.upsert_state({"last_host_access": at or utc_now_iso()})

    def get_user_presence_info(self, now_dt: datetime | None = None) -> UserPresenceInfo:
        state = self.get_runtime_state()
        now = now_dt or datetime.now(timezone.utc)
        last_user = _parse_iso(state.last_user_interaction)
        last_host = _parse_iso(state.last_host_access)

        seconds_since: int | None = None
        if last_user is not None:
            seconds_since = max(0, int((now - last_user).total_seconds()))

        user_present = seconds_since is not None and seconds_since < USER_PRESENCE_THRESHOLD_S
        host_connected = (
            last_host is not None
            and max(0, int((now - last_host).total_seconds())) < USER_PRESENCE_THRESHOLD_S
        )
        return UserPresenceInfo(
            seconds_since_last_interaction=seconds_since,
            user_present=user_present,
            host_connected=host_connected,
        )

    # ------------------------------------------------------------------
    # Working Memory (Active Goal)
    # ------------------------------------------------------------------

    def get_working_goal(self) -> WorkingGoal | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT goal, plan_json, blockers_json, decisions_json, expires_at, updated_at "
                "FROM working_memories WHERE agent_id = ? AND namespace = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        if not row:
            return None
        expires = _parse_iso(row["expires_at"])
        if expires is not None and expires < datetime.now(timezone.utc):
            return None
        return WorkingGoal(
            goal=row["goal"],
            plan=_safe_json_loads(row["plan_json"], []),
            blockers=_safe_json_loads(row["blockers_json"], []),
            decisions=_safe_json_loads(row["decisions_json"], []),
            expires_at=row["expires_at"],
            updated_at=row["updated_at"],
        )

    def set_working_goal(
        self,
        goal: str,
        plan: list[str] | None = None,
        blockers: list[str] | None = None,
        decisions: list[str] | None = None,
        ttl_hours: float = 24.0,
    ) -> WorkingGoal:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(hours=ttl_hours)).isoformat()
        wg = WorkingGoal(
            goal=goal[:300],
            plan=[str(x)[:200] for x in (plan or [])][:8],
            blockers=[str(x)[:200] for x in (blockers or [])][:5],
            decisions=[str(x)[:200] for x in (decisions or [])][:5],
            expires_at=expires_at,
            updated_at=now,
        )
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO working_memories "
                "(id, agent_id, namespace, goal, plan_json, blockers_json, decisions_json, expires_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"working:{self.agent_id}:{self.namespace}",
                    self.agent_id,
                    self.namespace,
                    wg.goal,
                    json.dumps(wg.plan, ensure_ascii=False),
                    json.dumps(wg.blockers, ensure_ascii=False),
                    json.dumps(wg.decisions, ensure_ascii=False),
                    wg.expires_at,
                    wg.updated_at,
                ),
            )
        return wg

    def clear_working_goal(self) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM working_memories WHERE agent_id = ? AND namespace = ?",
                (self.agent_id, self.namespace),
            )

    # ------------------------------------------------------------------
    # Work Queue (queued -> in_progress -> completed -> verified | failed)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_work_item(r: sqlite3.Row) -> WorkItem:
        return WorkItem(
            id=r["id"],
            title=r["title"],
            description=r["description"] or "",
            status=r["status"],
            priority=int(r["priority"] or 0),
            parent_id=r["parent_id"],
            source=r["source"] or "planner",
            proof=r["proof"],
            error=r["error"],
            created_at=r["created_at"],
            started_at=r["started_at"],
            completed_at=r["completed_at"],
            verified_at=r["verified_at"],
        )

    def create_work_item(
        self,
        title: str,
        description: str = "",
        source: WorkItemSource = "planner",
        priority: int = 0,
        parent_id: str | None = None,
    ) -> WorkItem:
        wid = f"wi:{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        item = WorkItem(
            id=wid,
            title=title[:200],
            description=description[:1000],
            status="queued",
            priority=priority,
            parent_id=parent_id,
            source=source,
            created_at=now,
        )
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO work_items "
                "(id, agent_id, namespace, title, description, status, priority, parent_id, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
                (wid, self.agent_id, self.namespace, item.title, item.description, priority, parent_id, source, now),
            )
        return item

    def start_work_item(self, item_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE work_items SET status = 'in_progress', started_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (utc_now_iso(), item_id),
            )

    def complete_work_item(self, item_id: str, proof: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE work_items SET status = 'completed', proof = ?, completed_at = ? "
                "WHERE id = ? AND status IN ('queued', 'in_progress')",
                (proof[:2000], utc_now_iso(), item_id),
            )

    def verify_work_item(self, item_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE work_items SET status = 'verified', verified_at = ? "
                "WHERE id = ? AND status = 'completed'",
                (utc_now_iso(), item_id),
            )

    def append_work_item_progress(self, item_id: str, note: str) -> None:
        with self._conn() as conn:
            row = conn.execute("SELECT description FROM work_items WHERE id = ?", (item_id,)).fetchone()
            if not row:
                return
            current = row["description"] or ""
            if len(current) >= 1800:
                return
            updated = f"{current}\n• {note[:200]}"[:2000]
            conn.execute("UPDATE work_items SET description = ? WHERE id = ?", (updated, item_id))

    def fail_work_item(self, item_id: str, error: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE work_items SET status = 'failed', error = ?, completed_at = ? "
                "WHERE id = ? AND status IN ('queued', 'in_progress')",
                (error[:1000], utc_now_iso(), item_id),
            )

    def get_active_work_item(self) -> WorkItem | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM work_items WHERE agent_id = ? AND namespace = ? AND status = 'in_progress' "
                "ORDER BY priority DESC, created_at ASC LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        return self._row_to_work_item(row) if row else None

    def get_next_work_item(self) -> WorkItem | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM work_items WHERE agent_id = ? AND namespace = ? AND status = 'queued' "
                "ORDER BY priority DESC, created_at ASC LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        return self._row_to_work_item(row) if row else None

    def list_work_items(self, status: WorkItemStatus | None = None, limit: int = 20) -> list[WorkItem]:
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM work_items WHERE agent_id = ? AND namespace = ? AND status = ? "
                    "ORDER BY priority DESC, created_at DESC LIMIT ?",
                    (self.agent_id, self.namespace, status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM work_items WHERE agent_id = ? AND namespace = ? "
                    "ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'queued' THEN 1 "
                    "WHEN 'completed' THEN 2 WHEN 'verified' THEN 3 ELSE 4 END, priority DESC, created_at DESC LIMIT ?",
                    (self.agent_id, self.namespace, limit),
                ).fetchall()
        return [self._row_to_work_item(r) for r in rows]

    def get_recently_completed_work_items(self, limit: int = 5) -> list[WorkItem]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM work_items WHERE agent_id = ? AND namespace = ? "
                "AND status IN ('completed', 'verified') ORDER BY completed_at DESC LIMIT ?",
                (self.agent_id, self.namespace, limit),
            ).fetchall()
        return [self._row_to_work_item(r) for r in rows]

    def get_work_item_stats(self) -> WorkItemStats:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM work_items WHERE agent_id = ? AND namespace = ? GROUP BY status",
                (self.agent_id, self.namespace),
            ).fetchall()
        counts = {r["status"]: int(r["cnt"]) for r in rows}
        return WorkItemStats(
            queued=counts.get("queued", 0),
            in_progress=counts.get("in_progress", 0),
            completed=counts.get("completed", 0),
            verified=counts.get("verified", 0),
            failed=counts.get("failed", 0),
        )

    # ------------------------------------------------------------------
    # Semantic Facts & Memory Links (with temporal validity)
    # ------------------------------------------------------------------

    def store_semantic_fact(
        self,
        subject: str,
        key_name: str,
        value_text: str,
        *,
        confidence: float = 0.7,
        objectivity: str = "fact",
        source_kind: str = "conversation",
        source_ref: str = "",
        source_count: int = 1,
        supersede_existing: bool = False,
        fact_id: str | None = None,
    ) -> SemanticFact:
        now = utc_now_iso()
        fid = fact_id or f"sem:{uuid.uuid4().hex[:10]}"
        obj_val = objectivity if objectivity in ("fact", "belief", "observation") else "fact"
        fact = SemanticFact(
            id=fid,
            subject=subject[:100],
            key_name=key_name[:100],
            value_text=value_text[:500],
            confidence=max(0.0, min(1.0, confidence)),
            source_count=source_count,
            objectivity=obj_val,  # type: ignore[arg-type]
            source_kind=source_kind[:60],
            source_ref=source_ref[:200],
            valid_from=now,
            last_seen_at=now,
        )
        with self._conn() as conn:
            if supersede_existing:
                conn.execute(
                    "UPDATE semantic_facts SET valid_until = ? "
                    "WHERE agent_id = ? AND namespace = ? AND LOWER(subject) = LOWER(?) "
                    "AND LOWER(key_name) = LOWER(?) AND valid_until IS NULL",
                    (now, self.agent_id, self.namespace, fact.subject, fact.key_name),
                )
            self._insert_semantic_fact(conn, fact, replace=True)
        return fact

    def _insert_semantic_fact(self, conn: sqlite3.Connection, fact: SemanticFact, *, replace: bool = False) -> None:
        insert = "INSERT OR REPLACE" if replace else "INSERT"
        written = conn.execute(
            f"{insert} INTO semantic_facts "
            "(id, agent_id, namespace, subject, key_name, value_text, confidence, source_count, "
            "objectivity, source_kind, source_ref, valid_from, valid_until, consolidated_into, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)",
            (
                fact.id, self.agent_id, self.namespace, fact.subject, fact.key_name, fact.value_text,
                fact.confidence, fact.source_count, fact.objectivity, fact.source_kind, fact.source_ref,
                fact.valid_from, fact.last_seen_at,
            ),
        ).rowcount
        if not replace and written != 1:
            raise sqlite3.IntegrityError("semantic summary was not inserted")

    def list_semantic_facts(
        self,
        *,
        active_only: bool = True,
        exclude_beliefs: bool = False,
        subject: str | None = None,
        limit: int = 50,
        include_consolidated_corrections: bool = False,
    ) -> list[SemanticFact]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if active_only:
            clauses.append("(valid_until IS NULL OR valid_until = '')")
            unconsolidated = "consolidated_into IS NULL OR consolidated_into = ''"
            if include_consolidated_corrections:
                unconsolidated += " OR (source_kind = 'user_correction' AND objectivity = 'fact')"
            clauses.append(f"({unconsolidated})")
        if exclude_beliefs:
            clauses.append("objectivity != 'belief'")
        if subject:
            clauses.append("LOWER(subject) = LOWER(?)")
            params.append(subject)
        params.append(limit)
        sql = f"SELECT * FROM semantic_facts WHERE {' AND '.join(clauses)} ORDER BY confidence DESC, last_seen_at DESC LIMIT ?"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            SemanticFact(
                id=r["id"],
                subject=r["subject"],
                key_name=r["key_name"],
                value_text=r["value_text"],
                confidence=float(r["confidence"]),
                source_count=int(r["source_count"]),
                objectivity=r["objectivity"],
                source_kind=r["source_kind"],
                source_ref=r["source_ref"],
                valid_from=r["valid_from"],
                valid_until=r["valid_until"],
                consolidated_into=r["consolidated_into"],
                last_seen_at=r["last_seen_at"],
            )
            for r in rows
        ]

    def count_active_semantic_facts(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM semantic_facts WHERE agent_id = ? AND namespace = ? "
                "AND (valid_until IS NULL OR valid_until = '') AND (consolidated_into IS NULL OR consolidated_into = '')",
                (self.agent_id, self.namespace),
            ).fetchone()
        return int(row["c"]) if row else 0

    def mark_semantic_consolidated(self, fact_ids: list[str], merged_id: str) -> int:
        with self._conn() as conn:
            self._set_semantic_parent(conn, fact_ids, merged_id)
            self._link_memory_sources(conn, merged_id, fact_ids, utc_now_iso())
        return len(fact_ids)

    def _set_semantic_parent(self, conn: sqlite3.Connection, fact_ids: list[str], merged_id: str) -> int:
        return conn.executemany(
            "UPDATE semantic_facts SET consolidated_into = ? WHERE agent_id = ? AND namespace = ? AND id = ?",
            [(merged_id, self.agent_id, self.namespace, fid) for fid in fact_ids],
        ).rowcount

    @staticmethod
    def _link_memory_sources(
        conn: sqlite3.Connection, summary_id: str, source_ids: list[str], now: str,
    ) -> int:
        return conn.executemany(
            "INSERT OR IGNORE INTO memory_links (source_id, target_id, link_type, strength, created_at) "
            "VALUES (?, ?, 'derived_from', 0.9, ?)",
            [(summary_id, source_id, now) for source_id in source_ids],
        ).rowcount

    def consolidate_semantic_facts(self, fact_ids: list[str], summary: SemanticFact) -> int:
        """Commit a recursive summary only while every source fact is still active."""
        if not fact_ids:
            return 0
        placeholders = ",".join("?" for _ in fact_ids)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COUNT(*) FROM semantic_facts WHERE agent_id = ? AND namespace = ? "
                "AND (valid_until IS NULL OR valid_until = '') AND (consolidated_into IS NULL OR consolidated_into = '') "
                f"AND id IN ({placeholders})",
                (self.agent_id, self.namespace, *fact_ids),
            ).fetchone()
            if row[0] != len(fact_ids):
                return 0
            self._insert_semantic_fact(conn, summary)
            updated = self._set_semantic_parent(conn, fact_ids, summary.id)
            links = self._link_memory_sources(conn, summary.id, fact_ids, summary.valid_from)
            if updated != len(fact_ids) or links != updated:
                raise sqlite3.IntegrityError("incomplete semantic consolidation")
            return links

    # ------------------------------------------------------------------
    # Procedural Rules (Behavioral If-Then Rules)
    # ------------------------------------------------------------------

    def store_procedural_rule(
        self,
        trigger_text: str,
        rule_text: str,
        *,
        confidence: float = 0.7,
        rule_id: str | None = None,
    ) -> ProceduralRule:
        now = utc_now_iso()
        trig_norm = trigger_text.strip().lower()[:80]
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT id, confidence FROM procedural_memories "
                "WHERE agent_id = ? AND namespace = ? AND LOWER(SUBSTR(trigger_text, 1, 80)) = ? LIMIT 1",
                (self.agent_id, self.namespace, trig_norm),
            ).fetchone()
            if existing and rule_id is None:
                new_conf = min(1.0, float(existing["confidence"]) + 0.05)
                conn.execute(
                    "UPDATE procedural_memories SET rule_text = ?, confidence = ?, last_applied_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (rule_text[:500], new_conf, now, now, existing["id"]),
                )
                return ProceduralRule(
                    id=existing["id"],
                    trigger_text=trigger_text[:160],
                    rule_text=rule_text[:500],
                    confidence=new_conf,
                    last_applied_at=now,
                    updated_at=now,
                )
            pid = rule_id or f"proc:{uuid.uuid4().hex[:10]}"
            conn.execute(
                "INSERT OR REPLACE INTO procedural_memories "
                "(id, agent_id, namespace, rule_text, trigger_text, confidence, last_applied_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, self.agent_id, self.namespace, rule_text[:500], trigger_text[:160], confidence, now, now),
            )
        return ProceduralRule(
            id=pid,
            trigger_text=trigger_text[:160],
            rule_text=rule_text[:500],
            confidence=confidence,
            last_applied_at=now,
            updated_at=now,
        )

    def list_procedural_rules(self, limit: int = 20) -> list[ProceduralRule]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM procedural_memories WHERE agent_id = ? AND namespace = ? "
                "ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                (self.agent_id, self.namespace, limit),
            ).fetchall()
        return [
            ProceduralRule(
                id=r["id"],
                trigger_text=r["trigger_text"],
                rule_text=r["rule_text"],
                confidence=float(r["confidence"]),
                last_applied_at=r["last_applied_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def count_procedural_rules(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM procedural_memories WHERE agent_id = ? AND namespace = ?",
                (self.agent_id, self.namespace),
            ).fetchone()
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # Episodic Records (Planner Experiments, Open Loops, User Corrections)
    # ------------------------------------------------------------------

    def add_episodic_record(
        self,
        summary: str,
        *,
        kind: str = "planner",
        successes: list[str] | None = None,
        failures: list[str] | None = None,
        open_loops: list[str] | None = None,
        importance: float = 0.6,
        record_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        eid = record_id or f"ep:{uuid.uuid4().hex[:12]}"
        now = created_at or utc_now_iso()
        with self._conn() as conn:
            written = conn.execute(
                f"INSERT INTO episodic_records ({_EPISODIC_COLUMNS}) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM episodic_archive WHERE id = ?) "
                "ON CONFLICT(id) DO UPDATE SET summary = excluded.summary, kind = excluded.kind, "
                "successes_json = excluded.successes_json, failures_json = excluded.failures_json, "
                "open_loops_json = excluded.open_loops_json, importance = excluded.importance, created_at = excluded.created_at "
                "WHERE episodic_records.agent_id = excluded.agent_id AND episodic_records.namespace = excluded.namespace",
                (
                    eid, self.agent_id, self.namespace, summary[:600], kind,
                    json.dumps(successes or [], ensure_ascii=False),
                    json.dumps(failures or [], ensure_ascii=False),
                    json.dumps(open_loops or [], ensure_ascii=False),
                    importance, now, eid,
                ),
            ).rowcount
            if written != 1:
                raise ValueError("episode ID is reserved by an archive or a different scope")
        return eid

    def list_episodic_records(
        self,
        *,
        limit: int = 20,
        kind: str | None = None,
        only_successes: bool = False,
        only_failures: bool = False,
        older_than_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if only_successes:
            clauses.append("successes_json != '[]'")
        if only_failures:
            clauses.append("failures_json != '[]'")
        if older_than_iso:
            clauses.append("created_at <= ?")
            params.append(older_than_iso)
        params.append(limit)
        sql = f"SELECT * FROM episodic_records WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._episode_from_row(row) for row in rows]

    @staticmethod
    def _episode_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "summary": row["summary"],
            "kind": row["kind"],
            "successes": _safe_json_loads(row["successes_json"], []),
            "failures": _safe_json_loads(row["failures_json"], []),
            "open_loops": _safe_json_loads(row["open_loops_json"], []),
            "importance": float(row["importance"]),
            "created_at": row["created_at"],
        }

    def _compaction_candidates(
        self, conn: sqlite3.Connection, now: str, extra_filter: str, params: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT episode.* FROM episodic_records AS episode WHERE agent_id = ? AND namespace = ? "
            "AND (archive_protected_until IS NULL OR archive_protected_until <= ?) "
            f"AND NOT EXISTS ({_EPISODE_SUMMARY_QUERY}) AND {extra_filter}",
            (self.agent_id, self.namespace, now, *params),
        ).fetchall()
        return [self._episode_from_row(row) for row in rows]

    def list_episodic_compaction_candidates(self, *, older_than_iso: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return self._compaction_candidates(
                conn, utc_now_iso(), "created_at <= ? ORDER BY created_at DESC LIMIT ?", (older_than_iso, limit),
            )

    def archive_compacted_episodes(self, episodes: list[dict[str, Any]], summary: SemanticFact) -> int:
        """Commit one sleep group if its source records still match the selection."""
        episode_ids = [episode["id"] for episode in episodes]
        if not episode_ids:
            return 0
        placeholders = ",".join("?" for _ in episode_ids)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now_iso()
            current = self._compaction_candidates(conn, now, f"id IN ({placeholders})", tuple(episode_ids))
            if {episode["id"]: episode for episode in current} != {episode["id"]: episode for episode in episodes}:
                return 0
            self._insert_semantic_fact(conn, summary)
            if self._link_memory_sources(conn, summary.id, episode_ids, now) != len(episode_ids):
                raise sqlite3.IntegrityError("incomplete episode summary links")
            return self._move_episodes_to_archive(conn, episode_ids, "sleep_compaction", now)

    def _move_episodes_to_archive(
        self, conn: sqlite3.Connection, episode_ids: list[str], reason: str, now: str,
    ) -> int:
        keys = [(self.agent_id, self.namespace, episode_id) for episode_id in episode_ids]
        copied = conn.executemany(
            f"INSERT INTO episodic_archive ({_EPISODIC_COLUMNS}, reason, archived_at) "
            f"SELECT {_EPISODIC_COLUMNS}, ?, ? FROM episodic_records WHERE agent_id = ? AND namespace = ? AND id = ?",
            [(reason, now, *key) for key in keys],
        ).rowcount
        removed = conn.executemany(
            "DELETE FROM episodic_records WHERE agent_id = ? AND namespace = ? AND id = ?", keys,
        ).rowcount
        if copied != len(keys) or removed != copied:
            raise sqlite3.IntegrityError("incomplete episode archive move")
        return removed

    def list_archived_episodic_records(
        self, *, record_id: str | None = None, limit: int = 50, offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Inspect archived records from this store's agent and namespace."""
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("archive query requires a limit from 1 to 200 and a nonnegative offset")
        match_id = "AND id = ?" if record_id is not None else ""
        ids = (record_id,) if record_id is not None else ()
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT episode.*, ({_EPISODE_SUMMARY_QUERY}) AS summary_id FROM episodic_archive AS episode "
                f"WHERE agent_id = ? AND namespace = ? {match_id} ORDER BY archived_at DESC, id LIMIT ? OFFSET ?",
                (self.agent_id, self.namespace, *ids, limit, offset),
            ).fetchall()
        return [
            {**self._episode_from_row(row), "reason": row["reason"], "archived_at": row["archived_at"],
             "summary_id": row["summary_id"]}
            for row in rows
        ]

    def restore_episodic_record(self, record_id: str) -> str:
        """Restore the original ID and payload, with time to use it before automatic archiving."""
        key = (self.agent_id, self.namespace, record_id)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM episodic_archive WHERE agent_id = ? AND namespace = ? AND id = ?", key,
            ).fetchone():
                active = conn.execute(
                    "SELECT 1 FROM episodic_records WHERE agent_id = ? AND namespace = ? AND id = ?", key,
                ).fetchone()
                return "already_active" if active else "not_found"

            until = (datetime.now(timezone.utc) + timedelta(hours=EPISODIC_RESTORE_GRACE_HOURS)).isoformat()
            restored = conn.execute(
                f"INSERT INTO episodic_records ({_EPISODIC_COLUMNS}, archive_protected_until) "
                f"SELECT {_EPISODIC_COLUMNS}, ? FROM episodic_archive WHERE agent_id = ? AND namespace = ? AND id = ?",
                (until, *key),
            ).rowcount
            removed = conn.execute(
                "DELETE FROM episodic_archive WHERE agent_id = ? AND namespace = ? AND id = ?", key,
            ).rowcount
            if restored != 1 or removed != 1:
                raise sqlite3.IntegrityError("incomplete episode restore")
            return "restored"

    def list_open_loops(self, limit: int | None = 10, *, deduplicate_by_full_text: bool = False) -> list[str]:
        rows = self.list_episodic_records(limit=30)
        resolved = set(self.get_runtime_state().planner_progress.resolved_loop_keys)
        loops: list[str] = []
        seen: set[str] = set()
        for r in rows:
            for item in r["open_loops"]:
                s = str(item).strip()
                key = s.lower()[:80]
                seen_key = s if deduplicate_by_full_text else key
                if s and seen_key not in seen and key not in resolved:
                    seen.add(seen_key)
                    loops.append(s)
                    if limit is not None and len(loops) >= limit:
                        return loops
        return loops

    def delete_episodic_records(self, record_ids: list[str]) -> int:
        """Permanently remove active or archived episodes and their derived summaries."""
        if not record_ids:
            return 0
        deleted = 0
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for record_id in record_ids:
                key = (self.agent_id, self.namespace, record_id)
                active = conn.execute(
                    "DELETE FROM episodic_records WHERE agent_id = ? AND namespace = ? AND id = ?", key,
                ).rowcount
                archived = conn.execute(
                    "DELETE FROM episodic_archive WHERE agent_id = ? AND namespace = ? AND id = ?", key,
                ).rowcount
                if active or archived:
                    self._delete_episode_summaries(conn, record_id)
                    deleted += 1
        return deleted

    def _delete_episode_summaries(self, conn: sqlite3.Connection, record_id: str) -> None:
        scope = (self.agent_id, self.namespace)
        summaries = conn.execute(
            "WITH RECURSIVE affected(id) AS ("
            "SELECT fact.id FROM memory_links AS link JOIN semantic_facts AS fact ON fact.id = link.source_id "
            "WHERE link.target_id = ? AND link.link_type = 'derived_from' "
            "AND fact.agent_id = ? AND fact.namespace = ? AND fact.source_kind = 'sleep_compaction' "
            "UNION "
            "SELECT fact.id FROM affected JOIN memory_links AS link ON link.target_id = affected.id "
            "JOIN semantic_facts AS fact ON fact.id = link.source_id WHERE link.link_type = 'derived_from' "
            "AND fact.agent_id = ? AND fact.namespace = ? AND fact.source_kind = 'semantic_consolidation'"
            ") SELECT id FROM affected",
            (record_id, *scope, *scope),
        ).fetchall()
        for summary in summaries:
            summary_id = summary["id"]
            conn.execute(
                "DELETE FROM semantic_facts WHERE agent_id = ? AND namespace = ? AND id = ?", (*scope, summary_id),
            )
            conn.execute(
                "DELETE FROM memory_links WHERE source_id = ? OR target_id = ?", (summary_id, summary_id),
            )
            conn.execute(
                "UPDATE semantic_facts SET consolidated_into = NULL "
                "WHERE agent_id = ? AND namespace = ? AND consolidated_into = ?", (*scope, summary_id),
            )

    # ------------------------------------------------------------------
    # Pending Discoveries (Proactive Sharing on Next Chat)
    # ------------------------------------------------------------------

    def add_discovery(
        self,
        summary: str,
        source_action: str,
        *,
        source_experiment_id: str = "",
        importance: float = 0.6,
    ) -> PendingDiscovery:
        did = f"disc:{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        disc = PendingDiscovery(
            id=did,
            summary=summary[:500],
            source_action=source_action,
            source_experiment_id=source_experiment_id,
            importance=importance,
            surfaced=False,
            created_at=now,
        )
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO pending_discoveries "
                "(id, agent_id, namespace, summary, source_action, source_experiment_id, importance, surfaced, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (did, self.agent_id, self.namespace, disc.summary, source_action, source_experiment_id, importance, now),
            )
        return disc

    def list_pending_discoveries(self, *, unsurfaced_only: bool = True, limit: int = 5) -> list[PendingDiscovery]:
        clause = "AND surfaced = 0" if unsurfaced_only else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM pending_discoveries WHERE agent_id = ? AND namespace = ? {clause} "
                "ORDER BY importance DESC, created_at DESC LIMIT ?",
                (self.agent_id, self.namespace, limit),
            ).fetchall()
        return [
            PendingDiscovery(
                id=r["id"],
                summary=r["summary"],
                source_action=r["source_action"],
                source_experiment_id=r["source_experiment_id"],
                importance=float(r["importance"]),
                surfaced=bool(r["surfaced"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def mark_discoveries_surfaced(self, discovery_ids: list[str]) -> None:
        if not discovery_ids:
            return
        with self._conn() as conn:
            conn.executemany("UPDATE pending_discoveries SET surfaced = 1 WHERE id = ?", [(did,) for did in discovery_ids])

    # ------------------------------------------------------------------
    # Self-Model Revisions & Introspection Events
    # ------------------------------------------------------------------

    def record_self_model_revision(self, rev: SelfModelRevision) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO self_model_revisions "
                "(id, agent_id, namespace, summary, strategy, next_question, "
                "previous_summary, previous_strategy, previous_next_question, "
                "corrections_json, evidence_ids_json, trigger_action, trigger_outcome, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rev.id, self.agent_id, self.namespace,
                    rev.summary, rev.strategy, rev.next_question,
                    rev.previous_summary, rev.previous_strategy, rev.previous_next_question,
                    json.dumps([c.model_dump() for c in rev.corrections], ensure_ascii=False),
                    json.dumps(rev.evidence_ids, ensure_ascii=False),
                    rev.trigger_action, rev.trigger_outcome, rev.created_at,
                ),
            )

    def list_self_model_revisions(self, limit: int = 20, since_iso: str | None = None) -> list[SelfModelRevision]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if since_iso:
            clauses.append("created_at > ?")
            params.append(since_iso)
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM self_model_revisions WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        out: list[SelfModelRevision] = []
        for r in rows:
            raw_corrs = _safe_json_loads(r["corrections_json"], [])
            corrs = [BeliefCorrection.model_validate(c) for c in raw_corrs if isinstance(c, dict)]
            out.append(
                SelfModelRevision(
                    id=r["id"],
                    summary=r["summary"],
                    strategy=r["strategy"],
                    next_question=r["next_question"],
                    previous_summary=r["previous_summary"],
                    previous_strategy=r["previous_strategy"],
                    previous_next_question=r["previous_next_question"],
                    corrections=corrs,
                    evidence_ids=_safe_json_loads(r["evidence_ids_json"], []),
                    trigger_action=r["trigger_action"],
                    trigger_outcome=r["trigger_outcome"],
                    created_at=r["created_at"],
                )
            )
        return out

    def record_introspection_event(self, evt: IntrospectionEvent) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO introspection_events "
                "(id, agent_id, namespace, purpose_alignment, principle_alignment, focus_alignment, maturity_score, "
                "summary, evidence_ids_json, tensions_json, existential_questions_json, should_reflect_further, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    evt.id, self.agent_id, self.namespace,
                    evt.purpose_alignment, evt.principle_alignment, evt.focus_alignment, evt.maturity_score,
                    evt.summary[:500],
                    json.dumps(evt.evidence_ids, ensure_ascii=False),
                    json.dumps(evt.tensions, ensure_ascii=False),
                    json.dumps(evt.existential_questions, ensure_ascii=False),
                    1 if evt.should_reflect_further else 0,
                    evt.created_at,
                ),
            )

    def list_introspection_events(self, limit: int = 10) -> list[IntrospectionEvent]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM introspection_events WHERE agent_id = ? AND namespace = ? ORDER BY created_at DESC LIMIT ?",
                (self.agent_id, self.namespace, limit),
            ).fetchall()
        return [
            IntrospectionEvent(
                id=r["id"],
                purpose_alignment=float(r["purpose_alignment"]),
                principle_alignment=float(r["principle_alignment"]),
                focus_alignment=float(r["focus_alignment"]),
                maturity_score=float(r["maturity_score"]),
                summary=r["summary"],
                evidence_ids=_safe_json_loads(r["evidence_ids_json"], []),
                tensions=_safe_json_loads(r["tensions_json"], []),
                existential_questions=_safe_json_loads(r["existential_questions_json"], []),
                should_reflect_further=bool(r["should_reflect_further"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Pending Evolutions (Risk-Tiered Proposals)
    # ------------------------------------------------------------------

    def create_evolution(
        self,
        description: str,
        category: EvolutionCategory,
        code: str,
        risk_level: EvolutionRiskLevel,
        status: EvolutionStatus = "pending",
    ) -> PendingEvolution:
        eid = f"evo:{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        evo = PendingEvolution(
            id=eid,
            description=description[:500],
            category=category,
            code=code[:4000],
            risk_level=risk_level,
            status=status,
            created_at=now,
        )
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO pending_evolutions "
                "(id, agent_id, namespace, description, category, code, risk_level, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (eid, self.agent_id, self.namespace, evo.description, category, evo.code, risk_level, status, now),
            )
        return evo

    def get_evolution(self, evo_id: str) -> PendingEvolution | None:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM pending_evolutions WHERE id = ?", (evo_id,)).fetchone()
        if not r:
            return None
        return PendingEvolution(
            id=r["id"], description=r["description"], category=r["category"], code=r["code"],
            risk_level=r["risk_level"], status=r["status"], result=r["result"],
            created_at=r["created_at"], applied_at=r["applied_at"],
        )

    def list_evolutions(self, statuses: list[str] | None = None, limit: int = 20) -> list[PendingEvolution]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM pending_evolutions WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [
            PendingEvolution(
                id=r["id"], description=r["description"], category=r["category"], code=r["code"],
                risk_level=r["risk_level"], status=r["status"], result=r["result"],
                created_at=r["created_at"], applied_at=r["applied_at"],
            )
            for r in rows
        ]

    def update_evolution_status(self, evo_id: str, status: EvolutionStatus, result: str = "") -> None:
        now = utc_now_iso()
        applied_at = now if status == "applied" else None
        with self._conn() as conn:
            if applied_at:
                conn.execute(
                    "UPDATE pending_evolutions SET status = ?, result = ?, applied_at = ? WHERE id = ?",
                    (status, result[:500], applied_at, evo_id),
                )
            else:
                conn.execute(
                    "UPDATE pending_evolutions SET status = ?, result = ? WHERE id = ?",
                    (status, result[:500], evo_id),
                )

    def count_evolutions_by_status(self, since_iso: str | None = None) -> dict[str, int]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if since_iso:
            clauses.append("created_at > ?")
            params.append(since_iso)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) as c FROM pending_evolutions WHERE {' AND '.join(clauses)} GROUP BY status",
                params,
            ).fetchall()
        return {r["status"]: int(r["c"]) for r in rows}

    def count_recent_applied_evolutions(self, within_seconds: int = 3600) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM pending_evolutions "
                "WHERE agent_id = ? AND namespace = ? AND status = 'applied' AND applied_at > ?",
                (self.agent_id, self.namespace, cutoff),
            ).fetchone()
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # Diary, Sleep Cycles, Maturity, Events, Pruning
    # ------------------------------------------------------------------

    def add_diary_entry(self, entry: DiaryEntry) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO diary_entries "
                "(id, agent_id, namespace, tone, summary, notable_events_json, dominant_drives_json, state_summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.id, self.agent_id, self.namespace, entry.tone, entry.summary[:1000],
                    json.dumps(entry.notable_events, ensure_ascii=False),
                    json.dumps(entry.dominant_drives, ensure_ascii=False),
                    entry.state_summary[:300], entry.created_at,
                ),
            )

    def list_diary_entries(self, limit: int = 10) -> list[DiaryEntry]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM diary_entries WHERE agent_id = ? AND namespace = ? ORDER BY created_at DESC LIMIT ?",
                (self.agent_id, self.namespace, limit),
            ).fetchall()
        return [
            DiaryEntry(
                id=r["id"], tone=r["tone"], summary=r["summary"],
                notable_events=_safe_json_loads(r["notable_events_json"], []),
                dominant_drives=_safe_json_loads(r["dominant_drives_json"], []),
                state_summary=r["state_summary"], created_at=r["created_at"],
            )
            for r in rows
        ]

    def record_sleep_cycle(self, summary: str, pruned_episodes: int, diary_entry_id: str) -> str:
        now = utc_now_iso()
        sid = f"sleep:{uuid.uuid4().hex[:10]}"
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO sleep_cycles (id, agent_id, namespace, summary, pruned_episodes, diary_entry_id, slept_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, self.agent_id, self.namespace, summary[:500], pruned_episodes, diary_entry_id, now),
            )
        return sid

    def get_last_sleep_at(self) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT slept_at FROM sleep_cycles WHERE agent_id = ? AND namespace = ? ORDER BY slept_at DESC LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        return str(row["slept_at"]) if row else None

    def record_maturity(self, stage: str, score: float, summary: str) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO maturity_records (id, agent_id, namespace, stage, score, summary, changed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"mat:{uuid.uuid4().hex[:10]}", self.agent_id, self.namespace, stage, score, summary[:400], now),
            )

    def get_latest_maturity(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT stage, score, summary, changed_at FROM maturity_records "
                "WHERE agent_id = ? AND namespace = ? ORDER BY changed_at DESC LIMIT 1",
                (self.agent_id, self.namespace),
            ).fetchone()
        if not row:
            return None
        return dict(row)

    def add_event(
        self,
        kind: str,
        source: str,
        payload: dict[str, Any],
        *,
        planner_source: str = "",
        importance: float = 0.5,
    ) -> str:
        eid = f"evt:{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO soul_events (id, agent_id, namespace, kind, source, planner_source, payload_json, importance, occurred_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (eid, self.agent_id, self.namespace, kind, source, planner_source, json.dumps(payload, ensure_ascii=False), importance, now),
            )
        return eid

    def list_events(
        self,
        *,
        kind: str | None = None,
        since_iso: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["agent_id = ?", "namespace = ?"]
        params: list[Any] = [self.agent_id, self.namespace]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if since_iso:
            clauses.append("occurred_at > ?")
            params.append(since_iso)
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM soul_events WHERE {' AND '.join(clauses)} ORDER BY occurred_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "source": r["source"],
                "planner_source": r["planner_source"],
                "payload": _safe_json_loads(r["payload_json"], {}),
                "importance": float(r["importance"]),
                "occurred_at": r["occurred_at"],
            }
            for r in rows
        ]

    def count_recent_loop_guards(self, window_seconds: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM soul_events "
                "WHERE agent_id = ? AND namespace = ? AND kind = 'planner_step' "
                "AND planner_source = 'loop-guard' AND occurred_at > ?",
                (self.agent_id, self.namespace, cutoff),
            ).fetchone()
        return int(row["c"]) if row else 0

    def prune_oversized_tables(self, keep_events: int = 500, keep_episodes: int = 400, keep_work_items: int = 100) -> dict[str, int]:
        pruned: dict[str, int] = {}
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT occurred_at FROM soul_events WHERE agent_id = ? AND namespace = ? "
                "ORDER BY occurred_at DESC LIMIT 1 OFFSET ?",
                (self.agent_id, self.namespace, keep_events),
            ).fetchone()
            if row:
                cur = conn.execute(
                    "DELETE FROM soul_events WHERE agent_id = ? AND namespace = ? AND occurred_at < ?",
                    (self.agent_id, self.namespace, row["occurred_at"]),
                )
                if cur.rowcount > 0:
                    pruned["soul_events"] = cur.rowcount

            now = utc_now_iso()
            episode_ids = [
                row["id"] for row in conn.execute(
                    "SELECT id FROM episodic_records WHERE agent_id = ? AND namespace = ? "
                    "AND (archive_protected_until IS NULL OR archive_protected_until <= ?) "
                    "ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?",
                    (self.agent_id, self.namespace, now, max(0, keep_episodes)),
                )
            ]
            if episode_ids:
                pruned["episodic_records"] = self._move_episodes_to_archive(conn, episode_ids, "capacity", now)

            row = conn.execute(
                "SELECT completed_at FROM work_items WHERE agent_id = ? AND namespace = ? "
                "AND status IN ('completed', 'verified', 'failed') ORDER BY completed_at DESC LIMIT 1 OFFSET ?",
                (self.agent_id, self.namespace, keep_work_items),
            ).fetchone()
            if row and row["completed_at"]:
                cur = conn.execute(
                    "DELETE FROM work_items WHERE agent_id = ? AND namespace = ? "
                    "AND status IN ('completed', 'verified', 'failed') AND completed_at < ?",
                    (self.agent_id, self.namespace, row["completed_at"]),
                )
                if cur.rowcount > 0:
                    pruned["work_items"] = cur.rowcount
        return pruned

    # ------------------------------------------------------------------
    # Persistent Daily API Call Cap (survives process restarts)
    # ------------------------------------------------------------------

    def check_and_increment_api_cap(self, api_key_or_id: str, daily_cap: int) -> bool:
        if daily_cap <= 0:
            return False
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        suffix = (api_key_or_id[-8:] if api_key_or_id else "default") or "default"
        with self._conn() as conn:
            row = conn.execute(
                "SELECT count FROM api_call_caps WHERE key_suffix = ? AND date = ?",
                (suffix, today),
            ).fetchone()
            current = int(row["count"]) if row else 0
            if current >= daily_cap:
                return False
            conn.execute(
                "INSERT INTO api_call_caps (key_suffix, date, count) VALUES (?, ?, 1) "
                "ON CONFLICT(key_suffix, date) DO UPDATE SET count = count + 1",
                (suffix, today),
            )
        return True

    def get_api_cap_usage(self, api_key_or_id: str) -> dict[str, Any]:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        suffix = (api_key_or_id[-8:] if api_key_or_id else "default") or "default"
        with self._conn() as conn:
            row = conn.execute(
                "SELECT count FROM api_call_caps WHERE key_suffix = ? AND date = ?",
                (suffix, today),
            ).fetchone()
        return {"count": int(row["count"]) if row else 0, "date": today}
