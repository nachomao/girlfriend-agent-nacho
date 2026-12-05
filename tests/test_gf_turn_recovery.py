import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
ENTRY = REPO / "grokbot" / "gf_turn.py"


@pytest.fixture
def turn_cli(tmp_path):
    # Keep runtime in the fixture directory and leave host keys outside the subprocess.
    env = {
        name: os.environ[name]
        for name in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC")
        if name in os.environ
    }
    python_paths = [str(REPO)]
    inherited_paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    python_paths.extend(str(Path(path).resolve()) for path in inherited_paths if path)
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        APPDATA=str(tmp_path),
        LOCALAPPDATA=str(tmp_path),
        PYTHONPATH=os.pathsep.join(python_paths),
        GIRLFRIEND_LIGHTWEIGHT_MEMORY="true",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(tmp_path / "unused-gitconfig"),
        GIT_AUTHOR_NAME="SoulFrame tests",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="SoulFrame tests",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        TMP=str(tmp_path),
        TEMP=str(tmp_path),
        PYTHONIOENCODING="utf-8",
    )
    data_dir = tmp_path / "agent data"

    def run(*args, feed=None, fault=None, script=ENTRY):
        entry = [str(script)] if fault is None else ["-c", fault]
        return subprocess.run(
            [sys.executable, "-B", *entry, "--data-dir", str(data_dir), *args],
            cwd=tmp_path,
            env=env,
            input=feed,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
            check=False,
        )

    return data_dir, run


def read_db(data_dir):
    path = data_dir / "data" / "gf_turn_settlement.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        record = conn.execute("SELECT state_json FROM relationship").fetchone()
        turns = conn.execute("SELECT seq, turn_id, card FROM settled_turn ORDER BY seq").fetchall()
    return json.loads(record[0]), turns


def card(result, seq):
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"=== GF_TURN_OK#{seq} ===\n"), result.stdout
    return result.stdout


def test_interruption_before_commit(turn_cli):
    data_dir, run = turn_cli
    card(run("first"), 1)
    crash = """
import os
from grokbot import gf_turn

settle = gf_turn._settle_turn
def stop_before_commit(*args):
    settle(*args)
    os._exit(91)
gf_turn._settle_turn = stop_before_commit
gf_turn.main()
"""
    args = ("--turn-id", "event-2", "--prev", "previous reply", "second")
    assert run(*args, fault=crash).returncode == 91
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["recent_reply_records"]) == (1, [])
    assert [row[:2] for row in turns] == [(1, None)]

    rendered = card(run(*args), 2)
    assert card(run(*args), 2) == rendered
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (2, 2)
    assert state["recent_reply_records"] == [{"length": 14, "layer": "baseline"}]
    assert [row[:2] for row in turns] == [(1, None), (2, "event-2")]


def test_interruption_after_commit_before_card(turn_cli):
    data_dir, run = turn_cli
    crash = """
import os
from grokbot import gf_turn

def stop_after_commit(*args):
    os._exit(92)
gf_turn._finish_turn = stop_after_commit
gf_turn.main()
"""
    args = ("--turn-id", "first-commit", "message")
    result = run(*args, fault=crash)
    assert result.returncode == 92, result.stderr
    assert not result.stdout
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns == [(1, "first-commit", None)]
    assert not (data_dir / "data" / "turn_audit.jsonl").exists()

    rendered = card(run(*args), 1)
    (data_dir / "config" / "persona.json").write_text("unreadable persona", encoding="utf-8")
    assert card(run(*args), 1) == rendered
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns[0][2] == rendered
    assert len((data_dir / "data" / "turn_audit.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_same_and_distinct_ids_concurrently(turn_cli):
    data_dir, run = turn_cli
    ids = ["same-id", "same-id", "same-id", "another-id", "third-id", "fourth-id"]
    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        # Same text under different IDs still settles independently.
        outputs = list(pool.map(lambda event_id: run("--turn-id", event_id, "identical text"), ids))
    assert all(result.returncode == 0 for result in outputs), [result.stderr for result in outputs]
    assert outputs[0].stdout == outputs[1].stdout == outputs[2].stdout
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == state["daily_intimacy_gained"] == 4
    assert state["attributes"]["care"] == 2.0
    assert [row[0] for row in turns] == [1, 2, 3, 4]
    assert {row[1] for row in turns} == set(ids)
    assert len({result.stdout.splitlines()[0] for result in outputs}) == 4
    audit = (data_dir / "data" / "turn_audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["seq"] for row in audit] == [1, 2, 3, 4]


@pytest.mark.parametrize("message, prev", [("different message", "prev"), ("message", "different prev")])
def test_id_conflict_rejects_different_input(turn_cli, message, prev):
    data_dir, run = turn_cli
    card(run("--turn-id", "event", "--prev", "prev", "message"), 1)
    result = run("--turn-id", "event", "--prev", prev, message)
    assert result.returncode == 2
    assert "different MSG or PREV" in result.stderr
    assert not result.stdout
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], len(turns)) == (1, 1)


def test_context_and_audit_failures_do_not_repeat_settlement(turn_cli):
    data_dir, run = turn_cli
    fault = """
import sqlite3
from grokbot import gf_turn

def context_failure(*args, **kwargs):
    raise sqlite3.OperationalError("simulated context failure")
gf_turn.ChatService.build_context = context_failure
gf_turn.main()
"""
    args = ("--turn-id", "retry-context", "message")
    failed = run(*args, fault=fault)
    assert failed.returncode == 1, failed.stderr
    assert "simulated context failure" in failed.stderr
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns == [(1, "retry-context", None)]

    # A different turn may proceed. Recovering the older one must keep the newer sidecars.
    card(run("--turn-id", "later", "next message"), 2)
    data = data_dir / "data"
    last_turn = (data / "last_turn.json").read_bytes()
    shadow = (data / "irritation_shadow.json").read_bytes()
    card(run(*args), 1)
    assert (data / "last_turn.json").read_bytes() == last_turn
    assert (data / "irritation_shadow.json").read_bytes() == shadow

    audit_path = data / "turn_audit.jsonl"
    audit_path.rename(data / "audit-backup.jsonl")
    audit_path.mkdir()
    third = run("--turn-id", "audit-error", "third message")
    assert "# turn audit: " in third.stderr
    assert card(run("--turn-id", "audit-error", "third message"), 3) == card(third, 3)
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], len(turns)) == (3, 3)


def test_legacy_migration_stdin_length_rule_and_export(turn_cli):
    data_dir, run = turn_cli
    data = data_dir / "data"
    data.mkdir(parents=True)
    legacy_path = data_dir / "config" / "relationship.json"
    legacy_path.parent.mkdir()
    legacy_data = {
        "intimacy_points": 3,
        "nickname": "fixture",
        "shared_jokes": ["old joke"],
        "recent_reply_records": [{"length": 9, "layer": "sister"}],
        "historic_field": {"fixture": True},
    }
    legacy = json.dumps(legacy_data).encode("utf-8")
    legacy_path.write_bytes(legacy)
    old_last = json.dumps({"seq": 10, "active_layer": "control"})
    (data / "last_turn.json").write_text(old_last, encoding="utf-8")
    old_audit = '{"seq": 11, "turn_seq": 11}\n'
    (data / "turn_audit.jsonl").write_text(old_audit, encoding="utf-8")
    assert json.loads(run("--audit").stdout)["intimacy_points"] == 3
    assert not (data / "gf_turn_settlement.sqlite3").exists()

    # Both lengths are daily chats when no explicit layer matches.
    card(run(feed="PREV: last answer\nMSG: " + "x" * 44 + "\n"), 12)
    card(run("x" * 45), 13)
    card(run("x" * 45), 14)
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (6, 3)
    assert state["recent_reply_records"] == [
        {"length": 9, "layer": "sister"},
        {"length": 11, "layer": "control"},
    ]
    assert state["shared_jokes"] == ["old joke"]
    assert [row[:2] for row in turns] == [(12, None), (13, None), (14, None)]
    assert json.loads(run("--audit").stdout)["intimacy_points"] == 6
    assert legacy_path.read_bytes() == legacy
    assert (data / "turn_audit.jsonl").read_text(encoding="utf-8").startswith(old_audit)
    assert len(list((data / "session_memory").glob("*.json"))) == 3

    export = data_dir / "relationship-export.json"
    assert run("--export-relationship", str(export)).returncode == 0
    saved = json.loads(export.read_text(encoding="utf-8"))
    assert saved == {**legacy_data, **state}
    assert run("--export-relationship", str(export)).returncode != 0
    assert json.loads(export.read_text(encoding="utf-8")) == saved
    assert legacy_path.read_bytes() == legacy


    # Once the database has been archived, the legacy reader uses the exported state.
    from src.core.config import Config
    from src.core.state_manager import StateManager

    legacy_backup = legacy_path.with_suffix(".before-rollback.json")
    legacy_path.rename(legacy_backup)
    result = run("--export-relationship", str(legacy_path))
    assert result.returncode == 2 and "active relationship.json" in result.stderr
    export.replace(legacy_path)
    db = data / "gf_turn_settlement.sqlite3"
    archived = db.rename(db.with_suffix(".sqlite3.backup"))
    restored = StateManager(Config(data_dir=str(data_dir))).load_relationship()
    assert restored.model_dump() == state
    assert legacy_backup.read_bytes() == legacy
    with closing(sqlite3.connect(archived)) as conn:
        assert conn.execute("SELECT seq, turn_id, card FROM settled_turn ORDER BY seq").fetchall() == turns


@pytest.mark.parametrize(
    ("message", "layer", "interaction_type", "topics", "gain"),
    [
        pytest.param("桌" * 44, "baseline", "daily_chat", ["chat"], 1, id="44-characters"),
        pytest.param("桌" * 45, "baseline", "daily_chat", ["chat"], 1, id="45-characters"),
        pytest.param("桌" * 46, "baseline", "daily_chat", ["chat"], 1, id="46-characters"),
        pytest.param(
            "好几个小时没看手机" + "桌" * 37,
            "control", "deep_conversation", ["control"], 2, id="explicit-control",
        ),
    ],
)
def test_cli_settlement_uses_layer_without_length_fallback(
    turn_cli, message, layer, interaction_type, topics, gain,
):
    from src.core.config import Config
    from src.core.persona import PersonaEngine

    data_dir, run = turn_cli
    cfg = Config(data_dir=str(data_dir))
    cfg.ensure_dirs()
    PersonaEngine(cfg).apply_template("yandere_cold")
    legacy_state = {"current_level": 2, "intimacy_points": 50}
    Path(cfg.relationship_config_path).write_text(json.dumps(legacy_state), encoding="utf-8")

    data = data_dir / "data"
    (data_dir / "config" / "prob_hmac.key").write_text("01" * 32, encoding="utf-8")
    (data / "prob_shadow_state.json").write_text('{"mechanism_points_milli": 7000}', encoding="utf-8")

    args = ("--turn-id", "classification", "--now", "2026-12-04T12:00:00Z")
    feed = f"MSG: {message}\n"
    rendered = card(run(*args, feed=feed), 1)
    assert card(run(*args, feed=feed), 1) == rendered

    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (50 + gain, gain)
    assert turns == [(1, "classification", rendered)]

    audit = json.loads(run("--audit").stdout)
    entry = audit["last_audit"]
    assert audit["audit_turns_total"] == entry["seq"] == 1
    assert audit["intimacy_points"] == entry["intimacy"] == state["intimacy_points"]
    assert audit["daily_intimacy_gained"] == entry["daily_intimacy"] == gain
    assert entry["active_layer"] == layer

    [session_path] = (data / "session_memory").glob("*.json")
    session = json.loads(session_path.read_text(encoding="utf-8"))
    assert (session["interaction_type"], session["topics"], session["intimacy_gained"]) == (
        interaction_type, topics, gain,
    )
    with closing(sqlite3.connect(data / "gf_turn_settlement.sqlite3")) as conn:
        [(settled_session,)] = conn.execute("SELECT session_json FROM settled_turn").fetchall()
    assert session == json.loads(settled_session)

    with closing(sqlite3.connect(data / "prob_shadow_ledger.db")) as conn:
        shadow_events = conn.execute(
            "SELECT turn_seq, points_before_milli, points_after_milli FROM prob_events"
        ).fetchall()
    assert shadow_events == [(1, 7000, entry["prob_shadow_points_milli"])]


def test_replay_reuses_card_with_persona_and_memory(turn_cli, monkeypatch):
    from src.core.config import Config
    from src.core.memory import MemoryEngine
    from src.core.persona import PersonaEngine

    data_dir, run = turn_cli
    monkeypatch.setenv("GIRLFRIEND_LIGHTWEIGHT_MEMORY", "true")
    config = Config(data_dir=str(data_dir))
    config.ensure_dirs()
    PersonaEngine(config).apply_template("yandere_cold")
    engine = MemoryEngine(config)
    fragment = "orchid fixture blooms at noon"
    memory_id = engine.store_memory(fragment, "fact")

    args = ("--turn-id", "memory-event", "orchid")
    rendered = card(run(*args), 1)
    assert fragment in rendered
    before = engine.collection.get(ids=[memory_id])["metadatas"][0]
    assert int(before["access_count"]) == 1
    assert card(run(*args), 1) == rendered
    assert engine.collection.get(ids=[memory_id])["metadatas"][0] == before
    assert len(engine.load_recent_sessions()) == 1


MAINTENANCE_CLI = REPO / "grokbot" / "gf_soul_cli.py"


@pytest.fixture
def shared_mcp(turn_cli, monkeypatch):
    from src import mcp_server
    from src.core.config import Config

    data_dir, _ = turn_cli
    config = Config(data_dir=str(data_dir))
    monkeypatch.setenv("GIRLFRIEND_LIGHTWEIGHT_MEMORY", "true")
    monkeypatch.setattr(mcp_server, "get_config", lambda: config)
    monkeypatch.setattr(mcp_server, "_engines", None)

    def call(name, **arguments):
        result = asyncio.run(mcp_server.call_tool(name, arguments))
        return json.loads(result[0].text)

    return config, call


def seed_legacy(config, **entries):
    path = Path(config.relationship_config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def unkeyed_turns(data_dir):
    with closing(sqlite3.connect(data_dir / "data" / "gf_turn_settlement.sqlite3")) as conn:
        return conn.execute("SELECT seq, source FROM relationship_event ORDER BY seq").fetchall()


def test_mcp_migrates_and_shares_level_points_and_prev_with_gf_turn(turn_cli, shared_mcp):
    data_dir, run = turn_cli
    config, mcp = shared_mcp
    legacy = seed_legacy(config, intimacy_points=23, nickname="original", old_extra={"keep": True})
    original = legacy.read_bytes()
    data_root = data_dir / "data"
    data_root.mkdir()
    (data_root / "last_turn.json").write_text('{"seq": 4, "active_layer": "control"}', encoding="utf-8")

    def status():
        value = mcp("status_girlfriend")
        assert value["nickname"] == "original"
        return value["current_level"], value["intimacy_points"]

    assert status() == (0, 23)
    first = mcp("chat_girlfriend", user_message="hello")
    assert set(first) == {"persona_prompt", "memory_fragments", "relationship_summary", "de_ai_instructions"}
    assert status() == (0, 24)

    args = ("--turn-id", "groks-first")
    feed = "PREV: previous Grok reply\nMSG: hello\n"
    rendered = card(run(*args, feed=feed), 6)
    assert "Lv1" in rendered
    assert status() == (1, 0)
    for points in (1, 2):
        response = mcp("chat_girlfriend", user_message="hello", level=1, interaction_type="daily_chat")
        assert "Lv1" in response["relationship_summary"]
        assert status() == (1, points)
    assert card(run(*args, feed=feed), 6) == rendered
    assert status() == (1, 2)
    assert mcp("evolve_progress_girlfriend")["level"] == 1
    card(run("--turn-id", "groks-second", "--prev", "Grok second reply", "hello"), 9)

    state, turns = read_db(data_dir)
    assert state["recent_reply_records"] == [
        {"length": len("previous Grok reply"), "layer": "control"},
        {"length": len("Grok second reply"), "layer": "baseline"},
    ]
    assert [(row[0], row[1]) for row in turns] == [(6, "groks-first"), (9, "groks-second")]
    assert unkeyed_turns(data_dir) == [(5, "mcp"), (7, "mcp"), (8, "mcp")]
    audit = json.loads(run("--audit").stdout)
    assert (audit["current_level"], audit["intimacy_points"]) == status() == (1, 3)
    assert audit["last_audit"]["seq"] == 9
    assert legacy.read_bytes() == original


def test_concurrent_mcp_and_gf_turn_share_atomic_settlement(turn_cli, shared_mcp):
    data_dir, run = turn_cli
    config, mcp = shared_mcp
    legacy = seed_legacy(config, intimacy_points=4)
    original = legacy.read_bytes()
    assert mcp("status_girlfriend")["intimacy_points"] == 4

    def mcp_turns():
        return [mcp("chat_girlfriend", user_message="same text") for _ in range(4)]

    ids = ["repeated", "distinct-a", "distinct-b", "repeated"]
    with ThreadPoolExecutor(max_workers=5) as pool:
        pending_mcp = pool.submit(mcp_turns)
        pending_gf = [pool.submit(run, "--turn-id", event_id, "same text") for event_id in ids]
        gf_results = [pending.result() for pending in pending_gf]
        mcp_results = pending_mcp.result()

    assert all(result.returncode == 0 for result in gf_results), [result.stderr for result in gf_results]
    assert gf_results[0].stdout == gf_results[-1].stdout
    assert all("relationship_summary" in result for result in mcp_results)
    state, gf_turns = read_db(data_dir)
    mcp_turns = unkeyed_turns(data_dir)
    assert state["intimacy_points"] == 11
    assert state["daily_intimacy_gained"] == 7
    assert state["attributes"]["care"] == 3.5
    seqs = sorted([row[0] for row in gf_turns] + [row[0] for row in mcp_turns])
    assert seqs == list(range(1, 8))
    audits = (data_dir / "data" / "turn_audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["seq"] for line in audits] == seqs
    assert legacy.read_bytes() == original


def test_existing_gf_schema_and_pending_card_survive_mcp_write(turn_cli, shared_mcp):
    data_dir, run = turn_cli
    config, mcp = shared_mcp
    legacy = seed_legacy(config, intimacy_points=7)
    first_args = ("--turn-id", "old-card", "first")
    first_card = card(run(*first_args), 1)
    crash = """
import os
from grokbot import gf_turn
gf_turn._finish_turn = lambda *args: os._exit(92)
gf_turn.main()
"""
    pending_args = ("--turn-id", "old-pending", "--prev", "first reply", "second")
    assert run(*pending_args, fault=crash).returncode == 92
    data_root = data_dir / "data"
    with closing(sqlite3.connect(data_root / "gf_turn_settlement.sqlite3")) as conn, conn:
        conn.execute("DROP TABLE relationship_event")  # The pre-sharing schema has only the two original tables.
    # Simulate divergent archived JSON from an earlier local build. The settled SQLite state wins.
    legacy.write_text('{"intimacy_points": 100}', encoding="utf-8")
    original = legacy.read_bytes()
    assert mcp("status_girlfriend")["intimacy_points"] == 9
    assert "relationship_summary" in mcp("chat_girlfriend", user_message="third")
    assert mcp("status_girlfriend")["intimacy_points"] == 10
    audit_path = data_root / "turn_audit.jsonl"
    last_before_retry = (data_root / "last_turn.json").read_bytes()
    audit_before_retry = audit_path.read_bytes()
    assert card(run(*first_args), 1) == first_card
    recovered = card(run(*pending_args), 2)
    assert card(run(*pending_args), 2) == recovered
    assert (data_root / "last_turn.json").read_bytes() == last_before_retry
    assert audit_path.read_bytes() == audit_before_retry
    assert read_db(data_dir)[0]["intimacy_points"] == 10
    assert unkeyed_turns(data_dir) == [(3, "mcp")]
    assert legacy.read_bytes() == original


def test_failed_initialization_keeps_legacy_writes_closed(turn_cli, shared_mcp):
    from src.core.models import RelationshipState
    from src.core.relationship_store import SharedRelationshipError
    from src.core.state_manager import StateManager

    data_dir, run = turn_cli
    config, mcp = shared_mcp
    legacy = seed_legacy(config)
    legacy.write_bytes(b"{invalid")
    result = mcp("chat_girlfriend", user_message="first")
    assert "ValidationError" in result["error"]
    with closing(sqlite3.connect(data_dir / "data" / "gf_turn_settlement.sqlite3")) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []

    with pytest.raises(SharedRelationshipError, match="atomic mutation"):
        StateManager(config).save_relationship(RelationshipState(intimacy_points=100))
    with pytest.raises(ValueError):
        StateManager(config).update_relationship(lambda rel: rel.model_copy(update={"intimacy_points": 100}))
    assert run("--audit").returncode != 0
    assert run("--turn-id", "will-retry", "first").returncode == 1
    assert legacy.read_bytes() == b"{invalid"

    seed_legacy(config, intimacy_points=6)
    assert mcp("status_girlfriend")["intimacy_points"] == 6
    card(run("--turn-id", "will-retry", "first"), 1)
    assert mcp("status_girlfriend")["intimacy_points"] == 7


def test_api_and_maintenance_use_shared_state_and_reject_git_rollback(turn_cli, shared_mcp, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from starlette.datastructures import State

    from src import engine_server
    from src.core.git_manager import GitManager
    from src.core.relationship_store import SharedRelationshipError

    data_dir, run = turn_cli
    config, mcp = shared_mcp
    legacy = seed_legacy(config, intimacy_points=5)
    original = legacy.read_bytes()
    monkeypatch.setattr(engine_server, "get_config", lambda: config)
    monkeypatch.setattr(engine_server.app, "state", State())

    async def call_api():
        # Start the legacy API before SQLite exists to exercise a live cutover.
        async with engine_server.lifespan(engine_server.app):
            async with AsyncClient(transport=ASGITransport(app=engine_server.app), base_url="http://test") as api:
                assert (await api.get("/status")).json()["intimacy_points"] == 5
                card(run("--turn-id", "cutover", "first"), 1)
                assert (await api.get("/status")).json()["intimacy_points"] == 6
                chat = await api.post("/chat", json={
                    "user_message": "API chat",
                    "level": 1,
                    "interaction_type": "daily_chat",
                })
                assert chat.status_code == 200, chat.text
                assert (await api.post("/evolve")).json()["intimacy"] == 7
                assert (await api.get("/evolve/progress")).json()["level"] == 0

                old_commit = engine_server.app.state.git_manager.log()[-1]["hash"]
                for route in ("/rollback", "/evolve/revert", "/evolve/revert-to"):
                    response = await api.post(route, json={"commit_hash": old_commit})
                    assert response.status_code == 409
                    assert "--export-relationship" in response.json()["detail"]
                return old_commit

    old_commit = asyncio.run(call_api())
    for tool, args in (
        ("rollback_girlfriend", {"commit_hash": old_commit}),
        ("evolve_revert_girlfriend", {}),
        ("evolve_revert_to_girlfriend", {"commit_hash": old_commit}),
    ):
        assert "--export-relationship" in mcp(tool, **args)["error"]
    assert mcp("evolve_run_girlfriend")["intimacy"] == 7
    git = GitManager(str(data_dir))
    for revert in (
        lambda: git.checkout(old_commit),
        git.revert_last,
        git.revert_evolution_commit,
    ):
        with pytest.raises(SharedRelationshipError, match="--export-relationship"):
            revert()

    def cli(*args):
        result = run(*args, script=MAINTENANCE_CLI)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert cli("status")["relationship"]["intimacy_points"] == 7
    assert "Lv0" in cli("chat", "maintenance chat", "--json")["relationship_summary"]
    assert cli("evolve")["ok"]
    assert cli("init", "--template", "default", "--nickname", "new name")["nickname"] == "new name"
    status = mcp("status_girlfriend")
    assert (status["nickname"], status["intimacy_points"], status["current_level"]) == ("new name", 8, 0)
    assert unkeyed_turns(data_dir) == [(2, "api"), (3, "maintenance_cli")]
    assert legacy.read_bytes() == original
    denied = run("rollback", old_commit, script=MAINTENANCE_CLI)
    assert denied.returncode != 0 and "--export-relationship" in denied.stderr
