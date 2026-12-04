"""Exercise the episode archive through the SQLite store, sleep engine, and Grok Bot entry points."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from src.core.config import Config
from src.core.soul import SoulEngine, SoulStore
from src.core.soul.types import BrainConfig

REPO = Path(__file__).resolve().parents[1]
OLD_TIME = "2000-01-01T00:00:00+00:00"
EXPIRED = "2001-01-01T00:00:00+00:00"


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "archive test data"


@pytest.fixture
def soul(data_dir):
    return SoulEngine(Config(data_dir=str(data_dir)), brain_config=BrainConfig())


@pytest.fixture
def run_cli(data_dir, tmp_path):
    # Supply Python, Git, and temp paths without importing any host API credentials.
    env = {
        key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC")
        if key in os.environ
    }
    env.update(
        GIRLFRIEND_LIGHTWEIGHT_MEMORY="true",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(tmp_path / "unused-gitconfig"),
        GIT_AUTHOR_NAME="SoulFrame tests",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="SoulFrame tests",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        PYTHONPATH=os.pathsep.join(
            str(Path(path).resolve()) for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path
        ),
        PYTHONIOENCODING="utf-8",
        TEMP=str(tmp_path),
        TMP=str(tmp_path),
    )

    def run(*args, entry="gf_soul_cli.py", feed=None, exit_code=0, explicit_data_dir=True):
        data_args = ["--data-dir", str(data_dir)] if explicit_data_dir else []
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "grokbot" / entry), *data_args, *args],
            cwd=tmp_path,
            env=env,
            input=feed,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == exit_code, result.stdout + result.stderr
        return result

    return run


def seed(store, record_ids):
    for record_id in record_ids:
        store.add_episodic_record(
            f"Orchard lantern evening project / private details [{record_id}]",
            record_id=record_id,
            created_at=OLD_TIME,
            kind="host",
            successes=["success"],
            failures=["failure"],
            open_loops=[f"Open loop for {record_id}"],
            importance=0.9,
        )


def memory_links(store):
    with closing(sqlite3.connect(store.db_path)) as conn:
        return set(conn.execute("SELECT source_id, target_id FROM memory_links WHERE link_type = 'derived_from'"))


def expire_grace(store):
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(
            "UPDATE episodic_records SET archive_protected_until = ? WHERE archive_protected_until IS NOT NULL",
            (EXPIRED,),
        )


def test_legacy_schema_and_original_payload_survive_migration(tmp_path):
    db = str(tmp_path / "legacy.db")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE episodic_records (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                namespace TEXT NOT NULL,
                summary TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'planner',
                successes_json TEXT NOT NULL DEFAULT '[]',
                failures_json TEXT NOT NULL DEFAULT '[]',
                open_loops_json TEXT NOT NULL DEFAULT '[]',
                importance REAL NOT NULL DEFAULT 0.6,
                created_at TEXT NOT NULL
            );
        """)
        original = ("ep:old", "girlfriend", "default", "旧记录", "host",
                    '[ "确实做了" ]', '["没有完成"]', '["待办"]', 0.72, OLD_TIME)
        conn.execute("INSERT INTO episodic_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", original)

    store = SoulStore(db)
    legacy, = store.list_episodic_records()
    assert (legacy["created_at"], legacy["summary"], legacy["successes"]) == (OLD_TIME, "旧记录", ["确实做了"])
    assert store.list_archived_episodic_records() == []
    assert store.prune_oversized_tables(keep_episodes=0) == {"episodic_records": 1}
    reopened = SoulStore(db)
    assert reopened.restore_episodic_record("ep:old") == "restored"
    assert reopened.list_episodic_records() == [legacy]
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT * FROM episodic_records").fetchone()
    assert row[:-1] == original
    assert datetime.fromisoformat(row[-1]) > datetime.now(timezone.utc) + timedelta(hours=23)


@pytest.mark.parametrize("fault_table", ["memory_links", "episodic_records"])
def test_sleep_group_rolls_back_on_mid_transaction_failure(soul, fault_table):
    store = soul.store
    episode_ids = [f"ep:{i:02d}" for i in range(8)]
    seed(store, episode_ids)
    before = store.list_episodic_records()
    fault = {
        "memory_links": "INSERT ON memory_links WHEN NEW.target_id = 'ep:01'",
        "episodic_records": "DELETE ON episodic_records WHEN OLD.id = 'ep:01'",
    }[fault_table]
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(f"CREATE TRIGGER fail_archive BEFORE {fault} BEGIN SELECT RAISE(ABORT, 'injected failure'); END")

    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        soul.sleep_engine.run_sleep_cycle()
    assert store.list_episodic_records() == before
    assert store.list_semantic_facts(active_only=False) == []
    assert store.list_archived_episodic_records() == []
    assert not memory_links(store)

    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_archive")
    result = soul.sleep_engine.run_sleep_cycle()["compaction"]
    assert (result["episodic_compacted"], result["semantic_created"]) == (8, 1)
    summary, = store.list_semantic_facts()
    assert summary.source_count == 8
    assert memory_links(store) == {(summary.id, episode_id) for episode_id in episode_ids}
    archives = store.list_archived_episodic_records()
    assert {(row["id"], row["summary_id"], row["reason"]) for row in archives} == {
        (episode_id, summary.id, "sleep_compaction") for episode_id in episode_ids
    }
    assert not store.list_episodic_records()
    assert soul.sleep_engine.run_sleep_cycle()["compaction"]["semantic_created"] == 0
    assert store.list_semantic_facts(active_only=False) == [summary]


def test_concurrent_sleep_cycles_do_not_duplicate_summary(soul, data_dir, monkeypatch):
    other = SoulEngine(Config(data_dir=str(data_dir)), brain_config=BrainConfig())
    episode_ids = ["ep:first", "ep:second"]
    seed(soul.store, episode_ids)
    barrier = Barrier(2, timeout=10)

    def synced_candidates(**kwargs):
        stale = candidates(**kwargs)
        barrier.wait()
        return stale

    candidates = soul.store.list_episodic_compaction_candidates
    for engine in (soul, other):
        monkeypatch.setattr(engine.store, "list_episodic_compaction_candidates", synced_candidates)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda engine: engine.sleep_engine.run_sleep_compaction(), (soul, other)))
    assert sorted(result["episodic_compacted"] for result in results) == [0, 2]
    summary, = soul.store.list_semantic_facts(active_only=False)
    assert memory_links(soul.store) == {(summary.id, episode_id) for episode_id in episode_ids}


def test_recursive_summary_rolls_back_with_its_source_links(soul):
    store = soul.store
    originals = [
        store.store_semantic_fact("orchard", "orchard evening", f"Orchard lantern evening project note {i}")
        for i in range(3)
    ]
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("""
            CREATE TRIGGER fail_merge BEFORE INSERT ON memory_links
            BEGIN SELECT RAISE(ABORT, 'injected merge failure'); END
        """)

    with pytest.raises(sqlite3.IntegrityError, match="injected merge failure"):
        soul.sleep_engine.run_sleep_compaction()
    assert set(fact.id for fact in store.list_semantic_facts()) == {fact.id for fact in originals}
    assert len(store.list_semantic_facts(active_only=False)) == 3
    assert not memory_links(store)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_merge")

    result = soul.sleep_engine.run_sleep_compaction()
    assert (result["consolidated"], result["links_created"]) == (1, 3)
    merged, = store.list_semantic_facts()
    assert memory_links(store) == {(merged.id, fact.id) for fact in originals}


def test_capacity_archive_restores_without_immediate_rearchive_and_keeps_scope(soul):
    store = soul.store
    other = SoulStore(store.db_path, namespace="other")
    seed(other, ["ep:other"])
    seed(store, ["ep:a", "ep:b", "ep:c"])
    assert store.prune_oversized_tables(keep_episodes=1) == {"episodic_records": 2}
    assert [row["id"] for row in store.list_episodic_records()] == ["ep:c"]
    assert [row["id"] for row in other.list_episodic_records()] == ["ep:other"]
    assert other.list_archived_episodic_records() == []
    assert other.restore_episodic_record("ep:a") == "not_found"
    with pytest.raises(ValueError, match="reserved"):
        other.add_episodic_record("duplicate ID", record_id="ep:a")
    item, = store.list_archived_episodic_records(limit=1, offset=1)
    assert (item["id"], item["reason"], item["summary_id"]) == ("ep:b", "capacity", None)
    assert store.restore_episodic_record("ep:a") == "restored"
    assert store.restore_episodic_record("ep:b") == "restored"
    assert store.prune_oversized_tables(keep_episodes=1) == {}
    assert soul.sleep_engine.run_sleep_compaction()["episodic_compacted"] == 0
    expire_grace(store)
    assert soul.sleep_engine.run_sleep_compaction()["episodic_compacted"] == 3


@pytest.mark.asyncio
async def test_planner_loop_archives_when_capacity_is_exceeded(soul, monkeypatch):
    store = soul.store
    seed(store, [f"ep:{i:03d}" for i in range(401)])
    soul.record_user_interaction()
    loop = soul.create_planner_loop(interval_s=60, disabled=False, initial_delay_s=0)
    monkeypatch.setattr(loop, "PRUNE_EVERY_N_CYCLES", 1)
    done = asyncio.Event()
    prune_tables = store.prune_oversized_tables

    def prune_and_signal():
        result = prune_tables()
        done.set()
        return result

    monkeypatch.setattr(store, "prune_oversized_tables", prune_and_signal)
    loop.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=10)
    finally:
        await loop.stop()
    archived, = store.list_archived_episodic_records()
    assert (archived["id"], archived["reason"]) == ("ep:000", "capacity")
    assert len(store.list_episodic_records(limit=401)) == 400


def test_capacity_move_and_restore_roll_back_on_failure(soul):
    store = soul.store
    seed(store, ["ep:one", "ep:two"])
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("""
            CREATE TRIGGER fail_move BEFORE DELETE ON episodic_records WHEN OLD.id = 'ep:two'
            BEGIN SELECT RAISE(ABORT, 'injected move failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="injected move failure"):
        store.prune_oversized_tables(keep_episodes=0)
    assert len(store.list_episodic_records()) == 2
    assert not store.list_archived_episodic_records()

    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_move")
        conn.execute("""
            CREATE TRIGGER fail_restore BEFORE DELETE ON episodic_archive
            BEGIN SELECT RAISE(ABORT, 'injected restore failure'); END
        """)
    assert store.prune_oversized_tables(keep_episodes=0) == {"episodic_records": 2}
    with pytest.raises(sqlite3.IntegrityError, match="injected restore failure"):
        store.restore_episodic_record("ep:one")
    assert not store.list_episodic_records()
    assert len(store.list_archived_episodic_records()) == 2


@pytest.mark.parametrize("restore_before_delete", [False, True])
def test_explicit_delete_purges_episode_and_transitive_summary_only(soul, restore_before_delete):
    store = soul.store
    groups = [["ep:a1", "ep:a2"], ["ep:b1", "ep:b2"], ["ep:c1", "ep:c2"]]
    for group in groups:
        seed(store, group)
        assert soul.sleep_engine.run_sleep_compaction()["episodic_compacted"] == 2
    merged, = store.list_semantic_facts()
    assert merged.source_kind == "semantic_consolidation"
    old_id = store.list_archived_episodic_records(record_id="ep:a1")[0]["summary_id"]
    if restore_before_delete:
        assert store.restore_episodic_record("ep:a1") == "restored"

    other = SoulStore(store.db_path, agent_id="other")
    assert other.delete_episodic_records(["ep:a1"]) == 0
    seed(store, ["ep:uncompacted"])
    assert store.delete_episodic_records(["ep:a1", "ep:a1", "ep:uncompacted"]) == 2
    assert store.delete_episodic_records(["ep:a1"]) == 0
    for episode_id in ("ep:a1", "ep:uncompacted"):
        assert store.restore_episodic_record(episode_id) == "not_found"
        assert store.list_archived_episodic_records(record_id=episode_id) == []
    survivor, = store.list_archived_episodic_records(record_id="ep:a2")
    assert survivor["summary_id"] is None
    remaining = store.list_semantic_facts(active_only=False)
    assert len(remaining) == 2
    assert all(fact.consolidated_into is None for fact in remaining)
    assert not any({merged.id, old_id, "ep:a1"} & set(link) for link in memory_links(store))
    assert store.restore_episodic_record("ep:a2") == "restored"


def test_mode_a_cli_sleep_query_restore_and_gf_turn_context(soul, run_cli):
    store = soul.store
    seed(store, ["ep:first", "ep:second"])
    originals = {row["id"]: row for row in store.list_episodic_records()}
    assert "requires an explicit --data-dir" in run_cli(
        "episode-archive", "list", explicit_data_dir=False, exit_code=2,
    ).stderr
    prepared = json.loads(run_cli("planner", "prepare", "--ignore-presence").stdout)
    assert prepared["ready"]
    committed = json.loads(run_cli("planner", "commit", "--action", "idle", "--reason", "archive test").stdout)
    assert committed["ok"]
    result = json.loads(run_cli("sleep").stdout)
    assert result["compaction"]["episodic_compacted"] == 2
    before = json.loads(run_cli("context", "--json").stdout)
    assert not before["structured"]["open_loops"]
    source, = before["structured"]["recent_facts"]
    assert source["source_kind"] == "sleep_compaction"
    assert all(row["summary"] not in before["context_prompt"] for row in originals.values())
    output = run_cli(
        "--turn-id", "archive-hidden", entry="gf_turn.py", feed="MSG: 今天怎么样\nPREV: 上一句回复\n",
    ).stdout
    assert output.startswith("=== GF_TURN_OK#")
    assert "Open loop for ep:first" not in output

    listed, = json.loads(run_cli("episode-archive", "list", "--id", "ep:first").stdout)["items"]
    assert listed["summary_id"] == source["id"]
    assert {key: listed[key] for key in originals["ep:first"]} == originals["ep:first"]
    for record_id in originals:
        assert json.loads(run_cli("episode-archive", "restore", record_id).stdout)["status"] == "restored"
    assert json.loads(run_cli("episode-archive", "restore", "ep:first").stdout)["status"] == "already_active"
    assert json.loads(run_cli("episode-archive", "restore", "missing", exit_code=1).stdout)["status"] == "not_found"
    assert all(row in store.list_episodic_records() for row in originals.values())
    output = run_cli(
        "--turn-id", "archive-restored", entry="gf_turn.py", feed="MSG: 再说一句\nPREV: 上一句回复\n",
    ).stdout
    assert output.startswith("=== GF_TURN_OK#")
    assert "Open loop for ep:first" in output
    assert store.prune_oversized_tables(keep_episodes=0) == {"episodic_records": 1}
    expire_grace(store)
    assert soul.sleep_engine.run_sleep_compaction()["semantic_created"] == 0
    assert store.prune_oversized_tables(keep_episodes=0) == {"episodic_records": 2}
    assert memory_links(store) == {(source["id"], record_id) for record_id in originals}
    assert all(store.list_archived_episodic_records(record_id=record_id)[0]["summary_id"] == source["id"]
               for record_id in originals)
